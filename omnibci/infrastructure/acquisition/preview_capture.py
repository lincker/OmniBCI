"""Bounded, best-effort copies of selected normalized acquisition samples."""
import logging
from queue import Full
from time import monotonic
from typing import Any

import numpy as np

from omnibci.application.acquisition_preview import (
    CAPTURE_TIMEOUT_SECONDS, MAX_CACHE_BYTES, MAX_FRAME_BYTES, MAX_ROWS, MAX_SAMPLES,
    MAX_VALUES, PreviewSelection, limits,
)
from omnibci.infrastructure.acquisition.preview_codec import encode_preview_frame


logger = logging.getLogger(__name__)


def _preview_values_dtype(sample_dtype: np.dtype, events: np.ndarray) -> np.dtype:
    """Keep sample_dtype when events fit losslessly; otherwise promote without losing precision."""
    if events.size == 0:
        return sample_dtype
    max_event = int(np.asarray(events).max())
    if sample_dtype.kind in "iu":
        if max_event <= np.iinfo(sample_dtype).max:
            return sample_dtype
        return np.dtype(np.int64)
    if sample_dtype.itemsize == 8:
        return sample_dtype
    exact_float_limit = 1 << (24 if sample_dtype.itemsize == 4 else 11)
    return sample_dtype if max_event <= exact_float_limit else np.dtype(np.float64)


class PreviewCapture:
    def __init__(self, queue, *, clock=monotonic):
        self.queue = queue
        self._clock = clock
        self._deadline = None
        self._selection = None
        self._state: dict[str, Any] = {
            "capture_id": None, "generation": None, "acquisition_revision": None, "engine_revision": None,
            "source_id": None, "connection_id": None, "status": "idle", "reason": None,
            "continuous": False, "last_enqueued_sequence": None,
            "observed": 0, "enqueued": 0, "dropped": 0, "oversized": 0, "enqueued_bytes": 0,
        }

    def start(self, capture_id: object, selection: PreviewSelection | None, identity: dict,
              *, continuous: bool = False) -> dict:
        if type(continuous) is not bool:
            raise ValueError("continuous must be a boolean")
        if selection is None and not continuous:
            raise ValueError("A selection is required for a finite capture")
        self.expire()
        if self._state["status"] == "capturing" and not self._state["continuous"]:
            raise ValueError("A preview capture is already active")
        if self.queue is None:
            raise ValueError("Acquisition preview is unavailable")
        if not isinstance(capture_id, str) or not capture_id or len(capture_id) > 128:
            raise ValueError("A valid capture_id is required")
        self._selection = selection
        self._deadline = None if continuous else self._clock() + CAPTURE_TIMEOUT_SECONDS
        self._state = {
            "capture_id": capture_id, **identity, "status": "capturing", "reason": None,
            "continuous": continuous, "last_enqueued_sequence": None,
            "observed": 0, "enqueued": 0, "dropped": 0, "oversized": 0, "enqueued_bytes": 0,
        }
        return self.snapshot()

    def finish(self, reason: str) -> None:
        if self._state["status"] == "capturing":
            self._state.update(status="finished", reason=reason)
            self._deadline = None

    def expire(self) -> None:
        if self._deadline is not None and self._clock() >= self._deadline:
            self.finish("timeout")

    @property
    def active(self) -> bool:
        self.expire()
        return self._state["status"] == "capturing"

    def snapshot(self) -> dict:
        self.expire()
        return {**self._state, "selection": self._selection.to_dict() if self._selection else None,
                "limits": limits()}

    def offer(self, chunk, identity: dict, *, descriptor=None) -> None:
        self.expire()
        if self._state["status"] != "capturing" or any(
            identity.get(key) != self._state[key]
            for key in ("generation", "acquisition_revision", "engine_revision", "connection_id", "source_id")
        ):
            return
        self._state["observed"] += 1
        samples_arr = chunk.samples
        events_arr = chunk.events
        if (not isinstance(samples_arr, np.ndarray) or isinstance(samples_arr, np.ma.MaskedArray)
                or samples_arr.dtype.kind not in "biuf" or samples_arr.dtype.itemsize > 8):
            self._state["dropped"] += 1
            self.finish("unsupported_dtype")
            return
        channel_count, total_samples = samples_arr.shape
        trigger_row_index = channel_count
        if self._selection is None:
            default_rows = tuple(range(min(MAX_ROWS, channel_count)))
            self._selection = PreviewSelection(
                rows=default_rows, sample_count=min(MAX_SAMPLES, MAX_VALUES // (len(default_rows) + 1)),
            )
        selection = self._selection
        if any(row >= channel_count for row in selection.rows):
            self._state["dropped"] += 1
            self.finish("invalid_selection")
            return
        rows = list(selection.rows) + ([trigger_row_index] if selection.include_trigger else [])
        start = selection.sample_start
        stop = min(start + selection.sample_count, total_samples)
        samples = max(0, stop - start)
        slice_start = min(start, total_samples)
        try:
            sig_slice = samples_arr[list(selection.rows), slice_start:stop]
            if selection.include_trigger:
                evt_slice = events_arr[slice_start:stop]
                values_dtype = _preview_values_dtype(samples_arr.dtype, evt_slice)
                if len(rows) * samples * values_dtype.itemsize > MAX_FRAME_BYTES:
                    self._state["oversized"] += 1
                    self._state["dropped"] += 1
                    return
                values = np.empty((len(rows), samples), dtype=values_dtype)
                if selection.rows:
                    values[:-1, :] = sig_slice
                values[-1, :] = evt_slice
            else:
                values_dtype = samples_arr.dtype
                if len(rows) * samples * values_dtype.itemsize > MAX_FRAME_BYTES:
                    self._state["oversized"] += 1
                    self._state["dropped"] += 1
                    return
                values = sig_slice.copy()
            frame = {
                "capture_id": self._state["capture_id"], **identity,
                "sequence_id": chunk.sequence_id, "timestamp_ns": str(chunk.timestamp),
                "original_shape": [channel_count + 1, total_samples], "dtype": str(values.dtype),
                "row_indices": rows, "sample_start": start, "sample_count": samples,
                "trigger_row_index": trigger_row_index,
                "values": values, "descriptor": descriptor,
            }
            encoded = encode_preview_frame(frame)
            if len(encoded) > MAX_FRAME_BYTES:
                self._state["oversized"] += 1
                self._state["dropped"] += 1
                return
            if (not self._state["continuous"]
                    and self._state["enqueued_bytes"] + len(encoded) > MAX_CACHE_BYTES):
                self._state["dropped"] += 1
                self.finish("byte_limit")
                return
            self.queue.put_nowait(encoded)
            self._state["last_enqueued_sequence"] = chunk.sequence_id
            self._state["enqueued"] += 1
            self._state["enqueued_bytes"] += len(encoded)
        except Full:
            self._state["dropped"] += 1
        except Exception:
            self._state["dropped"] += 1
            self.finish("preview_error")
            logger.exception("Acquisition preview failed; the signal stream is unaffected")
        finally:
            if not self._state["continuous"] and self._state["observed"] >= selection.chunk_count:
                self.finish("chunk_limit")
