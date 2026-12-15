"""EventBus-to-worker command routing and delivery-failure reporting for NeuroEngine."""

from __future__ import annotations

from functools import partial
import logging
import multiprocessing as mp
from queue import Full
from typing import Any, Callable
from uuid import uuid4

from omnibci.application.events import CommandFailureKind, CommandRequest, CommandResult
from omnibci.infrastructure.acquisition.acquisition import AcquisitionCommand
from omnibci.infrastructure.ipc.event_bus import EventBus
from omnibci.infrastructure.signal_processing.signal_processor import SignalProcessorCommand
from omnibci.shared.events import Event, EventType

logger = logging.getLogger(__name__)


class CommandRouter:
    """Routes EventBus control commands to worker queues and reports rejections."""

    def __init__(
        self,
        *,
        event_bus: EventBus,
        acquisition_command_queue: mp.Queue,
        processor_command_queue: mp.Queue,
        is_module_running: Callable[[str], bool],
        identity_provider: Callable[[], tuple[str | None, str | None, dict[str, str] | None]],
    ) -> None:
        self._event_bus = event_bus
        self._acquisition_command_queue = acquisition_command_queue
        self._processor_command_queue = processor_command_queue
        self._is_module_running = is_module_running
        self._identity_provider = identity_provider

    def routes(self) -> dict[EventType, tuple[mp.Queue, Any]]:
        """Single source of truth mapping EventType -> (worker queue, worker command)."""
        acq = self._acquisition_command_queue
        proc = self._processor_command_queue
        return {
            EventType.ConnectDataProvider: (acq, AcquisitionCommand.connect),
            EventType.DisconnectDataProvider: (acq, AcquisitionCommand.disconnect),
            EventType.StartStream: (acq, AcquisitionCommand.start_stream),
            EventType.StartAcquisitionPreview: (acq, AcquisitionCommand.start_preview),
            EventType.GetAcquisitionPreview: (acq, AcquisitionCommand.get_preview),
            EventType.GetSourceMetadata: (acq, AcquisitionCommand.get_metadata),
            EventType.StopAndDrain: (acq, AcquisitionCommand.stop_and_drain),
            EventType.AttachProcessingInput: (acq, AcquisitionCommand.attach_processing),
            EventType.DetachProcessingInput: (acq, AcquisitionCommand.detach_processing),
            EventType.GetSourceCheckpoint: (acq, AcquisitionCommand.get_checkpoint),
            EventType.RestoreSourceCheckpoint: (acq, AcquisitionCommand.restore_checkpoint),
            EventType.StageProcessingConfiguration: (proc, SignalProcessorCommand.stage_configuration),
            EventType.CancelProcessingConfiguration: (proc, SignalProcessorCommand.cancel_configuration),
            EventType.PrepareSignalProcessing: (proc, SignalProcessorCommand.prepare_signal),
            EventType.ResetProcessingInput: (proc, SignalProcessorCommand.reset_input),
        }

    def register_listeners(self) -> None:
        """Install all command routes and fault handlers onto the engine EventBus."""
        for event_type, (queue, command) in self.routes().items():
            module = "acquisition" if queue is self._acquisition_command_queue else "processing"
            self._event_bus.register_event_listener(
                event_type,
                self.make_route(
                    queue,
                    command,
                    event_bus=self._event_bus,
                    is_running=partial(self._is_module_running, module),
                ),
            )
        self._event_bus.register_event_listener(
            EventType.ProcessingInputFault,
            self.on_processing_input_fault,
        )

    def send_reset_input(
        self,
        *,
        generation: str | None,
        engine_revision: str | None,
        expected_acquisition_revision: str | None,
        input_id: str | None = None,
    ) -> None:
        """Route a ResetProcessingInput command to Signal Processing when running."""
        payload: dict[str, Any] = {
            "generation": generation,
            "engine_revision": engine_revision,
            "expected_acquisition_revision": expected_acquisition_revision,
        }
        if input_id is not None:
            payload["input_id"] = input_id
        self.make_route(
            self._processor_command_queue,
            SignalProcessorCommand.reset_input,
            event_bus=self._event_bus,
        )(Event(EventType.ResetProcessingInput, CommandRequest(uuid4().hex, payload)))

    def on_processing_input_fault(self, event: Event) -> None:
        """Forward valid acquisition input faults to Signal Processing as input resets."""
        fault = event.data
        generation, engine_revision, module_revisions = self._identity_provider()
        if (
            not isinstance(fault, dict)
            or fault.get("generation") != generation
            or fault.get("engine_revision") != engine_revision
            or fault.get("acquisition_revision") != (module_revisions or {}).get("acquisition")
            or not isinstance(fault.get("input_id"), str)
            or not fault["input_id"]
            or not self._is_module_running("processing")
        ):
            return
        self.send_reset_input(
            generation=generation,
            engine_revision=engine_revision,
            expected_acquisition_revision=fault["acquisition_revision"],
            input_id=fault["input_id"],
        )

    @staticmethod
    def make_route(
        queue: mp.Queue,
        command: Any,
        *,
        event_bus: EventBus,
        is_running: Callable[[], bool] | None = None,
    ) -> Callable[[Event], None]:
        """Enqueue ``(command, event.data)`` and report rejected requests."""
        def _route(event: Event) -> None:
            if is_running is not None and not is_running():
                request = CommandRequest.from_value(event.data)
                if request is not None:
                    event_bus.put_event(Event(EventType.CommandResult, CommandResult(
                        command_id=request.command_id,
                        command=event.type.name,
                        ok=False,
                        message="Start the module before sending commands",
                        error_code="MODULE_NOT_RUNNING",
                        failure_kind=CommandFailureKind.REJECTED,
                    )))
                return
            try:
                queue.put_nowait((command, event.data))
            except Full:
                request = CommandRequest.from_value(event.data)
                if request is None:
                    logger.warning("Command queue is full; rejecting %s", event.type.name)
                    return
                event_bus.put_event(Event(EventType.CommandResult, CommandResult(
                    command_id=request.command_id,
                    command=event.type.name,
                    ok=False,
                    message="Command queue is full; retry when the worker is available",
                    error_code="COMMAND_QUEUE_FULL",
                    failure_kind=CommandFailureKind.REJECTED,
                )))
        return _route
