"""Tests for event-driven RuntimeStateProjection, autonomous exits, and idle peer notifications."""
from __future__ import annotations

import asyncio
import multiprocessing as mp
from unittest.mock import AsyncMock, MagicMock

import pytest

from omnibci.application.configuration.definitions import PreparedModuleConfig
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
    from omnibci.application.events import AcquisitionSnapshot
    from omnibci.shared.events import Event, EventType

    acquisition_service.on_acquisition_state(
        Event(EventType.AcquisitionState, AcquisitionSnapshot(True, False, "conn-1"))
    )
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
        actuation._config = PreparedModuleConfig.from_snapshot({
            "CONFIG.generation": "gen-act-1",
            "CONFIG.operation_id": "op-1",
            "CONFIG.engine_revision": None,
            "CONFIG.module_revisions": {"actuation": "a" * 64},
            "ACTUATION.auto_spawn": True,
        })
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

    engine._workers.stop_module_locked = fake_stop_module  # type: ignore[method-assign]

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
    stimulation._config = PreparedModuleConfig.from_snapshot({
        "CONFIG.generation": "gen-ext-1",
        "CONFIG.module_revisions": {"stimulation": "b" * 64},
        "STIMULATION.auto_spawn": False,
    })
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


def _assert_projection_signal_invariant(snapshot: dict) -> None:
    acq = snapshot["acquisition"]
    sig = snapshot["signal"]
    if sig is None:
        return
    descriptor = sig.get("acquisition_descriptor")
    readiness = sig.get("readiness") or {}
    receipt = readiness.get("receipt")
    if descriptor is not None:
        assert acq["connected"] is True
        assert isinstance(acq["connection_id"], str) and acq["connection_id"]
        assert descriptor.get("connection_id") == acq["connection_id"]
    if readiness.get("ready") is True:
        assert acq["connected"] is True
        assert isinstance(acq["connection_id"], str) and acq["connection_id"]
        assert isinstance(descriptor, dict) and descriptor.get("connection_id") == acq["connection_id"]
        assert isinstance(receipt, dict) and receipt.get("connection_id") == acq["connection_id"]
    else:
        assert receipt is None


