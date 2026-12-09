"""Ordered stream preprocessing before acquisition publishes its chunks."""

from dataclasses import replace
import logging
from typing import Protocol

import numpy as np

from omnibci.domain.ports.acquisition import SourceChunk
from omnibci.domain.signal import SignalChunk


logger = logging.getLogger(__name__)


class ChunkPreprocessor(Protocol):
    """Transform a chunk without mutating its input or changing sample positions."""

    def process(self, chunk: SignalChunk) -> SignalChunk: ...

    def reset(self) -> None: ...


class TriggerEdgePreprocessor:
    """Keep the first sample of each nonzero value run across chunk boundaries."""

    def __init__(self) -> None:
        self._previous_trigger = 0

    def reset(self) -> None:
        self._previous_trigger = 0

    def process(self, chunk: SignalChunk) -> SignalChunk:
        events = chunk.events
        if events.size == 0:
            return chunk

        previous_trigger = self._previous_trigger
        repeated = np.empty(events.shape, dtype=bool)
        repeated[0] = int(events[0]) == previous_trigger
        repeated[1:] = events[1:] == events[:-1]
        repeated &= events != 0
        self._previous_trigger = int(events[-1])
        result = chunk
        if repeated.any():
            cleaned = events.copy()
            cleaned[repeated] = 0
            result = replace(chunk, chunk=SourceChunk(samples=chunk.samples, events=cleaned))

        if logger.isEnabledFor(logging.INFO):
            nonzero = int(np.count_nonzero(events))
            if nonzero:
                suppressed = int(np.count_nonzero(repeated))
                kept = nonzero - suppressed
                positions = np.flatnonzero(result.events)[:8]
                kept_events = [(int(index), result.events[index].item()) for index in positions]
                logger.info(
                    "Trigger preprocessing: sequence_id=%s samples=%d input_nonzero=%d "
                    "kept=%d suppressed=%d previous_trigger=%s last_trigger=%s "
                    "kept_events=%s events_truncated=%s",
                    chunk.sequence_id, events.size, nonzero, kept, suppressed,
                    previous_trigger, self._previous_trigger, kept_events, kept > len(kept_events),
                )
        return result
