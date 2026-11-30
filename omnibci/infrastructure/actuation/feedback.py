"""Consume controller acknowledgements, device state and faults on server IPC."""

from copy import deepcopy
import logging
from threading import Lock
from typing import Any, Optional

from omnibci.shared.events import Event, EventType

logger = logging.getLogger(__name__)
_TRANSPORT_KEYS = ("peer", "channel_id")


def _clean_payload(value: Any) -> Any:
    if not isinstance(value, dict):
        return deepcopy(value)
    return {key: deepcopy(item) for key, item in value.items() if key not in _TRANSPORT_KEYS}


class ActuationFeedbackHandler:
    def __init__(self) -> None:
        self._lock = Lock()
        self.ack_count: int = 0          # total acks, any status
        self.ok_count: int = 0
        self.superseded_count: int = 0
        self.stale_count: int = 0
        self.fault_count: int = 0
        self.last_acked_command_id: Optional[str] = None
        self.last_state: Optional[object] = None
        self.last_fault: Optional[object] = None

    def snapshot(self) -> dict[str, Any]:
        """Return a thread-safe detached snapshot of recorded actuation feedback."""
        with self._lock:
            return {
                "ack_count": self.ack_count,
                "ok_count": self.ok_count,
                "superseded_count": self.superseded_count,
                "stale_count": self.stale_count,
                "fault_count": self.fault_count,
                "last_acked_command_id": self.last_acked_command_id,
                "last_state": deepcopy(self.last_state),
                "last_fault": deepcopy(self.last_fault),
            }

    def reset(self) -> None:
        """Clear session-scoped last state and fault snapshots."""
        with self._lock:
            self.last_state = None
            self.last_fault = None

    def on_feedback(self, event: Event) -> None:
        """EventBus listener for ActuationAck / ActuationState / ActuationFault."""
        if event.type == EventType.ActuationAck:
            data = event.data if isinstance(event.data, dict) else {}
            status = data.get("status")
            identity = data.get("command_id")
            if (not isinstance(status, str) or status not in {"ok", "superseded", "stale", "cancelled"}
                    or not isinstance(identity, str) or not identity or identity != identity.strip()):
                logger.warning("Ignoring actuation acknowledgement without a valid status and command identity")
                return
            with self._lock:
                self.ack_count += 1
                if status == "ok":
                    self.ok_count += 1
                elif status == "superseded":
                    self.superseded_count += 1
                elif status == "stale":
                    self.stale_count += 1
                self.last_acked_command_id = identity
            logger.info("Actuation ack: %s", event.data)
        elif event.type == EventType.ActuationState:
            cleaned = _clean_payload(event.data)
            with self._lock:
                self.last_state = cleaned
            logger.debug("Actuation state: %s", cleaned)
        elif event.type == EventType.ActuationFault:
            cleaned = _clean_payload(event.data)
            with self._lock:
                self.fault_count += 1
                self.last_fault = cleaned
            logger.warning("Actuation fault: %s", cleaned)
        else:  # pragma: no cover - defensive; only the 3 types are registered
            logger.debug("ActuationFeedbackHandler: ignoring %s", event.type)
