"""Tests for event-driven RuntimeStateProjection, autonomous exits, and idle peer notifications."""
from __future__ import annotations

import asyncio
import multiprocessing as mp
from unittest.mock import MagicMock

import pytest

from omnibci.application.services.actuation_service import ActuationAppService
from omnibci.application.services.engine_service import NeuroEngineService
from omnibci.application.services.runtime_state_projection import RuntimeStateProjection
from omnibci.application.services.stimulation_service import StimulationAppService
from omnibci.infrastructure.ipc.event_bus import EventBus
from omnibci.infrastructure.ipc.peer_channel import PeerChannel
from omnibci.infrastructure.ipc.peer_transport import ListenTransport
from omnibci.infrastructure.ipc.routing import PeerConfig, RouteSpec
from omnibci.infrastructure.ipc.runtime import IpcRuntime
from omnibci.infrastructure.neuroengine.engine import NeuroEngine
from omnibci.infrastructure.process_lifecycle import ChildProcessState, ManagedOutputProcessManager


def _exit_after_signal(release_event) -> None:
    release_event.wait(timeout=5.0)


class _DummyManagedProcessManager(ManagedOutputProcessManager):
    _COMPONENT_NAME = "Actuation"
    _PROCESS_NAME = "ActuationProcess"
    _MODULE_NAME = "actuation"
    _AUTO_SPAWN_KEY = "ACTUATION.auto_spawn"
    _SELECTION_LABEL = "effector"
    _RESOURCE_NOUN = "actuation"

    def _configured_selection(self, snapshot: dict) -> str | None:
        return "test.effector"

    def _process_target(self):
        return _exit_after_signal

    @property
    def current_effector(self) -> str | None:
        return self._current_selection()


def test_runtime_snapshot_endpoint_returns_instance_scoped_monotonic_revisions(
    api_client, engine_service, acquisition_service,
):
    first = api_client.get("/api/v1/runtime/snapshot")
    assert first.status_code == 200
    data1 = first.json()["data"]
    assert data1["instance_id"] == api_client.app.state.instance_id
    assert data1["revision"] == 1
    assert data1["engine"]["running"] is False
    assert data1["acquisition"]["connected"] is False

    # Repeated GET without any state transition keeps the same revision.
    second = api_client.get("/api/v1/runtime/snapshot").json()["data"]
    assert second["revision"] == 1
    assert second == data1

    # State transition advances revision monotonically.
    acquisition_service._connected = True
    third = api_client.get("/api/v1/runtime/snapshot").json()["data"]
    assert third["revision"] == 2
    assert third["acquisition"]["connected"] is True


@pytest.mark.asyncio
async def test_autonomous_managed_child_exit_quarantines_and_pushes_projection_without_client_commands(
    engine_service, acquisition_service, stimulation_service, actuation_host,
):
    ctx = mp.get_context("spawn")
    release = ctx.Event()
    proc = ctx.Process(target=_exit_after_signal, args=(release,), daemon=True)
    proc.start()

    manager = _DummyManagedProcessManager()
    actuation = ActuationAppService(
        actuation_host, manager, MagicMock(), engine_service.admission,
    )
    actuation_host.is_peer_connected.return_value = True

    # Simulate an already-READY managed actuation session.
    with manager._lifecycle_lock:
        manager._process = proc
        manager._selection = "test.effector"
        manager._state = ChildProcessState.READY
        manager._start_exit_watcher_locked(proc)
    with actuation._state_lock:
        actuation._snapshot = {
            "CONFIG.generation": "gen-act-1",
            "CONFIG.operation_id": "op-1",
            "CONFIG.engine_revision": None,
            "CONFIG.module_revisions": {"actuation": "a" * 64},
            "ACTUATION.auto_spawn": True,
        }
        actuation._enabled = True

    projection = RuntimeStateProjection(
        instance_id="inst-exit",
        engine=engine_service,
        acquisition=acquisition_service,
        stimulation=stimulation_service,
        actuation=actuation,
    )
    projection.bind_sources(admission=engine_service.admission)

    pushed: asyncio.Queue[dict] = asyncio.Queue()
    publisher = asyncio.create_task(projection.publish_loop(pushed.put_nowait))
    try:
        await asyncio.sleep(0.05)
        assert pushed.empty()

        # Child exits autonomously with ZERO client commands.
        release.set()
        snapshot = await asyncio.wait_for(pushed.get(), timeout=3.0)
        assert snapshot["instance_id"] == "inst-exit"
        assert snapshot["revision"] >= 2
        assert snapshot["actuation"]["process_alive"] is False
        assert snapshot["actuation"]["active"] is False
        assert engine_service.admission.requires_recovery("actuation") is True
    finally:
        publisher.cancel()
        with pytest.raises(asyncio.CancelledError):
            await publisher
        manager._stop_exit_watcher()
        proc.join(timeout=2.0)
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=2.0)
        proc.close()


