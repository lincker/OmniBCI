"""Construction context records passed to plugin constructors."""
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from omnibci.domain.signal_info import SignalInfo


@dataclass(frozen=True, slots=True, kw_only=True)
class PluginContext:
    """Validated parameters and verified package directory for one plugin binding."""

    parameters: Mapping[str, object]
    resource_root: Path

    def __post_init__(self) -> None:
        if not isinstance(self.parameters, Mapping):
            raise TypeError("parameters must be a mapping")
        if not isinstance(self.resource_root, Path):
            raise TypeError("resource_root must be a pathlib.Path")


@dataclass(frozen=True, slots=True, kw_only=True)
class ProcessingContext(PluginContext):
    """Construction context for processing roles (EpochDetector, Filter, Decoder)."""

    input_signal: SignalInfo

    def __post_init__(self) -> None:
        PluginContext.__post_init__(self)
        if not isinstance(self.input_signal, SignalInfo):
            raise TypeError("input_signal must be a SignalInfo")
