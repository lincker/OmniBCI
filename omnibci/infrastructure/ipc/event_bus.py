#!/usr/bin/env python
# -*- coding: utf-8 -*-
# @Author   : lincker <haolin.d.wu@gmail.com>
# @Date     : 2025-04-21 10:16
import asyncio
from contextlib import suppress
from copy import deepcopy
import inspect
import logging
import queue
import threading
from typing import Any, Optional
from omnibci.shared.events import EventType, Event

logger = logging.getLogger(__name__)


def _is_mutable_payload(value) -> bool:
    """Return True for mutable container payloads that need in-process value isolation."""
    return isinstance(value, (dict, list, set, bytearray))


class EventBus:
    # Bug 1 fixed: removed mutable default argument `event_queue=asyncio.Queue()`.
    # A default asyncio.Queue() is created once at class definition time and
    # shared by every instance, causing all EventBus objects to read from and
    # write to the same queue.  Default is now None; callers must call
    # set_event_queue() or pass a queue explicitly.
    def __init__(self, event_queue=None):
        self._active = False
        self._event_handlers = {}
        self._event_queue: Any = event_queue
        # Strong reference to the consumer task — asyncio only keeps weak
        # references to tasks, so without this the processing loop could be
        # garbage-collected mid-run (same fix as ListenTransport._serve_task).
        self._process_task: Optional[asyncio.Task] = None
        # Lifecycle operations may be issued concurrently (for example an API
        # shutdown racing a subsystem failure).  Create the lock lazily so a bus
        # can be constructed outside an event loop and so child-process pickle
        # state contains no loop-bound synchronization primitive.
        self._lifecycle_lock: Optional[asyncio.Lock] = None
        self._wake_lock: Optional[threading.Lock] = None
        self._wake_loop: Optional[asyncio.AbstractEventLoop] = None
        self._wake_event: Optional[asyncio.Event] = None
        self._wake_pending = False

    def set_event_queue(self, queue) -> None:
        self._event_queue = queue

    def __getstate__(self):
        """
        Strip process-local state when crossing a process boundary (spawn
        platforms — macOS/Windows — pickle the whole worker object on start).

        Handlers are bound methods reaching into repositories (threading.Lock),
        asyncio loops and websockets: none of it picklable, none of it
        meaningful in the child. The child only needs the mp.Queue to
        put_event(); the parent keeps the one bus instance that dispatches to
        handlers. Without this, SignalProcessingWorker.start() dies with
        "TypeError: cannot pickle '_thread.lock' object" on macOS.
        """
        state = self.__dict__.copy()
        state['_event_handlers'] = {}
        state['_process_task'] = None
        state['_lifecycle_lock'] = None
        state['_wake_lock'] = None
        state['_wake_loop'] = None
        state['_wake_event'] = None
        state['_wake_pending'] = False
        state['_active'] = False
        return state

    def _get_lifecycle_lock(self) -> asyncio.Lock:
        lock = self._lifecycle_lock
        if lock is None:
            lock = asyncio.Lock()
            self._lifecycle_lock = lock
        return lock

    def _get_wake_lock(self) -> threading.Lock:
        lock = getattr(self, '_wake_lock', None)
        if lock is None:
            lock = threading.Lock()
            self._wake_lock = lock
        return lock

    def _is_inprocess_queue(self) -> bool:
        return type(self._event_queue) is queue.Queue

    def _signal_wake(self) -> None:
        with self._get_wake_lock():
            self._wake_pending = True
            loop = getattr(self, '_wake_loop', None)
            event = getattr(self, '_wake_event', None)
        if loop is not None and event is not None:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(event.set)

    #: Blocking wait window (seconds) for queue reads. After stop(), the
    #: consumer loop exits within at most one window, while incoming events
    #: wake the loop immediately without fixed-interval polling delay.
    _GET_TIMEOUT_S = 0.2

    def _get_blocking(self) -> "Event | None":
        """Read one event in an executor thread; return None if the window expires."""
        if self._event_queue is None:
            return None
        try:
            return self._event_queue.get(timeout=self._GET_TIMEOUT_S)
        except queue.Empty:
            return None

    async def _next_event(self, loop: asyncio.AbstractEventLoop, wake: asyncio.Event) -> "Event | None":
        if self._is_inprocess_queue():
            try:
                return self._event_queue.get_nowait()
            except queue.Empty:
                pass
            with self._get_wake_lock():
                if self._wake_pending:
                    self._wake_pending = False
                    return None
                wake.clear()
            try:
                await asyncio.wait_for(wake.wait(), timeout=self._GET_TIMEOUT_S)
            except asyncio.TimeoutError:
                pass
            with self._get_wake_lock():
                self._wake_pending = False
            return None
        return await loop.run_in_executor(None, self._get_blocking)

    async def _process_event(self) -> None:
        """Consume events from the queue and dispatch to registered listeners.

        In-process ``queue.Queue`` instances wake directly via an ``asyncio.Event``
        without occupying a thread-pool worker; cross-process ``mp.Queue`` instances
        use blocking ``get(timeout)`` on the executor. Each listener is isolated so
        one handler error or mutable payload edit does not corrupt the rest.
        """
        logger.info('EventBus: processing started')
        loop = asyncio.get_running_loop()
        wake = asyncio.Event()
        with self._get_wake_lock():
            self._wake_loop = loop
            self._wake_event = wake
            self._wake_pending = False
        try:
            while self._active:
                if self._event_queue is None:
                    await asyncio.sleep(0.01)
                    continue

                event: "Event | None" = await self._next_event(loop, wake)
                # stop() can run while waiting for the next event.
                # The returned item has already left the queue, but it must not
                # be dispatched after the bus crossed into the stopped state.
                if not self._active:
                    break
                if event is None:
                    continue
                event_type = event.type
                if event_type in self._event_handlers:
                    handlers = list(self._event_handlers[event_type])
                    isolate_handlers = (
                        len(handlers) > 1
                        and isinstance(self._event_queue, queue.Queue)
                        and _is_mutable_payload(event.data)
                    )
                    # Isolate each handler so one failure never skips the rest.
                    for handler in handlers:
                        # An async handler may yield while another task stops the
                        # bus.  Do not begin any remaining handlers afterwards.
                        if not self._active:
                            break
                        dispatched = Event(event_type, deepcopy(event.data)) if isolate_handlers else event
                        try:
                            if inspect.iscoroutinefunction(handler):
                                await handler(dispatched)
                            else:
                                handler(dispatched)
                        except Exception as exc:
                            logger.error(
                                'EventBus: handler %s raised for event %s: %s',
                                getattr(handler, '__name__', repr(handler)),
                                event_type,
                                exc,
                                exc_info=True,
                            )
                if self._active and self._is_inprocess_queue():
                    # Yield after each in-process event so ready coroutines
                    # (such as PeerChannel's sender task) can drain outbound
                    # frames instead of starving under bursty sync handlers.
                    await asyncio.sleep(0)
        finally:
            with self._get_wake_lock():
                self._wake_loop = None
                self._wake_event = None
                self._wake_pending = False
            logger.info('EventBus: processing stopped')

    def register_event_listener(self, event_type: EventType, handler) -> None:
        if event_type not in self._event_handlers:
            self._event_handlers[event_type] = []
        self._event_handlers[event_type].append(handler)

    def unregister_event_listener(self, event_type: EventType, handler) -> None:
        if event_type not in self._event_handlers:
            return
        try:
            self._event_handlers[event_type].remove(handler)
        except ValueError:
            pass  # handler was already removed; ignore

    async def start(self) -> None:
        """Start exactly one event consumer.

        Concurrent and repeated calls are idempotent.  A restart is permitted
        only after the previous consumer has fully exited (``stop`` serializes
        that transition with the same lifecycle lock).
        """
        async with self._get_lifecycle_lock():
            task = self._process_task
            if task is not None and not task.done():
                return
            if task is not None:
                # Retrieve a previous task's exception before replacing the
                # handle; unexpected consumer failures should not become
                # "Task exception was never retrieved" warnings.
                try:
                    task.result()
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    logger.warning(
                        "EventBus: previous consumer exited with error: %s", exc,
                        exc_info=True,
                    )
            self._active = True
            self._process_task = asyncio.create_task(self._process_event())

    async def stop(self) -> None:
        """Stop the consumer and wait until it has fully exited.

        The injected queue is deliberately left open: EventBus consumes it but
        does not own it.  Repeated/concurrent calls are safe, and keeping the
        task reference until after ``await`` prevents a racing ``start`` from
        creating a second consumer.
        """
        async with self._get_lifecycle_lock():
            self._active = False
            self._signal_wake()
            task = self._process_task
            if task is None:
                return
            if task is asyncio.current_task():
                # A handler cannot await its own consumer task.  The active flag
                # still makes the loop exit immediately after the handler.
                return
            try:
                # Shield the consumer so cancellation of the caller cannot leave
                # its blocking queue get alive while releasing the lifecycle lock
                # to a racing start().
                await asyncio.shield(task)
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    # Finish closing the unique consumer before propagating the
                    # caller's cancellation and releasing the lifecycle lock.
                    await task
                    raise
                # Otherwise the consumer itself was cancelled externally and is
                # already finished, which is a valid stopped state.
            finally:
                if self._process_task is task:
                    self._process_task = None

    def put_event(self, event: Event | None) -> None:
        if self._event_queue is None:
            logger.warning('EventBus.put_event called before queue is set; event dropped: %s', event)
            return
        if event is not None and isinstance(self._event_queue, queue.Queue) and _is_mutable_payload(event.data):
            event = Event(event.type, deepcopy(event.data))
        self._event_queue.put_nowait(event)
        if self._is_inprocess_queue():
            self._signal_wake()
