"""Unit tests for WorkerSupervisor, CommandRouter, and thin NeuroEngine coordination."""

from __future__ import annotations

import asyncio
import queue
import threading
from unittest.mock import AsyncMock, MagicMock

import pytest

from omnibci.application.events import (
    AcquisitionSnapshot,
    CommandFailureKind,
    CommandRequest,
)
from omnibci.application.services import command_result_service
from omnibci.application.services.command_result_service import (
    CommandExecutionError,
    CommandResultBroker,
)
from omnibci.application.services.engine_service import NeuroEngineService
from omnibci.infrastructure.ipc.data_manager import DataManager
from omnibci.infrastructure.ipc.event_bus import EventBus
from omnibci.infrastructure.neuroengine.command_router import CommandRouter
from omnibci.infrastructure.neuroengine.engine import NeuroEngine
from omnibci.infrastructure.process_lifecycle import (
    StartupChannel,
    StartupReport,
    StartupReporter,
)
from omnibci.infrastructure.signal_processing.signal_processor import SignalProcessorCommand
from omnibci.shared.events import Event, EventType

_SNAPSHOT = {
    "CONFIG.generation": "gen-1",
    "CONFIG.engine_revision": "e" * 64,
    "CONFIG.module_revisions": {"acquisition": "a" * 64, "processing": "p" * 64},
}


def _ready_channel(component: str, module: str, *, alive: bool = True, delayed: threading.Event | None = None) -> StartupChannel:
    process = MagicMock()
    process.is_alive.return_value = alive
    process.exitcode = 0
    process.join.side_effect = lambda **kw: setattr(process.is_alive, "return_value", False)
    receiver = MagicMock()
    if delayed is not None:
        receiver.poll.side_effect = delayed.wait
    else:
        receiver.poll.return_value = True
    receiver.recv.return_value = StartupReport.ready(
        component,
        module_revisions={module: _SNAPSHOT["CONFIG.module_revisions"][module]},
        engine_revision=_SNAPSHOT["CONFIG.engine_revision"],
        generation=_SNAPSHOT["CONFIG.generation"],
    )
    reporter = MagicMock(spec=StartupReporter)
    return StartupChannel(component, process, receiver, reporter)


def _hung_channel(component: str) -> StartupChannel:
    process = MagicMock()
    process.is_alive.return_value = True
    process.exitcode = None
    # Process ignores join; with allow_process_termination=False it stays retained.
    process.join.side_effect = lambda **kw: None
    receiver = MagicMock()
    receiver.poll.return_value = False
    reporter = MagicMock(spec=StartupReporter)
    return StartupChannel(component, process, receiver, reporter)


