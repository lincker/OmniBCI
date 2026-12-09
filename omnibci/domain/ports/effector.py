"""
Effector — domain port (plugin contract for the actuation subsystem).

An Effector is the pluggable device driver the actuation subsystem loads to
carry out decoded intent — the output-side analogue of a stimulation Paradigm
(actuation : Effector :: stimulation : Paradigm). The application layer translates
completed trials into ActuationCommand events (application/commands/actuation_commands.py
and application/services/actuation_service.py); the actuation
subsystem (infrastructure/actuation), started independently with its selected
Effector, receives them over the actuation peer
channel and drives the concrete device through this interface.
"""
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from omnibci.domain.classification import _normalize_confidence
from omnibci.domain.ports.acquisition import _init_plugin_fields
from omnibci.domain.target_mapping import _identifier

_EMPTY_PARAMETERS: Mapping[str, object] = MappingProxyType({})


@dataclass(frozen=True, slots=True, kw_only=True)
class ActionCommand:
    """Host-internal resolved actuation action."""

    action_id: str
    confidence: float | None = None

    def __post_init__(self) -> None:
        _identifier(self.action_id, "action_id")
        object.__setattr__(self, "confidence", _normalize_confidence(self.confidence))


class Effector(ABC):
    """Pluggable output-device driver (see module docstring)."""

    parameters: dict[str, object]
    resource_root: Path

    def __init__(
        self,
        *,
        parameters: Mapping[str, object] = _EMPTY_PARAMETERS,
        resource_root: Path = Path("."),
    ) -> None:
        """Store validated parameters and package directory; stateless effectors may omit overriding this."""
        _init_plugin_fields(self, parameters, resource_root)

    @abstractmethod
    def quiesce(self) -> None:
        """Confirm prior outputs finished or were safely cancelled before restart.

        Return only when no device action can continue after this call. Drivers
        unable to establish that state must raise; a returned execute() call alone
        does not prove physical completion. The host never replays old intents.
        """

    def setup(self) -> None:
        """Acquire and initialise the device before any command is issued."""

    def teardown(self) -> None:
        """Release resources, including after partial setup; emit no new output."""

    @abstractmethod
    def execute(self, action_id: str, confidence: float | None = None) -> None:
        """Carry out one resolved actuation command.

        *action_id* is the manifest-declared identifier resolved from the decoded
        target through the operator's target mapping, and *confidence* is the
        optional validated score (``None`` when absent), without host correlation
        or target IDs.

        May block for the duration of the device action — the actuation
        subsystem serializes setup, execute, quiesce and teardown on one device
        thread. Calls must settle within the driver's documented bounds.
        Cancelling a host wait does not stop physical work; quiesce must confirm
        that state before replacement. Commands are never automatically replayed.
        """
