"""Exclude overlapping module transitions from complete user operations."""
import asyncio
from contextlib import asynccontextmanager, contextmanager, nullcontext, suppress
from contextvars import ContextVar
from functools import wraps
from inspect import iscoroutinefunction
from threading import Condition, RLock, get_ident

from omnibci.application.configuration.definitions import ENGINE_MODULES, MODULES
from omnibci.application.configuration.errors import ProfileRevisionConflict


class AsyncSyncRLock:
    """Re-entrant lock shared across sync threads and async coroutines without holding a thread lock across await."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._condition = Condition(self._lock)
        self._owner: tuple[str, object] | None = None
        self._depth = 0
        self._waiters: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()

    @staticmethod
    def _current_owner() -> tuple[str, object]:
        try:
            task = asyncio.current_task()
        except RuntimeError:
            task = None
        return ("task", task) if task is not None else ("thread", get_ident())

    def _wake_waiters_locked(self) -> None:
        self._condition.notify_all()
        for loop, event in tuple(self._waiters):
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(event.set)

    def acquire(self, *, owner=None) -> None:
        owner = self._current_owner() if owner is None else owner
        with self._condition:
            while self._owner is not None and self._owner != owner:
                self._condition.wait()
            self._owner = owner
            self._depth += 1

    def release(self, *, owner=None) -> None:
        owner = self._current_owner() if owner is None else owner
        with self._condition:
            if self._owner != owner or self._depth <= 0:
                raise RuntimeError("Cannot release un-acquired lock")
            self._depth -= 1
            if self._depth == 0:
                self._owner = None
                self._wake_waiters_locked()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()

    async def acquire_async(self, *, owner=None):
        owner = self._current_owner() if owner is None else owner
        waiter: tuple[asyncio.AbstractEventLoop, asyncio.Event] | None = None
        try:
            while True:
                with self._lock:
                    if self._owner is None or self._owner == owner:
                        self._owner = owner
                        self._depth += 1
                        return self
                    if waiter is None:
                        waiter = (asyncio.get_running_loop(), asyncio.Event())
                        self._waiters.add(waiter)
                    waiter[1].clear()
                await waiter[1].wait()
        finally:
            if waiter is not None:
                with self._lock:
                    self._waiters.discard(waiter)

    async def __aenter__(self):
        return await self.acquire_async()

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self.release()


class RuntimeAdmission:
    """Reserve scopes under a short lock; never hold a thread lock across await."""

    def __init__(self):
        self._lock = RLock()
        self._condition = Condition(self._lock)
        self._owners = {}
        self._stopping = {}
        self._quarantine = {}
        self._waiters = set()
        self._state_listeners = []
        self._owner = ContextVar(f"runtime_owner_{id(self)}", default=None)

    def add_state_listener(self, callback) -> None:
        """Register a non-blocking callback invoked when quarantine/recovery state changes."""
        with self._lock:
            if callback not in self._state_listeners:
                self._state_listeners.append(callback)

    def _notify_state_changed(self) -> None:
        with self._lock:
            listeners = tuple(self._state_listeners)
        for listener in listeners:
            try:
                listener()
            except Exception:
                pass

    def _scopes(self, scopes):
        if scopes is None:
            owner = self._owners.get(self._owner.get())
            return owner[0] if owner is not None else frozenset(MODULES)
        scopes = {scopes} if isinstance(scopes, str) else set(scopes)
        if "all" in scopes:
            return frozenset(MODULES)
        if "engine" in scopes:
            scopes = (scopes - {"engine"}) | set(ENGINE_MODULES)
        if scopes - set(MODULES):
            raise ValueError("Unsupported runtime scope")
        return frozenset(scopes)

    def _nested(self, scopes, *, transition=False):
        owner = self._owners.get(self._owner.get())
        if owner is None:
            return False
        if not scopes <= owner[0] or transition and owner[1] != "transition":
            raise ProfileRevisionConflict("Nested operation exceeds its reserved runtime scope")
        return True

    def _check(self, scopes, *, transition, recovery=False):
        if any(scopes & held for held in self._stopping.values()):
            raise ProfileRevisionConflict("Module stop is in progress; retry after it completes")
        if any(scopes & held and (transition or kind == "transition")
               for held, kind in self._owners.values()):
            raise ProfileRevisionConflict("Another operation owns the requested runtime modules")
        if not recovery and self.requires_recovery(scopes):
            raise ProfileRevisionConflict("Runtime module requires recovery; stop it before resuming commands")

    def reserve_command(self, scopes=None, *, recovery=False):
        """Reserve a command scope before launching a service-owned task."""
        with self._lock:
            scopes = self._scopes(scopes)
            if self._nested(scopes):
                return None
            self._check(scopes, transition=False, recovery=recovery)
            owner = object()
            self._owners[owner] = scopes, "command"
            return owner

    @contextmanager
    def command(self, scopes=None, *, reservation=None, recovery=False):
        with self._lock:
            scopes = self._scopes(scopes)
            nested = reservation is None and self._nested(scopes)
            if not nested:
                if reservation is None:
                    self._check(scopes, transition=False, recovery=recovery)
                    reservation = object()
                    self._owners[reservation] = scopes, "command"
                elif self._owners.get(reservation) != (scopes, "command"):
                    raise RuntimeError("Runtime reservation does not own the requested modules")
        if nested:
            yield
            return
        context = self._owner.set(reservation)
        try:
            yield
        finally:
            self._owner.reset(context)
            self.release_reservation(reservation)

    def reserve_transition(self, scopes=None, *, recovery=False):
        """Reserve before publishing queued work so Stop cannot pass it."""
        with self._lock:
            scopes = self._scopes(scopes)
            self._check(scopes, transition=True, recovery=recovery)
            owner = object()
            self._owners[owner] = scopes, "transition"
            return owner

    def release_reservation(self, owner):
        with self._condition:
            self._owners.pop(owner, None)
            self._condition.notify_all()
            for loop, event in tuple(self._waiters):
                loop.call_soon_threadsafe(event.set)

    @contextmanager
    def transition(self, scopes=None, *, reservation=None, recovery=False):
        with self._lock:
            scopes = self._scopes(scopes)
            nested = reservation is None and self._nested(scopes, transition=True)
            if not nested:
                if reservation is None:
                    reservation = self.reserve_transition(scopes, recovery=recovery)
                elif self._owners.get(reservation) != (scopes, "transition"):
                    raise RuntimeError("Runtime reservation does not own the requested modules")
        if nested:
            yield
            return
        context = self._owner.set(reservation)
        try:
            yield
        except BaseException as exc:
            if getattr(exc, "recovery_required", False):
                self.quarantine(str(exc), scopes)
            raise
        finally:
            self._owner.reset(context)
            self.release_reservation(reservation)

    def _begin_stop(self, scopes):
        with self._lock:
            scopes = self._scopes(scopes)
            if self._nested(scopes):
                return scopes, None
            stopping = object()
            self._stopping[stopping] = scopes
            return scopes, stopping

    def _reserve_stopped(self, scopes):
        if any(scopes & held for held, _ in self._owners.values()):
            return None
        reservation = object()
        self._owners[reservation] = scopes, "transition"
        return reservation

    @contextmanager
    def stop_transition_sync(self, scopes=None):
        """Worker-thread Stop waits without holding the runtime state lock."""
        scopes, stopping = self._begin_stop(scopes)
        if stopping is None:
            yield
            return
        reservation = None
        try:
            with self._condition:
                while reservation is None:
                    reservation = self._reserve_stopped(scopes)
                    if reservation is None:
                        self._condition.wait()
            with self.transition(scopes, reservation=reservation, recovery=True):
                yield
        finally:
            with self._lock:
                self._stopping.pop(stopping, None)
            if reservation is not None:
                self.release_reservation(reservation)

    @asynccontextmanager
    async def stop_transition(self, scopes=None):
        """Close admission, let existing owners settle, then stop exclusively."""
        scopes, stopping = self._begin_stop(scopes)
        if stopping is None:
            yield
            return
        waiter = (asyncio.get_running_loop(), asyncio.Event())
        reservation = None
        with self._lock:
            self._waiters.add(waiter)
        try:
            while True:
                with self._lock:
                    reservation = self._reserve_stopped(scopes)
                    if reservation is not None:
                        break
                    waiter[1].clear()
                await waiter[1].wait()
            with self.transition(scopes, reservation=reservation, recovery=True):
                yield
        finally:
            with self._lock:
                self._waiters.discard(waiter)
                self._stopping.pop(stopping, None)
            if reservation is not None:
                self.release_reservation(reservation)

    @property
    def is_transition_owner(self):
        with self._lock:
            owner = self._owners.get(self._owner.get())
            return owner is not None and owner[1] == "transition"

    def owns(self, scopes):
        with self._lock:
            owner = self._owners.get(self._owner.get())
            return owner is not None and self._scopes(scopes) <= owner[0]

    @property
    def recovery_required(self) -> bool:
        with self._lock:
            return bool(self._quarantine)

    @property
    def recovery_status(self):
        with self._lock:
            return dict(self._quarantine)

    def requires_recovery(self, scopes):
        with self._lock:
            scopes = self._scopes(scopes)
            return bool(scopes and (scopes & self._quarantine.keys() or
                                    "engine" in self._quarantine and scopes.intersection(ENGINE_MODULES)))

    def quarantine(self, reason: str, scopes=None):
        with self._lock:
            previous = dict(self._quarantine)
            if scopes == "engine" or scopes is None or self._scopes(scopes) == frozenset(ENGINE_MODULES):
                self._quarantine["engine"] = reason
            else:
                self._quarantine.update({module: reason for module in self._scopes(scopes)})
            changed = self._quarantine != previous
        if changed:
            self._notify_state_changed()

    def clear_quarantine(self, scopes=None):
        with self._lock:
            previous = dict(self._quarantine)
            if scopes == "engine":
                self._quarantine.pop("engine", None)
            elif scopes is None or scopes == "all":
                self._quarantine.clear()
            else:
                for module in self._scopes(scopes):
                    self._quarantine.pop(module, None)
            changed = self._quarantine != previous
        if changed:
            self._notify_state_changed()


def admitted(method=None, *, scopes=None, recovery=False):
    """An application command owns its modules until dependent commands finish."""
    if method is None:
        return lambda function: admitted(function, scopes=scopes, recovery=recovery)

    def guard(service, args, kwargs):
        admission = getattr(service, "_admission", None)
        selected = scopes(service, *args, **kwargs) if callable(scopes) else scopes
        return admission.command(selected, recovery=recovery) if admission is not None else nullcontext()

    if iscoroutinefunction(method):
        @wraps(method)
        async def asynchronous(self, *args, **kwargs):
            with guard(self, args, kwargs):
                return await method(self, *args, **kwargs)
        return asynchronous

    @wraps(method)
    def synchronous(self, *args, **kwargs):
        with guard(self, args, kwargs):
            return method(self, *args, **kwargs)
    return synchronous
