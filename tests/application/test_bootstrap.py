"""
P4 tests — composition root wiring.

Covers the pure, I/O-free parts of omnibci.bootstrap:
  - assemble(): acquisition and live results use Engine while stimulation owns its IPC host.
  - register_engine_listeners(): registers read-model + extra subscriptions via
    engine.subscribe, in order, and no-ops when the engine isn't ready.

build_container() itself is not unit-tested here because it performs real
engine startup; assemble() is the seam that lets us test wiring without it.
"""
from __future__ import annotations

import pytest

from omnibci.bootstrap import (
    AppContainer,
    assemble,
    register_engine_listeners,
)
from omnibci.application.ports.engine_port import EnginePort
from omnibci.application.services.acquisition_service import AcquisitionAppService
from omnibci.application.services.stimulation_service import StimulationAppService
from omnibci.application.services.command_result_service import CommandResultBroker
from omnibci.application.services.results_service import ResultsService
from omnibci.shared.events import Event, EventType


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeEngine(EnginePort):
    """Engine stub recording subscribe() calls; lifecycle flags toggleable."""

    def __init__(self, initialized: bool = True, ready: bool = False):
        from omnibci.application.runtime_admission import RuntimeAdmission
        self.admission = RuntimeAdmission()
        self._initialized = initialized
        self._ready = ready
        self.subscriptions = []
        self.generation = "test-generation"

    def dispatch(self, event: Event) -> None:  # unused here
        pass

    @property
    def is_initialized(self) -> bool:
        return self._initialized

    @property
    def is_engine_ready(self) -> bool:
        return self._ready

    def subscribe(self, event_type, handler) -> None:
        self.subscriptions.append((event_type, handler))

    def on_peer_delivery_fault(self, event):
        pass

    def read_acquisition_preview(self, capture_id, sequence_id=None) -> dict:
        raise NotImplementedError("Preview reads are not exercised by this wiring fake")


def _container(engine) -> AppContainer:
    from omnibci.infrastructure.stimulation.process_manager import StimulationProcessManager
    command_results = CommandResultBroker(engine)
    return AppContainer(
        engine_service=engine,
        acquisition_service=AcquisitionAppService(
            command_results,
        ),
        stimulation_service=StimulationAppService(engine),
        stimulation_process_manager=StimulationProcessManager(),
        results_service=ResultsService(lambda: engine.generation),
        command_results=command_results,
    )


# ---------------------------------------------------------------------------
# assemble()
# ---------------------------------------------------------------------------

class TestAssemble:
    def test_acquisition_and_stimulation_dispatch_to_their_owners(self):
        engine = FakeEngine()
        c = assemble(engine)
        assert c.acquisition_service._command_executor is c.command_results
        assert c.actuation_service._host is c.ipc_runtime
        assert c.stimulation_service._host is c.ipc_runtime
        assert c.stimulation_service._command_results._dispatcher is c.ipc_runtime
        assert c.engine_service is engine
        assert c.acquisition_service._preview_provider == engine.read_acquisition_preview
        engine.generation = "next-generation"
        assert c.acquisition_service._generation_provider() == "next-generation"

    def test_results_follow_the_same_engine(self):
        engine = FakeEngine()
        c = assemble(engine)
        assert c.results_service.snapshot()["generation"] == engine.generation
        engine.generation = "next-generation"
        assert c.results_service.snapshot()["generation"] == "next-generation"

    @pytest.mark.asyncio
    async def test_container_start_and_stop_encapsulate_ipc_and_listeners(self):
        from unittest.mock import MagicMock

        engine = FakeEngine(initialized=True)
        ipc = MagicMock()
        ipc.has_owned_resources = True
        container = assemble(engine, ipc_runtime=ipc)
        ack_handler = lambda _event: None
        trial_handler = lambda _event: None

        registered = container.start(
            ipc_subscriptions=[(EventType.StimulationAck, ack_handler)],
            engine_subscriptions=[(EventType.TrialCompleted, trial_handler)],
        )
        assert registered == 6
        ipc.start.assert_called_once()
        assert (EventType.StimulationAck, ack_handler) in [call.args for call in ipc.subscribe.call_args_list]
        assert (EventType.TrialCompleted, trial_handler) in engine.subscriptions

        errors = await container.stop()
        assert errors == []
        ipc.stop.assert_called_once()


# ---------------------------------------------------------------------------
# register_engine_listeners()
# ---------------------------------------------------------------------------

class TestRegisterListeners:
    @pytest.mark.asyncio
    async def test_repeated_container_start_cannot_duplicate_trial_forwarding(self):
        from unittest.mock import Mock
        from omnibci.application.events import TrialOutcome
        from omnibci.domain.classification import Classification

        engine = FakeEngine(ready=True)
        container = assemble(engine, ipc_runtime=Mock(has_owned_resources=False))
        container.actuation_service.on_trial_completed = Mock()
        container.stimulation_service.on_trial_completed = Mock()
        container.start()
        with pytest.raises(RuntimeError, match="already"):
            container.start()
        event = Event(EventType.TrialCompleted, TrialOutcome(engine.generation, 1, Classification(1, 1)))
        for kind, handler in engine.subscriptions:
            if kind == event.type:
                handler(event)
        container.actuation_service.on_trial_completed.assert_called_once()
        container.stimulation_service.on_trial_completed.assert_called_once()
        await container.stop()

    def test_processing_input_fault_updates_its_read_model(self):
        from unittest.mock import Mock

        engine = FakeEngine(initialized=True)
        container = _container(engine)
        container.signal_setup_service = Mock()
        register_engine_listeners(container)
        assert (EventType.ProcessingInputFault, container.signal_setup_service.on_input_fault) in engine.subscriptions

    def test_registers_readmodel_then_extra_in_order(self):
        # Listener wiring is valid after graph construction and deliberately
        # does not require the runtime-ready state.
        engine = FakeEngine(initialized=True, ready=False)
        container = _container(engine)

        def broadcaster_handler(event):
            pass

        extra = [(EventType.TrialCompleted, broadcaster_handler)]
        count = register_engine_listeners(container, extra)

        assert count == 6
        registered_types = [t for t, _ in engine.subscriptions]
        assert registered_types == [
            EventType.CommandResult,
            EventType.TrialCompleted,
            EventType.TrialCompleted,
            EventType.EpochProcessed,
            EventType.AcquisitionState,
            EventType.TrialCompleted,
        ]
        assert engine.subscriptions[1][1] == container.results_service.on_trial_completed
        assert engine.subscriptions[3][1] == container.results_service.on_epoch_processed
        assert engine.subscriptions[4][1] == container.acquisition_service.on_acquisition_state
        assert engine.subscriptions[5][1] is broadcaster_handler

    def test_default_subscriptions_without_extra(self):
        engine = FakeEngine(initialized=True, ready=False)
        count = register_engine_listeners(_container(engine))
        assert count == 5

    def test_noop_when_engine_not_initialized(self):
        engine = FakeEngine(initialized=False)
        count = register_engine_listeners(_container(engine))
        assert count == 0
        assert engine.subscriptions == []


