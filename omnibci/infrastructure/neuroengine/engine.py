"""Thin NeuroEngine coordinator composing WorkerSupervisor and CommandRouter."""

import asyncio
import logging
import multiprocessing as mp
import threading
from contextlib import AsyncExitStack
from copy import deepcopy
from typing import Any

from omnibci.infrastructure.acquisition.logging import AcquisitionLogListener
from omnibci.infrastructure.acquisition.preview_cache import PreviewCache
from omnibci.infrastructure.acquisition.worker import AcquisitionWorker
from omnibci.infrastructure.ipc.data_manager import DataManager
from omnibci.infrastructure.ipc.event_bus import EventBus
from omnibci.infrastructure.neuroengine.command_router import CommandRouter
from omnibci.infrastructure.neuroengine.worker_supervisor import WorkerSupervisor
from omnibci.infrastructure.process_lifecycle import StartupChannel
from omnibci.infrastructure.signal_processing.worker import SignalProcessingWorker
from omnibci.shared.events import Event

logger = logging.getLogger(__name__)


class NeuroEngine:
    """
    Owns the event loop thread, EventBus, preview/log listeners, owned IPC queues,
    and transactional foundation start/stop, delegating worker lifecycles to
    ``WorkerSupervisor`` and command routing to ``CommandRouter``.
    """

    def __init__(
        self,
        event_bus: EventBus,
        data_manager: DataManager,
        acquisition_worker: AcquisitionWorker | None,
        acquisition_command_queue: mp.Queue,
        signal_processing_worker: SignalProcessingWorker | None,
        processor_command_queue: mp.Queue,
        debug: bool = False,
        owned_ipc_queues: tuple[Any, ...] = (),
        startup_channels: tuple[StartupChannel, ...] = (),
        startup_timeout_s: float = 5.0,
        module_revisions: dict[str, str] | None = None,
        engine_revision: str | None = None,
        generation: str | None = None,
        allow_process_termination: bool = True,
        preview_cache: PreviewCache | None = None,
        acquisition_logs: AcquisitionLogListener | None = None,
        worker_factory=None,
        processing_active=None,
        acquisition_stop_event=None,
        data_queue_size: int = 100,
        record_execution=None,
    ) -> None:
        self.event_bus = event_bus
        self.data_manager = data_manager
        self.preview_cache = preview_cache
        self.acquisition_logs = acquisition_logs
        self.acquisition_command_queue = acquisition_command_queue
        self.processor_command_queue = processor_command_queue
        # Queues constructed by the composition builder but not otherwise
        # exposed as command queues (EventBus input + DataManager buffer).
        self._owned_ipc_queues = tuple(owned_ipc_queues)
        self._engine_revision = engine_revision
        self._generation = generation
        self._debug = debug

        self._workers = WorkerSupervisor(
            event_bus=event_bus,
            data_manager=data_manager,
            acquisition_worker=acquisition_worker,
            acquisition_command_queue=acquisition_command_queue,
            signal_processing_worker=signal_processing_worker,
            processor_command_queue=processor_command_queue,
            startup_channels=startup_channels,
            startup_timeout_s=startup_timeout_s,
            module_revisions=module_revisions,
            engine_revision=engine_revision,
            generation=generation,
            allow_process_termination=allow_process_termination,
            worker_factory=worker_factory,
            processing_active=processing_active,
            acquisition_stop_event=acquisition_stop_event,
            data_queue_size=data_queue_size,
            record_execution=record_execution,
        )
        self._router = CommandRouter(
            event_bus=event_bus,
            acquisition_command_queue=acquisition_command_queue,
            processor_command_queue=processor_command_queue,
            is_module_running=self._workers.is_module_running,
            identity_provider=lambda: (
                self._generation,
                self._engine_revision,
                self._workers.module_revisions,
            ),
        )

        # The public stop flag wakes the engine loop across thread boundaries.
        self._should_stop = False
        self._stop_event: "asyncio.Event | None" = None
        self._loop: "asyncio.AbstractEventLoop | None" = None
        self._startup_complete = threading.Event()
        self._startup_error: BaseException | None = None

        self._event_bus_started = False
        self._started = False
        self._queues_closed = False
        self._shutdown_complete = False

    # ------------------------------------------------------------------
    # Delegating worker/router properties (preserve existing seams)
    # ------------------------------------------------------------------

    @property
    def acquisition_worker(self):
        return self._workers.acquisition_worker

    @acquisition_worker.setter
    def acquisition_worker(self, value) -> None:
        self._workers.acquisition_worker = value

    @property
    def signal_processing_worker(self):
        return self._workers.signal_processing_worker

    @signal_processing_worker.setter
    def signal_processing_worker(self, value) -> None:
        self._workers.signal_processing_worker = value

    @property
    def _acquisition_started(self) -> bool:
        return self._workers.acquisition_started

    @_acquisition_started.setter
    def _acquisition_started(self, value: bool) -> None:
        self._workers.acquisition_started = bool(value)

    @property
    def _processor_started(self) -> bool:
        return self._workers.processor_started

    @_processor_started.setter
    def _processor_started(self, value: bool) -> None:
        self._workers.processor_started = bool(value)

    @property
    def _ready_modules(self) -> set[str]:
        return self._workers.ready_modules

    @property
    def _startup_channels(self) -> tuple[StartupChannel, ...]:
        return self._workers.startup_channels

    @_startup_channels.setter
    def _startup_channels(self, value: tuple[StartupChannel, ...]) -> None:
        self._workers.startup_channels = tuple(value)
        self._workers.startup_channels_closed = not self._workers.startup_channels

    @property
    def _startup_channels_closed(self) -> bool:
        return self._workers.startup_channels_closed

    @property
    def _module_locks(self) -> dict[str, asyncio.Lock]:
        return self._workers.module_locks

    @property
    def _module_revisions(self) -> dict[str, str] | None:
        return self._workers.module_revisions

    @_module_revisions.setter
    def _module_revisions(self, value: dict[str, str] | None) -> None:
        self._workers.module_revisions = value

    @property
    def _worker_factory(self):
        return self._workers.worker_factory

    @property
    def _allow_process_termination(self) -> bool:
        return self._workers.allow_process_termination

    @property
    def _processing_active(self):
        return self._workers._processing_active

    @property
    def _acquisition_stop_event(self):
        return self._workers._acquisition_stop_event

    @property
    def processing_queue_dirty(self) -> bool:
        return self._workers.processing_queue_dirty

    @property
    def _processing_queue_dirty(self) -> bool:
        return self._workers.processing_queue_dirty

    @_processing_queue_dirty.setter
    def _processing_queue_dirty(self, value: bool) -> None:
        self._workers.processing_queue_dirty = bool(value)

    def set_module_exit_listener(self, callback) -> None:
        """Register a non-blocking callback invoked when a managed worker exits unexpectedly."""
        self._workers.set_exit_listener(callback)

    # ------------------------------------------------------------------
    # Stop flag
    # ------------------------------------------------------------------

    @property
    def should_stop(self) -> bool:
        return self._should_stop

    @should_stop.setter
    def should_stop(self, value: bool) -> None:
        """Set the stop flag and wake the engine loop from any thread."""
        self._should_stop = bool(value)
        if value and self._loop is not None and self._stop_event is not None:
            try:
                self._loop.call_soon_threadsafe(self._stop_event.set)
            except RuntimeError:
                pass

    # ------------------------------------------------------------------
    # Public lifecycle
    # ------------------------------------------------------------------

    def subscribe(self, event_type, handler) -> None:
        self.event_bus.register_event_listener(event_type, handler)

    def dispatch(self, event: Event) -> None:
        self.event_bus.put_event(event)

    def request_stop(self) -> None:
        self.should_stop = True

    def run(self) -> None:
        """Blocking entry point — call from a dedicated thread."""
        try:
            asyncio.run(self.serve(), debug=self._debug)
        except BaseException as exc:
            if not self._startup_complete.is_set():
                self._startup_error = exc
                self._startup_complete.set()
            raise

    def wait_until_started(self, timeout: float | None = None) -> None:
        """Block the caller until async startup either succeeds or fails."""
        if not self._startup_complete.wait(timeout):
            raise TimeoutError("NeuroEngine startup timed out")
        if self._startup_error is not None:
            raise RuntimeError("NeuroEngine startup failed") from self._startup_error

    @property
    def shutdown_complete(self) -> bool:
        """Whether this single-use graph released every resource it owns."""
        return self._shutdown_complete

    async def serve(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._stop_event = asyncio.Event()
        try:
            await self._start()
            self._startup_complete.set()
            await self._main_loop()
        finally:
            await self._stop()

    # ------------------------------------------------------------------
    # Internal lifecycle steps
    # ------------------------------------------------------------------

    async def _start(self) -> None:
        if self._started:
            return
        if (
            self._workers.any_started
            or self._event_bus_started
            or (self.preview_cache is not None and not self.preview_cache.stopped)
            or (self.acquisition_logs is not None and not self.acquisition_logs.stopped)
        ):
            raise RuntimeError("NeuroEngine is in a partial lifecycle state")
        if self._shutdown_complete:
            raise RuntimeError("A stopped NeuroEngine graph cannot be restarted")

        try:
            self._loop = asyncio.get_running_loop()
            self._register_event_listeners()
            if self.acquisition_logs is not None:
                self.acquisition_logs.start()
            if self.preview_cache is not None:
                await self.preview_cache.start()
            self._event_bus_started = True
            await self.event_bus.start()
            self._started = True
        except BaseException:
            logger.exception("NeuroEngine startup failed; rolling back")
            try:
                await self._shutdown_resources()
            except Exception:
                logger.exception("NeuroEngine startup rollback was incomplete")
            raise
        logger.info("NeuroEngine started")

    def is_module_running(self, module: str) -> bool:
        return self._workers.is_module_running(module)

    async def start_module(self, module: str, snapshot: dict) -> None:
        await self._on_engine_loop(
            self._workers.change_module(
                module,
                deepcopy(snapshot),
                engine_started=lambda: self._started,
            )
        )

    async def stop_module(self, module: str) -> None:
        await self._on_engine_loop(
            self._workers.change_module(
                module,
                None,
                engine_started=lambda: self._started,
            )
        )

    async def drain_abandoned_processing_queue(self, timeout_s: float = 3.0) -> bool:
        """Confirm an empty FIFO boundary on the shared data queue after consumer exit."""
        return await self._on_engine_loop(self._drain_abandoned_processing_queue(timeout_s))

    async def _drain_abandoned_processing_queue(self, timeout_s: float) -> bool:
        return await self._workers.drain_abandoned_processing_queue(timeout_s)

    async def _on_engine_loop(self, operation):
        if self._loop is None or not self._loop.is_running():
            operation.close()
            raise RuntimeError("NeuroEngine loop is unavailable")
        if asyncio.get_running_loop() is self._loop:
            return await operation
        future = asyncio.run_coroutine_threadsafe(operation, self._loop)
        return await asyncio.wrap_future(future)

    async def _main_loop(self) -> None:
        # The timeout also bounds detection of a worker that exits after READY.
        while not self.should_stop:
            await self._workers.check_unexpected_exits(
                on_acquisition_exit=lambda: self._router.send_reset_input(
                    generation=self._generation,
                    engine_revision=self._engine_revision,
                    expected_acquisition_revision=(self._workers.module_revisions or {}).get("acquisition"),
                ),
            )
            try:
                assert self._stop_event is not None
                await asyncio.wait_for(self._stop_event.wait(), timeout=0.05)
            except asyncio.TimeoutError:
                continue

    async def _stop(self) -> None:
        if self._shutdown_complete:
            return
        logger.info("NeuroEngine: initiating shutdown")
        await self._shutdown_resources()
        logger.info("NeuroEngine: shutdown complete")

    async def _shutdown_resources(self) -> None:
        self._started = False
        async with AsyncExitStack() as locks:
            for lock in self._workers.module_locks.values():
                await locks.enter_async_context(lock)
            await self._release_resources()

    def _close_owned_queues_if_ready(self) -> list[Exception]:
        workers_stopped = not self._workers.any_started
        preview_stopped = self.preview_cache is None or self.preview_cache.stopped
        logs_stopped = self.acquisition_logs is None or self.acquisition_logs.stopped
        errors: list[Exception] = []
        if (
            workers_stopped
            and preview_stopped
            and logs_stopped
            and not self._event_bus_started
            and not self._queues_closed
        ):
            queue_errors: list[Exception] = []
            for queue in (
                self.processor_command_queue,
                self.acquisition_command_queue,
                *self._owned_ipc_queues,
            ):
                try:
                    self._close_queue(queue)
                except Exception as exc:
                    queue_errors.append(exc)
                    logger.exception("Error closing an engine-owned IPC queue")
            if queue_errors:
                errors.extend(queue_errors)
            else:
                self._queues_closed = True
        self._shutdown_complete = (
            workers_stopped
            and not self._event_bus_started
            and self._queues_closed
            and self._workers.startup_channels_closed
            and preview_stopped
            and logs_stopped
        )
        return errors

    async def _release_resources(self) -> None:
        """Release every resource owned by this engine graph, best-effort."""
        self._started = False
        errors = await self._workers.stop_all_workers()

        if self.acquisition_logs is not None and not self._workers.acquisition_started:
            try:
                if not await asyncio.to_thread(self.acquisition_logs.stop):
                    raise RuntimeError("Acquisition log consumer did not stop")
            except Exception as exc:
                errors.append(exc)
                logger.exception("Error stopping acquisition log consumer")

        if self.preview_cache is not None:
            try:
                await self.preview_cache.stop()
            except Exception as exc:
                errors.append(exc)
                logger.exception("Error stopping acquisition preview consumer")

        if self._event_bus_started:
            try:
                await self.event_bus.stop()
            except Exception as exc:
                errors.append(exc)
                logger.exception("Error stopping EventBus")
            else:
                self._event_bus_started = False

        # A still-live worker owns its queue endpoints; retain handles until
        # all workers, log/preview consumers, and EventBus are confirmed stopped.
        errors.extend(self._close_owned_queues_if_ready())
        if errors:
            raise ExceptionGroup("NeuroEngine shutdown failed", errors)

    def reconcile_shutdown(self) -> bool:
        """Retry synchronous cleanup off the retired Engine loop after an earlier timeout."""
        if self._shutdown_complete:
            return True
        errors = self._workers.reconcile_workers()
        if (
            self.acquisition_logs is not None
            and not self._workers.acquisition_started
            and not self.acquisition_logs.stopped
        ):
            try:
                if not self.acquisition_logs.stop():
                    raise RuntimeError("Acquisition log consumer did not stop")
            except Exception as exc:
                errors.append(exc)
                logger.exception("Error reconciling acquisition log consumer")
        errors.extend(self._close_owned_queues_if_ready())
        if errors:
            raise ExceptionGroup("NeuroEngine shutdown reconciliation failed", errors)
        return self._shutdown_complete

    # ------------------------------------------------------------------
    # Event routing & preview helpers
    # ------------------------------------------------------------------

    def read_acquisition_preview(self, capture_id: str | None, sequence_id: int | None = None) -> dict:
        if self.preview_cache is None:
            raise RuntimeError("Acquisition preview is unavailable")
        return self.preview_cache.read(capture_id, sequence_id)

    def _command_routes(self) -> dict:
        return self._router.routes()

    def _on_processing_input_fault(self, event):
        self._router.on_processing_input_fault(event)

    def _register_event_listeners(self) -> None:
        self._router.register_listeners()

    @staticmethod
    def _make_command_router(queue: mp.Queue, command, *, event_bus: EventBus, is_running=None):
        return CommandRouter.make_route(queue, command, event_bus=event_bus, is_running=is_running)

    @staticmethod
    def _join_process(process: mp.Process, name: str, timeout: int = 3,
                      *, allow_process_termination: bool = True) -> None:
        WorkerSupervisor.join_process(
            process, name, timeout=timeout, allow_process_termination=allow_process_termination,
        )

    @staticmethod
    def _close_queue(queue: mp.Queue) -> None:
        """Close a queue without waiting forever for discarded backlog."""
        errors = []
        cancel_join = getattr(queue, "cancel_join_thread", None)
        if callable(cancel_join):
            try:
                cancel_join()
            except Exception as exc:
                errors.append(exc)
        try:
            queue.close()
        except Exception as exc:
            errors.append(exc)
        if errors:
            raise ExceptionGroup("IPC queue cleanup failed", errors)
