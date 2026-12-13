"""Stateful epoch processing engine isolated from worker command queues."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timezone
import logging
from typing import Any, cast
from uuid import uuid4

from omnibci.application.events import EpochProcessed, TrialOutcome
from omnibci.domain.classification import Classification
from omnibci.domain.ports.algorithm import Abstention, Decoder, EpochDetector, Filter
from omnibci.domain.signal import SignalChunk
from omnibci.shared.events import Event, EventType

from .epoch.epoch_processor import EpochProcessor
from .epoch.pretrigger_buffer import PreTriggerBuffer
from .processing_state import AssemblingEpochState, AwaitingEpochState

logger = logging.getLogger(__name__)


class EpochProcessingEngine:
    """Owns the epoch-detection state machine, pre-trigger history, and plugin lifecycle.

    Can be exercised synchronously and directly via ``process_chunk(chunk)``
    without multiprocessing queues, worker loops, or command envelopes.
    """

    def __init__(
        self,
        detector: EpochDetector | None,
        decoder: Decoder | None,
        event_bus: Any,
        *,
        sample_rate: float | None = None,
        baseline_duration: float = 0.0,
        filters: Sequence[Filter] | None = None,
        generation: str | None = None,
        processing_revision: str | None = None,
        acquisition_revision: str | None = None,
        runtime_counters: Any = None,
        event_bus_provider: Callable[[], Any] | None = None,
        generation_provider: Callable[[], str] | None = None,
        processing_revision_provider: Callable[[], str | None] | None = None,
        acquisition_revision_provider: Callable[[], str | None] | None = None,
        on_epoch_boundary: Callable[[], None] | None = None,
        on_teardown_aborted: Callable[[], None] | None = None,
        on_cleanup_failure: Callable[[str], None] | None = None,
        state_context: Any | None = None,
    ) -> None:
        self._static_event_bus = event_bus
        self._event_bus_provider = event_bus_provider
        self._static_generation = generation or str(uuid4())
        self._generation_provider = generation_provider
        self._static_processing_revision = processing_revision
        self._processing_revision_provider = processing_revision_provider
        self._static_acquisition_revision = acquisition_revision
        self._acquisition_revision_provider = acquisition_revision_provider
        self._on_epoch_boundary = on_epoch_boundary
        self._on_teardown_aborted = on_teardown_aborted
        self._on_cleanup_failure = on_cleanup_failure

        self.detector = detector
        self.decoder = decoder
        self.filters: list[Any] = list(filters or [])
        self.sample_rate = sample_rate
        self.baseline_duration = baseline_duration
        self.owned_instances: dict[int, tuple[str, Any]] = {}
        self.cleanup_failure: str | None = None

        self.pre_trigger_samples = (
            round(baseline_duration * self.sample_rate)
            if self.sample_rate is not None
            else 0
        )
        self.pretrigger = PreTriggerBuffer(capacity=self.pre_trigger_samples)
        self.current_epoch: EpochProcessor | None = None

        context = self if state_context is None else state_context
        self._context = context
        self.awaiting_state = AwaitingEpochState(context)
        self.assembling_state = AssemblingEpochState(context)
        self.current_state: Any = self.awaiting_state

        self._runtime_counters = runtime_counters
        self.completed_trials = runtime_counters[0] if runtime_counters is not None else 0
        self.epoch_number = runtime_counters[1] if runtime_counters is not None else 0
        self.epoch_record: dict[str, Any] | None = None

        if decoder is not None or self.filters:
            try:
                self.setup_pipeline(self.filters, decoder)
            except BaseException as exc:
                try:
                    self.release_pipeline(self.filters, decoder)
                except Exception as cleanup:
                    exc.add_note(f"Pipeline setup cleanup failed: {cleanup}")
                raise

    @property
    def _event_bus(self) -> Any:
        return self._event_bus_provider() if self._event_bus_provider is not None else self._static_event_bus

    @property
    def generation(self) -> str:
        return self._generation_provider() if self._generation_provider is not None else self._static_generation

    @property
    def processing_revision(self) -> str | None:
        if self._processing_revision_provider is not None:
            return self._processing_revision_provider()
        return self._static_processing_revision

    @property
    def acquisition_revision(self) -> str | None:
        if self._acquisition_revision_provider is not None:
            return self._acquisition_revision_provider()
        return self._static_acquisition_revision

    def require_healthy_binding(self) -> None:
        if self.cleanup_failure is not None:
            raise RuntimeError(
                f"Processing cleanup failed; restart the processing module: {self.cleanup_failure}"
            )

    @staticmethod
    def pipeline_stages(filters: Iterable[Any], decoder: Any) -> tuple[tuple[str, Any], ...]:
        stages: list[tuple[str, Any]] = [(f"filter[{index}]", flt) for index, flt in enumerate(filters)]
        if decoder is not None:
            stages.append(("decoder", decoder))
        return tuple(stages)

    def setup_pipeline(self, filters: Iterable[Any], decoder: Any) -> None:
        """Prepare ordered filters then decoder once per binding."""
        self.require_healthy_binding()
        for label, stage in self.pipeline_stages(filters, decoder):
            self.owned_instances[id(stage)] = (label, stage)
            stage.setup()

    def release_instances(self, instances: Iterable[Any]) -> None:
        errors: list[Exception] = []
        messages: list[str] = []
        for stage in tuple(instances):
            if stage is None or id(stage) not in self.owned_instances:
                continue
            # A failed teardown may already have released some resources. Do not
            # implicitly retry it during stop/finally; fail the processing owner.
            label, _ = self.owned_instances.pop(id(stage))
            try:
                stage.teardown()
            except BaseException as exc:
                if self._on_teardown_aborted is not None:
                    self._on_teardown_aborted()
                detail = f"{label}: {exc}"
                if not isinstance(exc, Exception):
                    self.cleanup_failure = detail
                    if self._on_cleanup_failure is not None:
                        self._on_cleanup_failure(detail)
                    raise
                messages.append(detail)
                errors.append(exc)
        if messages:
            combined = "; ".join(messages)
            self.cleanup_failure = (
                combined if self.cleanup_failure is None
                else f"{self.cleanup_failure}; {combined}"
            )
            if self._on_cleanup_failure is not None:
                self._on_cleanup_failure(self.cleanup_failure)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ExceptionGroup("; ".join(messages), errors)

    def release_pipeline(self, filters: Iterable[Any], decoder: Any) -> None:
        self.release_instances(stage for _, stage in reversed(self.pipeline_stages(filters, decoder)))

    def release_all_owned(self) -> None:
        self.release_instances(reversed(tuple(stage for _, stage in self.owned_instances.values())))

    def install_prepared_pipeline(
        self,
        decoder: Any,
        detector: Any,
        filters: Iterable[Any],
        *,
        sample_rate: float,
    ) -> None:
        self.release_pipeline(self.filters, self.decoder)
        self.decoder = decoder
        self.detector = detector
        self.filters = list(filters)
        self.sample_rate = sample_rate
        self.pre_trigger_samples = round(self.baseline_duration * self.sample_rate)
        self.pretrigger = PreTriggerBuffer(capacity=self.pre_trigger_samples)

    def swap_active_pipeline(self, decoder: Any, filters: Iterable[Any]) -> None:
        self.release_pipeline(self.filters, self.decoder)
        self.decoder = decoder
        self.filters = list(filters)

    def clear_active_pipeline(self) -> None:
        self.release_pipeline(self.filters, self.decoder)
        self.decoder = None
        self.detector = None
        self.filters = []

    def process_chunk(self, chunk: SignalChunk) -> None:
        """Process one already-mapped SignalChunk synchronously through the epoch state machine."""
        collecting = self.current_state is self.assembling_state
        try:
            if collecting or self.detector is not None:
                self.current_state._process_chunk(chunk, collecting=collecting)
        except Exception as exc:
            self._context.record_epoch_processed("error", "error", error=str(exc))
            raise

    def new_epoch_processor(self) -> EpochProcessor:
        """Build a fresh EpochProcessor for a newly opened epoch."""
        self.require_healthy_binding()
        if self._on_epoch_boundary is not None:
            self._on_epoch_boundary()
        return EpochProcessor(
            decoder=cast(Any, self.decoder),
            sample_rate=cast(Any, self.sample_rate),
            filters=self.filters,
            processing_revision=self.processing_revision,
            acquisition_revision=self.acquisition_revision,
        )

    def complete_trial(self, classification: Classification) -> TrialOutcome:
        """Publish each decoded result before advancing to the next epoch."""
        epoch = self.current_epoch
        if epoch is None:
            raise AttributeError("Cannot complete trial without an active epoch")
        outcome = TrialOutcome(
            generation=self.generation,
            trial_number=self.completed_trials + 1,
            classification=classification,
            processing_revision=epoch.processing_revision,
            acquisition_revision=epoch.acquisition_revision,
        )
        if self._runtime_counters is not None:
            self._runtime_counters[0] = outcome.trial_number
        self._event_bus.put_event(Event(EventType.TrialCompleted, outcome))
        self.completed_trials = outcome.trial_number
        return outcome

    def record_epoch_started(self, event_id: int, channel_count: int) -> None:
        """Capture the identity and signal metadata before collecting an epoch."""
        self.epoch_number += 1
        if self._runtime_counters is not None:
            self._runtime_counters[1] = self.epoch_number
        self.epoch_record = {
            "generation": self.generation,
            "epoch_number": self.epoch_number,
            "event_id": event_id,
            "processing_revision": self.processing_revision,
            "acquisition_revision": self.acquisition_revision,
            "sample_rate": self.sample_rate,
            "channel_count": channel_count,
            "started_at": datetime.now(timezone.utc),
        }

    def record_epoch_processed(
        self,
        status: str,
        reason: str,
        *,
        classification: Classification | None = None,
        trial_number: int | None = None,
        error: str | None = None,
        detail: str | None = None,
    ) -> None:
        """Publish terminal metadata without copying signals or changing outcomes."""
        metadata = self.epoch_record
        if metadata is None:
            return
        # Clear before publishing: shutdown and drain error paths may converge.
        self.epoch_record = None
        try:
            record = EpochProcessed(
                **metadata,
                completed_at=datetime.now(timezone.utc),
                sample_count=self.current_epoch.sample_count if self.current_epoch is not None else 0,
                pre_trigger_samples=self.current_epoch.pre_trigger_samples if self.current_epoch is not None else 0,
                status=status,
                reason=reason,
                classification=classification,
                trial_number=trial_number,
                error=error,
                detail=detail,
            )
            self._event_bus.put_event(Event(EventType.EpochProcessed, record))
        except Exception:
            # Inspection must not turn a successful decode into a failed trial,
            # or replace the original algorithm exception during shutdown.
            logger.exception("Unable to publish epoch processing record")

    def drain_active_epoch(self, reason: str) -> bool:
        """Finalize any ready epoch at a stream barrier, otherwise mark it interrupted."""
        interrupted = self.current_epoch is not None
        if self.current_epoch is not None:
            complete, outcome_value = self.current_epoch.decode_if_ready()
            if complete and isinstance(outcome_value, Classification):
                outcome = self._context.complete_trial(outcome_value)
                self._context.record_epoch_processed(
                    "decoded",
                    reason,
                    classification=outcome_value,
                    trial_number=outcome.trial_number,
                )
                interrupted = False
            elif complete and isinstance(outcome_value, Abstention):
                self._context.record_epoch_processed(
                    "no_result",
                    "decoder_abstained",
                    detail=outcome_value.detail,
                )
                interrupted = False
            else:
                self._context.record_epoch_processed("interrupted", reason)
        self._context.transition_to_awaiting()
        self.pretrigger.clear()
        return interrupted

    def transition_to_awaiting(self) -> None:
        # Drop the just-completed epoch; the next start builds a fresh one.
        self.current_epoch = None
        self.current_state = self.awaiting_state
        if self._on_epoch_boundary is not None:
            self._on_epoch_boundary()
        logger.debug("→ AwaitingEpochState")

    def transition_to_assembling(self) -> None:
        self.current_state = self.assembling_state
        logger.debug("→ AssemblingEpochState")