@pytest.mark.asyncio
async def test_autonomous_engine_worker_exit_pushes_projection_without_client_commands(
    acquisition_service, stimulation_service, actuation_service,
):
    from queue import Queue

    acq_worker = MagicMock(pid=1234, exitcode=1)
    acq_worker.is_alive.return_value = True
    proc_worker = MagicMock(pid=1235, exitcode=None)
    proc_worker.is_alive.return_value = False

    engine = NeuroEngine(
        data_manager=MagicMock(),
        acquisition_worker=acq_worker,
        signal_processing_worker=proc_worker,
        event_bus=EventBus(Queue()),
        acquisition_command_queue=MagicMock(),
        processor_command_queue=MagicMock(),
    )
    engine._acquisition_started = True
    engine._ready_modules.add("acquisition")
    engine._started = True
    engine._stop_event = asyncio.Event()

    stopped_modules: list[str] = []

    async def fake_stop_module(module: str) -> None:
        stopped_modules.append(module)
        engine._ready_modules.discard(module)
        if module == "acquisition":
            engine._acquisition_started = False

    engine._stop_module = fake_stop_module  # type: ignore[method-assign]

    service = NeuroEngineService(engine_factory=lambda _snap: engine)
    service._engine = engine
    service._running = True
    service._accepting_commands = True
    service._engine_thread = MagicMock(is_alive=lambda: True)
    service._acquisition = acquisition_service
    engine.set_module_exit_listener(service._on_unexpected_module_exit)

    projection = RuntimeStateProjection(
        instance_id="inst-worker-exit",
        engine=service,
        acquisition=acquisition_service,
        stimulation=stimulation_service,
        actuation=actuation_service,
    )
    projection.bind_sources(admission=service.admission)

    pushed: asyncio.Queue[dict] = asyncio.Queue()
    publisher = asyncio.create_task(projection.publish_loop(pushed.put_nowait))
    loop_task = asyncio.create_task(engine._main_loop())
    try:
        await asyncio.sleep(0.05)
        assert projection.snapshot()["engine"]["acquisition_alive"] is True
        assert pushed.empty()

        # Acquisition worker crashes autonomously with ZERO client commands.
        acq_worker.is_alive.return_value = False
        snapshot = await asyncio.wait_for(pushed.get(), timeout=1.5)
        assert stopped_modules == ["acquisition"]
        assert snapshot["engine"]["acquisition_alive"] is False
    finally:
        engine.should_stop = True
        engine._stop_event.set()
        await asyncio.wait_for(loop_task, timeout=1.0)
        publisher.cancel()
        with pytest.raises(asyncio.CancelledError):
            await publisher


class _FakeWriter:
    def __init__(self) -> None:
        self._closed = False

    def get_extra_info(self, name: str, default=None):
        return ("127.0.0.1", 55555) if name == "peername" else default

    def write(self, _data: bytes) -> None:
        pass

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self._closed = True

    async def wait_closed(self) -> None:
        pass

    def is_closing(self) -> bool:
        return self._closed