def _projection_signal_harness():
    from copy import deepcopy
    from types import SimpleNamespace
    from omnibci.application.configuration.models import ActivationSet
    from omnibci.application.events import AcquisitionSnapshot, CommandResult, StreamDrainReceipt
    from omnibci.application.queries.engine_queries import EngineStatusResult
    from omnibci.application.runtime_admission import RuntimeAdmission
    from omnibci.application.services.acquisition_service import AcquisitionAppService
    from omnibci.application.services.signal_setup_service import SignalSetupService
    from omnibci.application.source_metadata import source_descriptor
    from omnibci.domain.channel_mapping import ChannelBinding, ProcessingInput
    from omnibci.domain.ports.acquisition import SourceObservation
    from omnibci.domain.signal_info import ChannelDescriptor, SignalInfo
    from omnibci.shared.events import Event, EventType

    source_binding = {
        "slot": "acquisition.source",
        "kind": "acquisition",
        "selection": {"package_id": "test.source", "contribution_id": "default", "version": "1"},
        "parameters": {"sample_rate": 500},
    }
    setup = ProcessingInput(outputs=(ChannelBinding("O1", "channel-0"),)).to_dict()
    snapshot = {
        "CONFIG.module_revisions": {"acquisition": "a" * 64, "processing": "p" * 64},
        "CONFIG.engine_revision": "s" * 64,
        "CONFIG.generation": "gen-1",
        "ACQUISITION.sample_rate": 500,
        "PLUGINS.bindings": [
            {
                "slot": "processing.decoder",
                "processing_input": setup,
                "selection": {"package_id": "test.decoder", "contribution_id": "default", "version": "1"},
            },
            {
                "slot": "processing.epoch_detector",
                "selection": {"package_id": "test.detector", "contribution_id": "default", "version": "1"},
            },
            source_binding,
        ],
    }

    def make_metadata(connection_id: str) -> dict:
        descriptor = source_descriptor(
            SourceObservation(
                native_text="native",
                signal_info=SignalInfo(
                    sample_rate=500,
                    channels=(
                        ChannelDescriptor("O1", signal_type="unknown", unit="uV", index=0, channel_id="channel-0"),
                    ),
                ),
                native_event="final-row",
                provenance="device-reported",
            ),
            source_id="test.source/default@1",
            connection_id=connection_id,
        )
        return {
            "source_id": "test.source/default@1",
            "connection_id": connection_id,
            "metadata": f"connection {connection_id}",
            "descriptor": descriptor,
            "descriptor_error": None,
        }

    state = {"connection_id": "conn-A"}
    admission = RuntimeAdmission()

    def handle_command(event_type, payload=None, *, timeout_s=None):
        if event_type is EventType.ConnectDataProvider:
            return CommandResult("connect", "ConnectDataProvider", True)
        if event_type is EventType.GetSourceMetadata:
            return CommandResult("meta", "GetSourceMetadata", True, data=make_metadata(state["connection_id"]))
        if event_type is EventType.PrepareSignalProcessing:
            return CommandResult("prep", "PrepareSignalProcessing", True, data=deepcopy(payload["receipt"]))
        if event_type is EventType.AttachProcessingInput:
            return CommandResult(
                "attach", "AttachProcessingInput", True,
                data={**deepcopy(payload), "attached": True, "last_sequence": 0},
            )
        if event_type is EventType.DetachProcessingInput:
            return CommandResult(
                "detach",
                "DetachProcessingInput",
                True,
                data=StreamDrainReceipt(
                    snapshot["CONFIG.generation"],
                    snapshot["CONFIG.module_revisions"]["acquisition"],
                    0,
                    0,
                    False,
                    engine_revision=snapshot["CONFIG.engine_revision"],
                    processing_revision=snapshot["CONFIG.module_revisions"]["processing"],
                ).to_dict(),
            )
        raise AssertionError(f"Unexpected command: {event_type}")

    executor = MagicMock()
    executor.request = AsyncMock(side_effect=handle_command)

    engine = SimpleNamespace(
        admission=admission,
        is_engine_ready=True,
        applied_snapshot=snapshot,
        generation=snapshot["CONFIG.generation"],
        is_module_running=lambda module: module in ("acquisition", "processing"),
        handle_get_status=lambda _q: EngineStatusResult(
            running=True,
            acquisition_alive=True,
            processor_alive=True,
            stimulation_connected=False,
            actuation_connected=False,
        ),
    )
    profiles = SimpleNamespace(
        selected_configuration=lambda modules: ActivationSet({}, None),
        materialize=lambda activation: {},
        get_plugin_configuration=lambda *args: SimpleNamespace(channel_requirements=None),
    )
    acquisition = AcquisitionAppService(
        executor,
        admission=admission,
        generation_provider=lambda: engine.generation,
    )
    acquisition.set_metadata_binding(lambda: deepcopy(source_binding))
    signal_setup = SignalSetupService(profiles, engine, acquisition, executor)
    idle_output = SimpleNamespace(status=lambda _ready: {"active": False, "connected": False})
    projection = RuntimeStateProjection(
        instance_id="inst-consistency",
        engine=engine,
        acquisition=acquisition,
        stimulation=idle_output,
        actuation=idle_output,
        signal_setup=signal_setup,
    )

    def connect_and_prepare(connection_id: str) -> None:
        async def _run() -> None:
            state["connection_id"] = connection_id
            acquisition.on_acquisition_state(
                Event(EventType.AcquisitionState, AcquisitionSnapshot(True, False, connection_id))
            )
            await acquisition.get_descriptor(refresh=True)
            await signal_setup.prepare()

        asyncio.run(_run())

    return projection, acquisition, signal_setup, executor, state, connect_and_prepare


def test_projection_stays_consistent_across_reconnect_and_reaches_ready_b():
    from threading import Event as ThreadEvent, Thread

    projection, acquisition, signal_setup, _, _, connect_and_prepare = _projection_signal_harness()
    connect_and_prepare("conn-A")

    entered, release = ThreadEvent(), ThreadEvent()
    original_read = signal_setup.read
    pause_once = [True]

    def interleaved_read(*args, **kwargs):
        if pause_once[0]:
            pause_once[0] = False
            entered.set()
            assert release.wait(timeout=2.0)
        return original_read(*args, **kwargs)

    signal_setup.read = interleaved_read
    collected = []
    thread = Thread(target=lambda: collected.append(projection.snapshot()))
    thread.start()
    assert entered.wait(timeout=2.0)

    connect_and_prepare("conn-B")
    release.set()
    thread.join(timeout=2.0)
    assert not thread.is_alive()
    assert len(collected) == 1

    first_snap = collected[0]
    _assert_projection_signal_invariant(first_snap)

    stable_snap = projection.snapshot()
    _assert_projection_signal_invariant(stable_snap)
    assert stable_snap["acquisition"]["connected"] is True
    assert stable_snap["acquisition"]["connection_id"] == "conn-B"
    assert stable_snap["signal"]["acquisition_descriptor"]["connection_id"] == "conn-B"
    assert stable_snap["signal"]["readiness"]["ready"] is True
    assert stable_snap["signal"]["readiness"]["receipt"]["connection_id"] == "conn-B"


