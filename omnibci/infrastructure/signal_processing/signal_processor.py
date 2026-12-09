"""Signal-stream state machine for epoch detection and decoding."""

import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
from enum import Enum
import logging
from queue import Empty
from typing import Optional
from uuid import uuid4

from omnibci.domain.signal import SignalChunk

from omnibci.domain.classification import Classification
from omnibci.domain.ports.algorithm import Abstention, Decoder, EpochDetector
from omnibci.application.command_contracts import prepare_signal_request, reset_input_request
from omnibci.application.events import (
    CommandFailureKind, CommandRequest, CommandResult, EpochProcessed,
    ProcessingInputStart, SignalPreparationReceipt, StreamBarrier, StreamDrainReceipt, TrialOutcome,
)
from omnibci.application.processing_source import requires_signal_preparation, validate_plan_binding
from omnibci.infrastructure.plugin_management.preparation import execution_receipt
from omnibci.shared.events import Event, EventType
from .processing_state import AwaitingEpochState, AssemblingEpochState
from .epoch.epoch_processor import EpochProcessor
from .epoch.pretrigger_buffer import PreTriggerBuffer
from .configuration_transactions import ConfigurationTransactions

logger = logging.getLogger(__name__)


class SignalProcessorCommand(Enum):
    should_stop = 'stream_processor_stop'
    stage_configuration = 'stage_processing_configuration'
    cancel_configuration = 'cancel_processing_configuration'
    prepare_signal = 'prepare_signal_processing'
    reset_input = 'reset_processing_input'


