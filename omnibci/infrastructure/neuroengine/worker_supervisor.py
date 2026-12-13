"""Worker process supervision, startup handshakes, teardown, and FIFO drain for NeuroEngine."""

from __future__ import annotations

import asyncio
import logging
import multiprocessing as mp
import time
from queue import Empty, Full
from typing import Any, Callable
from uuid import uuid4

from omnibci.application.events import AcquisitionSnapshot, StreamBarrier
from omnibci.infrastructure.acquisition.acquisition import AcquisitionCommand
from omnibci.infrastructure.async_lifecycle import await_owned
from omnibci.infrastructure.ipc.data_manager import DataManager
from omnibci.infrastructure.ipc.event_bus import EventBus
from omnibci.infrastructure.process_lifecycle import (
    ChildProcessStartupError,
    StartupChannel,
    wait_for_startup_report,
)
from omnibci.infrastructure.signal_processing.signal_processor import SignalProcessorCommand
from omnibci.shared.events import Event, EventType

logger = logging.getLogger(__name__)

_COMPONENT_TO_MODULE = {
    "Acquisition": "acquisition",
    "Signal Processing": "processing",
}


class WorkerSupervisor:
    """Owns acquisition and processing worker lifecycles, readiness, and cleanup."""

    def __init__(
        self,
        *,
        event_bus: EventBus,
        data_manager: DataManager,
        acquisition_worker: Any,
        acquisition_command_queue: mp.Queue,
        signal_processing_worker: Any,
        processor_command_queue: mp.Queue,
        startup_channels: tuple[StartupChannel, ...] = (),
        startup_timeout_s: float = 5.0,
        module_revisions: dict[str, str] | None = None,
        engine_revision: str | None = None,
        generation: str | None = None,
        allow_process_termination: bool = True,
        worker_factory: Callable[[str, dict[str, Any]], StartupChannel] | None = None,
        processing_active: Any = None,
        acquisition_stop_event: Any = None,
        data_queue_size: int = 100,
        record_execution: Callable[[Any], None] | None = None,
    ) -> None:
        self.event_bus = event_bus
        self.data_manager = data_manager
        self.acquisition_worker = acquisition_worker
        self.acquisition_command_queue = acquisition_command_queue
        self.signal_processing_worker = signal_processing_worker
        self.processor_command_queue = processor_command_queue
        self.worker_factory = worker_factory
        self._processing_active = processing_active
        self._acquisition_stop_event = acquisition_stop_event
        self._data_queue_size = max(1, int(data_queue_size))
        self._record_execution = record_execution
        self.startup_channels = tuple(startup_channels)
        self.startup_channels_closed = not self.startup_channels
        self._startup_timeout_s = startup_timeout_s
        self.module_revisions = dict(module_revisions) if module_revisions is not None else None
        self._engine_revision = engine_revision
        self._generation = generation
        self.allow_process_termination = allow_process_termination

        self.acquisition_started = False
        self.processor_started = False
        self.processing_queue_dirty = False
        self.ready_modules: set[str] = set()
        self.module_locks: dict[str, asyncio.Lock] = {
            module: asyncio.Lock() for module in ("acquisition", "processing")
        }
        self._module_exit_listener: Callable[[str], None] | None = None

    def set_exit_listener(self, callback: Callable[[str], None] | None) -> None:
        """Register a non-blocking callback invoked when a managed worker exits unexpectedly."""
        self._module_exit_listener = callback

    @property
    def any_started(self) -> bool:
        return self.acquisition_started or self.processor_started

    def is_module_running(self, module: str) -> bool:
        if module not in {"acquisition", "processing"}:
            raise ValueError("Unknown worker module")
        worker = self.acquisition_worker if module == "acquisition" else self.signal_processing_worker
        try:
            return module in self.ready_modules and worker is not None and worker.is_alive()
        except ValueError:
            return False

    def _is_started(self, module: str) -> bool:
        return self.acquisition_started if module == "acquisition" else self.processor_started

    def _set_started(self, module: str, value: bool) -> None:
        if module == "acquisition":
            self.acquisition_started = value
        else:
            self.processor_started = value

    def _worker_for(self, module: str) -> Any:
        return self.acquisition_worker if module == "acquisition" else self.signal_processing_worker

    def _set_worker(self, module: str, worker: Any) -> None:
        if module == "acquisition":
            self.acquisition_worker = worker
        else:
            self.signal_processing_worker = worker

    def _queue_for(self, module: str) -> mp.Queue:
        return self.acquisition_command_queue if module == "acquisition" else self.processor_command_queue

    async def change_module(
        self,
        module: str,
        snapshot: dict[str, Any] | None,
        *,
        engine_started: Callable[[], bool],
    ) -> None:
        if module not in self.module_locks:
            raise ValueError("Unknown worker module")
        async with self.module_locks[module]:
            if snapshot is None:
                await self.stop_module_locked(module)
            else:
                await self.start_module_locked(module, snapshot, engine_started=engine_started)

    async def start_module_locked(
        self,
        module: str,
        snapshot: dict[str, Any],
        *,
        engine_started: Callable[[], bool],
    ) -> None:
        if module not in {"acquisition", "processing"}:
            raise ValueError("Unknown worker module")
        if not engine_started():
            raise RuntimeError("Start NeuroEngine before starting a module")
        if (
            snapshot.get("CONFIG.generation") != self._generation
            or snapshot.get("CONFIG.engine_revision") != self._engine_revision
        ):
            raise ValueError("Module belongs to a different Engine generation or configuration")
        if self.is_module_running(module):
            return
        if module == "processing" and self.processing_queue_dirty:
            raise RuntimeError(
                "Processing input queue cleanup was not confirmed; stop and restart the Engine"
            )
        # Retain any previous worker handle and ownership flag until its
        # cleanup succeeds; failing here aborts before spawning a replacement.
        if self._is_started(module):
            await self.stop_module_locked(module)
        if module == "acquisition" and self._acquisition_stop_event is not None:
            self._acquisition_stop_event.clear()
        queue = self._queue_for(module)
        if self.worker_factory is not None:
            self._discard_queued(queue)
            channel = self.worker_factory(module, snapshot)
            self._set_worker(module, channel.process)
            self.startup_channels += (channel,)
            self.startup_channels_closed = False
        worker = self._worker_for(module)
        if worker is None:
            raise RuntimeError(f"{module} worker is unavailable")
        channels = tuple(channel for channel in self.startup_channels if channel.process is worker)
        revisions = snapshot.get("CONFIG.module_revisions")
        if revisions is not None:
            self.module_revisions = {**(self.module_revisions or {}), module: revisions.get(module)}
        try:
            worker.start()
            self._set_started(module, True)
            self._close_parent_startup_sender(worker)
            await self._wait_for_workers(channels)
            if not engine_started():
                raise RuntimeError("NeuroEngine is stopping")
            if not worker.is_alive():
                raise ChildProcessStartupError(f"{module} subprocess exited before becoming ready")
            self.ready_modules.add(module)
        except BaseException:
            try:
                self.close_startup_channels(channels)
            finally:
                await self.stop_module_locked(module)
            raise

    async def stop_module_locked(self, module: str) -> None:
        if module not in {"acquisition", "processing"}:
            raise ValueError("Unknown worker module")
        self.ready_modules.discard(module)
        if module == "processing" and self._processing_active is not None:
            self._processing_active.clear()
        if not self._is_started(module):
            return
        worker = self._worker_for(module)
        queue = self._queue_for(module)
        command = (
            AcquisitionCommand.stop_acquisition
            if module == "acquisition"
            else SignalProcessorCommand.should_stop
        )
        if module == "acquisition" and self._acquisition_stop_event is not None:
            self._acquisition_stop_event.set()
        self._put_stop_command(queue, command, module)
        if module == "acquisition" and not self.processor_started:
            await asyncio.to_thread(self._join_acquisition_with_drain, worker, "acquisition")
        else:
            await asyncio.to_thread(
                self.join_process,
                worker,
                module,
                allow_process_termination=self.allow_process_termination,
            )
        self._set_started(module, False)
        if self.worker_factory is not None:
            self._discard_queued(queue)
        if module == "acquisition":
            self.event_bus.put_event(Event(EventType.AcquisitionState, AcquisitionSnapshot(False, False)))

    async def check_unexpected_exits(
        self,
        on_acquisition_exit: Callable[[], None],
    ) -> None:
        """Detect and clean up workers that exited unexpectedly after startup."""
        for module in ("acquisition", "processing"):
            lock = self.module_locks[module]
            if lock.locked():
                continue
            async with lock:
                started = self._is_started(module)
                process = self._worker_for(module)
                if started and process is not None and not process.is_alive():
                    logger.error("%s subprocess exited unexpectedly (exit code %s)", module, process.exitcode)
                    if module == "acquisition":
                        if self._processing_active is not None:
                            self._processing_active.clear()
                        if self.is_module_running("processing"):
                            on_acquisition_exit()
                    try:
                        await self.stop_module_locked(module)
                    except Exception:
                        logger.exception("Could not release failed %s worker", module)
                    listener = self._module_exit_listener
                    if listener is not None:
                        try:
                            listener(module)
                        except Exception:
                            logger.exception("Module exit listener failed for %s", module)

    async def stop_all_workers(self) -> list[Exception]:
        """Stop all started workers in consumer-before-producer order, best-effort."""
        errors: list[Exception] = []
        self.ready_modules.clear()
        if self._processing_active is not None:
            self._processing_active.clear()
        try:
            self.close_startup_channels()
        except Exception as exc:
            errors.append(exc)

        if self.acquisition_started:
            if self._acquisition_stop_event is not None:
                self._acquisition_stop_event.set()
            self._put_stop_command(
                self.acquisition_command_queue,
                AcquisitionCommand.stop_acquisition,
                "AcquisitionWorker",
            )
        if self.processor_started:
            self._put_stop_command(
                self.processor_command_queue,
                SignalProcessorCommand.should_stop,
                "SignalProcessingWorker",
            )

        # Join the consumer before draining and joining the producer so a full
        # EEG pipe cannot deadlock AcquisitionWorker's Queue._finalize_join.
        if self.processor_started:
            try:
                await asyncio.to_thread(
                    self.join_process,
                    self.signal_processing_worker,
                    "SignalProcessingWorker",
                    allow_process_termination=self.allow_process_termination,
                )
            except Exception as exc:
                errors.append(exc)
                logger.exception("Error stopping %s", "SignalProcessingWorker")
            else:
                self.processor_started = False

        if self.acquisition_started:
            try:
                if not self.processor_started:
                    await asyncio.to_thread(
                        self._join_acquisition_with_drain,
                        self.acquisition_worker,
                        "AcquisitionWorker",
                    )
                else:
                    await asyncio.to_thread(
                        self.join_process,
                        self.acquisition_worker,
                        "AcquisitionWorker",
                        allow_process_termination=self.allow_process_termination,
                    )
            except Exception as exc:
                errors.append(exc)
                logger.exception("Error stopping %s", "AcquisitionWorker")
            else:
                self.acquisition_started = False

        return errors

    def reconcile_workers(self) -> list[Exception]:
        """Retry synchronous worker cleanup off the retired Engine loop."""
        if self._processing_active is not None:
            self._processing_active.clear()
        errors: list[Exception] = []
        try:
            self.close_startup_channels()
        except Exception as exc:
            errors.append(exc)
        if self.processor_started:
            self._put_stop_command(
                self.processor_command_queue,
                SignalProcessorCommand.should_stop,
                "SignalProcessingWorker",
            )
            try:
                self.join_process(
                    self.signal_processing_worker,
                    "SignalProcessingWorker",
                    allow_process_termination=self.allow_process_termination,
                )
            except Exception as exc:
                errors.append(exc)
                logger.exception("Error reconciling SignalProcessingWorker shutdown")
            else:
                self.processor_started = False
        if self.acquisition_started:
            if self._acquisition_stop_event is not None:
                self._acquisition_stop_event.set()
            self._put_stop_command(
                self.acquisition_command_queue,
                AcquisitionCommand.stop_acquisition,
                "AcquisitionWorker",
            )
            try:
                if not self.processor_started:
                    self._join_acquisition_with_drain(self.acquisition_worker, "AcquisitionWorker")
                else:
                    self.join_process(
                        self.acquisition_worker,
                        "AcquisitionWorker",
                        allow_process_termination=self.allow_process_termination,
                    )
            except Exception as exc:
                errors.append(exc)
                logger.exception("Error reconciling AcquisitionWorker shutdown")
            else:
                self.acquisition_started = False
        return errors

    async def drain_abandoned_processing_queue(self, timeout_s: float) -> bool:
        """Confirm an empty FIFO boundary on the shared data queue after consumer exit."""
        async with self.module_locks["processing"]:
            if self.processor_started:
                self.processing_queue_dirty = True
                return False
            if self._processing_active is not None:
                self._processing_active.clear()
            if not isinstance(self.data_manager, DataManager):
                self.processing_queue_dirty = False
                return True
            if self.is_module_running("acquisition"):
                token = uuid4().hex
                try:
                    self.acquisition_command_queue.put_nowait(
                        (AcquisitionCommand.flush_processing_queue, token)
                    )
                except Exception:
                    self.processing_queue_dirty = True
                    return False
                confirmed = await asyncio.to_thread(self._drain_until_flush_barrier, token, timeout_s)
                self.processing_queue_dirty = not confirmed
                return confirmed
            if not self.acquisition_started:
                await asyncio.to_thread(self._drain_until_empty, min(timeout_s, 0.25))
                self.processing_queue_dirty = False
                return True
            self.processing_queue_dirty = True
            return False

    def _drain_until_flush_barrier(self, token: str, timeout_s: float) -> bool:
        deadline = time.monotonic() + timeout_s
        max_items = max(self._data_queue_size * 4, 256)
        drained = 0
        while time.monotonic() < deadline and drained < max_items:
            remaining = max(0.01, min(0.05, deadline - time.monotonic()))
            try:
                item = self.data_manager.get_data(timeout=remaining)
            except Exception:
                return False
            if item is None:
                continue
            if (
                isinstance(item, StreamBarrier)
                and item.command == "FlushProcessingQueue"
                and item.command_id == token
            ):
                return True
            drained += 1
        return False

    def _drain_until_empty(self, timeout_s: float) -> int:
        deadline = time.monotonic() + timeout_s
        max_items = max(self._data_queue_size * 4, 256)
        drained = 0
        while time.monotonic() < deadline and drained < max_items:
            try:
                item = self.data_manager.get_data(timeout=0.02)
            except Exception:
                break
            if item is None:
                break
            drained += 1
        return drained

    def _join_acquisition_with_drain(self, process: mp.Process, name: str, timeout: float = 3.0) -> None:
        """Drain a retiring EEG queue while AcquisitionWorker exits so Queue._finalize_join cannot block."""
        if not isinstance(self.data_manager, DataManager) or self.processor_started:
            self.join_process(
                process,
                name,
                timeout=timeout,
                allow_process_termination=self.allow_process_termination,
            )
            return
        deadline = time.monotonic() + timeout
        process.join(timeout=min(0.1, timeout))
        if process.is_alive():
            max_items = max(self._data_queue_size * 4, 256)
            drained = 0
            while process.is_alive() and time.monotonic() < deadline and drained < max_items:
                try:
                    item = self.data_manager.get_data(timeout=0.05)
                except Exception:
                    break
                if item is None:
                    process.join(timeout=0.02)
                    continue
                drained += 1
        remaining = max(0.0, deadline - time.monotonic())
        self.join_process(
            process,
            name,
            timeout=remaining,
            allow_process_termination=self.allow_process_termination,
        )

    def _close_parent_startup_sender(self, process: Any) -> None:
        for channel in self.startup_channels:
            if channel.process is process:
                channel.reporter.close()

    async def _wait_for_workers(self, channels: tuple[StartupChannel, ...]) -> None:
        try:
            results = await asyncio.gather(
                *(
                    asyncio.to_thread(
                        wait_for_startup_report,
                        channel.receiver,
                        channel.process,
                        component=channel.component,
                        timeout_s=self._startup_timeout_s,
                        expected_module_revisions=(
                            {
                                _COMPONENT_TO_MODULE[channel.component]:
                                self.module_revisions[_COMPONENT_TO_MODULE[channel.component]],
                            }
                            if self.module_revisions is not None
                            else None
                        ),
                        expected_engine_revision=self._engine_revision,
                        expected_generation=self._generation,
                        expected_execution=channel.expected_execution,
                    )
                    for channel in channels
                ),
                return_exceptions=True,
            )
            for result in results:
                if (
                    not isinstance(result, BaseException)
                    and result.execution is not None
                    and self._record_execution is not None
                ):
                    await await_owned(
                        asyncio.create_task(asyncio.to_thread(self._record_execution, result.execution))
                    )
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            for channel in channels:
                if not channel.process.is_alive():
                    raise ChildProcessStartupError(
                        f"{channel.component} subprocess exited before becoming ready"
                    )
        finally:
            self.close_startup_channels(channels)

    def close_startup_channels(self, channels: tuple[StartupChannel, ...] | None = None) -> None:
        if self.startup_channels_closed:
            return
        errors: list[Exception] = []
        target = self.startup_channels if channels is None else channels
        target = tuple(channel for channel in target if channel in self.startup_channels)
        for channel in target:
            for handle in (channel.reporter, channel.receiver):
                try:
                    handle.close()
                except Exception as exc:
                    errors.append(exc)
        if errors:
            raise ExceptionGroup("Worker startup channel cleanup failed", errors)
        self.startup_channels = tuple(
            channel for channel in self.startup_channels if channel not in target
        )
        self.startup_channels_closed = not self.startup_channels

    @staticmethod
    def _discard_queued(queue: mp.Queue) -> None:
        while True:
            try:
                queue.get(timeout=0.01)
            except Empty:
                return

    @staticmethod
    def _put_stop_command(queue: mp.Queue, command: Any, owner: str) -> None:
        """Never block the engine loop on a full bounded command queue."""
        try:
            queue.put_nowait((command, None))
        except Full:
            logger.warning("%s command queue is full; escalating during join", owner)
        except Exception as exc:
            logger.warning("Could not enqueue stop command for %s: %s", owner, exc)

    @staticmethod
    def join_process(
        process: mp.Process,
        name: str,
        timeout: float = 3,
        *,
        allow_process_termination: bool = True,
    ) -> None:
        process.join(timeout=timeout)
        if process.is_alive():
            if not allow_process_termination:
                raise RuntimeError(
                    f"{name} did not stop gracefully; process retained for an explicit force-exit decision"
                )
            logger.warning("%s did not exit gracefully; terminating", name)
            process.terminate()
            process.join(timeout=timeout)
        if process.is_alive():
            kill = getattr(process, "kill", None)
            if callable(kill):
                logger.warning("%s ignored terminate; killing", name)
                kill()
                process.join(timeout=timeout)
        if process.is_alive():
            raise RuntimeError(f"{name} is still alive after shutdown escalation")
        close = getattr(process, "close", None)
        if callable(close):
            close()
