"""Decoded results and bounded processed epoch summaries for one engine generation."""
from collections import deque
from copy import deepcopy
from itertools import islice
from threading import RLock
from typing import Any, Callable

from omnibci.application.events import EpochProcessed, TrialOutcome
from omnibci.shared.events import Event

MAX_TRIALS = 200
MAX_EPOCHS = 2000


class ResultsService:
    def __init__(self, generation: Callable[[], str | None], *, max_epochs: int = MAX_EPOCHS):
        if type(max_epochs) is not int or not 1 <= max_epochs <= MAX_EPOCHS:
            raise ValueError(f"max_epochs must be an integer between 1 and {MAX_EPOCHS}")
        self._generation_provider = generation
        self._generation: str | None = None
        self._trials: deque[TrialOutcome] = deque(maxlen=MAX_TRIALS)
        self._epochs: deque[dict[str, Any]] = deque(maxlen=max_epochs)
        self._last_epoch_number = 0
        self._lock = RLock()

    def on_trial_completed(self, event: Event) -> None:
        result = event.data
        if not isinstance(result, TrialOutcome):
            return
        with self._lock:
            self._refresh()
            if result.generation != self._generation:
                return
            if any(item.trial_number == result.trial_number for item in self._trials):
                return
            self._trials.append(result)

    def on_epoch_processed(self, event: Event) -> None:
        record = event.data
        if not isinstance(record, EpochProcessed):
            return
        with self._lock:
            self._refresh()
            if (
                record.generation != self._generation
                or type(record.epoch_number) is not int
                or record.epoch_number <= self._last_epoch_number
            ):
                return
            self._last_epoch_number = record.epoch_number
            classification = record.classification
            self._epochs.append({
                "generation": record.generation,
                "epoch_number": record.epoch_number,
                "event_id": record.event_id,
                "processing_revision": record.processing_revision,
                "acquisition_revision": record.acquisition_revision,
                "status": record.status,
                "reason": record.reason,
                "sample_rate": record.sample_rate,
                "channel_count": record.channel_count,
                "sample_count": record.sample_count,
                "pre_trigger_samples": record.pre_trigger_samples,
                "started_at": record.started_at,
                "completed_at": record.completed_at,
                "trial_number": record.trial_number,
                "result": None if classification is None else {
                    "target_id": classification.target_id,
                    "confidence": classification.confidence,
                    "forced": classification.forced,
                },
                "detail": record.detail,
                "error": record.error,
            })

    def _refresh(self) -> None:
        generation = self._generation_provider()
        if generation != self._generation:
            self._generation = generation
            self._trials.clear()
            self._epochs.clear()
            self._last_epoch_number = 0

    def epochs(self, *, offset=0, limit=25):
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Invalid epoch page")
        with self._lock:
            self._refresh()
            total = len(self._epochs)
            items = (
                []
                if offset >= total
                else [deepcopy(item) for item in islice(reversed(self._epochs), offset, offset + limit)]
            )
            return {
                "generation": self._generation,
                "total": total,
                "offset": offset,
                "limit": limit,
                "epochs": items,
            }

    def snapshot(self):
        with self._lock:
            self._refresh()
            return {"generation": self._generation, "trials": [
                {"generation": item.generation, "trial_number": item.trial_number,
                 "processing_revision": item.processing_revision,
                 "acquisition_revision": item.acquisition_revision,
                 "target_id": item.classification.target_id,
                 "event_id": item.classification.event_id,
                 "confidence": item.classification.confidence,
                 "forced": item.classification.forced,
                 "produced_at": item.classification.produced_at}
                for item in self._trials
            ]}
