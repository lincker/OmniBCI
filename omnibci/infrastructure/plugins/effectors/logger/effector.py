"""
LogEffector — hardware-free Effector for end-to-end smoke tests.

Selecting ``omnibci.logger/default`` in the Actuation module exercises the full
closed loop (TrialCompleted → ActuationCommand → execute → ActuationAck)
without any device attached: each command is simply logged.
"""
import logging

from omnibci.sdk import ActionCommand, Effector, PluginContext

logger = logging.getLogger(__name__)


class LogEffector(Effector):

    def __init__(self, context: PluginContext) -> None:
        pass

    def setup(self) -> None:
        logger.info("[LogEffector] setup — ready (no hardware)")

    def teardown(self) -> None:
        logger.info("[LogEffector] teardown")

    def quiesce(self) -> None:
        """Logging is synchronous and has no continuing physical output."""
        return None

    def execute(self, command: ActionCommand) -> None:
        if not isinstance(command, ActionCommand):
            raise TypeError("command must be an ActionCommand")
        logger.info("[LogEffector] execute: action=%s confidence=%s",
                    command.action_id, command.confidence)
