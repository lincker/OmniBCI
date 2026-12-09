"""
Paradigm — domain port for stimulus-presentation plugins.

The stimulation subsystem loads the configured Paradigm plugin and drives it
to present stimuli. Each paradigm owns its own per-trial JSON object shape
(SSVEP: cue_target_id; P300: flash sequence; MI: cue class), opaque to the
dispatch/queue layer.
"""
from abc import ABC, abstractmethod
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

from omnibci.domain.ports.acquisition import _init_plugin_fields
from omnibci.domain.ports.algorithm import Prediction

_EMPTY_PARAMETERS: Mapping[str, object] = MappingProxyType({})


class Paradigm(ABC):
    # Optional nominal display refresh rate (Hz) required by this paradigm.
    # When set, the host validates the system-reported nominal display rate
    # once at startup, exits on mismatch, then runs the paradigm at its
    # declared rate while logging the reported and measured refresh rates.
    required_refresh_rate_hz: float | None = None
    parameters: dict[str, object]
    resource_root: Path

    def __init__(
        self,
        *,
        parameters: Mapping[str, object] = _EMPTY_PARAMETERS,
        resource_root: Path = Path("."),
    ) -> None:
        """Store validated parameters and package directory; stateless paradigms may omit overriding this."""
        _init_plugin_fields(self, parameters, resource_root)

    @abstractmethod
    def setup(self, renderer: Any, trigger: Any) -> None:
        """Borrow drawing/output capabilities and prepare stimulus resources."""

    def teardown(self) -> None:
        """Release partial or complete stimulus resources on the owner thread."""

    @abstractmethod
    def present_trial(self, parameters: Mapping[str, object]) -> None:
        """Present one trial using the declared, host-validated JSON object."""

    def present_result(self, prediction: Prediction) -> None:
        """Present feedback for a published prediction; open-loop paradigms inherit this no-op."""

    @abstractmethod
    def render_frame(self, elapsed_seconds: float) -> None:
        """Draw on the renderer owner thread; the host submits the frame.

        ``elapsed_seconds`` uses a monotonic clock since this rendering session began.
        """

    @abstractmethod
    def is_presenting(self) -> bool:
        """Report trial or feedback activity on the renderer owner thread.

        Return a bool: False admits another trial. Query failures propagate;
        neither a missing method nor an invalid result means the paradigm is idle.
        """
