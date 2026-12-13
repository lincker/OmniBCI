"""Shared single-process IPC host plumbing for Stimulation and Actuation output nodes."""
from __future__ import annotations

import asyncio
from contextlib import suppress
from copy import deepcopy
import logging
from queue import Queue
from threading import Lock
from typing import Any, Callable

from omnibci.application.command_contracts import command_contract
from omnibci.application.configuration.definitions import MODULE_SETTING_DEFAULTS
from omnibci.application.events import CommandFailureKind, CommandRequest, CommandResult
from omnibci.infrastructure.ipc.event_bus import EventBus
from omnibci.infrastructure.ipc.peer_channel import PeerChannel
from omnibci.infrastructure.plugin_management.preparation import execution_receipt
from omnibci.infrastructure.process_lifecycle import StartupReporter
from omnibci.shared.events import Event, EventType

logger = logging.getLogger(__name__)

_MANAGED_CONNECT_TIMEOUT_S = 5.0
_EXTERNAL_CONNECT_TIMEOUT_S = 10.0
_LOOP_WAIT_S = 0.2


class OutputNodeHost:
    """Common startup, in-process EventBus, PeerChannel, wakeup, and shutdown plumbing."""

    _role: str = ""
    _node_label: str = "OutputNode"
    _invalid_payload_failure_kind: CommandFailureKind | None = None

    def _init_host(
        self,
        *,
        settings_snapshot: dict,
        peer_config_factory: Callable[..., Any],
        stop_event: Any = None,
        startup_reporter: StartupReporter | None = None,
    ) -> dict:
        self._runtime_snapshot = deepcopy(settings_snapshot)
        source = MODULE_SETTING_DEFAULTS[self._role] | self._runtime_snapshot
        prefix = self._role.upper()
        host = source[f"{prefix}.server_ip"]
        port = int(source[f"{prefix}.server_port"])
        self._external_node = source.get("CONFIG.node_role") == self._role
        self._reconnect_requested = False
        receipt = (
            execution_receipt(source, self._role, source["CONFIG.operation_id"])
            if self._external_node
            else None
        )
        self._event_queue: Queue[Any] = Queue()
        self._event_queue_closed = False
        self.event_bus = EventBus(self._event_queue)
        self.peer_channel = PeerChannel(
            peer_config_factory(
                host,
                port,
                receipt=receipt,
                reconnect=not self._external_node,
                on_disconnect=self._connection_lost if self._external_node else None,
            ),
            self.event_bus,
        )
        self.should_stop = False
        self._stop_event = stop_event
        self._startup_reporter = startup_reporter
        self.cleanup_confirmed = False
        self._wake_lock = Lock()
        self._wake_loop: asyncio.AbstractEventLoop | None = None
        self._wake_event: asyncio.Event | None = None
        self._wake_pending = False
        return source

    async def serve(self) -> None:
        raise NotImplementedError

    async def execute_command(self) -> None:
        raise NotImplementedError

    def _before_command_iteration(self) -> None:
        return None

    async def _wait_next_command(self) -> None:
        await self._wait_for_wakeup()

    async def _run_command_loop(self) -> None:
        while not self._stop_requested():
            self._before_command_iteration()
            await self.execute_command()
            if self._stop_requested():
                break
            await self._wait_next_command()

    def _abort_if_stopped_during_startup(
        self,
        stage: str = "preflight",
        *,
        preposition: str = "before",
    ) -> bool:
        if not self._stop_requested():
            return False
        self._report_startup_failed(
            stage,
            RuntimeError(f"stop requested {preposition} {self._node_label} startup"),
        )
        return True

    def _requires_managed_connection(self) -> bool:
        return (
            getattr(self, "_startup_reporter", None) is not None
            or getattr(self, "_external_node", False)
        )

    def _check_external_connection(self) -> bool:
        if getattr(self, "_external_node", False) and not self.peer_channel.is_connected:
            self._connection_lost()
            return False
        return True

    def _runtime_identity_receipt(self, *, require_snapshot: bool = False) -> dict[str, Any]:
        snapshot = self._runtime_snapshot if require_snapshot else getattr(self, "_runtime_snapshot", {})
        return {
            "generation": snapshot.get("CONFIG.generation"),
            "module_revision": snapshot.get("CONFIG.module_revisions", {}).get(self._role),
            "engine_revision": snapshot.get("CONFIG.engine_revision"),
        }

    def _emit_command_result(
        self,
        request: CommandRequest,
        command: EventType,
        *,
        ok: bool,
        message: str | None = None,
        error_code: str | None = None,
        failure_kind: CommandFailureKind | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        self.event_bus.put_event(Event(
            EventType.CommandResult,
            CommandResult(
                command_id=request.command_id,
                command=command.name,
                ok=ok,
                message=message,
                error_code=error_code,
                failure_kind=failure_kind,
                data=data,
            ),
        ))

    def _control_request(self, event: Event) -> CommandRequest | None:
        request = CommandRequest.from_value(event.data)
        if request is not None:
            try:
                command_contract(event.type).parse_payload(request.payload)
            except (TypeError, ValueError) as exc:
                self._emit_command_result(
                    request,
                    event.type,
                    ok=False,
                    message=str(exc),
                    error_code="INVALID_COMMAND_PAYLOAD",
                    failure_kind=self._invalid_payload_failure_kind,
                )
                return None
        return request

    def _raise_shutdown_errors(self, errors: list[BaseException], message: str) -> None:
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup(message, errors)

    def run(self) -> bool:
        logger.info("%s process starting", self._node_label)
        asyncio.run(self.serve())
        return self._reconnect_requested

    def _get_wake_lock(self) -> Lock:
        lock = getattr(self, "_wake_lock", None)
        if lock is None:
            lock = Lock()
            self._wake_lock = lock
        return lock

    def _signal_wake(self) -> None:
        with self._get_wake_lock():
            self._wake_pending = True
            loop = getattr(self, "_wake_loop", None)
            event = getattr(self, "_wake_event", None)
        if loop is not None and event is not None:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(event.set)

    async def _wait_for_wakeup(self, timeout_s: float = _LOOP_WAIT_S) -> None:
        loop = asyncio.get_running_loop()
        with self._get_wake_lock():
            event = getattr(self, "_wake_event", None)
            if event is None or getattr(self, "_wake_loop", None) is not loop:
                event = asyncio.Event()
                self._wake_loop = loop
                self._wake_event = event
            if getattr(self, "_wake_pending", False):
                self._wake_pending = False
                return
            event.clear()
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout_s)
        except asyncio.TimeoutError:
            pass
        with self._get_wake_lock():
            self._wake_pending = False

    def _connection_lost(self) -> None:
        self._reconnect_requested = True
        self._paused = True
        self.should_stop = True
        self._signal_wake()

    def _on_delivery_fault(self, event: Event) -> None:
        fault = event.data
        if (isinstance(fault, dict) and fault.get("peer") == "engine"
                and fault.get("channel_id") == self.peer_channel.channel_id):
            self._connection_lost()

    def _connect_timeout_s(self) -> float:
        return (
            _EXTERNAL_CONNECT_TIMEOUT_S
            if getattr(self, "_external_node", False)
            else _MANAGED_CONNECT_TIMEOUT_S
        )

    def _report_startup_failed(self, stage: str, error: BaseException) -> None:
        reporter = getattr(self, "_startup_reporter", None)
        if reporter is not None:
            reporter.failed(stage, error)

    def _report_startup_ready(self) -> None:
        reporter = getattr(self, "_startup_reporter", None)
        if reporter is not None:
            reporter.ready(execution=execution_receipt(
                self._runtime_snapshot, self._role, self._runtime_snapshot["CONFIG.operation_id"],
            ))

    def _stop_requested(self) -> bool:
        if self.should_stop:
            return True
        stop_event = getattr(self, "_stop_event", None)
        return stop_event is not None and stop_event.is_set()

    async def stop(self) -> None:
        logger.info("%s stopping", self._node_label)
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
                    f"{self._node_label} cleanup also failed during cancellation", errors,
                )
            raise cancellation
        if errors:
            raise ExceptionGroup(f"{self._node_label} IPC cleanup failed", errors)

    def _close_event_queue(self) -> None:
        if getattr(self, "_event_queue_closed", False):
            return
        event_queue = getattr(self, "_event_queue", None)
        if event_queue is not None:
            errors = []
            cancel_join = getattr(event_queue, "cancel_join_thread", None)
            if callable(cancel_join):
                try:
                    cancel_join()
                except Exception as exc:
                    errors.append(exc)
            close = getattr(event_queue, "close", None)
            if callable(close):
                try:
                    close()
                except Exception as exc:
                    errors.append(exc)
            if errors:
                raise ExceptionGroup(f"{self._node_label} event queue cleanup failed", errors)
        self._event_queue_closed = True
