"""Shared single-process IPC host plumbing for Stimulation and Actuation output nodes."""
from __future__ import annotations

import asyncio
from contextlib import suppress
from copy import deepcopy
import logging
from queue import Queue
from threading import Lock
from typing import Any, Callable

from omnibci.application.configuration.definitions import MODULE_SETTING_DEFAULTS
from omnibci.infrastructure.ipc.event_bus import EventBus
from omnibci.infrastructure.ipc.peer_channel import PeerChannel
from omnibci.infrastructure.plugin_management.preparation import execution_receipt
from omnibci.infrastructure.process_lifecycle import StartupReporter
from omnibci.shared.events import Event

logger = logging.getLogger(__name__)

_MANAGED_CONNECT_TIMEOUT_S = 5.0
_EXTERNAL_CONNECT_TIMEOUT_S = 10.0
_LOOP_WAIT_S = 0.2


class OutputNodeHost:
    """Common startup, in-process EventBus, PeerChannel, wakeup, and shutdown plumbing."""

    _role: str = ""
    _node_label: str = "OutputNode"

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
        self._event_queue = Queue()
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