class TestCommandRouter:
    def test_rejects_when_module_not_running_and_when_queue_full(self) -> None:
        bus = MagicMock(spec=EventBus)
        acq_q = queue.Queue(maxsize=1)
        proc_q = queue.Queue(maxsize=1)
        running = {"acquisition": False, "processing": True}
        router = CommandRouter(
            event_bus=bus,
            acquisition_command_queue=acq_q,
            processor_command_queue=proc_q,
            is_module_running=lambda m: running[m],
            identity_provider=lambda: ("gen-1", "e" * 64, {"acquisition": "a" * 64}),
        )
        router.register_listeners()
        handlers = {call.args[0]: call.args[1] for call in bus.register_event_listener.call_args_list}

        # Module not running -> MODULE_NOT_RUNNING rejection.
        handlers[EventType.ConnectDataProvider](
            Event(EventType.ConnectDataProvider, CommandRequest("cmd-1", None))
        )
        event = bus.put_event.call_args.args[0]
        assert event.type is EventType.CommandResult
        assert event.data.command_id == "cmd-1"
        assert event.data.error_code == "MODULE_NOT_RUNNING"
        assert event.data.failure_kind is CommandFailureKind.REJECTED
        assert acq_q.empty()

        # Queue full -> COMMAND_QUEUE_FULL rejection.
        proc_q.put_nowait(("existing", None))
        handlers[EventType.ResetProcessingInput](
            Event(EventType.ResetProcessingInput, CommandRequest("cmd-2", {}))
        )
        event2 = bus.put_event.call_args.args[0]
        assert event2.type is EventType.CommandResult
        assert event2.data.command_id == "cmd-2"
        assert event2.data.error_code == "COMMAND_QUEUE_FULL"
        assert event2.data.failure_kind is CommandFailureKind.REJECTED

    def test_processing_input_fault_filters_stale_identity_and_routes_matching(self) -> None:
        bus = MagicMock(spec=EventBus)
        proc_q = queue.Queue(maxsize=4)
        router = CommandRouter(
            event_bus=bus,
            acquisition_command_queue=queue.Queue(maxsize=4),
            processor_command_queue=proc_q,
            is_module_running=lambda m: m == "processing",
            identity_provider=lambda: ("gen-1", "e" * 64, {"acquisition": "a" * 64}),
        )
        valid_fault = {
            "generation": "gen-1",
            "engine_revision": "e" * 64,
            "acquisition_revision": "a" * 64,
            "input_id": "input-1",
        }
        # Stale generation ignored.
        router.on_processing_input_fault(
            Event(EventType.ProcessingInputFault, {**valid_fault, "generation": "old"})
        )
        assert proc_q.empty()

        # Matching fault routes ResetProcessingInput with expected_acquisition_revision & input_id.
        router.on_processing_input_fault(Event(EventType.ProcessingInputFault, valid_fault))
        cmd, request = proc_q.get_nowait()
        assert cmd is SignalProcessorCommand.reset_input
        assert isinstance(request, CommandRequest)
        assert request.payload == {
            "generation": "gen-1",
            "engine_revision": "e" * 64,
            "expected_acquisition_revision": "a" * 64,
            "input_id": "input-1",
        }