@pytest.mark.asyncio
async def test_idle_external_peer_connect_and_disconnect_push_projection_without_client_commands(
    engine_service, acquisition_service, actuation_service,
):
    from queue import Queue

    bus = EventBus(Queue())
    transport = ListenTransport("127.0.0.1", 0, max_clients=1)
    state_events: list[str] = []
    config = PeerConfig(
        name="stimulation",
        transport=transport,
        routes=RouteSpec(inbound=frozenset(), outbound=frozenset()),
    )

    # Wire a real PeerChannel around ListenTransport's NetworkServer without needing real TCP connect.
    channel = PeerChannel(config, bus, on_state_change=state_events.append)
    channel._started = True
    channel._transport_started = True
    transport.set_inbound_handler(channel._on_inbound)
    transport.set_liveness_handler(channel._on_liveness)
    transport.set_connection_handler(channel._on_connection_changed)

    host = MagicMock()
    host.is_peer_connected.side_effect = lambda role: role == "stimulation" and channel.is_connected
    host.is_peer_ready.return_value = True
    host.peer_connection_token.side_effect = lambda role: transport.connection_token if channel.is_connected else None

    stimulation = StimulationAppService(host, MagicMock(is_alive=False, current_paradigm=None), MagicMock(), engine_service.admission)
    stimulation._snapshot = {
        "CONFIG.generation": "gen-ext-1",
        "CONFIG.module_revisions": {"stimulation": "b" * 64},
        "STIMULATION.auto_spawn": False,
    }
    engine_service.bind_output_peers(stimulation=stimulation, actuation=actuation_service)

    projection = RuntimeStateProjection(
        instance_id="inst-peer",
        engine=engine_service,
        acquisition=acquisition_service,
        stimulation=stimulation,
        actuation=actuation_service,
    )
    channel._state_handler = lambda role: (state_events.append(role), projection.request_refresh())

    pushed: asyncio.Queue[dict] = asyncio.Queue()
    publisher = asyncio.create_task(projection.publish_loop(pushed.put_nowait))
    reader = asyncio.StreamReader()
    writer = _FakeWriter()
    client_task = None
    try:
        await asyncio.sleep(0.05)
        assert pushed.empty()

        # External peer connects while server is completely idle (no client commands).
        client_task = asyncio.create_task(transport._server.handle_client(reader, writer))
        connected_snap = await asyncio.wait_for(pushed.get(), timeout=1.5)
        assert connected_snap["stimulation"]["connected"] is True
        assert connected_snap["engine"]["stimulation_connected"] is True
        assert connected_snap["revision"] == 2

        # External peer disconnects while idle (EOF) with zero client commands.
        reader.feed_eof()
        disconnected_snap = await asyncio.wait_for(pushed.get(), timeout=1.5)
        assert disconnected_snap["stimulation"]["connected"] is False
        assert disconnected_snap["engine"]["stimulation_connected"] is False
        assert disconnected_snap["revision"] == 3
        assert state_events.count("stimulation") >= 2
    finally:
        reader.feed_eof()
        if client_task is not None:
            await asyncio.gather(client_task, return_exceptions=True)
        publisher.cancel()
        with pytest.raises(asyncio.CancelledError):
            await publisher


def test_ipc_runtime_propagates_peer_connection_changes_to_state_listeners():
    runtime = IpcRuntime()
    observed: list[str | None] = []
    runtime.add_state_listener(observed.append)
    # Gateway was wired directly to IpcRuntime._notify_state_changed.
    assert runtime._gateway._on_peer_state_change == runtime._notify_state_changed
    runtime._gateway._on_peer_state_change("actuation")
    assert observed == ["actuation"]


def test_request_refresh_inside_collect_state_does_not_deadlock(
    engine_service, acquisition_service, stimulation_service, actuation_service,
):
    projection = RuntimeStateProjection(
        instance_id="inst-reentrant",
        engine=engine_service,
        acquisition=acquisition_service,
        stimulation=stimulation_service,
        actuation=actuation_service,
    )
    original = actuation_service.status

    def status_triggering_refresh(engine_ready):
        projection.request_refresh()
        return original(engine_ready)

    actuation_service.status = status_triggering_refresh
    snap = projection.snapshot()
    assert snap["instance_id"] == "inst-reentrant"
    assert snap["revision"] == 1