@pytest.fixture
def bootstrap_settings(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from omnibci import bootstrap
    from omnibci.application.configuration.definitions import SERVER_STARTUP_DEFAULTS
    from omnibci.infrastructure.repositories.configuration_repository import TomlConfigurationRepository

    settings = TomlConfigurationRepository()
    settings.save_server(SERVER_STARTUP_DEFAULTS, expected_revision=settings.read_server()[1])
    monkeypatch.setenv("OMNIBCI_PLUGIN_DIR", str(tmp_path / "plugins"))
    builder = Mock(side_effect=AssertionError("Bootstrap must not construct a worker graph"))
    monkeypatch.setattr(bootstrap, "NeuroEngineBuilder", builder)
    yield settings
    builder.assert_not_called()


def _toml_files(root):
    return {path: path.read_bytes() for path in root.rglob("*.toml")}


def _configure(container):
    from tests.plugin_configuration_helpers import accept_profiles

    return accept_profiles(container.configuration_service, (
        ("acquisition.source", "acquisition", "file_reader", {
            "data_file_path": "recordings/custom.cnt", "sample_rate": 256,
            "channel_count": 5, "file_reader_chunk_size": 17,
        }),
        ("processing.decoder", "decoder", "THUBCI_SSVEP_classic40FBCCA", {
            "window_duration": 4.25, "offset_time": 0.15,
        }),
        ("processing.epoch_detector", "epoch_detector", "DEFAULT_EPOCH_DETECTOR", {}),
        ("stimulation.paradigm", "paradigm", "STIMULATION_THUBCI_SSVEP_classic40", {}),
    ))


@pytest.mark.asyncio
async def test_saved_edits_do_not_change_explicitly_selected_startup():
    from omnibci.bootstrap import build_container

    container = await build_container()
    try:
        profiles = container.configuration_service
        accepted = _configure(container)
        before = container.engine_service._module_snapshot_provider("acquisition")
        source = next(binding for binding in accepted.bindings() if binding.kind == "acquisition")
        profile = profiles.repository.get_profile(source.profile_id)
        parameters = {**profile.parameters, "sample_rate": 250}
        profiles.update(profile.profile_id, name="Saved edit", parameters=parameters,
                        expected_revision=profile.revision)

        assert container.engine_service._module_snapshot_provider("acquisition") == before
        assert before["CONFIG.module_revisions"]["acquisition"] == accepted.modules["acquisition"].revision
        assert [binding["slot"] for binding in before["PLUGINS.bindings"]] == ["acquisition.source"]
        assert container.engine_service._snapshot_provider()["PLUGINS.bindings"] == []
    finally:
        await container.engine_service.shutdown()


@pytest.mark.asyncio
async def test_fresh_installation_does_not_select_plugins():
    from omnibci.bootstrap import build_container

    container = await build_container()
    try:
        profiles = container.configuration_service
        assert all(value is None for value in profiles.selected_configuration().revisions().values())
        assert profiles.repository.list_profiles() == []
        assert container.acquisition_service._device_metadata() == (None, None, None)
        snapshot = container.engine_service._snapshot_provider()
        assert snapshot["PLUGINS.bindings"] == []
        assert profiles.repository.get_engine() is not None
        assert all(module is None for module in profiles.selected_configuration().modules.values())
    finally:
        await container.engine_service.shutdown()


def test_status_reads_applied_values_while_engine_running():
    from unittest.mock import Mock
    from omnibci.application.configuration.models import ActivationSet
    from omnibci.bootstrap import _RuntimeSettings

    engine = Mock(is_engine_ready=True, applied_snapshot={"ACQUISITION.sample_rate": 250})
    profiles = Mock()
    profiles.selected_configuration.return_value = ActivationSet({}, None)
    profiles.materialize.return_value = {"ACQUISITION.sample_rate": 1000}
    view = _RuntimeSettings(engine, profiles)
    assert view.get("ACQUISITION.sample_rate") == 250
    profiles.materialize.assert_not_called()
    engine.is_engine_ready = False
    assert view.get("ACQUISITION.sample_rate") == 1000


@pytest.mark.asyncio
async def test_stream_prepares_only_processing_and_keeps_receipt(monkeypatch):
    from unittest.mock import Mock
    from omnibci.application.services.signal_setup_service import SignalSetupService
    from omnibci.bootstrap import build_container

    calls = []
    plan = {"schema_version": 2}

    async def fake_prepare(self):
        calls.append("processing")
        return plan

    monkeypatch.setattr(SignalSetupService, "prepare", fake_prepare)
    container = await build_container()
    try:
        container.actuation_process_manager.start = Mock()

        assert container.acquisition_service._prepare_signal is None
        assert await container.runtime_configuration.executor.prepare_processing() == plan
        assert await container.engine_service._try_prepare_processing() == plan
        assert calls == ["processing", "processing"]
        container.actuation_process_manager.start.assert_not_called()
    finally:
        await container.engine_service.shutdown()


@pytest.mark.asyncio
async def test_metadata_binding_uses_the_running_source_without_reading_saved_profiles():
    from unittest.mock import Mock
    from omnibci.bootstrap import _acquisition_binding, build_container

    container = await build_container()
    try:
        profiles = container.configuration_service
        accepted = _configure(container)
        binding = next(item for item in accepted.bindings() if item.slot == "acquisition.source")
        engine = Mock(applied_snapshot=profiles.materialize(accepted))
        assert _acquisition_binding(engine) == binding.to_dict()
        profile = profiles.repository.get_profile(binding.profile_id)
        profiles.update(profile.profile_id, name=profile.name,
                        parameters={**profile.parameters, "sample_rate": 250}, expected_revision=profile.revision)
        assert _acquisition_binding(engine) == binding.to_dict()
        engine.applied_snapshot = None
        assert _acquisition_binding(engine) is None
    finally:
        await container.engine_service.shutdown()


@pytest.mark.asyncio
async def test_server_restart_changes_command_timeout_without_blocking_engine_review(bootstrap_settings):
    from omnibci.bootstrap import build_container
    from omnibci.infrastructure.config_paths import config_root

    first = await build_container()
    before = _configure(first)
    bootstrap_settings.save_server({"NEUROENGINE.command_timeout_s": 15.0},
                                   expected_revision=bootstrap_settings.read_server()[1])
    original_files = _toml_files(config_root())

    plan = first.runtime_configuration.plan("engine", [], expected_revision=before.engine.revision,
                                            settings=before.engine.settings)
    assert plan.target_revisions["engine"] == before.engine.revision
    assert not plan.errors
    assert first.command_results._timeout_s == 10.0
    assert _toml_files(config_root()) == original_files

    await first.engine_service.shutdown()
    restarted = await build_container()
    try:
        assert restarted.command_results._timeout_s == 15.0
        plan = restarted.runtime_configuration.plan("engine", [], expected_revision=before.engine.revision,
                                                    settings=before.engine.settings)
        assert plan.target_revisions["engine"] == before.engine.revision
        assert plan.changed_settings == ()
        assert not plan.errors
        assert _toml_files(config_root()) == original_files
    finally:
        await restarted.engine_service.shutdown()


@pytest.mark.asyncio
async def test_plugin_directory_edits_do_not_block_engine_review(bootstrap_settings, monkeypatch, tmp_path):
    from omnibci.bootstrap import build_container
    from omnibci.infrastructure.config_paths import config_root

    container = await build_container()
    try:
        before = _configure(container)
        bootstrap_settings.save_server({"PLUGINS.user_dir": str(tmp_path / "masked-by-environment")},
                                       expected_revision=bootstrap_settings.read_server()[1])
        original_files = _toml_files(config_root())

        plan = container.runtime_configuration.plan("engine", [], expected_revision=before.engine.revision,
                                                    settings=before.engine.settings)

        assert plan.target_revisions["engine"] == before.engine.revision
        assert not plan.errors
        monkeypatch.setenv("OMNIBCI_PLUGIN_DIR", str(tmp_path / "changed-effective-path"))
        plan = container.runtime_configuration.plan("engine", [], expected_revision=before.engine.revision,
                                                    settings=before.engine.settings)
        assert not plan.errors
        assert _toml_files(config_root()) == original_files
    finally:
        await container.engine_service.shutdown()


@pytest.mark.asyncio
async def test_existing_activation_keeps_its_revision_and_pinned_inputs(bootstrap_settings):
    from omnibci.bootstrap import build_container

    first = await build_container()
    profiles = first.configuration_service
    current = _configure(first)
    historical = current
    source = next(binding for binding in historical.bindings() if binding.kind == "acquisition")
    profile = profiles.repository.get_profile(source.profile_id)
    profiles.update(profile.profile_id, name="Saved source edit",
                    parameters={**profile.parameters, "sample_rate": 1024},
                    expected_revision=profile.revision)
    bootstrap_settings.save_server({"LOGGING.level": "DEBUG"},
                                   expected_revision=bootstrap_settings.read_server()[1])
    original_files = _toml_files(profiles.repository.root)
    original_settings = (bootstrap_settings.root / "settings.toml").read_bytes()

    await first.engine_service.shutdown()
    restarted = await build_container()
    try:
        assert restarted.configuration_service.selected_configuration() == historical
        runtime = restarted.engine_service._module_snapshot_provider("acquisition")
        assert runtime["CONFIG.module_revisions"]["acquisition"] == historical.modules["acquisition"].revision
        assert runtime["ACQUISITION.sample_rate"] == 256
        assert runtime["ACQUISITION.channel_count"] == 5
        assert not {"ALGORITHM.window_duration", "ssvep.duration",
                    "ACQUISITION.parallel_port_address"} & runtime.keys()
        processing_runtime = restarted.engine_service._module_snapshot_provider("processing")
        decoder = next(binding for binding in processing_runtime["PLUGINS.bindings"]
                       if binding["kind"] == "decoder")
        selected_decoder = next(binding for binding in historical.bindings() if binding.kind == "decoder")
        assert decoder["selection"] == selected_decoder.selection.to_dict()
        assert decoder["parameters"] == {"window_duration": 4.25, "offset_time": 0.15}
        assert _toml_files(profiles.repository.root) == original_files
        assert (bootstrap_settings.root / "settings.toml").read_bytes() == original_settings
    finally:
        await restarted.engine_service.shutdown()


@pytest.mark.asyncio
async def test_broken_activation_keeps_management_available_without_replacement(bootstrap_settings):
    from omnibci.bootstrap import build_container

    first = await build_container()
    repository = first.configuration_service.repository
    path = repository.root / "activation" / "acquisition.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('format_version = "unterminated', encoding="utf-8")
    original_files = _toml_files(repository.root)

    await first.engine_service.shutdown()
    container = await build_container()
    try:
        assert container.configuration_service.read_server()[0][0]
        assert container.acquisition_service._device_metadata() == (None, None, None)
        foundation = container.engine_service._snapshot_provider()
        assert foundation["PLUGINS.bindings"] == []
        with pytest.raises(RuntimeError, match="configuration is invalid"):
            container.engine_service._module_snapshot_provider("acquisition")
        assert path.read_bytes() == original_files[path]
        assert repository.get_engine() is not None
    finally:
        await container.engine_service.shutdown()


@pytest.mark.asyncio
async def test_saved_edit_during_bootstrap_does_not_change_loaded_startup_baseline(bootstrap_settings):
    from omnibci.application.configuration.definitions import ENGINE_SETTING_DEFAULTS
    from omnibci.bootstrap import build_container

    loaded, revision = bootstrap_settings.read_server()
    bootstrap_settings.save_server({"NEUROENGINE.command_timeout_s": 20.0}, expected_revision=revision)
    container = await build_container(host_settings=loaded)
    try:
        service = container.configuration_service

        assert container.command_results._timeout_s == 10.0
        candidate = service.propose_engine(ENGINE_SETTING_DEFAULTS)
        assert candidate.settings == ENGINE_SETTING_DEFAULTS
        assert "NEUROENGINE.command_timeout_s" not in candidate.settings
    finally:
        await container.engine_service.shutdown()


@pytest.mark.asyncio
async def test_bootstrap_shares_pinned_plugin_selection_between_status_and_engine(monkeypatch, tmp_path):
    from unittest.mock import patch
    from omnibci import bootstrap
    from omnibci.application.commands.engine_commands import StartEngineCommand
    from omnibci.application.configuration.models import EngineSettings
    from omnibci.infrastructure.repositories.configuration_repository import TomlConfigurationRepository
    from tests.plugin_configuration_helpers import builtin_selection

    repository = TomlConfigurationRepository()
    repository.save_engine(EngineSettings({"NEUROENGINE.queue_size": 32}), expected_revision=None)
    monkeypatch.setenv("OMNIBCI_PLUGIN_DIR", str(tmp_path / "plugins"))
    with patch.object(bootstrap, "NeuroEngineBuilder") as builder:
        container = await bootstrap.build_container()
        builder.assert_not_called()
        profiles = container.configuration_service
        selected = profiles.create("acquisition", builtin_selection(
            "acquisition", "neuroscan_scan45_reader"), "Lab", {
                "DATA_PROVIDER_IP": "192.168.0.3", "DATA_PROVIDER_PORT": 4000,
                "sample_rate": 500, "channel_count": 10,
            })
        bindings = [{"slot": "acquisition.source", "profile_id": selected.profile_id}]
        for slot, kind, alias in (
            ("processing.decoder", "decoder", "THUBCI_SSVEP_classic40CCA"),
            ("processing.epoch_detector", "epoch_detector", "DEFAULT_EPOCH_DETECTOR"),
            ("stimulation.paradigm", "paradigm", "STIMULATION_THUBCI_SSVEP_classic40"),
        ):
            selected = profiles.create(kind, builtin_selection(kind, alias), alias, {})
            bindings.append({"slot": slot, "profile_id": selected.profile_id})
        profiles.repository.save_engine(profiles.propose_engine({"NEUROENGINE.queue_size": 32}),
                                        expected_revision=profiles.repository.get_engine().revision)
        for module in ("acquisition", "processing", "stimulation"):
            profiles.repository.save_module(profiles.propose(module, [
                binding for binding in bindings if binding["slot"].startswith(f"{module}.")
            ], settings=profiles.default_module_settings(module)), expected_revision=None)
        assert container.acquisition_service._device_metadata() == ("omnibci.neuroscan_scan45_reader/default@0.1.0", None, None)
        with patch("omnibci.application.services.engine_service.Thread"):
            await container.engine_service.handle_start_engine(StartEngineCommand())
        snapshot = builder.call_args.kwargs["settings_snapshot"]
        assert snapshot["PLUGINS.bindings"] == []
        source_snapshot = container.engine_service._module_snapshot_provider("acquisition")
        assert source_snapshot["ACQUISITION.sample_rate"] == 500
        assert source_snapshot["ACQUISITION.DATA_PROVIDER_PORT"] == 4000


def test_failed_final_shutdown_does_not_block_subsequent_startup(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from fastapi.testclient import TestClient
    from omnibci.presentation.main import create_app

    app = create_app()
    with pytest.raises(RuntimeError, match="NeuroEngine stopped with unreleased resources"):
        with TestClient(app):
            engine = app.state.engine_service
            monkeypatch.setattr(engine, "_engine", Mock(shutdown_complete=False))
            monkeypatch.setattr(engine, "_running", True)
    assert engine.restart_blocked
    assert not app.state.shutdown_complete
    assert app.state.container.ipc_runtime.shutdown_complete
    state_dir = tmp_path / "plugins" / "state"
    assert not (state_dir / ".controller.active").exists()
    assert not (state_dir / ".controller.lock").exists()
    assert not (state_dir / "controller.json").exists()

    restarted = create_app()
    with TestClient(restarted) as client:
        assert client.get("/healthz").status_code == 200
    assert restarted.state.shutdown_complete is True


@pytest.mark.asyncio
@pytest.mark.parametrize("during_registration", [False, True])
async def test_container_keeps_both_roots_until_failed_ipc_cleanup_can_be_retried(monkeypatch, during_registration):
    from unittest.mock import Mock
    from omnibci import bootstrap
    from omnibci.infrastructure.storage import acquire_controller_locks, ControllerOwnershipError

    container = await bootstrap.build_container()
    ipc = Mock(has_owned_resources=True)
    ipc.stop.side_effect = TimeoutError("still stopping")
    container.ipc_runtime = ipc
    if during_registration:
        monkeypatch.setattr(bootstrap, "register_engine_listeners", Mock(side_effect=ValueError("bad listener")))
        with pytest.raises(ValueError, match="bad listener"):
            container.start()
        ipc.stop.assert_called_once()
    else:
        container.start()
        assert await container.stop() == ["IPC runtime: still stopping"]
    for root in container.controller_roots:
        with pytest.raises(ControllerOwnershipError):
            with acquire_controller_locks([root]):
                pass
    ipc.stop.side_effect = lambda: setattr(ipc, "has_owned_resources", False)
    assert await container.stop() == []
    with acquire_controller_locks(container.controller_roots):
        pass


@pytest.mark.integration
@pytest.mark.asyncio
async def test_disconnected_actuation_keeps_listener_for_prepare_and_releases_it_on_final_exit(unused_tcp_port):
    import asyncio
    from omnibci.infrastructure.ipc.peer_configs import actuation_client_config
    from omnibci.infrastructure.plugin_management.preparation import execution_receipt
    from omnibci.infrastructure.storage import acquire_controller_locks, ControllerOwnershipError
    from omnibci.presentation.main import create_app
    from tests.plugin_configuration_helpers import accept_profiles, prepared_snapshot

    app = create_app(desktop=True)
    reason = "actuation: Reconnect the external Actuation node to confirm settlement"
    with pytest.raises(RuntimeError, match=reason):
        async with app.router.lifespan_context(app):
            container = app.state.container
            runtime = container.ipc_runtime
            accept_profiles(container.configuration_service, [("actuation.effector", "effector", "logger", {})],
                            module_settings={"actuation": {"ACTUATION.auto_spawn": False,
                                                           "ACTUATION.server_ip": "127.0.0.1",
                                                           "ACTUATION.server_port": unused_tcp_port}})
            owner = container.actuation_service
            await owner.prepare_external()
            snapshot = prepared_snapshot(owner.applied_snapshot)
            receipt = execution_receipt(snapshot, "actuation", snapshot["CONFIG.operation_id"])
            node = actuation_client_config("127.0.0.1", unused_tcp_port, receipt=receipt, reconnect=False).transport
            try:
                await node.start()
                async with asyncio.timeout(3):
                    while not (node.is_connected and runtime.is_peer_connected("actuation")):
                        await asyncio.sleep(0.005)
            finally:
                await node.stop()
            async with asyncio.timeout(3):
                while runtime.is_peer_connected("actuation"):
                    await asyncio.sleep(0.005)

            assert await app.state.shutdown_service.prepare() == [reason]
            app.state.shutdown_service.resume()
            assert runtime.is_peer_ready("actuation")
            for root in container.controller_roots:
                with pytest.raises(ControllerOwnershipError), acquire_controller_locks([root]):
                    pass

    assert runtime.shutdown_complete and not runtime._thread.is_alive()
    assert app.state.shutdown_errors == [reason]
    assert not app.state.shutdown_complete
    restarted = create_app()
    async with restarted.router.lifespan_context(restarted):
        await restarted.state.actuation_service.prepare_external()
        assert restarted.state.actuation_service.applied_snapshot["ACTUATION.server_port"] == unused_tcp_port
        assert restarted.state.container.ipc_runtime.is_peer_ready("actuation")


@pytest.mark.asyncio
async def test_final_exit_holds_roots_until_the_engine_thread_finishes(monkeypatch):
    import asyncio
    from threading import Event as Signal
    from unittest.mock import Mock
    from omnibci.application.commands.engine_commands import StartEngineCommand
    from omnibci.infrastructure.storage import acquire_controller_locks, ControllerOwnershipError
    from omnibci.presentation.main import create_app

    app = create_app()
    finish = Signal()
    try:
        with pytest.raises(RuntimeError, match="NeuroEngine thread did not stop"):
            async with app.router.lifespan_context(app):
                container = app.state.container
                engine = container.engine_service
                graph = Mock(shutdown_complete=True)
                graph.run.side_effect = finish.wait
                monkeypatch.setattr(engine, "_engine", graph)
                monkeypatch.setattr(engine, "_SHUTDOWN_TIMEOUT_S", 0.05)
                await engine.handle_start_engine(StartEngineCommand())
        assert container.ipc_runtime.shutdown_complete
        for root in container.controller_roots:
            with pytest.raises(ControllerOwnershipError), acquire_controller_locks([root]):
                pass
    finally:
        finish.set()
        await asyncio.to_thread(engine._engine_thread.join, 3)
    assert not engine._engine_thread.is_alive()
    with acquire_controller_locks(container.controller_roots):
        pass


@pytest.mark.asyncio
async def test_final_exit_releases_roots_when_timed_out_ipc_finishes(monkeypatch):
    import asyncio
    from threading import Event as Signal
    from omnibci.infrastructure.storage import acquire_controller_locks, ControllerOwnershipError
    from omnibci.presentation.main import create_app

    app = create_app()
    finish = Signal()
    try:
        with pytest.raises(RuntimeError, match="IPC runtime did not stop"):
            async with app.router.lifespan_context(app):
                container = app.state.container
                runtime = container.ipc_runtime
                stop = runtime._gateway.stop

                async def delayed_stop():
                    await asyncio.to_thread(finish.wait)
                    await stop()

                monkeypatch.setattr(runtime._gateway, "stop", delayed_stop)
                monkeypatch.setattr(runtime, "_TIMEOUT", 0.05)
        assert not app.state.shutdown_complete
        for root in container.controller_roots:
            with pytest.raises(ControllerOwnershipError), acquire_controller_locks([root]):
                pass
    finally:
        finish.set()
        await asyncio.to_thread(runtime._thread.join, 3)
    assert runtime.shutdown_complete
    with acquire_controller_locks(container.controller_roots):
        pass


def test_stale_legacy_markers_and_controller_binding_do_not_block_startup(tmp_path):
    import json
    from fastapi.testclient import TestClient
    from omnibci.presentation.main import create_app

    state_dir = tmp_path / "plugins" / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    for name in (".controller.active", ".stimulation.active", ".actuation.active"):
        (state_dir / name).write_text("Plugin resource settlement has not been confirmed.\n", encoding="utf-8")
    (state_dir / "controller.json").write_text(
        json.dumps({"schema_version": 1, "configuration_root": str(tmp_path / "other-config")}),
        encoding="utf-8",
    )

    app = create_app()
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
    assert app.state.shutdown_complete is True


def test_presentation_startup_failure_leaves_no_runtime_state_files(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from fastapi.testclient import TestClient
    from omnibci import bootstrap
    from omnibci.presentation.main import create_app

    monkeypatch.setattr(bootstrap, "register_engine_listeners",
                        Mock(side_effect=RuntimeError("listener registration failed")))
    with pytest.raises(RuntimeError, match="listener registration failed"):
        with TestClient(create_app()):
            pytest.fail("Startup should fail")
    assert not (tmp_path / "plugins" / "state").exists()


@pytest.fixture
def isolated_composition(tmp_path, monkeypatch):
    from unittest.mock import Mock

    monkeypatch.setenv("OMNIBCI_PLUGIN_DIR", str(tmp_path / "plugins"))
    monkeypatch.setenv("OMNIBCI_CONFIG_DIR", str(tmp_path / "configuration"))
    for name in ("OMNIBCI_MARKET_URL", "OMNIBCI_MARKET_REPOSITORY_ID", "OMNIBCI_MARKET_TRUSTED_KEYS", "OMNIBCI_MARKET_CACHE_DIR"):
        monkeypatch.delenv(name, raising=False)
    builder = Mock(side_effect=AssertionError("Package APIs must not construct an engine graph"))
    monkeypatch.setattr("omnibci.bootstrap.NeuroEngineBuilder.build", builder)
    yield builder
    builder.assert_not_called()


def _configure_market(monkeypatch, tmp_path):
    import base64
    import json
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from tests.infrastructure.test_market_repository import _URL

    key = Ed25519PrivateKey.generate()
    monkeypatch.setenv("OMNIBCI_MARKET_URL", _URL)
    monkeypatch.setenv("OMNIBCI_MARKET_REPOSITORY_ID", "example.plugins")
    monkeypatch.setenv("OMNIBCI_MARKET_TRUSTED_KEYS", json.dumps({
        "test-key": base64.b64encode(key.public_key().public_bytes_raw()).decode(),
    }))
    monkeypatch.setenv("OMNIBCI_MARKET_CACHE_DIR", str(tmp_path / "cache"))
    return key


@pytest.mark.asyncio
async def test_actual_container_shares_package_references_without_runtime_gate(tmp_path, isolated_composition):
    from omnibci.application.plugin_management.packages import PluginPackageConflictError
    from omnibci.bootstrap import build_container
    from tests.infrastructure.test_package_store import package_archive

    container = await build_container()
    try:
        packages = container.plugin_package_service
        assert not hasattr(packages, "profiles")
        assert not hasattr(container, "package_owner")
        shared_lock = container.configuration_service.change_guard()
        assert container.runtime_configuration.reference_guard() is shared_lock
        assert packages.admission_guard() is shared_lock
        assert packages.store.plugin_dir == tmp_path / "plugins"
        assert container.plugin_market_service is None
        assert container.engine_service.is_initialized and not container.engine_service.is_engine_ready
        assert container.engine_service._engine is None

        installed = packages.install(package_archive(tmp_path)).package
        assert not installed.enabled and packages.list() == [installed]
        with container.engine_service.admission.command("processing"):
            enabled = packages.set_enabled(installed.package_id, installed.version, True)
        assert enabled.enabled
        profiles = container.configuration_service
        source = profiles.create("effector", installed.contributions[0].selection, "Output", {})
        packages.install(package_archive(tmp_path, "2.0.0"))
        proposal = profiles.propose_profile(source.profile_id, "2.0.0")
        assert not proposal.target_enabled
        packages.set_enabled(installed.package_id, "2.0.0", True)
        copied = profiles.create_version_profile(source.profile_id, "2.0.0", expected_source_revision=source.revision)
        assert copied.selection.version == "2.0.0" and copied.profile_id != source.profile_id
        with pytest.raises(PluginPackageConflictError, match="referenced"):
            packages.set_enabled(installed.package_id, "2.0.0", False)
    finally:
        await container.engine_service.shutdown()


@pytest.mark.asyncio
async def test_queued_current_configuration_pins_its_package_before_execution(tmp_path, isolated_composition):
    from uuid import uuid4
    from omnibci.application.plugin_management.packages import PluginPackageConflictError
    from omnibci.bootstrap import build_container
    from tests.infrastructure.test_package_store import package_archive

    container = await build_container()
    try:
        packages = container.plugin_package_service
        installed = packages.install(package_archive(tmp_path)).package
        packages.set_enabled(installed.package_id, installed.version, True)
        selection = installed.contributions[0].selection
        profiles = container.configuration_service
        runtime = container.runtime_configuration
        assert profiles.repository.list_profiles() == []
        assert profiles.repository.get_module("actuation") is None
        plan = runtime.plan("actuation", [{"slot": "actuation.effector", "selection": selection.to_dict(),
                                           "parameters": {"gain": 2.0}}],
                            settings=profiles.default_module_settings("actuation"), expected_revision=None)
        operation = runtime.submit(plan.plan_id, str(uuid4()))
        assert operation["status"] == "queued"
        assert runtime.pending_package_snapshots
        with pytest.raises(PluginPackageConflictError, match="referenced"):
            packages.set_enabled(installed.package_id, installed.version, False)
        await runtime.wait_for_idle()
        assert runtime.operation(operation["operation_id"])["status"] == "succeeded"
        assert runtime.pending_package_snapshots == ()
        assert profiles.repository.get_module("actuation") is not None
    finally:
        await container.engine_service.shutdown()


@pytest.mark.asyncio
async def test_operator_configured_market_uses_same_installer_and_admission(monkeypatch, tmp_path, isolated_composition):
    from omnibci.bootstrap import build_container

    _configure_market(monkeypatch, tmp_path)
    container = await build_container()
    try:
        market = container.plugin_market_service
        packages = container.plugin_package_service
        assert market.installation is packages
        assert market.installation.admission_guard == packages.admission_guard
        assert not hasattr(market.repository, "store")
        assert not hasattr(market.repository.repository, "installer")
        assert market.repository.repository.expected_repository_id == "example.plugins"
        assert market.repository.repository.cache_dir == tmp_path / "cache"
        assert not (tmp_path / "cache").exists()
    finally:
        await container.engine_service.shutdown()


@pytest.mark.asyncio
async def test_additive_package_operations_create_no_runtime_state_files(tmp_path, isolated_composition):
    from omnibci.bootstrap import build_container
    from tests.infrastructure.test_package_store import package_archive

    container = await build_container()
    try:
        packages = container.plugin_package_service
        first = packages.install(package_archive(tmp_path)).package
        packages.set_enabled(first.package_id, first.version, True)
        second = packages.install(package_archive(tmp_path, "2.0.0")).package
        assert [item.version for item in packages.list()] == ["1.0.0", "2.0.0"]
        assert not second.enabled
        state_dir = tmp_path / "plugins" / "state"
        for forbidden in (".controller.active", ".stimulation.active", ".actuation.active",
                          ".controller.lock", ".stimulation.lock", ".actuation.lock", "controller.json"):
            assert not (state_dir / forbidden).exists()
    finally:
        await container.engine_service.shutdown()


def test_real_lifespan_routes_install_enable_save_references_and_remove(tmp_path, isolated_composition):
    from time import monotonic, sleep
    from uuid import uuid4
    from fastapi.testclient import TestClient
    from omnibci.presentation.main import create_app
    from tests.infrastructure.test_package_store import package_archive

    app = create_app()
    with TestClient(app) as client:
        container = app.state.container
        assert app.state.plugin_package_service is container.plugin_package_service
        assert app.state.plugin_market_service is None
        assert client.get("/api/v1/market/catalog").status_code == 503
        assert client.post("/api/v1/market/install", json={"package_id": "acme.device", "version": "1.0.0"}).status_code == 503

        response = client.post("/api/v1/plugin-packages/install", content=package_archive(tmp_path).read_bytes(),
                               headers={"Content-Type": "application/zip"})
        assert response.status_code == 201, response.text
        installed = response.json()["data"]["package"]
        assert not installed["enabled"]
        selection = installed["contributions"][0]["selection"]
        assert client.get("/api/v1/plugin-packages").json()["data"] == [installed]
        body = {"kind": "effector", "selection": selection, "name": "Managed output", "parameters": {"gain": 2.0}}
        assert client.post("/api/v1/config/plugin-profiles", json=body).status_code == 422
        path = "/api/v1/plugin-packages/acme.device/1.0.0"
        assert client.put(path + "/enabled", json={"enabled": True}).status_code == 200
        saved = client.post("/api/v1/config/plugin-profiles", json=body)
        assert saved.status_code == 201, saved.text
        profile = saved.json()["data"]
        assert profile["selection"] == selection
        inventory = client.get("/api/v1/plugin-packages").json()["data"][0]
        assert any(ref["scope"] == "profile" and ref["identifier"] == profile["profile_id"] for ref in inventory["references"])
        assert client.put(path + "/enabled", json={"enabled": False}).status_code == 409
        assert client.delete(path).status_code == 409

        def apply(bindings, settings, expected_revision):
            planned = client.post("/api/v1/config/apply-plan", json={
                "module": "actuation", "bindings": bindings, "settings": settings,
                "expected_revision": expected_revision})
            assert planned.status_code == 200, planned.text
            plan = planned.json()["data"]
            assert plan["errors"] == []
            operation_id = str(uuid4())
            response = client.post("/api/v1/config/apply", json={
                "plan_id": plan["plan_id"], "operation_id": operation_id})
            assert response.status_code == 202, response.text
            deadline = monotonic() + 5
            while True:
                operation = client.get(f"/api/v1/config/operations/{operation_id}").json()["data"]
                if operation["status"] not in ("queued", "applying"):
                    assert operation["status"] == "succeeded", operation
                    return client.get("/api/v1/config/modules/actuation").json()["data"]
                assert monotonic() < deadline, operation
                sleep(.01)

        before = client.get("/api/v1/config/modules/actuation").json()["data"]
        original_bindings = [{"slot": item["slot"], "profile_id": item["profile_id"]} for item in before["bindings"]]
        bindings = [item for item in original_bindings if item["slot"] != "actuation.effector"]
        accepted = apply([*bindings, {"slot": "actuation.effector", "profile_id": profile["profile_id"]}],
                         before["settings"], before["revision"])
        inventory = client.get("/api/v1/plugin-packages").json()["data"][0]
        assert {ref["scope"] for ref in inventory["references"]} == {"profile", "accepted"}
        profile_path = f"/api/v1/config/plugin-profiles/{profile['profile_id']}?expected_revision=1"
        assert client.delete(profile_path).status_code == 409
        apply(original_bindings, accepted["settings"], accepted["revision"])
        assert client.delete(profile_path).status_code == 200
        assert client.put(path + "/enabled", json={"enabled": False}).status_code == 200
        assert client.delete(path).status_code == 200
        assert client.get("/api/v1/plugin-packages").json()["data"] == []
        assert container.engine_service._engine is None


def test_lifespan_package_and_profile_mutations_remain_available_during_processing_apply(tmp_path, isolated_composition):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from fastapi.testclient import TestClient
    from omnibci.presentation.main import create_app
    from tests.infrastructure.test_package_store import package_archive

    app = create_app()
    with TestClient(app) as client:
        content = package_archive(tmp_path).read_bytes()
        installed = client.post("/api/v1/plugin-packages/install", content=content, headers={"Content-Type": "application/zip"})
        assert installed.status_code == 201
        selection = installed.json()["data"]["package"]["contributions"][0]["selection"]
        entered, release = Event(), Event()

        def occupied():
            with app.state.container.engine_service.admission.transition("processing"):
                entered.set()
                assert release.wait(5)

        with ThreadPoolExecutor(max_workers=1) as executor:
            operation = executor.submit(occupied)
            try:
                assert entered.wait(2)
                assert client.get("/api/v1/plugin-packages").status_code == 200
                assert client.post("/api/v1/plugin-packages/install", content=content, headers={"Content-Type": "application/zip"}).status_code == 201
                assert client.put("/api/v1/plugin-packages/acme.device/1.0.0/enabled", json={"enabled": True}).status_code == 200
                assert client.post("/api/v1/config/plugin-profiles", json={
                    "kind": "effector", "selection": selection, "name": "Independent output", "parameters": {},
                }).status_code == 201
                assert client.delete("/api/v1/plugin-packages/acme.device/1.0.0").status_code == 409
            finally:
                release.set()
            operation.result(timeout=2)


def test_configured_market_is_published_by_real_lifespan_and_installs_disabled(monkeypatch, tmp_path, isolated_composition):
    from fastapi.testclient import TestClient
    from omnibci.presentation.main import create_app
    from tests.infrastructure.test_market_repository import _DOWNLOAD, _NOW, _Opener, _URL, _index, _signed
    from tests.infrastructure.test_package_store import package_archive

    key = _configure_market(monkeypatch, tmp_path)
    archive = package_archive(tmp_path).read_bytes()
    index = _index(archive)
    index["packages"][0]["contributions"] = [{"id": "output", "kind": "effector"}]
    app = create_app()
    with TestClient(app) as client:
        market = app.state.plugin_market_service
        assert market is app.state.container.plugin_market_service
        repository = market.repository.repository
        repository.clock = lambda: _NOW
        repository._opener = _Opener({_URL: _signed(index, key), _DOWNLOAD: archive})
        catalog = client.get("/api/v1/market/catalog")
        assert catalog.status_code == 200, catalog.text
        assert catalog.json()["data"][0]["repository_id"] == "example.plugins"
        installed = client.post("/api/v1/market/install", json={"package_id": "acme.device", "version": "1.0.0"})
        assert installed.status_code == 201, installed.text
        package = installed.json()["data"]["package"]
        assert not package["enabled"] and package["available"]
        assert client.get("/api/v1/plugin-packages").json()["data"] == [package]
        assert market.installation is app.state.plugin_package_service
        assert not list((tmp_path / "plugins").rglob("__pycache__"))


@pytest.mark.parametrize("problem,status", [("invalid", 422), ("unreadable", 503)])
def test_inventory_reports_profile_storage_failures_as_actionable_errors(monkeypatch, problem, status, isolated_composition):
    from unittest.mock import Mock
    from fastapi.testclient import TestClient
    from omnibci.application.configuration.errors import PluginProfileStorageError
    from omnibci.presentation.main import create_app

    app = create_app()
    with TestClient(app, raise_server_exceptions=False) as client:
        repository = app.state.container.configuration_service.repository
        if problem == "invalid":
            directory = repository.root / "plugin-profiles" / "00000000-0000-0000-0000-000000000001"
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "current.toml").write_text("broken = [not valid TOML")
        else:
            monkeypatch.setattr(repository, "list_profiles", Mock(side_effect=PluginProfileStorageError("Profiles unavailable")))
        response = client.get("/api/v1/plugin-packages")
        assert response.status_code == status, response.text
        assert response.json()["success"] is False


@pytest.mark.asyncio
async def test_production_container_logs_actuation_acks_without_websocket_clients(
    tmp_path, monkeypatch, caplog,
):
    import logging
    from time import monotonic, sleep
    from omnibci.bootstrap import build_container

    monkeypatch.setenv("OMNIBCI_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("OMNIBCI_PLUGIN_DIR", str(tmp_path / "plugins"))
    container = await build_container()
    try:
        container.start()
        statuses = ("ok", "superseded", "stale", "cancelled")
        with caplog.at_level(logging.INFO, logger="omnibci.application.services.actuation_service"):
            for index, status in enumerate(statuses, 1):
                container.ipc_runtime.dispatch(Event(EventType.ActuationAck, {
                    "peer": "actuation",
                    "command_id": f"cmd-{status}-{index}",
                    "target_id": index,
                    "status": status,
                    "message": f"detail-{status}" if status == "cancelled" else None,
                }))
            container.ipc_runtime.dispatch(Event(EventType.ActuationAck, {
                "peer": "actuation",
                "command_id": "",
                "status": "unknown",
            }))
            deadline = monotonic() + 5.0
            while monotonic() < deadline:
                messages = [record.getMessage() for record in caplog.records]
                if all(
                    any(f"cmd-{status}-{index}" in msg and f"status={status}" in msg for msg in messages)
                    for index, status in enumerate(statuses, 1)
                ):
                    break
                sleep(0.01)
            messages = [record.getMessage() for record in caplog.records]
            for index, status in enumerate(statuses, 1):
                assert any(
                    f"cmd-{status}-{index}" in msg and f"status={status}" in msg
                    for msg in messages
                ), f"Missing server log for {status}: {messages}"
            assert any("Ignoring actuation acknowledgement" in msg for msg in messages)
            assert container.engine_service._engine is None
    finally:
        await container.engine_service.shutdown()
        await container.stop()


@pytest.mark.asyncio
async def test_single_active_container_per_process_rejects_second_start_until_stopped(
    tmp_path, monkeypatch,
):
    from omnibci.bootstrap import build_container
    from omnibci.infrastructure.storage import ControllerOwnershipError

    config_a, plugins_a = tmp_path / "config-a", tmp_path / "plugins-a"
    config_b, plugins_b = tmp_path / "config-b", tmp_path / "plugins-b"

    monkeypatch.setenv("OMNIBCI_CONFIG_DIR", str(config_a))
    monkeypatch.setenv("OMNIBCI_PLUGIN_DIR", str(plugins_a))
    first = await build_container()

    monkeypatch.setenv("OMNIBCI_CONFIG_DIR", str(config_b))
    monkeypatch.setenv("OMNIBCI_PLUGIN_DIR", str(plugins_b))
    second = await build_container()

    try:
        first.start()
        assert first.ipc_runtime.is_ready

        with pytest.raises(ControllerOwnershipError, match="already active in this OS process"):
            second.start()
        assert not second.ipc_runtime.is_ready
        assert not (config_b / "locks" / "controller.lock").exists()
        assert not (plugins_b / "locks" / "controller.lock").exists()
        # First instance remains active and unaffected.
        assert first.ipc_runtime.is_ready
    finally:
        await second.engine_service.shutdown()
        await second.stop()
        await first.engine_service.shutdown()
        assert await first.stop() == []

    # After full shutdown, a new container can start cleanly in the same OS process.
    monkeypatch.setenv("OMNIBCI_CONFIG_DIR", str(config_b))
    monkeypatch.setenv("OMNIBCI_PLUGIN_DIR", str(plugins_b))
    third = await build_container()
    try:
        third.start()
        assert third.ipc_runtime.is_ready
    finally:
        await third.engine_service.shutdown()
        assert await third.stop() == []


@pytest.mark.asyncio
async def test_concurrent_offloaded_preparation_and_package_remove_no_deadlock(
    tmp_path, isolated_composition, monkeypatch,
):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    import threading
    from unittest.mock import AsyncMock, MagicMock
    from uuid import uuid4
    from omnibci.application.plugin_management.packages import PluginPackageConflictError
    from omnibci.bootstrap import build_container
    from omnibci.infrastructure.plugin_management.preparation import PluginArtifactPreparer
    from tests.infrastructure.test_package_store import package_archive

    container = await build_container()
    try:
        packages = container.plugin_package_service
        installed = packages.install(package_archive(tmp_path)).package
        packages.set_enabled(installed.package_id, installed.version, True)
        selection = installed.contributions[0].selection
        profiles = container.configuration_service
        actuation = container.actuation_service
        actuation._host.ensure_peer_ready = AsyncMock()
        actuation._process_manager = MagicMock(is_alive=True, current_effector="acme.device")

        entered, release = threading.Event(), threading.Event()
        orig_prepare = PluginArtifactPreparer.prepare_snapshot
        loop_tid = threading.get_ident()
        prep_tid = None

        def paused_prepare(self_prep, snapshot, modules):
            nonlocal prep_tid
            prep_tid = threading.get_ident()
            entered.set()
            assert release.wait(timeout=5.0)
            return orig_prepare(self_prep, snapshot, modules)

        monkeypatch.setattr(PluginArtifactPreparer, "prepare_snapshot", paused_prepare)

        candidate = profiles.propose(
            "actuation",
            [{"slot": "actuation.effector", "selection": selection.to_dict(), "parameters": {"gain": 1.0}}],
            settings=profiles.default_module_settings("actuation"),
        )
        # Persist the accepted configuration to match production ownership before starting.
        profiles.repository.save_module(candidate, expected_revision=None)
        selected_snapshot = profiles.materialize(profiles.selected_configuration(("actuation",)))

        with ThreadPoolExecutor(max_workers=1) as pool:
            start_task = asyncio.create_task(actuation.start(selected_snapshot))
            try:
                assert await asyncio.to_thread(entered.wait, 2.0)
                assert prep_tid != loop_tid
                # Concurrent remove contends on package_references_lock in a worker thread while event loop stays free.
                remove_future = pool.submit(packages.remove, installed.package_id, installed.version)
                with pytest.raises(TimeoutError):
                    remove_future.result(timeout=0.05)
                ticks = 0
                for _ in range(3):
                    await asyncio.sleep(0.01)
                    ticks += 1
                assert ticks == 3
            finally:
                release.set()

            assert await asyncio.wait_for(start_task, timeout=3.0) == "started"
            with pytest.raises(PluginPackageConflictError, match="referenced"):
                remove_future.result(timeout=3.0)

        # Also exercise offloaded _execute_current candidate pinning concurrently with package removal.
        monkeypatch.setattr(PluginArtifactPreparer, "prepare_snapshot", orig_prepare)
        actuation._process_manager.stop = MagicMock()
        actuation._host.close_peer = AsyncMock()
        await actuation.release()
        profiles.repository.remove_module("actuation", expected_revision=candidate.revision)

        runtime = container.runtime_configuration
        pin_entered, pin_release = threading.Event(), threading.Event()
        orig_validate = profiles.validate_module
        validate_calls = 0

        def paused_pin_validate(*args, **kwargs):
            nonlocal validate_calls
            validate_calls += 1
            if validate_calls == 3:
                pin_entered.set()
                assert pin_release.wait(timeout=5.0)
            return orig_validate(*args, **kwargs)

        monkeypatch.setattr(profiles, "validate_module", paused_pin_validate)
        cfg = {
            "expected_revision": None,
            "settings": profiles.default_module_settings("actuation"),
            "bindings": [{"slot": "actuation.effector", "selection": selection.to_dict(), "parameters": {"gain": 1.0}}],
        }
        with ThreadPoolExecutor(max_workers=1) as pool:
            exec_task = asyncio.create_task(
                runtime.execute_current("actuation", "start", operation_id=str(uuid4()), configuration=cfg)
            )
            try:
                assert await asyncio.to_thread(pin_entered.wait, 2.0)
                remove_future2 = pool.submit(packages.remove, installed.package_id, installed.version)
                with pytest.raises(TimeoutError):
                    remove_future2.result(timeout=0.05)
                await asyncio.sleep(0.01)
            finally:
                pin_release.set()

            result = await asyncio.wait_for(exec_task, timeout=3.0)
            assert result["status"] == "succeeded"
            with pytest.raises(PluginPackageConflictError, match="referenced"):
                remove_future2.result(timeout=3.0)
    finally:
        await container.engine_service.shutdown()
        await container.stop()


@pytest.mark.asyncio
async def test_submit_async_rejects_draft_package_disabled_and_removed_after_resolve_plan(
    tmp_path, isolated_composition,
):
    import asyncio
    import threading
    from uuid import uuid4
    from omnibci.application.configuration.errors import ProfileRevisionConflict
    from omnibci.bootstrap import build_container
    from tests.infrastructure.test_package_store import package_archive

    container = await build_container()
    try:
        packages = container.plugin_package_service
        installed = packages.install(package_archive(tmp_path)).package
        packages.set_enabled(installed.package_id, installed.version, True)
        selection = installed.contributions[0].selection
        profiles = container.configuration_service
        runtime = container.runtime_configuration

        plan = runtime.plan(
            "actuation",
            [{"slot": "actuation.effector", "selection": selection.to_dict(), "parameters": {"gain": 2.0}}],
            settings=profiles.default_module_settings("actuation"),
            expected_revision=None,
        )
        entered, release = threading.Event(), threading.Event()
        orig_resolve = runtime.resolve_plan

        def paused_after_resolve(plan_id):
            resolved = orig_resolve(plan_id)
            entered.set()
            assert release.wait(timeout=5.0)
            return resolved

        runtime.resolve_plan = paused_after_resolve
        op_id = str(uuid4())
        task = asyncio.create_task(runtime.submit_async(plan.plan_id, op_id))
        try:
            assert await asyncio.to_thread(entered.wait, 2.0)
            await asyncio.to_thread(packages.set_enabled, installed.package_id, installed.version, False)
            await asyncio.to_thread(packages.remove, installed.package_id, installed.version)
        finally:
            release.set()

        with pytest.raises(ProfileRevisionConflict, match="changed"):
            await asyncio.wait_for(task, timeout=3.0)
        assert runtime.pending_package_snapshots == ()
        with pytest.raises(KeyError):
            runtime.operation(op_id)
    finally:
        await container.engine_service.shutdown()
        await container.stop()


@pytest.mark.asyncio
async def test_submit_async_rejects_engine_plan_when_startup_snapshot_initializes_defaults(
    tmp_path, isolated_composition,
):
    import asyncio
    import threading
    from unittest.mock import Mock
    from uuid import uuid4
    from omnibci.application.commands.engine_commands import StartEngineCommand, StopEngineCommand
    from omnibci.application.configuration.definitions import ENGINE_SETTING_DEFAULTS
    from omnibci.application.configuration.errors import ProfileRevisionConflict
    from omnibci.bootstrap import build_container

    container = await build_container()
    try:
        profiles = container.configuration_service
        runtime = container.runtime_configuration
        engine = container.engine_service
        assert profiles.repository.get_engine() is None

        stop_evt = threading.Event()

        def fake_engine_factory(_cfg):
            stop_evt.clear()
            fake = Mock()
            fake.shutdown_complete = True
            fake.run.side_effect = lambda: stop_evt.wait(timeout=5.0)
            fake.wait_until_started.side_effect = lambda _t: None
            fake.request_stop.side_effect = stop_evt.set
            fake.is_module_running.return_value = False
            return fake

        engine._engine_factory = fake_engine_factory

        plan = runtime.plan(
            "engine", [],
            settings={**ENGINE_SETTING_DEFAULTS, "NEUROENGINE.queue_size": 256},
            expected_revision=None,
        )
        entered, release = threading.Event(), threading.Event()
        orig_resolve = runtime.resolve_plan

        def paused_after_resolve(plan_id):
            resolved = orig_resolve(plan_id)
            entered.set()
            assert release.wait(timeout=5.0)
            return resolved

        runtime.resolve_plan = paused_after_resolve
        op_id = str(uuid4())
        task = asyncio.create_task(runtime.submit_async(plan.plan_id, op_id))
        try:
            assert await asyncio.to_thread(entered.wait, 2.0)
            await engine.handle_start_engine(StartEngineCommand())
            await engine.handle_stop_engine(StopEngineCommand())
            assert profiles.repository.get_engine() is not None
        finally:
            release.set()

        with pytest.raises(ProfileRevisionConflict, match="changed"):
            await asyncio.wait_for(task, timeout=3.0)
        with pytest.raises(KeyError):
            runtime.operation(op_id)
    finally:
        await container.engine_service.shutdown()
        await container.stop()


@pytest.mark.asyncio
async def test_failed_and_unrelated_package_mutations_do_not_invalidate_submit_async(
    tmp_path, isolated_composition, monkeypatch,
):
    import asyncio
    import threading
    from uuid import uuid4
    from omnibci.application.configuration.definitions import ENGINE_SETTING_DEFAULTS
    from omnibci.application.configuration.errors import ProfileRevisionConflict
    from omnibci.application.plugin_management.packages import (
        PluginPackageConflictError,
        PluginPackageNotFoundError,
        PluginPackageStorageError,
    )
    from omnibci.bootstrap import build_container
    from tests.infrastructure.test_package_store import package_archive

    container = await build_container()
    try:
        packages = container.plugin_package_service
        profiles = container.configuration_service
        runtime = container.runtime_configuration
        installed = packages.install(package_archive(tmp_path)).package
        packages.set_enabled(installed.package_id, installed.version, True)
        selection = installed.contributions[0].selection

        # 1. Engine-only plan (no plugin dependencies) is unaffected by 404 remove AND real package disable/remove.
        eng_plan = runtime.plan(
            "engine", [],
            settings={**ENGINE_SETTING_DEFAULTS, "NEUROENGINE.queue_size": 256},
            expected_revision=None,
        )
        entered, release = threading.Event(), threading.Event()
        orig_resolve = runtime.resolve_plan

        def paused_after_resolve(plan_id):
            resolved = orig_resolve(plan_id)
            entered.set()
            assert release.wait(timeout=5.0)
            return resolved

        runtime.resolve_plan = paused_after_resolve
        eng_op = str(uuid4())
        eng_task = asyncio.create_task(runtime.submit_async(eng_plan.plan_id, eng_op))
        try:
            assert await asyncio.to_thread(entered.wait, 2.0)
            with pytest.raises(PluginPackageNotFoundError):
                await asyncio.to_thread(packages.set_enabled, "missing.pkg", "1.0.0", False)
            await asyncio.to_thread(packages.set_enabled, installed.package_id, installed.version, False)
            await asyncio.to_thread(packages.remove, installed.package_id, installed.version)
        finally:
            release.set()

        assert (await asyncio.wait_for(eng_task, timeout=3.0))["status"] == "queued"
        await asyncio.wait_for(runtime.wait_for_idle(), timeout=3.0)
        assert runtime.operation(eng_op)["status"] == "succeeded"

        # 2. Reinstall package; failed pre-mutation remove (409 enabled / 404 missing) does not invalidate draft plan.
        installed = packages.install(package_archive(tmp_path)).package
        packages.set_enabled(installed.package_id, installed.version, True)
        act_plan = runtime.plan(
            "actuation",
            [{"slot": "actuation.effector", "selection": selection.to_dict(), "parameters": {"gain": 2.0}}],
            settings=profiles.default_module_settings("actuation"),
            expected_revision=None,
        )
        entered.clear()
        release.clear()
        act_op = str(uuid4())
        act_task = asyncio.create_task(runtime.submit_async(act_plan.plan_id, act_op))
        try:
            assert await asyncio.to_thread(entered.wait, 2.0)
            with pytest.raises(PluginPackageConflictError):
                await asyncio.to_thread(packages.remove, installed.package_id, installed.version)
            with pytest.raises(PluginPackageNotFoundError):
                await asyncio.to_thread(packages.set_enabled, "missing.pkg", "1.0.0", False)
        finally:
            release.set()

        assert (await asyncio.wait_for(act_task, timeout=3.0))["status"] == "queued"
        await asyncio.wait_for(runtime.wait_for_idle(), timeout=3.0)
        assert runtime.operation(act_op)["status"] == "succeeded"

        # 3. Partially completed removal (PluginPackageStorageError) MUST still advance package epoch and reject draft plan.
        profiles.repository.remove_module("actuation", expected_revision=act_plan.target_revisions["actuation"])
        act_plan2 = runtime.plan(
            "actuation",
            [{"slot": "actuation.effector", "selection": selection.to_dict(), "parameters": {"gain": 3.0}}],
            settings=profiles.default_module_settings("actuation"),
            expected_revision=None,
        )
        entered.clear()
        release.clear()

        def partial_remove(_pid, _ver):
            raise PluginPackageStorageError("Package is no longer installed; cleanup remains")

        monkeypatch.setattr(packages.store, "remove", partial_remove)
        act_op2 = str(uuid4())
        act_task2 = asyncio.create_task(runtime.submit_async(act_plan2.plan_id, act_op2))
        try:
            assert await asyncio.to_thread(entered.wait, 2.0)
            with pytest.raises(PluginPackageStorageError):
                await asyncio.to_thread(packages.remove, installed.package_id, installed.version)
        finally:
            release.set()

        with pytest.raises(ProfileRevisionConflict, match="changed"):
            await asyncio.wait_for(act_task2, timeout=3.0)
        with pytest.raises(KeyError):
            runtime.operation(act_op2)

        # 4. Malformed package identities never create retained _package_epochs entries.
        epochs_before = dict(packages._package_epochs)
        for bad_pkg, bad_ver in (("../escape", "1.0.0"), ("acme.device", "not-a-version"), ("bad", "1.0.0")):
            with pytest.raises(Exception):
                packages.set_enabled(bad_pkg, bad_ver, False)
            with pytest.raises(Exception):
                packages.remove(bad_pkg, bad_ver)
        assert packages._package_epochs == epochs_before
    finally:
        await container.engine_service.shutdown()
        await container.stop()


@pytest.mark.asyncio
async def test_submit_async_tolerates_unrelated_package_removal_during_registry_resolution(
    tmp_path, isolated_composition, monkeypatch,
):
    import asyncio
    import shutil
    import threading
    from uuid import uuid4
    from omnibci.application.configuration.definitions import ENGINE_SETTING_DEFAULTS
    from omnibci.application.plugin_management.packages import PluginPackageStorageError
    from omnibci.bootstrap import build_container
    from omnibci.infrastructure.plugin_management.registry import (
        InstalledPackageRegistry,
        enabled_package_directories,
    )
    from tests.infrastructure.test_package_store import package_archive
    from tests.plugin_configuration_helpers import builtin_selection

    container = await build_container()
    try:
        packages = container.plugin_package_service
        profiles = container.configuration_service
        runtime = container.runtime_configuration
        installed = packages.install(package_archive(tmp_path)).package
        packages.set_enabled(installed.package_id, installed.version, True)

        decoder = profiles.create("decoder", builtin_selection("decoder", "THUBCI_SSVEP_classic40FBCCA"), "Dec", {})
        detector = profiles.create("epoch_detector", builtin_selection("epoch_detector", "DEFAULT_EPOCH_DETECTOR"), "Det", {})
        profiles.repository.save_engine(profiles.propose_engine(dict(ENGINE_SETTING_DEFAULTS)), expected_revision=None)
        plan = runtime.plan(
            "processing",
            [
                {"slot": "processing.decoder", "profile_id": decoder.profile_id},
                {"slot": "processing.epoch_detector", "profile_id": detector.profile_id},
            ],
            settings=profiles.default_module_settings("processing"),
            expected_revision=None,
        )

        # Suspend right after InstalledPackageRegistry.read() during submit_async() resolution.
        entered, release = threading.Event(), threading.Event()
        orig_read = InstalledPackageRegistry.read
        paused_once = False
        pause_lock = threading.Lock()

        def paused_first_read(self_reg):
            nonlocal paused_once
            entries = orig_read(self_reg)
            should_pause = False
            with pause_lock:
                if not paused_once and (installed.package_id, installed.version) in entries:
                    paused_once = True
                    should_pause = True
            if should_pause:
                entered.set()
                assert release.wait(timeout=5.0)
            return entries

        monkeypatch.setattr(InstalledPackageRegistry, "read", paused_first_read)
        op_id = str(uuid4())
        submit_task = asyncio.create_task(runtime.submit_async(plan.plan_id, op_id))
        try:
            assert await asyncio.to_thread(entered.wait, 2.0)
            await asyncio.to_thread(packages.set_enabled, installed.package_id, installed.version, False)
            await asyncio.to_thread(packages.remove, installed.package_id, installed.version)
        finally:
            release.set()

        operation = await asyncio.wait_for(submit_task, timeout=3.0)
        assert operation["status"] == "queued"
        await asyncio.wait_for(runtime.wait_for_idle(), timeout=3.0)
        assert runtime.operation(op_id)["status"] == "succeeded"

        # Genuinely missing enabled package directory still raises PluginPackageStorageError.
        monkeypatch.setattr(InstalledPackageRegistry, "read", orig_read)
        installed2 = packages.install(package_archive(tmp_path)).package
        packages.set_enabled(installed2.package_id, installed2.version, True)
        shutil.rmtree(packages.store._path(installed2.package_id, installed2.version))
        with pytest.raises(PluginPackageStorageError, match="Enabled package is missing"):
            enabled_package_directories(packages.store.plugin_dir)
    finally:
        await container.engine_service.shutdown()
        await container.stop()
