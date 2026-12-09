"""
LogEffector — hardware-free Effector for end-to-end smoke tests.

Selecting ``omnibci.logger/default`` in the Actuation module exercises the full
closed loop (TrialCompleted → ActuationCommand → execute → ActuationAck)
without any device attached: each command is simply logged.
"""
import logging

from omnibci.sdk import Effector

logger = logging.getLogger(__name__)


class LogEffector(Effector):

    def setup(self) -> None:
        logger.info("[LogEffector] setup — ready (no hardware)")

    def teardown(self) -> None:
        logger.info("[LogEffector] teardown")

    def quiesce(self) -> None:
        """Logging is synchronous and has no continuing physical output."""
        return None

    def execute(self, action_id: str, confidence: float | None = None) -> None:
        if not isinstance(action_id, str) or not action_id:
            raise TypeError("action_id must be a non-empty string")
        logger.info("[LogEffector] execute: action=%s confidence=%s",
                    action_id, confidence)