def test_projection_publishes_not_ready_without_conflicting_metadata_on_repeated_churn():
    from threading import Event as ThreadEvent, Thread
    from omnibci.application.events import AcquisitionSnapshot
    from omnibci.shared.events import Event, EventType

    projection, acquisition, signal_setup, _, _, connect_and_prepare = _projection_signal_harness()
    connect_and_prepare("conn-A")

    call_count = [0]
    attempt2_raw_ready = []
    entered_1, release_1 = ThreadEvent(), ThreadEvent()
    entered_2, release_2 = ThreadEvent(), ThreadEvent()
    original_read = signal_setup.read

    def churning_read(*args, **kwargs):
        call_count[0] += 1
        if call_count[0] == 1:
            entered_1.set()
            assert release_1.wait(timeout=2.0)
            return original_read(*args, **kwargs)
        result = original_read(*args, **kwargs)
        if call_count[0] == 2:
            # Compute a ready B result first, then invalidate B -> C before returning it
            # so only the final reconciliation safeguard can clear readiness.
            attempt2_raw_ready.append(result["readiness"]["ready"])
            entered_2.set()
            assert release_2.wait(timeout=2.0)
        return result

    signal_setup.read = churning_read
    collected = []
    thread = Thread(target=lambda: collected.append(projection.snapshot()))
    thread.start()

    assert entered_1.wait(timeout=2.0)
    connect_and_prepare("conn-B")
    release_1.set()

    assert entered_2.wait(timeout=2.0)
    acquisition.on_acquisition_state(
        Event(EventType.AcquisitionState, AcquisitionSnapshot(True, False, "conn-C"))
    )
    release_2.set()

    thread.join(timeout=2.0)
    assert not thread.is_alive()
    assert len(collected) == 1
    assert call_count[0] == 2
    assert attempt2_raw_ready == [True]

    churn_snap = collected[0]
    _assert_projection_signal_invariant(churn_snap)
    assert churn_snap["signal"]["readiness"]["ready"] is False
    assert churn_snap["signal"]["readiness"]["receipt"] is None

    connect_and_prepare("conn-C")
    stable_snap = projection.snapshot()
    _assert_projection_signal_invariant(stable_snap)
    assert stable_snap["acquisition"]["connection_id"] == "conn-C"
    assert stable_snap["signal"]["readiness"]["ready"] is True
    assert stable_snap["signal"]["readiness"]["receipt"]["connection_id"] == "conn-C"


@pytest.mark.parametrize("blocked_command", ["ConnectDataProvider", "GetSourceMetadata"])
def test_projection_completes_while_acquisition_worker_command_is_blocked(blocked_command):
    from threading import Event as ThreadEvent, Thread
    from omnibci.application.commands.acquisition_commands import ConnectDataProviderCommand
    from omnibci.shared.events import EventType

    projection, acquisition, _, executor, _, connect_and_prepare = _projection_signal_harness()
    connect_and_prepare("conn-A")

    command_entered, release_command = ThreadEvent(), ThreadEvent()
    original_request = executor.request.side_effect
    target_event = (
        EventType.ConnectDataProvider if blocked_command == "ConnectDataProvider" else EventType.GetSourceMetadata
    )

    def blocking_request(event_type, payload=None, *, timeout_s=None):
        if event_type is target_event:
            command_entered.set()
            assert release_command.wait(timeout=3.0)
        return original_request(event_type, payload, timeout_s=timeout_s)

    executor.request.side_effect = blocking_request

    worker_errors = []

    def run_command():
        try:
            if blocked_command == "ConnectDataProvider":
                asyncio.run(acquisition.handle_connect(ConnectDataProviderCommand(), prepare_processing=False))
            else:
                asyncio.run(acquisition.get_metadata(refresh=True))
        except BaseException as exc:
            worker_errors.append(exc)

    cmd_thread = Thread(target=run_command)
    cmd_thread.start()
    try:
        assert command_entered.wait(timeout=2.0)

        snap_result = []
        proj_done = ThreadEvent()

        def run_projection():
            snap_result.append(projection.snapshot())
            proj_done.set()

        proj_thread = Thread(target=run_projection)
        proj_thread.start()
        try:
            assert proj_done.wait(timeout=1.5), (
                f"Projection blocked behind in-flight {blocked_command}"
            )
            _assert_projection_signal_invariant(snap_result[0])
        finally:
            release_command.set()
            proj_thread.join(timeout=2.0)
            assert not proj_thread.is_alive()
    finally:
        release_command.set()
        cmd_thread.join(timeout=2.0)
        assert not cmd_thread.is_alive()
    assert worker_errors == []


