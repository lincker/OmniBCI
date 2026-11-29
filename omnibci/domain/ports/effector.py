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


class Effector(ABC):
    """Pluggable output-device driver (see module docstring)."""

    @abstractmethod
    def quiesce(self) -> None:
        """Confirm prior outputs finished or were safely cancelled before restart.

        Return only when no device action can continue after this call. Drivers
        unable to establish that state must raise; a returned execute() call alone
        does not prove physical completion. The host never replays old intents.
        """

    @abstractmethod
    def setup(self) -> None:
        """Acquire and initialise the device before any command is issued."""

    @abstractmethod
    def teardown(self) -> None:
        """Release resources, including after partial setup; emit no new output."""

    @abstractmethod
    def execute(self, command: Mapping[str, object]) -> None:
        """Carry out one actuation command.

        *command* is the device payload, without host correlation/freshness:
        ``{"target_id": int, "event_id": int|None,
        "confidence": float|None}``. The target → concrete device action
        mapping (which joint, which direction, how far) is device-specific
        and lives in the implementation.

        May block for the duration of the device action — the actuation
        subsystem serializes setup, execute, quiesce and teardown on one device
        thread. Calls must settle within the driver's documented bounds.
        Cancelling a host wait does not stop physical work; quiesce must confirm
        that state before replacement. Commands are never automatically replayed.
        """
