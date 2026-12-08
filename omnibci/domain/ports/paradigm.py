"""
Paradigm — domain port for stimulus-presentation plugins.

The stimulation subsystem loads the configured Paradigm plugin and drives it
to present stimuli. Each paradigm owns its own per-trial JSON object shape
(SSVEP: cue_target_id; P300: flash sequence; MI: cue class), opaque to the
dispatch/queue layer.
"""
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass

from omnibci.domain.ports.acquisition import TriggerOutput
from omnibci.domain.ports.algorithm import Prediction
from omnibci.domain.ports.context import PluginContext
from omnibci.domain.ports.renderer import RenderSurface, _finite


@dataclass(frozen=True, slots=True, kw_only=True)
class ParadigmCapabilities:
    """Host capabilities lent to a Paradigm during setup() on the render thread."""

    renderer: RenderSurface
    trigger: TriggerOutput


@dataclass(frozen=True, slots=True, kw_only=True)
class FrameInfo:
    """Per-frame timing metadata passed to Paradigm.render_frame()."""

    elapsed_seconds: float

    def __post_init__(self) -> None:
        value = _finite(self.elapsed_seconds, "elapsed_seconds")
        if value < 0:
            raise ValueError("elapsed_seconds must be non-negative")
        object.__setattr__(self, "elapsed_seconds", value)


class Paradigm(ABC):
    # Optional nominal display refresh rate (Hz) required by this paradigm.
    # When set, the host validates the system-reported nominal display rate
    # once at startup, exits on mismatch, then runs the paradigm at its
    # declared rate while logging the reported and measured refresh rates.
    required_refresh_rate_hz: float | None = None

    def __init__(self, context: PluginContext) -> None:
        """Accept host-provided PluginContext; stateless paradigms may omit overriding this."""

    @abstractmethod
    def setup(self, capabilities: ParadigmCapabilities) -> None:
        """Borrow drawing/output capabilities and prepare stimulus resources."""

    def teardown(self) -> None:
        """Release partial or complete stimulus resources on the owner thread."""

    @abstractmethod
    def present_trial(self, parameters: Mapping[str, object]) -> None:
        """Present one trial using the declared, host-validated JSON object."""

    def present_result(self, prediction: Prediction) -> None:
        """Present feedback for a published prediction; open-loop paradigms inherit this no-op."""

    @abstractmethod
    def render_frame(self, frame: FrameInfo) -> None:
        """Draw on the renderer owner thread; the host submits the frame.

        ``frame.elapsed_seconds`` uses a monotonic clock since this rendering session began.
        """

    @abstractmethod
    def is_presenting(self) -> bool:
        """Report trial or feedback activity on the renderer owner thread.

        Return a bool: False admits another trial. Query failures propagate;
        neither a missing method nor an invalid result means the paradigm is idle.
        """
