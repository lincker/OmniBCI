"""
EpochProcessor — Infrastructure helper for the processor.

Responsibility:
  - Epoching: collect prepared signal chunks into an epoch buffer (boundary indices are
    located by SignalProcessor's EpochDetector and passed in).
  - Run the decoder and wrap the result as a Classification value-object.
"""

import logging
from typing import List, Optional, Tuple

import numpy as np

from omnibci.domain.classification import Classification
from omnibci.domain.ports.algorithm import Abstention, Decoder, Filter, Prediction
from omnibci.infrastructure.signal_processing.epoch.pipeline import ProcessingPipeline
from omnibci.domain.signal import SignalChunk
from omnibci.infrastructure.signal_processing.arrays import readonly

logger = logging.getLogger(__name__)


class EpochProcessor:
    """
    Stateful helper owned by SignalProcessor.

    One instance per epoch (created fresh on each detected start, dropped on
    completion). Lifecycle:
        initialize_epoch()                    — first samples stored from start_idx
        append_chunk() / append_until_index() — stream more samples
        _run_pipeline()                       — decode window → Classification
    """

    def __init__(
        self,
        decoder: Decoder,
        sample_rate: float = 1000.0,
        filters: Optional[List[Filter]] = None,
        processing_revision: str | None = None,
        acquisition_revision: str | None = None,
    ) -> None:
        self.decoder = decoder
        self.sample_rate = sample_rate
        self.processing_revision = processing_revision
        self.acquisition_revision = acquisition_revision
        # Ordered preprocessing followed by the terminal decoder.
        self.pipeline = ProcessingPipeline(
            decoder=decoder, filters=filters
        )

        # Accumulated post-trigger samples before epoch filters; pre-trigger
        # reference data is stored separately.
        self._epoch_data: np.ndarray = np.empty((0, 0))
        self._epoch_storage: np.ndarray = self._epoch_data
        # Pre-trigger samples captured at epoch open (channels × trigger_offset).
        # Empty when pre-trigger capture is disabled or no history is available.
        self._pre_trigger_data: np.ndarray = np.empty((0, 0))
        self._event_id: Optional[int] = None
        self._pending_decode = False

    @property
    def sample_count(self) -> int:
        """Number of collected post-trigger samples, excluding reference data."""
        return self._epoch_data.shape[1]

    @property
    def pre_trigger_samples(self) -> int:
        """Number of captured reference samples before the start marker."""
        return self._pre_trigger_data.shape[1]

    # ------------------------------------------------------------------
    # Buffer management
    # ------------------------------------------------------------------

    def initialize_epoch(
        self,
        chunk: SignalChunk,
        start_idx: int,
        event_id: int,
        pre_trigger_data: Optional[np.ndarray] = None,
        *,
        end_idx: Optional[int] = None,
    ) -> None:
        """
        Start a new epoch buffer from *start_idx* within *chunk*.

        *start_idx* is the start-marker index located by the caller's
        EpochDetector (SignalProcessor), so the epoch processor stays free of
        trigger-channel concerns.

        *pre_trigger_data* (channels × n) is the optional reference data supplied by
        the caller's PreTriggerBuffer. It is stored separately from the analysis
        window so filters can inspect pre-trigger reference samples while the
        decoder sees only post-trigger samples.

        *end_idx* optionally bounds the initial slice to ``[start_idx:end_idx]``
        without reconstructing a ``SourceChunk`` when another boundary follows
        in the same chunk.

        Raises:
            ValueError: if *start_idx* is negative or *end_idx* precedes *start_idx*.
        """
        if start_idx < 0:
            raise ValueError(f"Cannot initialize epoch: invalid start index {start_idx}")
        if end_idx is not None and end_idx < start_idx:
            raise ValueError(f"Cannot initialize epoch: invalid end index {end_idx} < {start_idx}")

        self.decoder.begin_epoch()
        self._epoch_data = chunk.data[:, start_idx:] if end_idx is None else chunk.data[:, start_idx:end_idx]
        # Borrow the initial slice; the first nonempty append allocates storage.
        self._epoch_storage = self._epoch_data
        # Default to empty pre-trigger data with the correct channel count.
        if pre_trigger_data is None:
            pre_trigger_data = chunk.data[:, :0]
        self._pre_trigger_data = pre_trigger_data
        self._event_id = event_id
        self._pending_decode = True
        logger.info(
            "Epoch initialised: event_id=%d, window_shape=%s, pre_trigger_samples=%d",
            event_id, self._epoch_data.shape, self._pre_trigger_data.shape[1],
        )

    def append_chunk(self, chunk: SignalChunk) -> None:
        """Append all samples in *chunk* to the epoch buffer."""
        self._append_samples(chunk.data)

    def append_until_index(self, chunk: SignalChunk, index: int) -> None:
        """
        Append samples up to (not including) *index*.

        Raises:
            ValueError: if *index* is negative.
        """
        if index < 0:
            raise ValueError(f"Invalid slice index: {index}")
        self._append_samples(chunk.data[:, :index])

    def _append_samples(self, samples: np.ndarray) -> None:
        """Grow geometrically, leaving all previously exposed window prefixes intact."""
        channels, size = self._epoch_data.shape
        if samples.shape[0] != channels:
            raise ValueError(f"Cannot append {samples.shape[0]} channels to an epoch with {channels} channels")
        total = size + samples.shape[1]
        # Empty appends still promote dtype, matching np.append.
        dtype = np.result_type(self._epoch_data.dtype, samples.dtype)
        capacity = self._epoch_storage.shape[1]
        if total > capacity or dtype != self._epoch_storage.dtype:
            if total > capacity:
                capacity = max(total, 2 * capacity)
            storage = np.empty((channels, capacity), dtype=dtype, order="C")
            storage[:, :size] = self._epoch_data
            self._epoch_storage = storage
        if samples.shape[1]:
            self._epoch_storage[:, size:total] = samples
        # A new view fixes each borrowed window's shape while only the suffix changes.
        self._epoch_data = self._epoch_storage[:, :total]
        self._pending_decode = True

    # ------------------------------------------------------------------
    # Decoding
    # ------------------------------------------------------------------

    def should_decode(self) -> bool:
        """
        Should the pipeline run this tick? True only when an epoch is active AND
        the decoder's cheap precondition gate (decoder.should_decode) is met.
        """
        if self._epoch_data.size == 0 or self._event_id is None:
            return False
        ready = self.decoder.should_decode(readonly(self._epoch_data))
        if not isinstance(ready, (bool, np.bool_)):
            raise TypeError(f"{type(self.decoder).__qualname__}.should_decode must return a boolean scalar")
        return bool(ready)

    def process_chunk(self, chunk: SignalChunk) -> Tuple[bool, Optional[Classification | Abstention]]:
        """
        Ingest one chunk, then decode **only if** should_decode() is satisfied.

        Returns (is_complete, result). (False, None) means "keep collecting" —
        either the gate is not met, or the decoder returned None.
        """
        self.append_chunk(chunk)
        if not self.should_decode():
            return False, None
        return self._run_pipeline()

    def force_decode_at_boundary(self) -> Tuple[bool, Optional[Classification | Abstention]]:
        """Attempt decoding at a closing boundary, bypassing the readiness gate."""
        return self._run_pipeline(forced=True)

    def decode_if_ready(self) -> Tuple[bool, Optional[Classification | Abstention]]:
        """Decode newly buffered data only when the decoder's readiness gate is met."""
        if not self._pending_decode or not self.should_decode():
            return False, None
        return self._run_pipeline()

    def _run_pipeline(self, forced: bool = False) -> Tuple[bool, Optional[Classification | Abstention]]:
        """
        Decode the current buffer. Used by marker-forced paths
        (end / unexpected-start), which bypass the should_decode() gate.
        """
        if self._epoch_data.size == 0 or self._event_id is None:
            return False, None
        self._pending_decode = False
        try:
            outcome = self.pipeline.run(
                self._epoch_data,
                pre_trigger_data=self._pre_trigger_data,
                is_final=forced,
            )
        except Exception as exc:
            decoder_type = type(self.decoder)
            exc.add_note(
                f"Processing pipeline with {decoder_type.__module__}.{decoder_type.__qualname__} "
                f"(event_id={self._event_id}, processing_revision={self.processing_revision!r})"
            )
            raise
        if outcome is None:
            return False, None
        if isinstance(outcome, Abstention):
            logger.info("Decoder abstained (forced=%s, detail=%r)", forced, outcome.detail)
            return True, outcome
        try:
            if not isinstance(outcome, Prediction):
                raise TypeError(
                    f"Decoder must return Prediction, Abstention, or None, got {type(outcome).__name__}"
                )
            classification = Classification(
                target_id=outcome.target_id,
                event_id=self._event_id,
                confidence=outcome.confidence,
                forced=forced,
            )
        except (TypeError, ValueError) as exc:
            decoder_type = type(self.decoder)
            raise type(exc)(
                f"Invalid Prediction from {decoder_type.__module__}.{decoder_type.__qualname__} "
                f"(event_id={self._event_id}, processing_revision={self.processing_revision!r}): {exc}"
            ) from exc
        logger.info("Decoder produced: %s (forced=%s)", classification, forced)
        return True, classification
