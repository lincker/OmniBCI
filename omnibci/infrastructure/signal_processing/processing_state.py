"""Epoch-detection states delegate trial completion to their processor context."""

import logging
from time import perf_counter

import numpy as np

from omnibci.domain.classification import Classification
from omnibci.domain.ports.acquisition import SourceChunk
from omnibci.domain.ports.algorithm import Abstention, EpochBoundary
from omnibci.domain.signal import SignalChunk
from .arrays import readonly

logger = logging.getLogger(__name__)


class ProcessingState:
    """Base class for signal-processing states."""

    def __init__(self, context) -> None:
        self.context = context

    async def run(self) -> None:
        raise NotImplementedError

    async def _run_chunk(self, *, collecting: bool) -> None:
        try:
            chunk = await self.context.next_chunk()
            if chunk is not None and (collecting or self.context.detector is not None):
                self._process_chunk(chunk, collecting=collecting)
        except Exception as exc:
            self.context.record_epoch_processed("error", "error", error=str(exc))
            raise

    def _boundaries(self, chunk: SignalChunk):
        """Validate the entire batch before any epoch state changes."""
        borrowed = SourceChunk(
            samples=readonly(chunk.samples),
            events=readonly(np.asarray(chunk.events, dtype=np.int64)),
        )
        boundaries = self.context.detector.detect(borrowed)
        samples = chunk.samples.shape[1]
        if not isinstance(boundaries, tuple) or len(boundaries) > 2 * samples:
            raise ValueError("Epoch boundaries must be a tuple with at most 2*N entries")
        previous = (-1, -1)
        for boundary in boundaries:
            if not isinstance(boundary, EpochBoundary) or boundary.offset >= samples:
                raise ValueError("Epoch boundary outside the signal chunk or invalid boundary type")
            key = (boundary.offset, 0 if boundary.kind == "end" else 1)
            if key <= previous:
                raise ValueError("Epoch boundaries must be ordered without duplicate kinds at an offset")
            previous = key
        return boundaries

    def _process_chunk(self, chunk: SignalChunk, *, collecting: bool) -> None:
        started = perf_counter()
        revision = self.context.processing_revision
        try:
            self._process_epoch_chunk(chunk, collecting=collecting)
        finally:
            logger.debug(
                "Signal chunk processing: sequence_id=%s samples=%d revision_at_start=%s duration_ms=%.3f",
                chunk.sequence_id, chunk.samples.shape[1], revision,
                (perf_counter() - started) * 1000,
            )

    def _finish_ordinary_outcome(self, complete: bool, outcome_value) -> bool:
        if not complete:
            return False
        if isinstance(outcome_value, Classification):
            outcome = self.context.complete_trial(outcome_value)
            self.context.record_epoch_processed(
                "decoded", "prediction", classification=outcome_value,
                trial_number=outcome.trial_number,
            )
        elif isinstance(outcome_value, Abstention):
            self.context.record_epoch_processed(
                "no_result", "decoder_abstained", detail=outcome_value.detail,
            )
        return True

    def _process_epoch_chunk(self, chunk: SignalChunk, *, collecting: bool) -> None:
        boundaries = self._boundaries(chunk)
        if not boundaries:
            if collecting:
                complete, outcome_value = self.context.current_epoch.process_chunk(chunk)
                if self._finish_ordinary_outcome(complete, outcome_value):
                    self.context.transition_to_awaiting()
            self.context.pretrigger.push(chunk.data)
            return

        was_collecting = collecting
        opened = False
        total_samples = chunk.samples.shape[1]
        for position, boundary in enumerate(boundaries):
            index, starts_epoch, event_id = boundary.offset, boundary.kind == "start", boundary.event_id
            if collecting:
                # Epochs opened in this chunk already end at this boundary.
                if not opened:
                    self.context.current_epoch.append_until_index(chunk, index)
                _, outcome_value = self.context.current_epoch.force_decode_at_boundary()
                if isinstance(outcome_value, Classification):
                    outcome = self.context.complete_trial(outcome_value)
                    self.context.record_epoch_processed(
                        "decoded",
                        "next_start" if starts_epoch else "end_marker",
                        classification=outcome_value,
                        trial_number=outcome.trial_number,
                    )
                elif isinstance(outcome_value, Abstention):
                    self.context.record_epoch_processed(
                        "no_result", "decoder_abstained", detail=outcome_value.detail,
                    )
                else:
                    self.context.record_epoch_processed(
                        "no_result",
                        "next_start" if starts_epoch else "end_marker",
                    )
                self.context.current_epoch = None
                collecting = False

            if starts_epoch:
                # History holds previous chunks until this whole chunk is done.
                # Every start combines it with its prefix exactly once.
                pre_trigger_data = self.context.pretrigger.take_pre_trigger_data(extra=chunk.data[:, :index])
                # The start sample belongs to this epoch; the next boundary does
                # not. A simultaneous end/start closes the old epoch first.
                end = boundaries[position + 1].offset if position + 1 < len(boundaries) else total_samples
                try:
                    epoch = self.context.new_epoch_processor()
                finally:
                    self.context.record_epoch_started(event_id, chunk.data.shape[0])
                init_kwargs = {"pre_trigger_data": pre_trigger_data}
                if end != total_samples:
                    init_kwargs["end_idx"] = end
                epoch.initialize_epoch(chunk, index, event_id, **init_kwargs)
                self.context.current_epoch = epoch
                collecting = True
                opened = True

        if collecting and opened:
            complete, outcome_value = self.context.current_epoch.decode_if_ready()
            if self._finish_ordinary_outcome(complete, outcome_value):
                self.context.current_epoch = None
                collecting = False

        self.context.pretrigger.push(chunk.data)
        if collecting:
            if not was_collecting:
                self.context.transition_to_assembling()
        elif was_collecting or opened:
            self.context.transition_to_awaiting()


class AwaitingEpochState(ProcessingState):
    """Idle state: drain the data queue and watch for a start trigger."""

    async def run(self) -> None:
        await self._run_chunk(collecting=False)


class AssemblingEpochState(ProcessingState):
    """Active state: accumulate chunks and record completed trials."""

    async def run(self) -> None:
        await self._run_chunk(collecting=True)
