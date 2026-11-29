"""
Actuation — main class of the actuation subsystem process.

Mirrors stimulation's application.Stimulation: an EventBus + a PeerChannel
that dials into the server's Actuation port, and an Actuator that drives the
loaded Effector plugin. Differences from stimulation:

  - the command stream is an *intent* stream: a one-slot latest-value mailbox
    retains only the newest pending command (last-write-wins) and immediately
    acks each replaced command with status="superseded" — a backlog must never
    make the device replay stale intents in order;
  - setup, execute, quiesce and teardown share one device thread, so a slow
    call cannot starve the event loop or overlap another device operation;
  - a heartbeat task publishes ActuationState every watchdog_timeout_s / 2 —
    the server's link watchdog treats inbound silence past the timeout as
    LINK_LOST, so a dialled-in peer must keep talking;
  - validation rejects only the malformed intent with INVALID_COMMAND before
    enqueue. If execute() raises, the node pauses device commands, cancels
    queued intents, and emits an ActuationFault with code COMMAND_FAILED.
    The controller quarantines the affected actuation session.
  - SettleActuation waits for any active command to finish and calls quiesce()
    to confirm that device outputs have settled. The node stays paused until
    ResumeActuation succeeds. A managed stop also releases the subprocess.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import logging
from copy import deepcopy
import multiprocessing as mp
import time
from queue import Empty, Full, Queue
from typing import Any

from omnibci.application.configuration.definitions import MODULE_SETTING_DEFAULTS
from omnibci.application.command_contracts import command_contract
from omnibci.application.events import CommandFailureKind, CommandRequest, CommandResult
from omnibci.shared.events import Event, EventType
from omnibci.infrastructure.ipc.event_bus import EventBus
from omnibci.infrastructure.async_lifecycle import await_owned
from omnibci.infrastructure.plugin_management.preparation import execution_receipt
from omnibci.infrastructure.outbound import make_actuation_ack, make_actuation_fault
from omnibci.infrastructure.ipc.peer_channel import PeerChannel
from omnibci.infrastructure.actuation.engine_channel import engine_peer_config
from omnibci.infrastructure.actuation.actuator import Actuator
from omnibci.application.commands.actuation_commands import (
    InvalidActuationCommand,
    ActuationIntent,
    validate_actuation_command,
)
from omnibci.infrastructure.process_lifecycle import StartupReporter

logger = logging.getLogger(__name__)

_MANAGED_CONNECT_TIMEOUT_S = 5.0
_EXTERNAL_CONNECT_TIMEOUT_S = 10.0


class Actuation:
    def __init__(
        self,
        stop_event: Any = None,
        startup_reporter: StartupReporter | None = None,
        *,
        settings_snapshot: dict,
    ):
        self._runtime_snapshot = deepcopy(settings_snapshot)
        source = MODULE_SETTING_DEFAULTS["actuation"] | self._runtime_snapshot
        host = source["ACTUATION.server_ip"]
        port = int(source["ACTUATION.server_port"])
        self._heartbeat_interval = float(source["ACTUATION.watchdog_timeout_s"]) / 2.0
        # Age gate for the slow-trickle case (old commands arriving one at a
        # time on a live-but-slow link, where drain-to-latest cannot help).
        # 0 = disabled; requires engine/device clocks roughly in sync to use.
        self._max_command_age = float(source["ACTUATION.max_command_age_s"])
        self._external_node = source.get("CONFIG.node_role") == "actuation"
        self._reconnect_requested = False
        receipt = None
        if self._external_node:
            receipt = execution_receipt(source, "actuation", source["CONFIG.operation_id"])
        self._event_queue = mp.Queue()
        self._event_queue_closed = False
        self.event_bus = EventBus(self._event_queue)

        self.peer_channel = PeerChannel(engine_peer_config(
            host, port, receipt=receipt, reconnect=not self._external_node,
            on_disconnect=self._connection_lost if self._external_node else None,
        ), self.event_bus)

        self.should_stop = False
        self._stop_event = stop_event
        self._startup_reporter = startup_reporter
        # Pending intents are a latest-value mailbox, not a FIFO backlog.  A
        # command already executing remains serial; among commands waiting for
        # it, only the newest valid intent is retained.
        self.command_queue = Queue(maxsize=1)
        self.actuator = Actuator(settings_snapshot=self._runtime_snapshot)
        self._heartbeat_task = None
        self._paused = self._external_node
        self._execution_task = None
        self._settlement_tasks = set()
        self._settlement_lock = asyncio.Lock()
        self._device_executor = None
        self._device_ready = False
        self._outputs_settled = False
        self._settlement_error = None
        self.cleanup_confirmed = False

    def run(self):
        logger.info('---ActuationMain run---')
        asyncio.run(self.serve())
        return self._reconnect_requested

    def _connection_lost(self) -> None:
        self._reconnect_requested = True
        self._paused = True
        self.should_stop = True

    def _on_delivery_fault(self, event: Event) -> None:
        fault = event.data
        if (isinstance(fault, dict) and fault.get("peer") == "engine"
                and fault.get("channel_id") == self.peer_channel.channel_id):
            self._connection_lost()

    async def serve(self):
        startup_complete = False
        self.cleanup_confirmed = False
        try:
            if self._stop_requested():
                self._report_startup_failed(
                    "preflight",
                    RuntimeError("stop requested before Actuation startup"),
                )
                return
            await self.start()
            self._heartbeat_task = asyncio.create_task(self._heartbeat())
            await self._await_managed_connection()
            if getattr(self, "_reconnect_requested", False):
                return
            reporter = getattr(self, "_startup_reporter", None)
            if reporter is not None:
                reporter.ready(execution=execution_receipt(
                    self._runtime_snapshot, "actuation", self._runtime_snapshot["CONFIG.operation_id"],
                ))
            startup_complete = True

            while not self._stop_requested():
                await self.execute_command()
                await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            if not startup_complete:
                self._report_startup_failed(
                    "initialization",
                    asyncio.CancelledError("Actuation startup cancelled"),
                )
            raise
        except Exception as exc:
            if not startup_complete:
                # Without a working effector/link the subsystem cannot serve.
                # Report the original cause synchronously to the parent, then
                # leave a wire Fault as a best-effort last word.
                self._report_startup_failed("initialization", exc)
                logger.error("Actuation setup failed: %s", exc)
                try:
                    self.event_bus.put_event(Event(
                        EventType.ActuationFault,
                        make_actuation_fault("SETUP_FAILED", message=str(exc)),
                    ))
                    await asyncio.sleep(0.5)   # give the channel a beat to flush
                except Exception:
                    logger.exception("Could not publish Actuation setup fault")
            raise
        finally:
            await await_owned(asyncio.create_task(self._shutdown()))
            self.cleanup_confirmed = True

    async def _call_device(self, function, *args):
        if self._device_executor is None:
            self._device_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="actuation-device")
        future = asyncio.get_running_loop().run_in_executor(self._device_executor, function, *args)
        return await await_owned(future)

    def _setup_device(self):
        self.actuator.setup()
        # Record acquisition on the owner even when the awaiting task is cancelled.
        self._device_ready = True

    async def _shutdown(self):
        """Settle owned calls, confirm outputs, release the device, then close IPC."""
        self._paused = True
        self.should_stop = True
        errors = []
        pending = tuple(self._settlement_tasks)
        if pending:
            results = await asyncio.gather(*pending, return_exceptions=True)
            errors.extend(result for result in results if isinstance(result, BaseException))
        try:
            self._cancel_pending()
        except BaseException as exc:
            errors.append(exc)
        if self._device_ready and not self._outputs_settled:
            try:
                await self._call_device(self.actuator.quiesce)
                self._outputs_settled = True
                self._settlement_error = None
            except BaseException as exc:
                errors.append(exc)
        try:
            await self._call_device(self.actuator.teardown)
        except BaseException as exc:
            errors.append(exc)
        finally:
            if self._device_executor is not None:
                self._device_executor.shutdown(wait=True)
                self._device_executor = None
        heartbeat = getattr(self, "_heartbeat_task", None)
        if heartbeat is not None:
            heartbeat.cancel()
            try:
                await heartbeat
            except asyncio.CancelledError:
                pass
            except BaseException as exc:
                errors.append(exc)
        try:
            await self.stop()
        except BaseException as exc:
            errors.append(exc)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("Actuation cleanup failed", errors)

    async def start(self):
        logger.info('---ActuationMain start---')
        # Install the route before a newly connected peer can deliver its first
        # command.  The command remains queued until setup completes.
        self.event_bus.register_event_listener(
            event_type=EventType.PeerDeliveryFault, handler=self._on_delivery_fault)
        self.event_bus.register_event_listener(
            event_type=EventType.ActuationCommand, handler=self._enqueue_command)
        self.event_bus.register_event_listener(
            event_type=EventType.SettleActuation, handler=self._request_settlement)
        self.event_bus.register_event_listener(
            event_type=EventType.ResumeActuation, handler=self._request_resume)
        await self.event_bus.start()
        if getattr(self, "_external_node", False):
            # The engine must not recognize this node until its device is ready.
            await self._call_device(self._setup_device)
            await self.peer_channel.start()
        else:
            await self.peer_channel.start()
            await self._call_device(self._setup_device)

    async def _await_managed_connection(self) -> None:
        """Wait for the verified connection before commands can run."""
        if (getattr(self, "_startup_reporter", None) is None
                and not getattr(self, "_external_node", False)):
            return
        try:
            timeout = (_EXTERNAL_CONNECT_TIMEOUT_S if getattr(self, "_external_node", False)
                       else _MANAGED_CONNECT_TIMEOUT_S)
            await self.peer_channel.wait_until_connected(timeout)
        except (RuntimeError, TimeoutError):
            if not getattr(self, "_reconnect_requested", False):
                raise

    def _report_startup_failed(self, stage: str, error: BaseException) -> None:
        reporter = getattr(self, "_startup_reporter", None)
        if reporter is not None:
            reporter.failed(stage, error)

    async def execute_command(self):
        if getattr(self, "_external_node", False) and not self.peer_channel.is_connected:
            self._connection_lost()
            return
        if getattr(self, "_paused", False):
            return
        try:
            command: ActuationIntent = self.command_queue.get_nowait()
        except Empty:
            return

        payload = command.parameters
        target = command.target_id
        # The optional age gate relies on synchronized controller/node clocks.
        issued_at = command.issued_at
        if (self._max_command_age > 0
                and time.time() - issued_at > self._max_command_age):
            logger.warning("Command id=%s target_id=%s dropped as stale "
                           "(age > %.3fs)", command.command_id, target, self._max_command_age)
            self._publish_command_outcome(Event(
                EventType.ActuationAck,
                make_actuation_ack(command, status="stale"),
            ))
            return
        try:
            self._outputs_settled = False
            self._execution_task = asyncio.create_task(
                self._call_device(self.actuator.execute, payload),
            )
            await await_owned(self._execution_task)
            reply = Event(EventType.ActuationAck,
                          make_actuation_ack(command))
        except asyncio.CancelledError:
            # await_owned has joined the device call. Caller cancellation must
            # not erase its outcome or claim an executed command was cancelled.
            task = self._execution_task
            if task.cancelled():
                reply = self._execution_fault("COMMAND_INTERRUPTED", command, "Device execution completion is unconfirmed")
            elif (error := task.exception()) is not None:
                reply = self._execution_fault("COMMAND_FAILED", command, str(error))
            else:
                reply = Event(EventType.ActuationAck, make_actuation_ack(command))
            self._publish_command_outcome(reply)
            raise
        except Exception as exc:
            logger.error("Effector command failed (target_id=%s): %s", target, exc)
            reply = self._execution_fault("COMMAND_FAILED", command, str(exc))
        finally:
            self._execution_task = None
        # PeerChannel's outbound subscription forwards these to server IPC.
        self._publish_command_outcome(reply)

    def _execution_fault(self, code, command, message):
        # A driver can write before raising. Block queued and incoming commands
        # locally while the control plane receives the fault and requests settlement.
        self._paused = True
        if not self._outputs_settled:
            self._settlement_error = RuntimeError(message)
        self._cancel_pending()
        return Event(EventType.ActuationFault, make_actuation_fault(code, command=command, message=message))

    def _publish_command_outcome(self, event):
        snapshot = self._runtime_snapshot
        execution = {"module": "actuation", "generation": snapshot["CONFIG.generation"],
                     "operation_id": snapshot["CONFIG.operation_id"],
                     "module_revision": snapshot["CONFIG.module_revisions"]["actuation"]}
        self.event_bus.put_event(Event(event.type, {**event.data, "execution": execution}))

    def _enqueue_command(self, command: Event):
        if command.type != EventType.ActuationCommand:
            return

        try:
            validated = validate_actuation_command(command.data)
        except InvalidActuationCommand as exc:
            logger.warning("Invalid actuation command dropped: %s", exc)
            self._publish_command_outcome(Event(
                EventType.ActuationFault,
                make_actuation_fault(
                    "INVALID_COMMAND",
                    command=exc, message=str(exc),
                ),
            ))
            return

        if getattr(self, "_paused", False):
            self._publish_cancelled(validated)
            return

        # Replacing happens in the EventBus callback, so every superseded
        # command is accounted for immediately instead of waiting for the
        # device command loop to wake up.  Invalid input never displaces a
        # previously validated intent.
        while True:
            try:
                superseded: ActuationIntent = self.command_queue.get_nowait()
            except Empty:
                break
            self._publish_superseded(superseded)

        # Producer and consumer normally share one event loop, making the slot
        # empty here.  Retrying on Full keeps the latest-value invariant if a
        # test or future adapter calls the listener from another thread.
        while True:
            try:
                self.command_queue.put_nowait(validated)
                break
            except Full:
                try:
                    superseded = self.command_queue.get_nowait()
                except Empty:
                    continue
                self._publish_superseded(superseded)

    def _publish_superseded(self, command: ActuationIntent) -> None:
        self._publish_command_outcome(Event(
            EventType.ActuationAck,
            make_actuation_ack(
                command, status="superseded",
            ),
        ))

    def _publish_cancelled(self, command: ActuationIntent) -> None:
        self._publish_command_outcome(Event(
            EventType.ActuationAck,
            make_actuation_ack(
                command, status="cancelled",
                message="Actuation paused or stopping; command was not executed",
            ),
        ))

    def _control_request(self, event):
        request = CommandRequest.from_value(event.data)
        if request is not None:
            try:
                command_contract(event.type).parse_payload(request.payload)
            except (TypeError, ValueError) as exc:
                self.event_bus.put_event(Event(EventType.CommandResult, CommandResult(
                    request.command_id, event.type.name, False, str(exc), "INVALID_COMMAND_PAYLOAD",
                    CommandFailureKind.REJECTED,
                )))
                return None
        return request

    def _request_settlement(self, event: Event) -> None:
        """Leave the EventBus free to forward heartbeats while a driver finishes."""
        request = self._control_request(event)
        if request is None:
            return
        if self._stop_requested():
            self.event_bus.put_event(Event(EventType.CommandResult, CommandResult(
                request.command_id, EventType.SettleActuation.name, ok=False,
                error_code="ACTUATION_STOPPING", message="Actuation is shutting down",
                failure_kind=CommandFailureKind.REJECTED,
            )))
            return
        self._paused = True
        task = asyncio.create_task(self._settle_actuation(event))
        self._settlement_tasks.add(task)
        task.add_done_callback(self._settlement_tasks.discard)

    def _cancel_pending(self) -> int:
        cancelled = 0
        while True:
            try:
                pending = self.command_queue.get_nowait()
            except Empty:
                break
            self._publish_cancelled(pending)
            cancelled += 1
        return cancelled

    async def _settle_actuation(self, event: Event) -> None:
        """Cancel queued intents, join active execution, then verify device quiescence."""
        request = self._control_request(event)
        if request is None:
            return
        self._paused = True
        cancelled = self._cancel_pending()
        self._settlement_error = RuntimeError("Output settlement did not complete")
        try:
            async with self._settlement_lock:
                self._paused = True
                execution = getattr(self, "_execution_task", None)
                if execution is not None:
                    try:
                        await await_owned(execution)
                    except Exception:
                        # execute_command reports the failure. Still verify physical stop.
                        pass
                # A driver must explicitly confirm safe device state; execute()
                # returning or process exit is insufficient evidence.
                await self._call_device(self.actuator.quiesce)
                self._outputs_settled = True
                self._settlement_error = None
            snapshot = getattr(self, "_runtime_snapshot", {})
            result = CommandResult(
                request.command_id, EventType.SettleActuation.name, ok=True,
                data={
                    "paused": True, "pending_cancelled": cancelled,
                    "execution_complete": True, "outputs_settled": True,
                    "generation": snapshot.get("CONFIG.generation"),
                    "module_revision": snapshot.get("CONFIG.module_revisions", {}).get("actuation"),
                    "engine_revision": snapshot.get("CONFIG.engine_revision"),
                },
            )
        except Exception as exc:
            self._settlement_error = exc
            result = CommandResult(
                request.command_id, EventType.SettleActuation.name, ok=False,
                error_code="ACTUATION_SETTLE_FAILED", message=str(exc),
                failure_kind=CommandFailureKind.EXECUTION_FAILED,
            )
        self.event_bus.put_event(Event(EventType.CommandResult, result))

    def _request_resume(self, event: Event) -> None:
        if self._control_request(event) is None:
            return
        task = asyncio.create_task(self._resume_actuation(event))
        self._settlement_tasks.add(task)
        task.add_done_callback(self._settlement_tasks.discard)

    async def _resume_actuation(self, event: Event) -> None:
        request = self._control_request(event)
        if request is None:
            return
        async with self._settlement_lock:
            if self._stop_requested():
                result = CommandResult(
                    request.command_id, EventType.ResumeActuation.name, ok=False,
                    error_code="ACTUATION_STOPPING", message="Actuation is shutting down",
                    failure_kind=CommandFailureKind.REJECTED,
                )
            elif self._settlement_error is not None:
                result = CommandResult(
                    request.command_id, EventType.ResumeActuation.name, ok=False,
                    error_code="ACTUATION_UNSETTLED", message=str(self._settlement_error),
                    failure_kind=CommandFailureKind.REJECTED,
                )
            else:
                self._paused = False
                snapshot = self._runtime_snapshot
                result = CommandResult(
                    request.command_id, EventType.ResumeActuation.name, ok=True,
                    data={"resumed": True, "paused": False, "generation": snapshot.get("CONFIG.generation"),
                          "module_revision": snapshot.get("CONFIG.module_revisions", {}).get("actuation"),
                          "engine_revision": snapshot.get("CONFIG.engine_revision")},
                )
        self.event_bus.put_event(Event(EventType.CommandResult, result))

    def _stop_requested(self) -> bool:
        if self.should_stop:
            return True
        stop_event = getattr(self, "_stop_event", None)
        return stop_event is not None and stop_event.is_set()

    async def _heartbeat(self):
        """Keep the server's link watchdog quiet while we are alive."""
        while True:
            await asyncio.sleep(self._heartbeat_interval)
            self.event_bus.put_event(Event(
                EventType.ActuationState, {"heartbeat": True}))

    async def stop(self):
        logger.info('---ActuationMain stop---')
        errors: list[Exception] = []
        cancellation: asyncio.CancelledError | None = None
        try:
            await self.peer_channel.stop()
        except asyncio.CancelledError as exc:
            cancellation = exc
        except Exception as exc:
            errors.append(exc)
        try:
            await self.event_bus.stop()
        except asyncio.CancelledError as exc:
            cancellation = cancellation or exc
        except Exception as exc:
            errors.append(exc)
        try:
            self._close_event_queue()
        except Exception as exc:
            errors.append(exc)

        if cancellation is not None:
            if errors:
                raise cancellation from ExceptionGroup(
                    "Actuation cleanup also failed during cancellation", errors
                )
            raise cancellation
        if errors:
            raise ExceptionGroup("Actuation IPC cleanup failed", errors)

    def _close_event_queue(self) -> None:
        if getattr(self, "_event_queue_closed", False):
            return
        event_queue = getattr(self, "_event_queue", None)
        if event_queue is not None:
            # No consumer remains after EventBus.stop().  Do not wait forever
            # for a feeder to flush discarded events into a full pipe.
            errors = []
            cancel_join = getattr(event_queue, "cancel_join_thread", None)
            if callable(cancel_join):
                try:
                    cancel_join()
                except Exception as exc:
                    errors.append(exc)
            try:
                event_queue.close()
            except Exception as exc:
                errors.append(exc)
            if errors:
                raise ExceptionGroup("Actuation event queue cleanup failed", errors)
        self._event_queue_closed = True
