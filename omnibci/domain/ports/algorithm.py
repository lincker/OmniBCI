"""
Algorithm domain ports — the decoding pipeline's plugin contracts.

  Filter        — one ordered preprocessing stage (pure transform).
  Decoder       — turns a filtered epoch window into a Prediction or Abstention.
  EpochDetector — finds epoch start/end markers in a signal chunk.
"""
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Literal, Optional, Protocol

from numpy import typing as npt

from omnibci.domain.classification import _normalize_confidence, _normalize_target_id
from omnibci.domain.ports.acquisition import SourceChunk, _PluginInstance, _init_plugin_fields
from omnibci.domain.signal_info import SignalInfo, integer, safe_integer

_EMPTY_PARAMETERS: Mapping[str, object] = MappingProxyType({})


class _ProcessingPluginInstance(_PluginInstance, Protocol):
    input_signal: SignalInfo


def _init_processing_fields(
    instance: _ProcessingPluginInstance,
    input_signal: SignalInfo,
    parameters: Mapping[str, object],
    resource_root: Path,
) -> None:
    if not isinstance(input_signal, SignalInfo):
        raise TypeError("input_signal must be a SignalInfo")
    _init_plugin_fields(instance, parameters, resource_root)
    instance.input_signal = input_signal


@dataclass(frozen=True, slots=True)
class EpochBoundary:
    """One ordered sample boundary; only a start carries an event label."""
    offset: int
    kind: Literal["start", "end"] = "start"
    event_id: int | None = None

    def __post_init__(self) -> None:
        integer(self.offset, "boundary offset")
        if self.kind == "start":
            safe_integer(self.event_id, "start event_id", 1)
        elif self.kind != "end" or self.event_id is not None:
            raise ValueError("Boundary must be start with an event ID or end with event_id=None")


class Filter(ABC):
    """Transform a whole window, preserving shape, channel order, rate and units.

    Inputs are borrowed read-only arrays. Copy anything retained or mutated.
    Repeated calls contain accumulated windows, not incremental sample delivery.
    """

    input_signal: SignalInfo
    parameters: dict[str, object]
    resource_root: Path

    def __init__(
        self,
        *,
        input_signal: SignalInfo,
        parameters: Mapping[str, object] = _EMPTY_PARAMETERS,
        resource_root: Path = Path("."),
    ) -> None:
        """Store input signal, parameters and package directory; stateless filters may omit overriding this."""
        _init_processing_fields(self, input_signal, parameters, resource_root)

    def setup(self) -> None:
        """Prepare reusable filter resources once for this binding."""

    @abstractmethod
    def apply(self, data: npt.NDArray, pre_trigger_data: npt.NDArray) -> npt.NDArray:
        """Transform a whole window using pre_trigger_data ((C, P); P == 0 when absent)."""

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


@dataclass(frozen=True, slots=True)
class Abstention:
    """Explicit decoder decision that an epoch has no valid target answer."""

    detail: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.detail, str):
            raise TypeError("Abstention detail must be a string")
        if len(self.detail) > 256:
            raise ValueError("Abstention detail must not exceed 256 characters")


class Decoder(ABC):
    """One prepared model, with explicitly reset working state for one active epoch.

    Calls are serialized by the host. Arrays are borrowed and read-only; copy
    anything retained or mutated. Event labels and runtime identity stay in the host.
    """

    input_signal: SignalInfo
    parameters: dict[str, object]
    resource_root: Path

    def __init__(
        self,
        *,
        input_signal: SignalInfo,
        parameters: Mapping[str, object] = _EMPTY_PARAMETERS,
        resource_root: Path = Path("."),
    ) -> None:
        """Store input signal, parameters and package directory; stateless decoders may omit overriding this."""
        _init_processing_fields(self, input_signal, parameters, resource_root)

    def setup(self) -> None:
        """Prepare reusable model resources once for this binding."""

    def begin_epoch(self) -> None:
        """Reset working state on every start, retaining reusable model resources."""

    def should_decode(self, raw_window: npt.NDArray) -> bool:
        """Return a boolean scalar for the raw accumulated window, without event row."""
        return True

    @abstractmethod
    def decode(
        self,
        filtered_window: npt.NDArray,
        is_final: bool = False,
    ) -> Prediction | Abstention | None:
        """Decode an accumulated filtered window; return Prediction, Abstention, or None.

        Neither input contains pre-trigger samples or an event row. Closing
        boundaries set is_final=True and bypass the readiness gate, so short
        windows may occur. Prediction or Abstention closes the epoch; None
        continues collecting when is_final is False.
        """

    def teardown(self) -> None:
        """Release resources, including after partially failed setup."""


class EpochDetector(ABC):
    """Detect all boundaries in one mapped SourceChunk with int64 events."""

    input_signal: SignalInfo
    parameters: dict[str, object]
    resource_root: Path

    def __init__(
        self,
        *,
        input_signal: SignalInfo,
        parameters: Mapping[str, object] = _EMPTY_PARAMETERS,
        resource_root: Path = Path("."),
    ) -> None:
        """Store input signal, parameters and package directory; stateless detectors may omit overriding this."""
        _init_processing_fields(self, input_signal, parameters, resource_root)

    @abstractmethod
    def detect(self, chunk: SourceChunk) -> tuple[EpochBoundary, ...]:
        """Return at most 2*N boundaries with offsets in [0, N).

        Order by offset, end before start on ties, without duplicate kinds at an
        offset. The host includes opening samples and excludes closing samples.
        Borrow chunk.samples and chunk.events (int64) read-only; input
        replacement creates a fresh detector.
        """