class SignalProcessor:
    """
    Orchestrates the epoch-detection state machine.

    Owns:
      - EpochDetector  — reads start/end markers from each chunk
      - State machine  — AwaitingEpochState / AssemblingEpochState
      - current_epoch  — the EpochProcessor for the epoch in flight (or None)

    Per-epoch lifecycle: a fresh EpochProcessor is created on each detected
    start (via new_epoch_processor()) and dropped on completion — no reused
    buffer / clear(). One prepared decoder retains its model across epochs;
    initialize_epoch resets its working state before receiving new samples.
    """

    def __init__(
        self,
        detector: EpochDetector,
        decoder: Decoder,
        command_queue,
        data_manager,
        event_bus,
        sample_rate: float | None = None,
        baseline_duration: float = 0.0,
        filters=None,
        generation: str | None = None,
        processing_revision: str | None = None,
        acquisition_revision: str | None = None,
        engine_revision: str | None = None,
        settings_snapshot: dict | None = None,
        runtime_counters=None,
        record_execution=None,
        stop_event=None,
    ) -> None:
        self.data_manager = data_manager
        self.event_bus = event_bus
        self.command_queue = command_queue
        self._record_execution = record_execution
        self._stop_event = stop_event

        # EpochDetector: reads epoch start/end markers from each chunk. Owned
        # here (the orchestration/state-machine level), not by EpochProcessor —
        # the state machine queries self.detector for boundaries.
        self.detector = detector

        # Ingredients for building a per-epoch EpochProcessor on demand.
        self._decoder = decoder
        # Ordered preprocessing filters (e.g. BaselineCorrection). Stateless pure
        # transforms, shared across all epochs.
        self._filters = list(filters or [])
        self._sample_rate = (None if requires_signal_preparation(settings_snapshot or {}) else sample_rate)
        self._baseline_duration = baseline_duration
        self._settings_snapshot = deepcopy(settings_snapshot)
        self._signal_plan = None
        self._signal_receipt = None
        self._input_attached = False
        self._owned_instances = {}
        self._cleanup_failure = None
        self._configuration_transactions = ConfigurationTransactions(self._release_pipeline)
        # Processing baseline_duration controls pre-trigger capture,
        # independently of whether a baseline-correction filter is configured.
        # Signal preparation supplies the observed sample rate.
        self.pre_trigger_samples = (round(baseline_duration * self._sample_rate)
                                    if self._sample_rate is not None else 0)
        # Rolling history of the continuous signal; supplies the samples before
        # each start marker, including prior trials. Capacity 0 disables capture.
        self.pretrigger = PreTriggerBuffer(capacity=self.pre_trigger_samples)
        # The EpochProcessor for the epoch currently being collected (or None
        # between epochs). Replaced — never reset — on each new start.
        self.current_epoch: Optional[EpochProcessor] = None

        # States hold a reference to this processor (the context)
        self._awaiting_state = AwaitingEpochState(self)
        self._assembling_state = AssemblingEpochState(self)
        self._current_state = self._awaiting_state

        self._should_stop = False
        self.generation = generation or (settings_snapshot or {}).get("CONFIG.generation") or str(uuid4())
        self._runtime_counters = runtime_counters
        self.completed_trials = runtime_counters[0] if runtime_counters is not None else 0
        self._epoch_number = runtime_counters[1] if runtime_counters is not None else 0
        self._epoch_record = None
        revisions = (settings_snapshot or {}).get("CONFIG.module_revisions", {})
        self.processing_revision = processing_revision if processing_revision is not None else revisions.get("processing")
        self.acquisition_revision = acquisition_revision if acquisition_revision is not None else revisions.get("acquisition")
        self.engine_revision = engine_revision if engine_revision is not None else (settings_snapshot or {}).get("CONFIG.engine_revision")
        self._last_sequence = runtime_counters[2] if runtime_counters is not None else -1
        self._drain_failure: str | None = None
        if decoder is not None or self._filters:
            try:
                self._setup_pipeline(self._filters, decoder)
            except BaseException as exc:
                try:
                    self._release_pipeline(self._filters, decoder)
                except Exception as cleanup:
                    exc.add_note(f"Pipeline setup cleanup failed: {cleanup}")
                raise

    def _require_healthy_binding(self):
        if self._cleanup_failure is not None:
            raise RuntimeError(f"Processing cleanup failed; restart the processing module: {self._cleanup_failure}")

    @staticmethod
    def _pipeline_stages(filters, decoder) -> tuple[tuple[str, object], ...]:
        stages = [(f"filter[{index}]", flt) for index, flt in enumerate(filters)]
        if decoder is not None:
            stages.append(("decoder", decoder))
        return tuple(stages)

    def _setup_pipeline(self, filters, decoder):
        """Prepare ordered filters then decoder once per binding."""
        self._require_healthy_binding()
        for label, stage in self._pipeline_stages(filters, decoder):
            self._owned_instances[id(stage)] = (label, stage)
            stage.setup()

    def _release_instances(self, instances):
        errors = []
        messages = []
        for stage in tuple(instances):
            if stage is None or id(stage) not in self._owned_instances:
                continue
            # A failed teardown may already have released some resources. Do not
            # implicitly retry it during stop/finally; fail the processing owner.
            label, _ = self._owned_instances.pop(id(stage))
            try:
                stage.teardown()
            except BaseException as exc:
                self._should_stop = True
                self._input_attached = False
                gate = getattr(self.data_manager, "processing_active", None)
                if gate is not None:
                    gate.clear()
                detail = f"{label}: {exc}"
                if not isinstance(exc, Exception):
                    self._cleanup_failure = self._drain_failure = detail
                    raise
                messages.append(detail)
                errors.append(exc)
        if messages:
            combined = "; ".join(messages)
            self._cleanup_failure = (
                combined if self._cleanup_failure is None
                else f"{self._cleanup_failure}; {combined}"
            )
            self._drain_failure = self._cleanup_failure
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ExceptionGroup("; ".join(messages), errors)

    def _release_pipeline(self, filters, decoder):
        self._release_instances(stage for _, stage in reversed(self._pipeline_stages(filters, decoder)))

    def _close_pipelines(self):
        errors = []
        try:
            self._cancel_pending_configuration("Signal Processing stopped before the trial boundary")
        except Exception as exc:
            errors.append(exc)
        try:
            self._release_instances(reversed(tuple(stage for _, stage in self._owned_instances.values())))
        except Exception as exc:
            errors.append(exc)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ExceptionGroup(self._cleanup_failure or "Processing cleanup failed", errors)
        self._require_healthy_binding()

    def new_epoch_processor(self) -> EpochProcessor:
        """Build a fresh EpochProcessor for a newly opened epoch."""
        self._require_healthy_binding()
        self._install_pending_configuration()
        return EpochProcessor(
            decoder=self._decoder,
            sample_rate=self._sample_rate,
            filters=self._filters,
            processing_revision=self.processing_revision,
            acquisition_revision=self.acquisition_revision,
        )

    def complete_trial(self, classification: Classification) -> TrialOutcome:
        """Publish each decoded result before advancing to the next epoch."""
        outcome = TrialOutcome(
            generation=self.generation, trial_number=self.completed_trials + 1,
            classification=classification,
            processing_revision=self.current_epoch.processing_revision,
            acquisition_revision=self.current_epoch.acquisition_revision,
        )
        if self._runtime_counters is not None:
            self._runtime_counters[0] = outcome.trial_number
        self.event_bus.put_event(Event(EventType.TrialCompleted, outcome))
        self.completed_trials = outcome.trial_number
        return outcome

    def record_epoch_started(self, event_id: int, channel_count: int) -> None:
        """Capture the identity and signal metadata before collecting an epoch."""
        self._epoch_number += 1
        if self._runtime_counters is not None:
            self._runtime_counters[1] = self._epoch_number
        self._epoch_record = {
            "generation": self.generation,
            "epoch_number": self._epoch_number,
            "event_id": event_id,
            "processing_revision": self.processing_revision,
            "acquisition_revision": self.acquisition_revision,
            "sample_rate": self._sample_rate,
            "channel_count": channel_count,
            "started_at": datetime.now(timezone.utc),
        }

    def record_epoch_processed(self, status: str, reason: str, *,
                               classification: Classification | None = None,
                               trial_number: int | None = None,
                               error: str | None = None,
                               detail: str | None = None) -> None:
        """Publish terminal metadata without copying signals or changing outcomes."""
        metadata = self._epoch_record
        if metadata is None:
            return
        # Clear before publishing: shutdown and drain error paths may converge.
        self._epoch_record = None
        try:
            record = EpochProcessed(
                **metadata, completed_at=datetime.now(timezone.utc),
                sample_count=self.current_epoch.sample_count if self.current_epoch is not None else 0,
                pre_trigger_samples=self.current_epoch.pre_trigger_samples if self.current_epoch is not None else 0,
                status=status, reason=reason,
                classification=classification, trial_number=trial_number, error=error,
                detail=detail,
            )
            self.event_bus.put_event(Event(EventType.EpochProcessed, record))
        except Exception:
            # Inspection must not turn a successful decode into a failed trial,
            # or replace the original algorithm exception during shutdown.
            logger.exception("Unable to publish epoch processing record")

    async def next_chunk(self, timeout: float = 0.05) -> "SignalChunk | None":
        """Wait off-loop for a chunk and return control after the timeout."""
        loop = asyncio.get_running_loop()
        pending = loop.run_in_executor(None, self.data_manager.get_data, timeout)
        try:
            item = await asyncio.shield(pending)
        except asyncio.CancelledError:
            # A cancelled await does not cancel a blocking queue get. Join it
            # before shutdown so an already-consumed barrier is not orphaned.
            item = await pending
            if isinstance(item, StreamBarrier):
                self._emit_drain_result(item, ok=False, error_code="PROCESSOR_CANCELLED",
                                        message="Signal Processing stopped before completing the drain")
            raise
        if isinstance(item, ProcessingInputStart):
            self._on_input_start(item)
            return None
        if isinstance(item, StreamBarrier):
            self._on_stream_barrier(item)
            return None
        if isinstance(item, SignalChunk):
            if not self._input_attached:
                return None
            if requires_signal_preparation(self._settings_snapshot or {}):
                if self._signal_plan is None:
                    raise RuntimeError("Signal processing has not been prepared")
                if self._signal_plan.requires_data_mapping:
                    item = self._signal_plan.apply(item)
            self._last_sequence = item.sequence_id
        return item

    def _on_input_start(self, marker: ProcessingInputStart) -> None:
        try:
            self._require_healthy_binding()
            if not self._signal_receipt or marker.receipt != self._signal_receipt:
                raise ValueError("Processing input does not match the prepared signal plan")
            if self._input_attached and self.current_epoch is not None:
                raise ValueError("Detach the previous input before attaching a new one")
            self._last_sequence = marker.last_sequence
            self._input_attached = True
            self._drain_failure = None
            result = CommandResult(marker.command_id, EventType.AttachProcessingInput.name,
                                   ok=True, data={**marker.receipt.to_dict(), "last_sequence": marker.last_sequence,
                                                  "attached": True})
        except Exception as exc:
            result = CommandResult(marker.command_id, EventType.AttachProcessingInput.name,
                                   ok=False, message=str(exc), error_code="PROCESSING_INPUT_REJECTED",
                                   failure_kind=CommandFailureKind.REJECTED)
        self.event_bus.put_event(Event(EventType.CommandResult, result))

    def _on_stream_barrier(self, barrier: StreamBarrier) -> None:
        """Prior data and its trial events have completed on this producer."""
        processing_started = False
        try:
            if (barrier.generation != self.generation
                    or barrier.engine_revision != self.engine_revision):
                raise ValueError("Drain barrier belongs to a different runtime generation or revision")
            if barrier.input_id is not None and barrier.input_id != (self._signal_receipt.input_id if self._signal_receipt else None):
                raise ValueError("Drain barrier belongs to a previous processing input")
            if barrier.last_sequence != self._last_sequence:
                raise ValueError("Drain barrier sequence differs from the last consumed signal chunk")
            # Source sequences survive module restarts. The FIFO marker proves
            # consumption even when its producer has a newer configuration;
            # pipeline source context changes only during signal preparation.
            if self._drain_failure is not None:
                raise RuntimeError(self._drain_failure)
            processing_started = True
            reason = "processing_detached" if barrier.command == EventType.DetachProcessingInput.name else "stream_stop"
            interrupted = self.current_epoch is not None
            if self.current_epoch is not None:
                complete, outcome_value = self.current_epoch.decode_if_ready()
                if complete and isinstance(outcome_value, Classification):
                    outcome = self.complete_trial(outcome_value)
                    self.record_epoch_processed(
                        "decoded", reason, classification=outcome_value,
                        trial_number=outcome.trial_number,
                    )
                    interrupted = False
                elif complete and isinstance(outcome_value, Abstention):
                    self.record_epoch_processed(
                        "no_result", "decoder_abstained", detail=outcome_value.detail,
                    )
                    interrupted = False
                else:
                    self.record_epoch_processed("interrupted", reason)
            self.transition_to_awaiting()
            self.pretrigger.clear()
            if barrier.command == EventType.DetachProcessingInput.name:
                self._input_attached = False
            receipt = StreamDrainReceipt(
                generation=self.generation, acquisition_revision=barrier.acquisition_revision,
                processing_revision=self.processing_revision, engine_revision=self.engine_revision,
                last_sequence=self._last_sequence, completed_trials=self.completed_trials,
                interrupted_epoch=interrupted,
            )
            self._emit_drain_result(barrier, ok=True, data=receipt.to_dict())
        except Exception as exc:
            if processing_started:
                # A stateful decoder or trial publisher may already have
                # mutated state. A retry must not silently discard that failure.
                self._drain_failure = str(exc)
                self.record_epoch_processed("error", "error", error=str(exc))
            logger.exception("Stream drain failed: %s", exc)
            self._emit_drain_result(barrier, ok=False, error_code="STREAM_DRAIN_FAILED", message=str(exc))

    def _emit_drain_result(self, barrier: StreamBarrier, *, ok: bool, data=None,
                           error_code=None, message=None) -> None:
        if barrier.command_id is None:
            return
        self.event_bus.put_event(Event(EventType.CommandResult, CommandResult(
            command_id=barrier.command_id, command=barrier.command,
            ok=ok, message=message, error_code=error_code, data=data,
            failure_kind=None if ok else CommandFailureKind.EXECUTION_FAILED,
        )))

    def run(self) -> None:
        asyncio.run(self.serve())

    def transition_to_awaiting(self) -> None:
        # Drop the just-completed epoch; the next start builds a fresh one.
        self.current_epoch = None
        self._current_state = self._awaiting_state
        self._install_pending_configuration()
        logger.debug("→ AwaitingEpochState")

    def transition_to_assembling(self) -> None:
        self._current_state = self._assembling_state
        logger.debug("→ AssemblingEpochState")

    async def serve(self) -> None:
        try:
            while not self._should_stop and not (self._stop_event and self._stop_event.is_set()):
                try:
                    command = self.command_queue.get_nowait()
                except Empty:
                    pass
                else:
                    self._execute(command)
                if self._should_stop:
                    break
                await self._current_state.run()
        except Exception as exc:
            self.record_epoch_processed("error", "error", error=str(exc))
            raise
        finally:
            gate = getattr(self.data_manager, "processing_active", None)
            if gate is not None:
                gate.clear()
            self.record_epoch_processed("interrupted", "processor_stop")
            self._close_pipelines()

    def _execute(self, item) -> None:
        """Execute a ``(command, payload)`` pair; process stop uses payload None."""
        command, raw_payload = item
        request = CommandRequest.from_value(raw_payload)
        if command == SignalProcessorCommand.reset_input:
            if request is not None:
                self._reset_input(request)
            return
        if command == SignalProcessorCommand.prepare_signal:
            if request is not None:
                self._prepare_signal(request)
            return
        if command in (SignalProcessorCommand.stage_configuration, SignalProcessorCommand.cancel_configuration):
            if request is None:
                logger.warning("Signal Processing configuration command requires a correlation envelope")
                return
            if command == SignalProcessorCommand.stage_configuration:
                self._stage_configuration(request)
            else:
                self._cancel_configuration(request)
            return

        ok = True
        message = None
        error_code = None
        if command == SignalProcessorCommand.should_stop:
            self._should_stop = True
            try:
                self._close_pipelines()
            except Exception as exc:
                detail = self._cleanup_failure or (exc.message if isinstance(exc, BaseExceptionGroup) else str(exc))
                ok, message, error_code = False, detail, "PROCESSING_CLEANUP_FAILED"
        else:
            logger.warning("SignalProcessor: unknown command %r", command)
            ok = False
            message = f"Unknown signal-processor command: {command!r}"
            error_code = "UNKNOWN_COMMAND"

        if request is not None:
            self._emit_command_result(
                request,
                command,
                ok=ok,
                message=message,
                error_code=error_code,
            )

    def _prepare_signal(self, request):
        from omnibci.domain.channel_mapping import ResolvedSignalPlan
        from .signal_configuration import load_signal_pipeline
        decoder = None
        filters = ()
        try:
            self._require_healthy_binding()
            payload = prepare_signal_request(request.payload)
            snapshot = deepcopy(self._settings_snapshot or {})
            source_snapshot = payload.get("settings_snapshot")
            if source_snapshot is not None:
                if (not isinstance(source_snapshot, dict)
                        or source_snapshot.get("CONFIG.generation") != self.generation
                        or source_snapshot.get("CONFIG.engine_revision") != self.engine_revision
                        or source_snapshot.get("CONFIG.module_revisions", {}).get("processing") != self.processing_revision):
                    raise ValueError("Signal source context belongs to a different processing runtime")
                for key in tuple(snapshot):
                    if key.startswith("ACQUISITION."):
                        del snapshot[key]
                snapshot.update({key: deepcopy(value) for key, value in source_snapshot.items()
                                 if key.startswith("ACQUISITION.")})
                snapshot["PLUGINS.bindings"] = [
                    deepcopy(binding) for binding in snapshot.get("PLUGINS.bindings", ())
                    if binding.get("slot") != "acquisition.source"
                ] + [deepcopy(binding) for binding in source_snapshot.get("PLUGINS.bindings", ())
                     if binding.get("slot") == "acquisition.source"]
                snapshot.setdefault("CONFIG.module_revisions", {})["acquisition"] = source_snapshot.get(
                    "CONFIG.module_revisions", {}).get("acquisition")
            acquisition_revision = snapshot.get("CONFIG.module_revisions", {}).get(
                "acquisition", self.acquisition_revision)
            plan = ResolvedSignalPlan.from_dict(payload["plan"])
            receipt = SignalPreparationReceipt.from_value(payload["receipt"])
            if (receipt.generation != self.generation
                    or receipt.processing_revision != self.processing_revision
                    or receipt.acquisition_revision != acquisition_revision
                    or receipt.engine_revision != self.engine_revision
                    or receipt.plan_fingerprint != plan.fingerprint
                    or plan.acquisition_revision != acquisition_revision):
                raise ValueError("Signal preparation belongs to a different runtime or connection")
            validate_plan_binding(snapshot, plan)
            if receipt != self._signal_receipt:
                if self.current_epoch is not None or self._configuration_transactions.pending is not None:
                    raise ValueError("Drain the stream before preparing a new signal plan")
                decoder, detector, filters = load_signal_pipeline(snapshot, plan)
                self._setup_pipeline(filters, decoder)
                if self._record_execution is not None:
                    self._record_execution(execution_receipt(snapshot, "processing", receipt.input_id))
                self._release_pipeline(self._filters, self._decoder)
                self._decoder, self.detector, self._filters = decoder, detector, list(filters)
                self._sample_rate = plan.source.sample_rate
                self.pre_trigger_samples = round(self._baseline_duration * self._sample_rate)
                self.pretrigger = PreTriggerBuffer(capacity=self.pre_trigger_samples)
                self._signal_plan = plan
                self._signal_receipt = receipt
                self._input_attached = False
                self._settings_snapshot = snapshot
                self.acquisition_revision = acquisition_revision
            result = CommandResult(request.command_id, EventType.PrepareSignalProcessing.name,
                                   ok=True, data=receipt.to_dict())
        except Exception as exc:
            if (decoder is not None and decoder is not self._decoder) or (filters and list(filters) != self._filters):
                try:
                    self._release_pipeline(filters, decoder)
                except Exception as cleanup:
                    exc.add_note(f"Candidate pipeline cleanup failed: {cleanup}")
            result = CommandResult(request.command_id, EventType.PrepareSignalProcessing.name,
                                   ok=False, message=str(exc),
                                   error_code="PROCESSING_CLEANUP_FAILED" if self._cleanup_failure else "SIGNAL_PREPARATION_FAILED",
                                   failure_kind=(CommandFailureKind.EXECUTION_FAILED if self._cleanup_failure
                                                 else CommandFailureKind.REJECTED))
        self._publish_configuration_result(result)

    def _reset_input(self, request):
        """Invalidate an input whose producer is gone; never claim it drained."""
        try:
            payload = reset_input_request(request.payload)
            expected = {"generation": self.generation, "engine_revision": self.engine_revision,
                        **({"expected_acquisition_revision": self.acquisition_revision}
                           if "expected_acquisition_revision" in payload
                           else {"expected_revision": self.processing_revision})}
            if (any(payload[key] != value for key, value in expected.items())
                    or "input_id" in payload
                    and payload["input_id"] != (self._signal_receipt.input_id if self._signal_receipt else None)):
                raise ValueError("Input reset belongs to another processing runtime")
        except (TypeError, ValueError):
            result = CommandResult(request.command_id, EventType.ResetProcessingInput.name,
                                   ok=False, message="Input reset belongs to another processing runtime",
                                   error_code="PROCESSING_INPUT_REJECTED", failure_kind=CommandFailureKind.REJECTED)
        else:
            gate = getattr(self.data_manager, "processing_active", None)
            if gate is not None:
                gate.clear()
            self.record_epoch_processed("interrupted", "processing_detached" if "input_id" in request.payload else "source_unavailable")
            self.pretrigger.clear()
            self._input_attached = False
            self._signal_receipt = None
            self._signal_plan = None
            self.current_epoch = None
            self._current_state = self._awaiting_state
            try:
                self._require_healthy_binding()
                # Reset must cancel a candidate before any natural-boundary installation.
                self._cancel_pending_configuration("Processing input became unavailable")
                self._release_pipeline(self._filters, self._decoder)
                self._decoder = self.detector = None
                self._filters = []
                self._drain_failure = None
                result = CommandResult(request.command_id, EventType.ResetProcessingInput.name, ok=True,
                                       data={"generation": self.generation, "engine_revision": self.engine_revision,
                                             "processing_revision": self.processing_revision, "attached": False})
            except Exception as exc:
                result = CommandResult(request.command_id, EventType.ResetProcessingInput.name, False,
                                       str(exc), "PROCESSING_CLEANUP_FAILED", CommandFailureKind.EXECUTION_FAILED)
        self._publish_configuration_result(result)

    def _publish_configuration_result(self, result):
        self.event_bus.put_event(Event(EventType.CommandResult, result))

    def _stage_configuration(self, request):
        if self._cleanup_failure is not None:
            self._publish_configuration_result(CommandResult(
                request.command_id, EventType.StageProcessingConfiguration.name, False,
                self._cleanup_failure, "PROCESSING_CLEANUP_FAILED", CommandFailureKind.EXECUTION_FAILED,
            ))
            return
        newly_staged, result = self._configuration_transactions.stage(
            request, generation=self.generation, revision=self.processing_revision,
            engine_revision=self.engine_revision, drained=self.current_epoch is None,
            current_snapshot=self._settings_snapshot, sample_rate=self._sample_rate,
            baseline_duration=self._baseline_duration, signal_plan=self._signal_plan,
        )
        if result is not None:
            self._publish_configuration_result(result)
        if newly_staged:
            try:
                candidate = self._configuration_transactions.pending[1]
                self._setup_pipeline(candidate.filters, candidate.decoder)
                if candidate.decoder is not None and self._record_execution is not None:
                    self._record_execution(execution_receipt(candidate.settings_snapshot, "processing", request.command_id))
            except Exception as exc:
                self._cancel_pending_configuration(str(exc), error_code="PROCESSING_CONFIGURATION_REJECTED")
                return
            if self.current_epoch is None:
                try:
                    self._install_pending_configuration()
                except Exception:
                    # The installation path already rejected the correlated candidate.
                    if self._cleanup_failure is None:
                        raise

    def _install_configuration(self, snapshot, pipeline=None):
        if pipeline is not None:
            self._release_pipeline(self._filters, self._decoder)
            self._decoder = pipeline.decoder
            self._filters = list(pipeline.filters)
        self._settings_snapshot = snapshot
        self.processing_revision = snapshot["CONFIG.module_revisions"]["processing"]
        if self._signal_receipt is not None:
            self._signal_receipt = replace(self._signal_receipt, processing_revision=self.processing_revision)

    def _install_pending_configuration(self):
        pending = self._configuration_transactions.pending
        if pending is None:
            return
        _, candidate = pending
        try:
            self._require_healthy_binding()
            self._install_configuration(candidate.settings_snapshot, pipeline=candidate)
        except Exception as exc:
            detail = self._cleanup_failure or (exc.message if isinstance(exc, BaseExceptionGroup) else str(exc))
            self._cancel_pending_configuration(
                detail, error_code="PROCESSING_CLEANUP_FAILED" if self._cleanup_failure else "PROCESSING_CONFIGURATION_REJECTED",
            )
            raise
        result = self._configuration_transactions.complete_applied(
            generation=self.generation, revision=self.processing_revision, engine_revision=self.engine_revision,
        )
        self._publish_configuration_result(result)

    def _cancel_pending_configuration(self, message, *, error_code="PROCESSING_CONFIGURATION_CANCELLED"):
        result = self._configuration_transactions.cancel_pending(
            message, generation=self.generation, revision=self.processing_revision, engine_revision=self.engine_revision,
            error_code=error_code,
        )
        if result is not None:
            self._publish_configuration_result(result)
            if result.error_code == "PROCESSING_CLEANUP_FAILED":
                raise RuntimeError(result.message)

    def _cancel_configuration(self, request):
        for result in self._configuration_transactions.cancel(
            request, generation=self.generation, revision=self.processing_revision, engine_revision=self.engine_revision,
        ):
            self._publish_configuration_result(result)

    def _emit_command_result(
        self,
        request: CommandRequest,
        command,
        *,
        ok: bool,
        message: str | None,
        error_code: str | None,
    ) -> None:
        command_name = command.name if isinstance(command, Enum) else str(command)
        self.event_bus.put_event(Event(
            EventType.CommandResult,
            CommandResult(
                command_id=request.command_id,
                command=command_name,
                ok=ok,
                message=message,
                error_code=error_code,
            ),
        ))