class _ClosableQueue(queue.Queue):
    def __init__(self, maxsize: int = 0) -> None:
        super().__init__(maxsize=maxsize)
        self.closed = False

    def cancel_join_thread(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class TestWorkerSupervisorPartialSpawnAndCleanup:
    @pytest.mark.asyncio
    async def test_partial_spawn_factory_and_start_failures_keep_foundation_clean(self) -> None:
        bus = MagicMock(start=AsyncMock(), stop=AsyncMock())
        created: list[StartupChannel] = []

        def factory(module: str, snapshot: dict) -> StartupChannel:
            if not created:
                raise RuntimeError("factory boom")
            ch = _ready_channel("Acquisition", "acquisition")
            ch.process.start.side_effect = RuntimeError("spawn boom")
            created.append(ch)
            return ch

        eng = NeuroEngine(
            event_bus=bus,
            data_manager=MagicMock(),
            acquisition_worker=None,
            acquisition_command_queue=_ClosableQueue(),
            signal_processing_worker=None,
            processor_command_queue=_ClosableQueue(),
            worker_factory=factory,
            module_revisions=_SNAPSHOT["CONFIG.module_revisions"],
            engine_revision=_SNAPSHOT["CONFIG.engine_revision"],
            generation=_SNAPSHOT["CONFIG.generation"],
        )
        await eng._start()
        try:
            with pytest.raises(RuntimeError, match="factory boom"):
                await eng.start_module("acquisition", _SNAPSHOT)
            assert eng._started is True
            assert not eng.is_module_running("acquisition")
            assert not eng._acquisition_started

            created.append(MagicMock())  # Advance factory to start-failure branch.
            with pytest.raises(RuntimeError, match="spawn boom"):
                await eng.start_module("acquisition", _SNAPSHOT)
            failed_channel = created[-1]
            failed_channel.receiver.close.assert_called_once()
            failed_channel.reporter.close.assert_called_once()
            assert not eng.is_module_running("acquisition")
            assert not eng._acquisition_started
            assert eng._startup_channels == ()
        finally:
            await eng._stop()
        assert eng.shutdown_complete is True

    @pytest.mark.asyncio
    async def test_unresponsive_worker_is_retained_until_cleanup_confirmed_before_restart(self) -> None:
        bus = MagicMock(start=AsyncMock(), stop=AsyncMock())
        hung = _hung_channel("Acquisition")
        factory_calls = 0

        def factory(module: str, snapshot: dict) -> StartupChannel:
            nonlocal factory_calls
            factory_calls += 1
            return hung if factory_calls == 1 else _ready_channel("Acquisition", "acquisition")

        owned_q = MagicMock()
        acq_q = MagicMock()
        acq_q.get.side_effect = queue.Empty
        proc_q = MagicMock()
        proc_q.get.side_effect = queue.Empty
        eng = NeuroEngine(
            event_bus=bus,
            data_manager=MagicMock(),
            acquisition_worker=None,
            acquisition_command_queue=acq_q,
            signal_processing_worker=None,
            processor_command_queue=proc_q,
            owned_ipc_queues=(owned_q,),
            worker_factory=factory,
            startup_timeout_s=0.01,
            allow_process_termination=False,
            module_revisions=_SNAPSHOT["CONFIG.module_revisions"],
            engine_revision=_SNAPSHOT["CONFIG.engine_revision"],
            generation=_SNAPSHOT["CONFIG.generation"],
        )
        await eng._start()

        # First start times out AND child refuses graceful exit -> retained, not terminated.
        with pytest.raises(RuntimeError, match="retained"):
            await eng.start_module("acquisition", _SNAPSHOT)
        assert factory_calls == 1
        assert eng._acquisition_started is True
        assert eng.acquisition_worker is hung.process
        hung.process.terminate.assert_not_called()

        # Retrying start_module MUST attempt cleanup first and NOT invoke worker_factory while hung.
        with pytest.raises(RuntimeError, match="retained"):
            await eng.start_module("acquisition", _SNAPSHOT)
        assert factory_calls == 1
        assert eng.acquisition_worker is hung.process

        # Foundation stop while worker is still hung keeps shutdown_complete=False and queues open.
        with pytest.raises(ExceptionGroup, match="shutdown failed"):
            await eng._stop()
        assert eng.shutdown_complete is False
        owned_q.close.assert_not_called()
        acq_q.close.assert_not_called()

        # Once the hung worker finally exits, reconcile_shutdown confirms cleanup and closes queues.
        hung.process.is_alive.return_value = False
        assert eng.reconcile_shutdown() is True
        assert eng.shutdown_complete is True
        owned_q.close.assert_called_once()
        acq_q.close.assert_called_once()
        proc_q.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_dirty_processing_queue_blocks_restart_until_abandoned_fifo_drained(self) -> None:
        bus = MagicMock(start=AsyncMock(), stop=AsyncMock())
        data_buffer: queue.Queue = queue.Queue()
        data_buffer.put("stale-chunk")
        processing_active = threading.Event()
        processing_active.set()
        data_manager = DataManager(buffer=data_buffer, processing_active=processing_active)
        proc_channel = _ready_channel("Signal Processing", "processing")

        eng = NeuroEngine(
            event_bus=bus,
            data_manager=data_manager,
            acquisition_worker=None,
            acquisition_command_queue=_ClosableQueue(),
            signal_processing_worker=None,
            processor_command_queue=_ClosableQueue(),
            processing_active=processing_active,
            worker_factory=lambda module, snap: proc_channel,
            module_revisions=_SNAPSHOT["CONFIG.module_revisions"],
            engine_revision=_SNAPSHOT["CONFIG.engine_revision"],
            generation=_SNAPSHOT["CONFIG.generation"],
        )
        await eng._start()
        try:
            eng._processing_queue_dirty = True
            with pytest.raises(RuntimeError, match="Processing input queue cleanup was not confirmed"):
                await eng.start_module("processing", _SNAPSHOT)
            assert not eng.is_module_running("processing")

            # Draining abandoned queue clears dirty flag and allows processing start.
            assert await eng.drain_abandoned_processing_queue(timeout_s=0.5) is True
            assert eng.processing_queue_dirty is False
            assert data_buffer.empty()
            await eng.start_module("processing", _SNAPSHOT)
            assert eng.is_module_running("processing")
        finally:
            await eng._stop()
        assert eng.shutdown_complete is True


class TestUnexpectedExitAndPendingCommandWakeup:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("crashed_module", ["acquisition", "processing"])
    async def test_unexpected_worker_exit_notifies_broker_immediately_and_updates_peers(
        self, crashed_module: str, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        bus = EventBus(_ClosableQueue())
        acq_q = _ClosableQueue()
        proc_q = _ClosableQueue()
        processing_active = threading.Event()
        processing_active.set()
        channels = {
            "acquisition": _ready_channel("Acquisition", "acquisition"),
            "processing": _ready_channel("Signal Processing", "processing"),
        }
        eng = NeuroEngine(
            event_bus=bus,
            data_manager=MagicMock(),
            acquisition_worker=None,
            acquisition_command_queue=acq_q,
            signal_processing_worker=None,
            processor_command_queue=proc_q,
            processing_active=processing_active,
            worker_factory=lambda module, snap: channels[module],
            module_revisions=_SNAPSHOT["CONFIG.module_revisions"],
            engine_revision=_SNAPSHOT["CONFIG.engine_revision"],
            generation=_SNAPSHOT["CONFIG.generation"],
        )

        # Wire NeuroEngineService + CommandResultBroker with polling extended well beyond
        # the 1s deadline so only explicit notify_state_changed() can wake the pending waiter.
        service = NeuroEngineService(engine_factory=lambda _: eng)
        await service.startup()
        broker = CommandResultBroker(service, timeout_s=5.0)
        monkeypatch.setattr(command_result_service, "_STATE_POLL_S", 5.0)
        exits: list[str] = []
        service.configure_modules(
            MagicMock(), broker, MagicMock(), None,
        )
        service._engine = eng
        service._running = service._accepting_commands = True
        service._engine_thread = MagicMock(is_alive=lambda: True)

        def on_exit(module: str) -> None:
            exits.append(module)
            service._on_unexpected_module_exit(module)

        eng.set_module_exit_listener(on_exit)
        acq_states: asyncio.Queue[AcquisitionSnapshot] = asyncio.Queue()
        bus.register_event_listener(EventType.AcquisitionState, lambda ev: acq_states.put_nowait(ev.data))

        serve_task = asyncio.create_task(eng.serve())
        try:
            assert await asyncio.to_thread(eng._startup_complete.wait, 1.0)
            await eng.start_module("acquisition", _SNAPSHOT)
            await eng.start_module("processing", _SNAPSHOT)

            if crashed_module == "acquisition":
                pending_request = asyncio.create_task(broker.request(EventType.ConnectDataProvider))
                target_q = acq_q
            else:
                pending_request = asyncio.create_task(
                    broker.request(
                        EventType.ResetProcessingInput,
                        {
                            "generation": "gen-1",
                            "engine_revision": "e" * 64,
                            "expected_revision": "p" * 64,
                        },
                    )
                )
                target_q = proc_q

            # Wait for actual routed command delivery before triggering the worker crash.
            await asyncio.to_thread(target_q.get, True, 1.0)
            assert not pending_request.done()
            assert broker.pending_count == 1

            # Simulate unexpected worker crash.
            channels[crashed_module].process.exitcode = -9
            channels[crashed_module].process.is_alive.return_value = False

            # Pending broker waiter must wake immediately via notify_state_changed() (<1s vs 5s poll).
            with pytest.raises(CommandExecutionError) as exc_info:
                await asyncio.wait_for(pending_request, timeout=1.0)
            assert exc_info.value.result.error_code == "MODULE_STOPPED"
            assert broker.pending_count == 0
            assert exits == [crashed_module]
            assert not eng.is_module_running(crashed_module)

            other = "processing" if crashed_module == "acquisition" else "acquisition"
            assert eng.is_module_running(other)

            if crashed_module == "acquisition":
                assert not processing_active.is_set()
                # Signal Processing received ResetProcessingInput for the crashed acquisition worker.
                cmd, reset_req = await asyncio.to_thread(proc_q.get, True, 1.0)
                assert cmd is SignalProcessorCommand.reset_input
                assert isinstance(reset_req, CommandRequest)
                assert reset_req.payload["expected_acquisition_revision"] == _SNAPSHOT["CONFIG.module_revisions"]["acquisition"]
                state = await asyncio.wait_for(acq_states.get(), timeout=1.0)
                assert state == AcquisitionSnapshot(False, False)
        finally:
            eng.should_stop = True
            await serve_task
        assert eng.shutdown_complete is True
