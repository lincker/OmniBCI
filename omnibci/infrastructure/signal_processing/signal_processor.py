"""Signal-stream worker coordinator composing EpochProcessingEngine and SignalCommandController."""

import asyncio
from copy import deepcopy
import logging
from queue import Empty
from typing import Optional
from uuid import uuid4

from omnibci.domain.signal import SignalChunk
from omnibci.domain.classification import Classification
from omnibci.domain.ports.algorithm import Decoder, EpochDetector
from omnibci.application.events import (
    CommandFailureKind, CommandRequest, CommandResult,
    ProcessingInputStart, StreamBarrier, StreamDrainReceipt, TrialOutcome,
)
from omnibci.application.processing_source import requires_signal_preparation
from omnibci.shared.events import Event, EventType

from .command_controller import (
    SignalCommandController,
    SignalProcessorCommand as SignalProcessorCommand,
)
from .epoch.epoch_processor import EpochProcessor
from .epoch_engine import EpochProcessingEngine

logger = logging.getLogger(__name__)


class SignalProcessor:
    """
    Worker coordinator bridging DataManager / command queues to EpochProcessingEngine.

    Delegates stateful epoch detection, pre-trigger history, and plugin lifecycle
    to ``EpochProcessingEngine``, and delegates worker command routing and hot-swap
    configuration transactions to ``SignalCommandController``.
    """

    def __init__(
        self,
        detector: EpochDetector | None,
        decoder: Decoder | None,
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

        self._settings_snapshot = deepcopy(settings_snapshot)
        self._signal_plan = None
        self._signal_receipt = None
        self._input_attached = False
        self._should_stop = False

        self.generation = generation or (settings_snapshot or {}).get("CONFIG.generation") or str(uuid4())
        revisions = (settings_snapshot or {}).get("CONFIG.module_revisions", {})
        self.processing_revision = processing_revision if processing_revision is not None else revisions.get("processing")
        self.acquisition_revision = acquisition_revision if acquisition_revision is not None else revisions.get("acquisition")
        self.engine_revision = engine_revision if engine_revision is not None else (settings_snapshot or {}).get("CONFIG.engine_revision")
        self._last_sequence = runtime_counters[2] if runtime_counters is not None else -1
        self._drain_failure: str | None = None

        initial_sample_rate = None if requires_signal_preparation(settings_snapshot or {}) else sample_rate
        self._epoch_engine = EpochProcessingEngine(
            detector=detector,
            decoder=decoder,
            event_bus=event_bus,
            sample_rate=initial_sample_rate,
            baseline_duration=baseline_duration,
            filters=filters,
            generation=self.generation,
            processing_revision=self.processing_revision,
            acquisition_revision=self.acquisition_revision,
            runtime_counters=runtime_counters,
            event_bus_provider=lambda: self.event_bus,
            generation_provider=lambda: self.generation,
            processing_revision_provider=lambda: self.processing_revision,
            acquisition_revision_provider=lambda: self.acquisition_revision,
            on_epoch_boundary=lambda: self._install_pending_configuration(),
            on_teardown_aborted=lambda: self._on_teardown_aborted(),
            on_cleanup_failure=lambda detail: self._on_cleanup_failure(detail),
            state_context=self,
        )
        self._commands = SignalCommandController(self, self._epoch_engine)

    def _on_teardown_aborted(self) -> None:
        self._should_stop = True
        self._input_attached = False
        gate = getattr(self.data_manager, "processing_active", None)
        if gate is not None:
            gate.clear()

    def _on_cleanup_failure(self, detail: str) -> None:
        self._drain_failure = detail

    # ------------------------------------------------------------------
    # Delegated stateful epoch/pipeline properties (single source of truth)
    # ------------------------------------------------------------------

    @property
    def detector(self):
        return self._epoch_engine.detector

    @detector.setter
    def detector(self, value) -> None:
        self._epoch_engine.detector = value

    @property
    def _decoder(self):
        return self._epoch_engine.decoder

    @_decoder.setter
    def _decoder(self, value) -> None:
        self._epoch_engine.decoder = value

    @property
    def _filters(self):
        return self._epoch_engine.filters

    @_filters.setter
    def _filters(self, value) -> None:
        self._epoch_engine.filters = value

    @property
    def _sample_rate(self):
        return self._epoch_engine.sample_rate

    @_sample_rate.setter
    def _sample_rate(self, value) -> None:
        self._epoch_engine.sample_rate = value

    @property
    def _baseline_duration(self):
        return self._epoch_engine.baseline_duration

    @_baseline_duration.setter
    def _baseline_duration(self, value) -> None:
        self._epoch_engine.baseline_duration = value

    @property
    def pre_trigger_samples(self) -> int:
        return self._epoch_engine.pre_trigger_samples

    @pre_trigger_samples.setter
    def pre_trigger_samples(self, value: int) -> None:
        self._epoch_engine.pre_trigger_samples = value

    @property
    def pretrigger(self):
        return self._epoch_engine.pretrigger

    @pretrigger.setter
    def pretrigger(self, value) -> None:
        self._epoch_engine.pretrigger = value

    @property
    def current_epoch(self) -> Optional[EpochProcessor]:
        return self._epoch_engine.current_epoch

    @current_epoch.setter
    def current_epoch(self, value: Optional[EpochProcessor]) -> None:
        self._epoch_engine.current_epoch = value

    @property
    def _awaiting_state(self):
        return self._epoch_engine.awaiting_state

    @property
    def _assembling_state(self):
        return self._epoch_engine.assembling_state

    @property
    def _current_state(self):
        return self._epoch_engine.current_state

    @_current_state.setter
    def _current_state(self, value) -> None:
        self._epoch_engine.current_state = value

    @property
    def completed_trials(self) -> int:
        return self._epoch_engine.completed_trials

    @completed_trials.setter
    def completed_trials(self, value: int) -> None:
        self._epoch_engine.completed_trials = value

    @property
    def _epoch_number(self) -> int:
        return self._epoch_engine.epoch_number

    @_epoch_number.setter
    def _epoch_number(self, value: int) -> None:
        self._epoch_engine.epoch_number = value

    @property
    def _epoch_record(self):
        return self._epoch_engine.epoch_record

    @_epoch_record.setter
    def _epoch_record(self, value) -> None:
        self._epoch_engine.epoch_record = value

    @property
    def _runtime_counters(self):
        return self._epoch_engine._runtime_counters

    @_runtime_counters.setter
    def _runtime_counters(self, value) -> None:
        self._epoch_engine._runtime_counters = value

    @property
    def _owned_instances(self):
        return self._epoch_engine.owned_instances

    @property
    def _cleanup_failure(self):
        return self._epoch_engine.cleanup_failure

    @_cleanup_failure.setter
    def _cleanup_failure(self, value) -> None:
        self._epoch_engine.cleanup_failure = value

    @property
    def _configuration_transactions(self):
        return self._commands.transactions

    # ------------------------------------------------------------------
    # Epoch & pipeline lifecycle delegation
    # ------------------------------------------------------------------

    def _require_healthy_binding(self):
        self._epoch_engine.require_healthy_binding()

    @staticmethod
    def _pipeline_stages(filters, decoder) -> tuple[tuple[str, object], ...]:
        return EpochProcessingEngine.pipeline_stages(filters, decoder)

    def _setup_pipeline(self, filters, decoder):
        self._epoch_engine.setup_pipeline(filters, decoder)

    def _release_instances(self, instances):
        self._epoch_engine.release_instances(instances)

    def _release_pipeline(self, filters, decoder):
        self._epoch_engine.release_pipeline(filters, decoder)

    def _close_pipelines(self):
        self._commands.close_pipelines()

    def new_epoch_processor(self) -> EpochProcessor:
        return self._epoch_engine.new_epoch_processor()

    def complete_trial(self, classification: Classification) -> TrialOutcome:
        return self._epoch_engine.complete_trial(classification)

    def record_epoch_started(self, event_id: int, channel_count: int) -> None:
        self._epoch_engine.record_epoch_started(event_id, channel_count)

    def record_epoch_processed(self, status: str, reason: str, *,
                               classification: Classification | None = None,
                               trial_number: int | None = None,
                               error: str | None = None,
                               detail: str | None = None) -> None:
        self._epoch_engine.record_epoch_processed(
            status, reason, classification=classification,
            trial_number=trial_number, error=error, detail=detail,
        )

    def transition_to_awaiting(self) -> None:
        self._epoch_engine.transition_to_awaiting()

    def transition_to_assembling(self) -> None:
        self._epoch_engine.transition_to_assembling()

    # ------------------------------------------------------------------
    # Worker queue consumption & FIFO stream control markers
    # ------------------------------------------------------------------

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
            interrupted = self._epoch_engine.drain_active_epoch(reason)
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

    # ------------------------------------------------------------------
    # Command controller delegation
    # ------------------------------------------------------------------

    def _execute(self, item) -> None:
        self._commands.execute(item)

    def _prepare_signal(self, request):
        self._commands.prepare_signal(request)

    def _reset_input(self, request):
        self._commands.reset_input(request)

    def _publish_configuration_result(self, result):
        self._commands.publish_configuration_result(result)

    def _stage_configuration(self, request):
        self._commands.stage_configuration(request)

    def _install_configuration(self, snapshot, pipeline=None):
        self._commands.install_configuration(snapshot, pipeline=pipeline)

    def _install_pending_configuration(self):
        self._commands.install_pending_configuration()

    def _cancel_pending_configuration(self, message, *, error_code="PROCESSING_CONFIGURATION_CANCELLED"):
        self._commands.cancel_pending_configuration(message, error_code=error_code)

    def _cancel_configuration(self, request):
        self._commands.cancel_configuration(request)

    def _emit_command_result(
        self,
        request: CommandRequest,
        command,
        *,
        ok: bool,
        message: str | None,
        error_code: str | None,
    ) -> None:
        self._commands.emit_command_result(
            request, command, ok=ok, message=message, error_code=error_code,
        )
