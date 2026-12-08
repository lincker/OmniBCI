"""
Algorithm domain ports — the decoding pipeline's plugin contracts.

  Filter        — one ordered preprocessing stage (pure transform).
  Decoder       — turns a filtered epoch window into a Prediction.
  EpochDetector — finds epoch start/end markers in a signal chunk.
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Literal, Optional, TypeAlias

import numpy as np
from numpy import typing as npt

from omnibci.domain.classification import _normalize_confidence, _normalize_target_id
from omnibci.domain.ports.context import ProcessingContext
from omnibci.domain.signal_info import integer, safe_integer


@dataclass(frozen=True, slots=True, kw_only=True)
class EpochBoundary:
    """One ordered sample boundary; only a start carries an event label."""
    offset: int
    kind: Literal["start", "end"]
    event_id: int | None

    def __post_init__(self) -> None:
        integer(self.offset, "boundary offset")
        if self.kind == "start":
            safe_integer(self.event_id, "start event_id", 1)
        elif self.kind != "end" or self.event_id is not None:
            raise ValueError("Boundary must be start with an event ID or end with event_id=None")


@dataclass(frozen=True, slots=True, kw_only=True)
class FilterInfo:
    """Read-only per-call context for Filter.apply()."""

    pre_trigger_data: np.ndarray

    def __post_init__(self) -> None:
        if not isinstance(self.pre_trigger_data, np.ndarray) or isinstance(self.pre_trigger_data, np.ma.MaskedArray):
            raise TypeError("pre_trigger_data must be a numpy.ndarray")
        if self.pre_trigger_data.ndim != 2 or self.pre_trigger_data.shape[0] < 1:
            raise ValueError("pre_trigger_data must be a 2D array with shape (channels, samples)")
        if self.pre_trigger_data.dtype.kind not in ("i", "u", "f") or self.pre_trigger_data.dtype.itemsize > 8:
            raise ValueError(f"Unsupported pre_trigger_data dtype: {self.pre_trigger_data.dtype}")


class Filter(ABC):
    """Transform a whole window, preserving shape, channel order, rate and units.

    Inputs are borrowed read-only arrays. Copy anything retained or mutated.
    Repeated calls contain accumulated windows, not incremental sample delivery.
    """

    def __init__(self, context: ProcessingContext) -> None:
        """Accept host-provided ProcessingContext; stateless filters may omit overriding this."""

    def setup(self) -> None:
        """Prepare reusable filter resources once for this binding."""

    @abstractmethod
    def apply(self, data: npt.NDArray, *, pre_trigger_data: npt.NDArray | None) -> npt.NDArray:
        """Use the original pre-trigger reference if needed; None/zero width means absent."""

    def teardown(self) -> None:
        """Release filter resources, including after partially failed setup."""


@dataclass(frozen=True, slots=True)
class Prediction:
    """A decoder's output for one epoch window (immutable).

    Nonnegative Python/NumPy integer targets are normalized to Python int.
    Floats (even 1.0), booleans, strings, and arrays are rejected. Confidence
    is absent or a finite non-boolean real number in [0, 1], stored as float.
    """
    target_id: int
    confidence: Optional[float] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "target_id", _normalize_target_id(self.target_id))
        object.__setattr__(self, "confidence", _normalize_confidence(self.confidence))


@dataclass(frozen=True, slots=True, kw_only=True)
class DecodeInfo:
    """Per-call metadata for Decoder.decode()."""

    is_final: bool

    def __post_init__(self) -> None:
        if type(self.is_final) is not bool:
            raise TypeError("is_final must be a boolean")


@dataclass(frozen=True, slots=True, kw_only=True)
class Abstention:
    """Explicit decoder decision that an epoch has no valid target answer."""

    detail: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.detail, str):
            raise TypeError("Abstention detail must be a string")
        if len(self.detail) > 256:
            raise ValueError("Abstention detail must not exceed 256 characters")


DecodeResult: TypeAlias = Prediction | Abstention | None


class Decoder(ABC):
    """One prepared model, with explicitly reset working state for one active epoch.

    Calls are serialized by the host. Arrays are borrowed and read-only; copy
    anything retained or mutated. Event labels and runtime identity stay in the host.
    """

    def __init__(self, context: ProcessingContext) -> None:
        """Accept host-provided ProcessingContext; stateless decoders may omit overriding this."""

    def setup(self) -> None:
        """Prepare reusable model resources once for this binding."""

    def begin_epoch(self) -> None:
        """Reset working state on every start, retaining reusable model resources."""

    def should_decode(self, raw_window: npt.NDArray) -> bool:
        """Return a boolean scalar for the raw accumulated window, without event row."""
        return True

    @abstractmethod
    def decode(self, filtered_window: npt.NDArray, *, latest_raw_segment: npt.NDArray) -> Optional[Prediction]:
        """Decode an accumulated filtered window; None means no prediction this time.

        latest_raw_segment is only the most recently appended mapped segment,
        before epoch filters, not all samples since the preceding decode. It can
        be an empty (channels, 0) array. Neither input contains pre-trigger samples
        or an event row. Closing markers bypass the gate: short windows may occur.
        A Prediction completes collection. Either outcome may update working state.
        """

    def teardown(self) -> None:
        """Release resources, including after partially failed setup."""


class EpochDetector(ABC):
    """Detect all boundaries in one mapped matrix, including its normalized event row."""

    def __init__(self, context: ProcessingContext) -> None:
        """Accept host-provided ProcessingContext; stateless detectors may omit overriding this."""

    @abstractmethod
    def detect(self, raw_data: npt.NDArray) -> tuple[EpochBoundary, ...]:
        """Return at most 2*N boundaries with offsets in [0, N).

        Order by offset, end before start on ties, without duplicate kinds at an
        offset. The host includes opening samples and excludes closing samples.
        Borrow the input read-only; input replacement creates a fresh detector.
        """
