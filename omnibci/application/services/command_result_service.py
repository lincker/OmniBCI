"""Correlated command execution results for synchronous and async control use cases.

Async control handlers await ``CommandResultBroker.request_async()`` directly on
the event loop without consuming worker threads, while legacy/synchronous callers
continue to use ``request()``.  ``CommandResultBroker`` owns that thread-safe
rendezvous:

    caller -> Event(CommandRequest) -> worker
    caller <- Event(CommandResult)  <- worker

The EventBus callback never blocks; it only stores the result and signals the
waiting caller immediately.  Late results are ignored after the timeout removes
the waiter.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
import inspect
import logging
from omnibci.application.runtime_admission import admitted
from omnibci.application.command_contracts import CommandContract, command_contract
import threading
import time
import uuid
from dataclasses import dataclass, replace
from typing import Protocol

from omnibci.application.events import (
    CommandFailureKind,
    CommandRequest,
    CommandResult,
)
from omnibci.application.ports.ipc_port import CommandDispatcherPort
from omnibci.shared.events import Event, EventType

logger = logging.getLogger(__name__)
_STATE_POLL_S = 0.1


class CommandExecutor(Protocol):
    """Application port for commands that require a terminal worker result."""

    def request(
        self,
        event_type: EventType,
        payload=None,
        *,
        timeout_s: float | None = None,
    ) -> CommandResult: ...

    async def request_async(
        self,
        event_type: EventType,
        payload=None,
        *,
        timeout_s: float | None = None,
    ) -> CommandResult: ...


async def request_command_async(executor, event_type: EventType, *args, **kwargs) -> CommandResult:
    """Await ``request_async`` when available, falling back to sync ``request`` for sync-only doubles."""
    if "request" in getattr(executor, "__dict__", ()):
        request_fn = executor.request
        if inspect.iscoroutinefunction(request_fn):
            return await request_fn(event_type, *args, **kwargs)
        return await asyncio.to_thread(request_fn, event_type, *args, **kwargs)
    method = getattr(executor, "request_async", None)
    if inspect.iscoroutinefunction(method):
        return await method(event_type, *args, **kwargs)
    return await asyncio.to_thread(executor.request, event_type, *args, **kwargs)


async def call_service_async(obj, async_name: str, sync_name: str, *args, **kwargs):
    """Invoke a native async service method while respecting sync-method test patches and doubles."""
    if sync_name in getattr(obj, "__dict__", ()):
        fn = getattr(obj, sync_name)
        if inspect.iscoroutinefunction(fn):
            return await fn(*args, **kwargs)
        return await asyncio.to_thread(fn, *args, **kwargs)
    async_fn = getattr(obj, async_name, None)
    if inspect.iscoroutinefunction(async_fn):
        return await async_fn(*args, **kwargs)
    return await asyncio.to_thread(getattr(obj, sync_name), *args, **kwargs)


class CommandRejectedError(RuntimeError):
    """The command reached its consumer but was not executed successfully."""

    def __init__(self, result: CommandResult) -> None:
        self.result = result
        super().__init__(result.message or f"Command {result.command!r} was rejected")


class CommandExecutionError(RuntimeError):
    """The consumer accepted the command but execution failed internally."""

    def __init__(self, result: CommandResult) -> None:
        self.result = result
        super().__init__(
            result.message or f"Command {result.command!r} failed during execution"
        )


class CommandTimeoutError(TimeoutError):
    """No terminal command result arrived before the configured deadline."""

    def __init__(self, command_id: str, command: str, timeout_s: float) -> None:
        self.command_id = command_id
        self.command = command
        self.timeout_s = timeout_s
        super().__init__(
            f"Timed out after {timeout_s:g}s waiting for command {command!r} "
            f"({command_id})"
        )


class CommandDeliveryError(RuntimeError):
    """Local delivery failed; no terminal execution result was received."""

    def __init__(self, command_id: str, command: str, reason: str, *, execution_unknown: bool):
        self.command_id = command_id
        self.command = command
        self.reason = reason
        self.execution_unknown = execution_unknown
        outcome = "execution outcome is unknown" if execution_unknown else "command was not sent"
        super().__init__(f"{reason}; {command}: {outcome}")


@dataclass
class _PendingCommand:
    event_type: EventType
    command: str
    contract: CommandContract
    peer: str | None = None
    done: threading.Event | None = None
    loop: asyncio.AbstractEventLoop | None = None
    async_wake: asyncio.Event | None = None
    result: CommandResult | None = None
    delivery_error: CommandDeliveryError | None = None

    def signal(self) -> None:
        if self.done is not None:
            self.done.set()
        if self.loop is not None and self.async_wake is not None:
            with suppress(RuntimeError):
                self.loop.call_soon_threadsafe(self.async_wake.set)


class CommandResultBroker:
    """Dispatch commands with correlation and wait boundedly for their result."""

    def __init__(self, dispatcher: CommandDispatcherPort, timeout_s: float = 10.0, *, admission=None, dispatcher_name="Engine") -> None:
        if timeout_s <= 0:
            raise ValueError("command timeout must be greater than zero")
        self._dispatcher_name = dispatcher_name
        self._dispatcher = dispatcher
        self._admission = admission
        self._timeout_s = float(timeout_s)
        self._pending: dict[str, _PendingCommand] = {}
        self._lock = threading.Lock()

    def _dispatcher_ready(self) -> bool:
        ready = getattr(self._dispatcher, "is_ready", None)
        if ready is not None:
            return bool(ready)
        return bool(getattr(self._dispatcher, "is_engine_ready", False))

    def _prepare_request(
        self,
        event_type: EventType,
        payload,
        timeout_s: float | None,
        *,
        asynchronous: bool,
    ) -> tuple[str, str, float, _PendingCommand]:
        wait_s = self._timeout_s if timeout_s is None else float(timeout_s)
        if wait_s <= 0:
            raise ValueError("command timeout must be greater than zero")

        contract = command_contract(event_type)
        if contract.parse_result is None:
            raise ValueError("This command uses its own result event")
        payload = contract.parse_payload(payload)
        command_id = str(uuid.uuid4())
        command_name = event_type.name
        peer = next((scope for scope in contract.scopes if scope in {"stimulation", "actuation"}), None)
        pending = (
            _PendingCommand(
                event_type=event_type,
                command=command_name,
                contract=contract,
                peer=peer,
                loop=asyncio.get_running_loop(),
                async_wake=asyncio.Event(),
            )
            if asynchronous
            else _PendingCommand(
                event_type=event_type,
                command=command_name,
                contract=contract,
                peer=peer,
                done=threading.Event(),
            )
        )
        with self._lock:
            self._pending[command_id] = pending

        try:
            self._dispatcher.dispatch(Event(
                event_type,
                CommandRequest(command_id=command_id, payload=payload),
            ))
        except BaseException:
            with self._lock:
                self._pending.pop(command_id, None)
            raise
        return command_id, command_name, wait_s, pending

    def _resolve_outcome(
        self,
        command_id: str,
        command_name: str,
        wait_s: float,
        result: CommandResult | None,
        delivery_error: CommandDeliveryError | None,
        *,
        dispatcher_stopped: bool,
        module_stopped: bool,
    ) -> CommandResult:
        # A result may race the timeout boundary: prefer an already-stored
        # terminal result even when a deadline or worker exit was just observed.
        if result is None and delivery_error is not None:
            raise delivery_error
        if result is None and dispatcher_stopped:
            raise CommandExecutionError(CommandResult(
                command_id=command_id, command=command_name, ok=False,
                message=f"{self._dispatcher_name} stopped before confirming command execution",
                error_code=f"{self._dispatcher_name.upper()}_STOPPED", failure_kind=CommandFailureKind.EXECUTION_FAILED,
            ))
        if result is None and module_stopped:
            raise CommandExecutionError(CommandResult(
                command_id=command_id, command=command_name, ok=False,
                message="Module stopped before confirming command execution",
                error_code="MODULE_STOPPED", failure_kind=CommandFailureKind.EXECUTION_FAILED,
            ))
        if result is None:
            raise CommandTimeoutError(command_id, command_name, wait_s)
        if not result.ok:
            if result.failure_kind is CommandFailureKind.EXECUTION_FAILED:
                raise CommandExecutionError(result)
            raise CommandRejectedError(result)
        return result

    @admitted(scopes=lambda self, event_type, *args, **kwargs: command_contract(event_type).scopes)
    def request(
        self,
        event_type: EventType,
        payload=None,
        *,
        timeout_s: float | None = None,
    ) -> CommandResult:
        """Dispatch one command and return only after a successful worker result.

        Rejections preserve the consumer's error details, execution failures
        remain distinct from state rejection, and missing results time out.
        """
        command_id, command_name, wait_s, pending = self._prepare_request(
            event_type, payload, timeout_s, asynchronous=False,
        )
        deadline = time.monotonic() + wait_s
        dispatcher_stopped = False
        module_stopped = False
        done = pending.done
        assert done is not None
        try:
            while True:
                with self._lock:
                    if pending.result is not None or pending.delivery_error is not None:
                        break
                    done.clear()
                if not self._dispatcher_ready():
                    dispatcher_stopped = True
                    break
                if not self._dispatcher.is_command_ready(event_type):
                    module_stopped = True
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                done.wait(min(remaining, _STATE_POLL_S))
        finally:
            with self._lock:
                self._pending.pop(command_id, None)
                result = pending.result
                delivery_error = pending.delivery_error

        return self._resolve_outcome(
            command_id, command_name, wait_s, result, delivery_error,
            dispatcher_stopped=dispatcher_stopped, module_stopped=module_stopped,
        )

    @admitted(scopes=lambda self, event_type, *args, **kwargs: command_contract(event_type).scopes)
    async def request_async(
        self,
        event_type: EventType,
        payload=None,
        *,
        timeout_s: float | None = None,
    ) -> CommandResult:
        """Dispatch one command and await its terminal result without occupying a worker thread."""
        command_id, command_name, wait_s, pending = self._prepare_request(
            event_type, payload, timeout_s, asynchronous=True,
        )
        deadline = time.monotonic() + wait_s
        dispatcher_stopped = False
        module_stopped = False
        wake = pending.async_wake
        assert wake is not None
        try:
            while True:
                with self._lock:
                    if pending.result is not None or pending.delivery_error is not None:
                        break
                    wake.clear()
                if not self._dispatcher_ready():
                    dispatcher_stopped = True
                    break
                if not self._dispatcher.is_command_ready(event_type):
                    module_stopped = True
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    await asyncio.wait_for(wake.wait(), timeout=min(remaining, _STATE_POLL_S))
                except asyncio.TimeoutError:
                    pass
        finally:
            with self._lock:
                self._pending.pop(command_id, None)
                result = pending.result
                delivery_error = pending.delivery_error

        return self._resolve_outcome(
            command_id, command_name, wait_s, result, delivery_error,
            dispatcher_stopped=dispatcher_stopped, module_stopped=module_stopped,
        )

    def notify_state_changed(self, scope: str | None = None) -> None:
        """Wake waiting callers immediately when the dispatcher or a module stops."""
        with self._lock:
            waiters = [
                pending for pending in self._pending.values()
                if scope is None or pending.contract.owner == scope or pending.peer == scope
            ]
        for pending in waiters:
            pending.signal()

    def on_peer_delivery_fault(self, event: Event) -> None:
        """Release this peer's waiters without fabricating execution receipts."""
        fault = event.data
        if not isinstance(fault, dict) or fault.get("peer") not in {"stimulation", "actuation"}:
            return
        unsent = fault.get("unsent_command_ids", ())
        with self._lock:
            for command_id, pending in self._pending.items():
                if pending.peer != fault["peer"] or pending.result is not None or pending.delivery_error is not None:
                    continue
                pending.delivery_error = CommandDeliveryError(
                    command_id, pending.command, fault["reason"],
                    execution_unknown=command_id not in unsent,
                )
                pending.signal()

    def on_result(self, event: Event) -> None:
        """EventBus callback; safe to invoke from the engine thread."""
        result = CommandResult.from_value(event.data)
        if result is None:
            logger.error(
                "CommandResultBroker received invalid result payload: %r",
                event.data,
            )
            return
        with self._lock:
            pending = self._pending.get(result.command_id)
            if pending is None:
                logger.warning(
                    "Late or unknown command result ignored: id=%s command=%s",
                    result.command_id,
                    result.command,
                )
                return
            if pending.result is not None:
                logger.warning(
                    "Duplicate command result ignored: id=%s command=%s",
                    result.command_id,
                    result.command,
                )
                return
            if result.command != pending.command:
                logger.error(
                    "Command result name mismatch for id=%s: expected=%s actual=%s",
                    result.command_id,
                    pending.command,
                    result.command,
                )
                result = CommandResult(
                    command_id=result.command_id,
                    command=pending.command,
                    ok=False,
                    message=(
                        f"Command result mismatch: expected {pending.command!r}, "
                        f"received {result.command!r}"
                    ),
                    error_code="COMMAND_RESULT_MISMATCH",
                    failure_kind=CommandFailureKind.EXECUTION_FAILED,
                )
            elif result.ok:
                try:
                    result = replace(result, data=pending.contract.parse_result(result.data))
                except (TypeError, ValueError) as exc:
                    result = CommandResult(
                        command_id=result.command_id, command=pending.command, ok=False,
                        message=f"Invalid command result: {exc}", error_code="INVALID_COMMAND_RESULT",
                        failure_kind=CommandFailureKind.EXECUTION_FAILED,
                    )
            pending.result = result
            pending.signal()

    @property
    def pending_count(self) -> int:
        """Diagnostic/test view of currently waiting commands."""
        with self._lock:
            return len(self._pending)