@pytest.mark.asyncio
async def test_readonly_status_and_projection_do_not_mutate_owners_or_cause_spurious_409(
    engine_service, acquisition_service, stimulation_service, stimulation_host,
    stimulation_snapshot, actuation_service, actuation_host,
):
    import contextvars
    from threading import Event as ThreadEvent, Thread
    from omnibci.application.commands.stimulation_commands import StartStimulationCommand
    from omnibci.application.configuration.errors import ProfileRevisionConflict

    stimulation_host.is_peer_connected.return_value = True
    actuation_host.is_peer_connected.return_value = True
    await stimulation_service.handle_start_stimulation(
        StartStimulationCommand(), settings_snapshot=stimulation_snapshot,
    )
    await actuation_service.start(
        {"ACTUATION.auto_spawn": False, "CONFIG.module_revisions": {"actuation": "a" * 64}},
    )

    engine_service._engine = MagicMock()
    engine_service._running = True
    engine_service._accepting_commands = True
    engine_service._engine_thread = MagicMock(is_alive=lambda: True)
    engine_service._engine.is_module_running.return_value = False

    projection = RuntimeStateProjection(
        instance_id="inst-readonly",
        engine=engine_service,
        acquisition=acquisition_service,
        stimulation=stimulation_service,
        actuation=actuation_service,
    )
    gate = engine_service.admission

    class TrackedOwners(dict):
        mutations = 0

        def __setitem__(self, key, value):
            self.mutations += 1
            super().__setitem__(key, value)

        def pop(self, *args):
            self.mutations += 1
            return super().pop(*args)

    tracked = TrackedOwners(gate._owners)
    gate._owners = tracked

    # Hold an acquisition command so stop_transition("engine") genuinely suspends on waiter.wait().
    acq_reservation = gate.reserve_command("acquisition")
    stop_entered = asyncio.Event()

    async def stop_engine():
        async with gate.stop_transition("engine"):
            stop_entered.set()

    stop_task = asyncio.create_task(stop_engine())
    await asyncio.sleep(0)
    assert len(gate._waiters) == 1
    assert not stop_entered.is_set()

    (_, waiter_event) = next(iter(gate._waiters))
    wakeups = 0
    original_set = waiter_event.set

    def counted_set():
        nonlocal wakeups
        wakeups += 1
        return original_set()

    waiter_event.set = counted_set  # type: ignore[method-assign]

    before_mutations = tracked.mutations
    for _ in range(5):
        stim_status = contextvars.Context().run(stimulation_service.status, True)
        act_status = contextvars.Context().run(actuation_service.status, True)
        snap = contextvars.Context().run(projection.snapshot)
        assert stim_status["engine_linked"] is True
        assert act_status["engine_linked"] is True
        assert snap["stimulation"]["engine_linked"] is True
        assert snap["actuation"]["engine_linked"] is True

    await asyncio.sleep(0)
    assert tracked.mutations == before_mutations
    assert wakeups == 0

    gate.release_reservation(acq_reservation)
    await asyncio.wait_for(stop_task, timeout=1.0)
    assert stop_entered.is_set()

    # Concurrent status polling on a worker thread must cause 0 spurious 409s during 1,000 transitions.
    stop_polling = ThreadEvent()
    poll_started = ThreadEvent()
    poll_count = 0
    poll_errors: list[BaseException] = []

    def poll_loop():
        nonlocal poll_count
        try:
            while not stop_polling.is_set():
                stimulation_service.status(True)
                actuation_service.status(True)
                poll_count += 1
                poll_started.set()
        except BaseException as exc:
            poll_errors.append(exc)
            poll_started.set()

    poller = Thread(target=poll_loop, daemon=True)
    poller.start()
    try:
        assert poll_started.wait(timeout=2.0)
        conflicts = 0
        for idx in range(1000):
            if idx == 500:
                poll_started.clear()
                assert poll_started.wait(timeout=2.0)
            for role in ("stimulation", "actuation"):
                try:
                    reservation = gate.reserve_transition(role)
                except ProfileRevisionConflict:
                    conflicts += 1
                else:
                    gate.release_reservation(reservation)
        assert conflicts == 0
        assert poll_count >= 2
    finally:
        stop_polling.set()
        poller.join(timeout=2.0)
        assert not poller.is_alive()
    assert poll_errors == []
