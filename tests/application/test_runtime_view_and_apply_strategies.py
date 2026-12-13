"""Tests for read-only EngineRuntimeView, private acquisition lock serialization, and split apply strategies."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from omnibci.application.commands.acquisition_commands import ConnectDataProviderCommand
from omnibci.application.configuration.definitions import PreparedModuleConfig
from omnibci.application.events import CommandResult, StreamDrainReceipt
from omnibci.application.ports.runtime_view import EngineRuntimeView
from omnibci.application.queries.acquisition_queries import AcquisitionStatusResult
from omnibci.application.runtime_admission import RuntimeAdmission
from omnibci.application.services.acquisition_service import AcquisitionAppService
from omnibci.application.services.command_result_service import CommandTimeoutError
from omnibci.application.services.engine_service import NeuroEngineService
from omnibci.application.services.runtime_apply_service import (
    RuntimeApplyCoordinator,
    RuntimeApplyFailure,
)
from omnibci.application.services.runtime_apply_strategies import (
    RestoreState,
    rebuild_acquisition_module,
    rebuild_engine_foundation,
)
from omnibci.application.services.runtime_configuration_service import RuntimeConfigurationService
from omnibci.application.services.signal_setup_service import SignalSetupService
from omnibci.application.source_metadata import source_descriptor
from omnibci.domain.channel_mapping import ChannelBinding, ProcessingInput
from omnibci.domain.ports.acquisition import SourceCheckpoint, SourceObservation
from omnibci.domain.signal_info import ChannelDescriptor, SignalInfo
from omnibci.shared.events import EventType


def _sample_config(generation: str = "gen-1") -> PreparedModuleConfig:
    return PreparedModuleConfig.from_snapshot({
        "CONFIG.generation": generation,
        "CONFIG.engine_revision": "e" * 64,
        "CONFIG.module_revisions": {"acquisition": "a" * 64, "processing": "p" * 64},
        "PLUGINS.bindings": [
            {
                "slot": "acquisition.source",
                "kind": "acquisition",
                "selection": {
                    "package_id": "test.source",
                    "contribution_id": "default",
                    "version": "1.0.0",
                },
                "parameters": {"sample_rate": 250},
            }
        ],
    })


def test_engine_runtime_view_is_read_only_and_returns_detached_binding() -> None:
    engine = NeuroEngineService(lambda _snapshot: MagicMock())
    engine._running = True
    engine._accepting_commands = True
    engine._engine = MagicMock(is_module_running=lambda module: module == "acquisition")
    engine._engine_thread = MagicMock(is_alive=lambda: True)
    engine._applied_config = _sample_config("gen-live")

    view = EngineRuntimeView(engine)
    assert view.is_engine_ready is True
    assert view.generation == "gen-live"
    assert view.is_module_running("acquisition") is True
    assert view.is_module_running("processing") is False
    assert view.admission is engine.admission
    assert view.applied_config == engine.applied_config
    assert view.applied_snapshot == engine.applied_snapshot

    binding = view.acquisition_binding()
    assert binding is not None
    assert binding["parameters"]["sample_rate"] == 250
    binding["parameters"]["sample_rate"] = 9999
    fresh = view.acquisition_binding()
    assert fresh is not None
    assert fresh["parameters"]["sample_rate"] == 250

    with view.acquisition_owner_guard() as (guarded_binding, guarded_gen):
        assert guarded_binding is not None
        assert guarded_binding["slot"] == "acquisition.source"
        assert guarded_gen == "gen-live"

    for forbidden in (
        "dispatch",
        "start_for_configuration",
        "stop_for_configuration",
        "acknowledge_configuration",
        "handle_start_engine",
        "handle_stop_engine",
        "stop_module",
    ):
        assert not hasattr(view, forbidden)


def test_engine_runtime_view_handles_minimal_test_doubles() -> None:
    minimal = SimpleNamespace(
        is_engine_ready=False,
        applied_snapshot=None,
        generation="gen-stub",
        admission=None,
    )
    view = EngineRuntimeView(minimal)
    assert view.is_engine_ready is False
    assert view.applied_config is None
    assert view.applied_snapshot is None
    assert view.generation == "gen-stub"
    assert view.is_module_running("acquisition") is False
    assert view.acquisition_binding() is None
    with view.acquisition_owner_guard() as (binding, generation):
        assert binding is None
        assert generation == "gen-stub"


@pytest.mark.asyncio
async def test_build_container_uses_read_only_runtime_view_without_circular_setters(
    tmp_path, monkeypatch,
) -> None:
    from omnibci.bootstrap import build_container

    monkeypatch.setenv("OMNIBCI_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("OMNIBCI_PLUGIN_DIR", str(tmp_path / "plugins"))
    container = await build_container()
    try:
        assert container.signal_setup_service is not None
        assert container.runtime_configuration is not None
        assert isinstance(container.signal_setup_service.engine, EngineRuntimeView)
        assert container.acquisition_service._prepare_signal is None
        assert not hasattr(container.acquisition_service, "lifecycle_lock")
        assert container.acquisition_service._metadata_binding is not None
        assert container.acquisition_service._owner_guard is not None
        assert (
            container.runtime_configuration.executor.signal_try_preparer
            == container.signal_setup_service.try_prepare
        )
    finally:
        await container.engine_service.shutdown()


@pytest.mark.asyncio
async def test_run_serialized_orders_operations_against_private_acquisition_lifecycle_lock() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    order: list[str] = []

    async def slow_request(event_type, payload=None, *, timeout_s=None):
        if event_type is EventType.ConnectDataProvider:
            order.append("connect-start")
            entered.set()
            await release.wait()
            order.append("connect-end")
            return CommandResult("c1", event_type.name, True, data={})
        raise AssertionError(f"Unexpected command {event_type}")

    executor = SimpleNamespace(request=slow_request)
    service = AcquisitionAppService(executor)
    assert not hasattr(service, "lifecycle_lock")
    assert isinstance(service._lifecycle_lock, asyncio.Lock)

    connect_task = asyncio.create_task(
        service.handle_connect(ConnectDataProviderCommand(), prepare_processing=False)
    )
    await asyncio.wait_for(entered.wait(), timeout=2.0)

    async def serialized_step() -> str:
        order.append("serialized")
        return "ok"

    serialized_task = asyncio.create_task(service.run_serialized(serialized_step))
    await asyncio.sleep(0)
    assert not serialized_task.done()

    release.set()
    await asyncio.wait_for(connect_task, timeout=2.0)
    assert await asyncio.wait_for(serialized_task, timeout=2.0) == "ok"
    assert order == ["connect-start", "connect-end", "serialized"]
    assert not service._lifecycle_lock.locked()

    async def failing_step() -> None:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await service.run_serialized(failing_step)
    assert not service._lifecycle_lock.locked()


@pytest.mark.asyncio
async def test_execute_current_uses_explicit_acquisition_status_query() -> None:
    from omnibci.application.configuration.models import ActivationSet, EngineSettings, ModuleActivation, ProfileBinding
    from omnibci.application.configuration.service import ConfigurationService
    from omnibci.application.plugin_management.identity import PluginSelection

    module = ModuleActivation(
        "acquisition",
        {},
        (
            ProfileBinding(
                slot="acquisition.source",
                kind="acquisition",
                profile_id=None,
                selection=PluginSelection("test.source", "default", "1.0.0"),
                parameters={},
                configuration_version=1,
            ),
        ),
    )
    engine_settings = EngineSettings({})
    profiles = MagicMock(spec=ConfigurationService)
    profiles.get_module.side_effect = lambda section: module if section == "acquisition" else None
    profiles.get_engine.return_value = engine_settings
    profiles.selected_configuration.side_effect = lambda modules: ActivationSet(
        {section: profiles.get_module(section) for section in modules}, engine_settings
    )
    profiles.propose.return_value = module

    engine = SimpleNamespace(
        admission=RuntimeAdmission(),
        is_engine_ready=True,
        generation="gen-1",
        applied_revisions={"acquisition": module.revision, "engine": engine_settings.revision},
        applied_snapshot={},
        restart_blocked=False,
        runtime_package_snapshots=(),
        is_module_running=lambda _module: False,
        is_peer_connected=lambda _peer: False,
    )
    status_calls = 0

    def acquisition_status() -> AcquisitionStatusResult:
        nonlocal status_calls
        status_calls += 1
        return AcquisitionStatusResult(connected=True, streaming=False)

    # Deliberately omit executor.acquisition to prove RuntimeConfigurationService uses the explicit query.
    executor = SimpleNamespace(
        active_kinds=lambda _activation: {"acquisition"},
        acquisition_status=acquisition_status,
        execute=AsyncMock(),
        execute_current_action=AsyncMock(),
        prepare_processing=AsyncMock(),
    )
    svc = RuntimeConfigurationService(profiles, engine, executor=executor)
    result = await svc.execute_current(
        "acquisition",
        "connect",
        operation_id=str(uuid4()),
        configuration={"expected_revision": module.revision, "settings": {}, "bindings": []},
    )
    assert status_calls == 1
    assert result["status"] == "failed"
    assert "Stop reading and disconnect" in result["error"]
    executor.execute.assert_not_called()


@pytest.mark.asyncio
async def test_restore_source_and_start_reading_preserve_explicit_signal_preparation_order() -> None:
    events: list[str] = []
    fail_stream = False

    class StubAcquisition:
        async def handle_connect(self, _cmd, *, prepare_processing: bool = True) -> None:
            assert prepare_processing is False
            events.append("connect")

        async def handle_start_stream(self, _cmd, *, prepare_processing: bool = True) -> None:
            assert prepare_processing is False
            events.append("start_stream")
            if fail_stream:
                raise CommandTimeoutError("cmd-timeout", "StartStream", 0.1)

        def handle_get_status(self, _query) -> AcquisitionStatusResult:
            return AcquisitionStatusResult(connected=True, streaming=False, connection_id="conn-1")

        async def prepare_processing(self) -> None:
            raise AssertionError("Coordinator and Engine should call signal_setup directly when wired")

    async def try_prepare() -> dict[str, str]:
        events.append("try_prepare")
        return {"status": "ready"}

    config = _sample_config("gen-1")
    checkpoint = SourceCheckpoint(
        resource_id="file.bdf",
        resource_revision="rev-1",
        state={"position": 100},
    )

    async def cmd_request(event_type, _payload=None, **_kwargs):
        events.append(event_type.name)
        if event_type is EventType.GetSourceCheckpoint:
            return CommandResult(
                "c1",
                event_type.name,
                True,
                data={
                    "generation": "gen-1",
                    "engine_revision": "e" * 64,
                    "acquisition_revision": "a" * 64,
                    "resume_mode": "checkpoint",
                    "checkpoint": {
                        "resource_id": "file.bdf",
                        "resource_revision": "rev-1",
                        "state": {"position": 0},
                    },
                },
            )
        if event_type is EventType.RestoreSourceCheckpoint:
            return CommandResult(
                "c2",
                event_type.name,
                True,
                data={
                    "generation": "gen-1",
                    "engine_revision": "e" * 64,
                    "acquisition_revision": "a" * 64,
                    "restored": True,
                },
            )
        raise AssertionError(f"Unexpected command {event_type}")

    coordinator = RuntimeApplyCoordinator(
        MagicMock(),
        MagicMock(),
        StubAcquisition(),
        MagicMock(),
        SimpleNamespace(request=cmd_request),
        repository=MagicMock(),
        signal_try_preparer=try_prepare,
    )

    # Best-effort try_prepare runs immediately after reconnect (before checkpoint restore)
    # and again after confirmed StartStream, preserving baseline sequencing.
    assert await coordinator.restore_source(config, RestoreState(connected=True, streaming=True), checkpoint) is True
    await coordinator.resume_stream(RestoreState(connected=True, streaming=True))
    assert events == [
        "connect",
        "try_prepare",
        "GetSourceCheckpoint",
        "RestoreSourceCheckpoint",
        "start_stream",
        "try_prepare",
    ]

    # An unconfirmed StartStream must not run post-start try_prepare.
    events.clear()
    fail_stream = True
    with pytest.raises(CommandTimeoutError):
        await coordinator.resume_stream(RestoreState(connected=True, streaming=True))
    assert events == ["start_stream"]
    fail_stream = False

    # NeuroEngineService.start_reading() invokes signal_setup.try_prepare() after releasing acquisition ownership.
    engine = NeuroEngineService(lambda _snapshot: MagicMock())
    engine._running = True
    engine._accepting_commands = True
    engine._engine = MagicMock()
    engine._engine_thread = MagicMock(is_alive=lambda: True)
    engine._applied_config = config
    ownership_during_prepare: list[bool] = []

    async def signal_try_prepare() -> dict[str, str]:
        ownership_during_prepare.append(engine.admission.owns("acquisition"))
        return {"status": "ready"}

    engine.configure_modules(
        StubAcquisition(),
        MagicMock(),
        SimpleNamespace(try_prepare=signal_try_prepare),
        None,
    )
    events.clear()
    await engine.start_reading(
        expected_revision=config.module_revision("acquisition"),
        generation="gen-1",
        connection_id="conn-1",
    )
    assert events == ["start_stream"]
    assert ownership_during_prepare == [False]


@pytest.mark.asyncio
async def test_streaming_rebuild_detects_source_drift_across_checkpoint_restore_and_rolls_back() -> None:
    """Best-effort prepare right after reconnect establishes fingerprint so drift after checkpoint restore rolls back."""
    from omnibci.application.configuration.models import ActivationSet, ModuleActivation, ProfileBinding
    from omnibci.application.plugin_management.identity import PluginSelection

    setup = ProcessingInput(outputs=(ChannelBinding("O1", "channel-0"),)).to_dict()
    old_rev = "a" * 64
    new_rev = "b" * 64
    proc_rev = "p" * 64
    eng_rev = "e" * 64

    def make_config(acq_rev: str) -> PreparedModuleConfig:
        return PreparedModuleConfig.from_snapshot({
            "CONFIG.generation": "gen-1",
            "CONFIG.engine_revision": eng_rev,
            "CONFIG.module_revisions": {"acquisition": acq_rev, "processing": proc_rev},
            "PLUGINS.bindings": [
                {
                    "slot": "acquisition.source",
                    "kind": "acquisition",
                    "selection": {"package_id": "test.source", "contribution_id": "default", "version": "1.0.0"},
                    "parameters": {},
                },
                {
                    "slot": "processing.decoder",
                    "kind": "decoder",
                    "processing_input": setup,
                    "selection": {"package_id": "test.decoder", "contribution_id": "default", "version": "1.0.0"},
                    "parameters": {},
                },
            ],
        })

    def make_descriptor(sample_rate: int, connection_id: str) -> dict:
        descriptor = source_descriptor(
            SourceObservation(
                native_text="native",
                signal_info=SignalInfo(
                    sample_rate=sample_rate,
                    channels=(ChannelDescriptor("O1", signal_type="eeg", unit="uV", index=0, channel_id="channel-0"),),
                ),
                native_event="final-row",
                provenance="protocol-defined",
            ),
            source_id="test.source/default@1.0.0",
            connection_id=connection_id,
        )
        assert descriptor is not None
        return descriptor

    admission = RuntimeAdmission()

    class LiveState:
        config: PreparedModuleConfig = make_config(old_rev)
        rate: int = 250
        connection_id: str = "conn-1"
        connected: bool = True
        streaming: bool = True

    state = LiveState()

    class LiveEngine:
        def __init__(self) -> None:
            self.admission = admission
            self.is_engine_ready = True
            self.restart_blocked = False
            self.stopped = 0
            self.started: list[str | None] = []

        @property
        def applied_config(self) -> PreparedModuleConfig:
            return state.config

        @property
        def applied_snapshot(self):
            return state.config.to_runtime_snapshot()

        @property
        def generation(self) -> str:
            return "gen-1"

        def is_module_running(self, module: str) -> bool:
            return module in ("acquisition", "processing")

        def prepare_module_config(self, cfg: PreparedModuleConfig, _modules) -> PreparedModuleConfig:
            return cfg

        def acknowledge_configuration(self, cfg: PreparedModuleConfig, *, modules=None) -> None:
            state.config = cfg

        async def stop_module_for_configuration(self, _module: str) -> None:
            self.stopped += 1

        async def start_module_for_configuration(self, _module: str, cfg: PreparedModuleConfig) -> None:
            self.started.append(cfg.module_revision("acquisition"))

    live_engine = LiveEngine()
    acq_lock = asyncio.Lock()

    class StubAcquisition:
        async def run_serialized(self, op):
            async with acq_lock:
                return await op()

        def handle_get_status(self, _query) -> AcquisitionStatusResult:
            return AcquisitionStatusResult(
                connected=state.connected, streaming=state.streaming, connection_id=state.connection_id,
            )

        async def handle_stop_and_drain(self) -> StreamDrainReceipt:
            state.streaming = False
            return StreamDrainReceipt("gen-1", old_rev, 5, 1, False, engine_revision=eng_rev, processing_revision=proc_rev)

        async def handle_connect(self, _cmd, *, prepare_processing: bool = True) -> None:
            assert prepare_processing is False
            state.connected = True
            state.connection_id = "conn-2" if state.config.module_revision("acquisition") == new_rev else "conn-3"
            state.rate = 250

        async def handle_start_stream(self, _cmd, *, prepare_processing: bool = True) -> None:
            assert prepare_processing is False
            state.streaming = True

        async def get_descriptor(self, *, refresh: bool = False) -> dict:
            return make_descriptor(state.rate, state.connection_id)

        def cached_descriptor_for(self, _binding) -> dict:
            return make_descriptor(state.rate, state.connection_id)

    async def cmd_request(event_type, payload=None, **_kwargs):
        acq_rev = state.config.module_revision("acquisition")
        if event_type is EventType.GetSourceCheckpoint:
            pos = 100 if acq_rev == old_rev else 0
            return CommandResult(
                "c", event_type.name, True,
                data={
                    "generation": "gen-1", "engine_revision": eng_rev, "acquisition_revision": acq_rev,
                    "resume_mode": "checkpoint",
                    "checkpoint": {
                        "resource_id": "file.bdf",
                        "resource_revision": "rev-1",
                        "state": {"position": pos},
                    },
                },
            )
        if event_type is EventType.RestoreSourceCheckpoint:
            # Candidate source drifts sample rate upon checkpoint restoration; original stays stable.
            if acq_rev == new_rev:
                state.rate = 500
            return CommandResult(
                "c", event_type.name, True,
                data={"generation": "gen-1", "engine_revision": eng_rev, "acquisition_revision": acq_rev, "restored": True},
            )
        if event_type is EventType.PrepareSignalProcessing:
            return CommandResult("c", event_type.name, True, data=deepcopy(payload["receipt"]))
        if event_type is EventType.AttachProcessingInput:
            return CommandResult("c", event_type.name, True, data={**deepcopy(payload), "attached": True, "last_sequence": 0})
        if event_type is EventType.DetachProcessingInput:
            return CommandResult(
                "c", event_type.name, True,
                data=StreamDrainReceipt("gen-1", acq_rev, 0, 0, False, engine_revision=eng_rev, processing_revision=proc_rev).to_dict(),
            )
        raise AssertionError(f"Unexpected command {event_type}")

    profiles = SimpleNamespace(
        selected_configuration=lambda _mods: ActivationSet({}, None),
        materialize=lambda activation, generation=None: make_config(new_rev).to_runtime_snapshot(),
        get_plugin_configuration=lambda *_args: SimpleNamespace(channel_requirements=None),
    )
    acquisition = StubAcquisition()
    commands = SimpleNamespace(request=cmd_request)
    signal_setup = SignalSetupService(profiles, EngineRuntimeView(live_engine), acquisition, commands)

    prev_binding = ProfileBinding(
        slot="acquisition.source", kind="acquisition", profile_id=None,
        selection=PluginSelection("test.source", "default", "1.0.0"), parameters={}, configuration_version=1,
    )
    previous_module = ModuleActivation("acquisition", {}, (prev_binding,))
    previous = ActivationSet({"acquisition": previous_module}, None)
    repository = MagicMock()
    repository.get_module.return_value = previous_module

    stored = SimpleNamespace(
        plan=SimpleNamespace(
            expected_revisions={"acquisition": previous_module.revision},
            target_revisions={"acquisition": new_rev},
        ),
        candidates={"acquisition": previous_module},
        engine=None,
    )
    coordinator = RuntimeApplyCoordinator(
        live_engine,
        profiles,
        acquisition,
        MagicMock(),
        commands,
        repository=repository,
        signal_preparer=signal_setup.prepare,
        signal_detacher=signal_setup.detach,
        signal_try_preparer=signal_setup.try_prepare,
    )
    with admission.transition(("acquisition", "processing")):
        with pytest.raises(RuntimeApplyFailure) as exc_info:
            await rebuild_acquisition_module(coordinator, stored, previous, lambda _stage: None)

    assert exc_info.value.rolled_back is True
    assert exc_info.value.recovery_required is False
    assert "metadata changed" in str(exc_info.value)
    assert live_engine.started == [new_rev, old_rev]
    assert state.config.module_revision("acquisition") == old_rev
    assert state.streaming is True


@pytest.mark.asyncio
async def test_coordinator_run_transaction_owns_unconfirmed_stream_start_recovery_policy(monkeypatch) -> None:
    """Real RuntimeApplyCoordinator.run_transaction() blocks rollback/replay/rewind on unconfirmed StartStream."""
    from omnibci.application.configuration.models import ActivationSet, ModuleActivation, ProfileBinding
    from omnibci.application.plugin_management.identity import PluginSelection

    config = _sample_config("gen-1")
    previous_binding = ProfileBinding(
        slot="acquisition.source",
        kind="acquisition",
        profile_id=None,
        selection=PluginSelection("test.source", "default", "1.0.0"),
        parameters={},
        configuration_version=1,
    )
    previous_module = ModuleActivation("acquisition", {}, (previous_binding,))
    previous = ActivationSet({"acquisition": previous_module}, None)
    stored = SimpleNamespace(
        plan=SimpleNamespace(
            expected_revisions={"acquisition": previous_module.revision},
            target_revisions={"acquisition": "b" * 64},
        ),
        candidates={"acquisition": previous_module},
        engine=None,
        activation_set=lambda _prev: previous,
    )

    def make_coordinator() -> tuple[RuntimeApplyCoordinator, MagicMock, AsyncMock, AsyncMock, AsyncMock]:
        engine = SimpleNamespace(
            admission=RuntimeAdmission(),
            applied_config=config,
            applied_snapshot=config.to_runtime_snapshot(),
            generation="gen-1",
            restart_blocked=False,
            is_module_running=lambda _m: True,
            prepare_module_config=lambda cfg, _mods: cfg,
            stop_module_for_configuration=AsyncMock(),
            start_module_for_configuration=AsyncMock(),
            acknowledge_configuration=MagicMock(),
            stop_for_configuration=AsyncMock(),
            start_for_configuration=AsyncMock(),
        )
        acquisition = SimpleNamespace(
            handle_get_status=lambda _q: AcquisitionStatusResult(connected=True, streaming=True),
            reset=MagicMock(),
        )
        repository = MagicMock()
        repository.get_module.return_value = previous_module
        profiles = SimpleNamespace(materialize=lambda _act, _gen=None: config.to_runtime_snapshot())
        coordinator = RuntimeApplyCoordinator(
            engine,
            profiles,
            acquisition,
            MagicMock(),
            MagicMock(),
            repository=repository,
        )
        restore_source = AsyncMock(return_value=True)
        restore_ready = AsyncMock(return_value=True)
        resume_stream = AsyncMock(side_effect=CommandTimeoutError("cmd-start", "StartStream", 0.1))
        rollback_spy = MagicMock()
        monkeypatch.setattr(coordinator, "quiesce", AsyncMock(return_value=None))
        monkeypatch.setattr(coordinator, "restore_source", restore_source)
        monkeypatch.setattr(coordinator, "restore_ready", restore_ready)
        monkeypatch.setattr(coordinator, "prepare_pipeline", AsyncMock())
        monkeypatch.setattr(coordinator, "resume_stream", resume_stream)
        monkeypatch.setattr(coordinator, "rollback_saved", rollback_spy)
        return coordinator, rollback_spy, restore_source, restore_ready, resume_stream

    acq_coord, acq_rollback, acq_restore_source, _, acq_resume = make_coordinator()
    with pytest.raises(RuntimeApplyFailure) as acq_exc:
        await rebuild_acquisition_module(acq_coord, stored, previous, lambda _stage: None)
    assert acq_exc.value.recovery_required is True
    assert acq_exc.value.rolled_back is False
    acq_rollback.assert_not_called()
    assert acq_restore_source.await_count == 1
    assert acq_resume.await_count == 1

    eng_coord, eng_rollback, _, eng_restore_ready, eng_resume = make_coordinator()
    with pytest.raises(RuntimeApplyFailure) as eng_exc:
        await rebuild_engine_foundation(eng_coord, stored, previous, lambda _stage: None)
    assert eng_exc.value.recovery_required is True
    assert eng_exc.value.rolled_back is False
    eng_rollback.assert_not_called()
    assert eng_restore_ready.await_count == 1
    assert eng_resume.await_count == 1
