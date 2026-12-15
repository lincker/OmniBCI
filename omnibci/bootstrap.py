"""Composition root for application services and infrastructure adapters."""

import asyncio
import logging
import os
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock, RLock
from typing import Callable, ClassVar, Iterable

from omnibci.shared.events import EventType
from omnibci.application.configuration.definitions import ENGINE_SETTING_DEFAULTS
from omnibci.application.configuration.models import MODULE_KINDS
from omnibci.application.ports.runtime_view import EngineRuntimeView, RuntimeStateView
from omnibci.application.services.engine_service import NeuroEngineService
from omnibci.application.services.acquisition_service import AcquisitionAppService
from omnibci.application.services.actuation_service import ActuationAppService
from omnibci.application.services.stimulation_service import StimulationAppService
from omnibci.application.services.command_result_service import CommandResultBroker
from omnibci.application.configuration.service import ConfigurationService
from omnibci.application.services.results_service import ResultsService
from omnibci.application.services.runtime_configuration_service import RuntimeConfigurationService
from omnibci.application.services.runtime_apply_service import RuntimeApplyCoordinator
from omnibci.application.services.node_configuration_service import NodeConfigurationService
from omnibci.application.services.signal_setup_service import SignalSetupService
from omnibci.application.configuration.accepted import accepted_runtime_settings
from omnibci.application.plugin_management.package_service import PluginPackageService
from omnibci.application.plugin_management.market_service import PluginMarketService
from omnibci.application.plugin_management.packages import package_references_from_settings
from omnibci.infrastructure.async_lifecycle import await_owned
from omnibci.infrastructure.ipc.runtime import IpcRuntime
from omnibci.infrastructure.server_logging import ServerLogging
from omnibci.infrastructure.storage import ControllerOwnershipError, acquire_controller_locks
from omnibci.infrastructure.neuroengine.builder import NeuroEngineBuilder
from omnibci.infrastructure.repositories.configuration_repository import TomlConfigurationRepository
from omnibci.infrastructure.plugin_management.catalog import CatalogConfigurationAdapter, user_plugins_dir
from omnibci.infrastructure.plugin_management.store import ManagedPluginPackageStore
from omnibci.infrastructure.plugin_management.execution_history import PluginExecutionHistory
from omnibci.infrastructure.plugin_management.market import configured_market_repository
from omnibci.infrastructure.plugin_management.preparation import PluginArtifactPreparer
from omnibci.infrastructure.stimulation.process_manager import StimulationProcessManager
from omnibci.infrastructure.actuation.process_manager import ActuationProcessManager

logger = logging.getLogger(__name__)


def load_host_settings() -> dict:
    """Capture saved inputs once for all server startup consumers."""
    return TomlConfigurationRepository().read_server()[0]


def create_server_logging(host_settings: dict) -> ServerLogging:
    """Configure server logging from the same snapshot as server assembly."""
    return ServerLogging(host_settings)


@contextmanager
def server_plugin_environment(host_settings: dict):
    """Keep catalogues and child processes on the server's startup directory."""
    previous = os.environ.get("OMNIBCI_PLUGIN_DIR")
    directory = user_plugins_dir(host_settings=host_settings)
    if directory is None:
        raise RuntimeError("User plugin directory is unavailable")
    os.environ["OMNIBCI_PLUGIN_DIR"] = str(directory.resolve())
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("OMNIBCI_PLUGIN_DIR", None)
        else:
            os.environ["OMNIBCI_PLUGIN_DIR"] = previous


@dataclass
class AppContainer:
    """The fully-wired object graph shared across the process."""
    engine_service: NeuroEngineService
    acquisition_service: AcquisitionAppService
    stimulation_service: StimulationAppService
    stimulation_process_manager: StimulationProcessManager
    results_service: ResultsService
    # The composition root supplies the manager; lightweight service fixtures may omit it.
    actuation_process_manager: ActuationProcessManager | None = None
    actuation_service: ActuationAppService | None = None
    # Shared correlation rendezvous for commands that must report actual worker
    # execution before REST returns success.
    command_results: CommandResultBroker | None = None
    configuration_service: ConfigurationService | None = None
    runtime_configuration: RuntimeConfigurationService | None = None
    node_configuration: NodeConfigurationService | None = None
    plugin_package_service: PluginPackageService | None = None
    plugin_market_service: PluginMarketService | None = None
    signal_setup_service: SignalSetupService | None = None
    ipc_runtime: IpcRuntime | None = None
    controller_roots: tuple[Path, ...] = ()
    _controller_locks: ExitStack | None = field(default=None, init=False, repr=False)
    _lifecycle_lock: RLock = field(default_factory=RLock, init=False, repr=False)
    _release_lock: Lock = field(default_factory=Lock, init=False, repr=False)
    _start_attempted: bool = field(default=False, init=False, repr=False)
    _owns_process: bool = field(default=False, init=False, repr=False)
    _process_lock: ClassVar[Lock] = Lock()
    _active_owner: ClassVar["AppContainer | None"] = None

    def _release_controller_locks(self) -> None:
        # A late completion can run on a thread another stop() is joining.
        with self._release_lock:
            if self._controller_locks is not None:
                self._controller_locks.close()
                self._controller_locks = None
            if self._owns_process:
                with AppContainer._process_lock:
                    if AppContainer._active_owner is self:
                        AppContainer._active_owner = None
                self._owns_process = False

    def _release_after_engine_exit(self) -> bool:
        after_exit = getattr(self.engine_service, "after_thread_exit", None)
        if callable(after_exit):
            return after_exit(self._release_controller_locks)
        self._release_controller_locks()
        return False

    def start(
        self,
        *,
        ipc_subscriptions: Iterable[tuple[EventType, Callable]] = (),
        engine_subscriptions: Iterable[tuple[EventType, Callable]] = (),
    ) -> int:
        """Start owned runtime infrastructure and register presentation/read-model listeners."""
        with self._lifecycle_lock:
            if self._start_attempted:
                raise RuntimeError("This container has already been started")
            enforce_single_owner = bool(self.controller_roots or isinstance(self.ipc_runtime, IpcRuntime))
            if enforce_single_owner:
                with AppContainer._process_lock:
                    if AppContainer._active_owner is not None:
                        raise ControllerOwnershipError(
                            "Another OmniBCI server container is already active in this OS process"
                        )
                    AppContainer._active_owner = self
                    self._owns_process = True
            try:
                if self.controller_roots:
                    self._controller_locks = acquire_controller_locks(self.controller_roots)
            except BaseException:
                self._release_controller_locks()
                raise
            self._start_attempted = True
            if self.ipc_runtime is not None:
                try:
                    self.ipc_runtime.start()
                except BaseException:
                    # IPC start performs its own rollback. Retain ownership if it failed.
                    if not self.ipc_runtime.has_owned_resources:
                        self._release_controller_locks()
                    raise
            try:
                if self.ipc_runtime is not None:
                    for event_type, handler in ipc_subscriptions:
                        self.ipc_runtime.subscribe(event_type, handler)
                return register_engine_listeners(self, engine_subscriptions)
            except BaseException as exc:
                for error in self._stop():
                    exc.add_note(error)
                raise

    async def start_async(
        self,
        *,
        ipc_subscriptions: Iterable[tuple[EventType, Callable]] = (),
        engine_subscriptions: Iterable[tuple[EventType, Callable]] = (),
    ) -> int:
        """Keep the server loop responsive and finish startup before teardown on cancellation."""
        startup = asyncio.to_thread(self.start, ipc_subscriptions=ipc_subscriptions,
                                    engine_subscriptions=engine_subscriptions)
        return await await_owned(asyncio.create_task(startup))

    async def stop(self) -> list[str]:
        """Release owned runtime infrastructure and return any teardown errors."""
        return await asyncio.to_thread(self._stop)

    def _stop(self) -> list[str]:
        with self._lifecycle_lock:
            errors = []
            has_ownership = self._controller_locks is not None or self._owns_process
            if self.ipc_runtime is not None and self.ipc_runtime.has_owned_resources:
                try:
                    self.ipc_runtime.stop()
                except Exception as exc:
                    errors.append(f"IPC runtime: {exc}")
                if self.ipc_runtime.has_owned_resources and has_ownership:
                    self.ipc_runtime.on_shutdown_complete(self._release_after_engine_exit)
                    return errors or ["IPC runtime still owns resources"]
            if has_ownership and self._release_after_engine_exit():
                errors.append("Controller locks retained until the NeuroEngine thread exits")
            return errors


def configured_market_service(installation: PluginPackageService, *, environ=None) -> PluginMarketService | None:
    """Assemble the market application service around a configured repository adapter."""
    repository = configured_market_repository(
        max_archive_bytes=installation.max_archive_bytes,
        environ=environ,
    )
    if repository is None:
        return None
    return PluginMarketService(repository, installation)


# ---------------------------------------------------------------------------
# Pure wiring (no I/O) — unit-testable without starting an engine
# ---------------------------------------------------------------------------

def assemble(
    engine_service: NeuroEngineService,
    *,
    settings=None,
    acquisition_settings=None,
    actuation_process_manager: ActuationProcessManager | None = None,
    stimulation_process_manager: StimulationProcessManager | None = None,
    admission=None,
    ipc_runtime=None,
    plugin_preparer=None,
    external_content_pinner=None,
    stimulation_snapshot=None,
    actuation_snapshot=None,
    runtime_view: RuntimeStateView | None = None,
) -> AppContainer:
    """Wire services around an existing engine without I/O."""
    command_timeout_s = (
        float(settings.get("NEUROENGINE.command_timeout_s", 10.0))
        if settings is not None
        else 10.0
    )
    view = runtime_view if runtime_view is not None else EngineRuntimeView(engine_service)
    admission = admission or view.admission
    command_results = CommandResultBroker(
        engine_service,
        timeout_s=command_timeout_s,
        admission=admission,
    )
    acquisition_service = AcquisitionAppService(
        command_results,
        settings=acquisition_settings if acquisition_settings is not None else settings,
        admission=admission,
        preview_provider=engine_service.read_acquisition_preview,
        runtime_view=view,
    )
    process_manager = stimulation_process_manager or StimulationProcessManager()
    ipc_runtime = ipc_runtime or IpcRuntime()
    output_results = CommandResultBroker(ipc_runtime, timeout_s=command_timeout_s, admission=admission,
                                         dispatcher_name="IPC")
    stimulation = StimulationAppService(
        ipc_runtime, process_manager, output_results, admission,
        plugin_preparer=plugin_preparer, external_content_pinner=external_content_pinner,
        snapshot_provider=stimulation_snapshot,
    )
    actuation = ActuationAppService(
        ipc_runtime, actuation_process_manager, output_results, admission,
        plugin_preparer=plugin_preparer, external_content_pinner=external_content_pinner,
        snapshot_provider=actuation_snapshot,
    )
    ipc_runtime.subscribe(EventType.CommandResult, output_results.on_result)
    add_state_listener = getattr(ipc_runtime, "add_state_listener", None)
    if callable(add_state_listener):
        add_state_listener(output_results.notify_state_changed)
    ipc_runtime.subscribe(EventType.PeerDeliveryFault, stimulation.on_peer_delivery_fault)
    ipc_runtime.subscribe(EventType.PeerDeliveryFault, actuation.on_peer_delivery_fault)
    ipc_runtime.subscribe(EventType.ActuationAck, actuation.on_actuation_ack)
    ipc_runtime.subscribe(EventType.ActuationFault, actuation.on_actuation_fault)
    ipc_runtime.subscribe(EventType.ActuationState, actuation.on_actuation_state)
    bind_peers = getattr(engine_service, "bind_output_peers", None)
    if callable(bind_peers):
        bind_peers(stimulation=stimulation, actuation=actuation)
    return AppContainer(
        ipc_runtime=ipc_runtime,
        engine_service=engine_service,
        acquisition_service=acquisition_service,
        stimulation_service=stimulation,
        stimulation_process_manager=process_manager,
        results_service=ResultsService(lambda: view.generation),
        actuation_process_manager=actuation_process_manager,
        actuation_service=actuation,
        command_results=command_results,
    )


# ---------------------------------------------------------------------------
# Full construction (performs engine startup)
# ---------------------------------------------------------------------------

async def build_container(*, host_settings: dict | None = None,
                          allow_process_termination: bool = True) -> AppContainer:
    """Wire services; resolve configuration and build workers on engine start."""
    host_settings = load_host_settings() if host_settings is None else dict(host_settings)
    store = ManagedPluginPackageStore()
    repository = TomlConfigurationRepository()
    return await _build_container_services(
        host_settings, allow_process_termination, store, repository, RLock(),
    )


async def _build_container_services(host_settings, allow_process_termination, package_store, repository, package_references_lock):
    controller_roots = (repository.root, package_store.plugin_dir)
    execution_history = PluginExecutionHistory(repository.root)
    artifact_preparer = PluginArtifactPreparer(package_store)

    def prepare_plugins(snapshot, modules):
        with package_references_lock:
            return artifact_preparer.prepare_snapshot(snapshot, modules)

    def pin_external_plugins(snapshot, modules):
        with package_references_lock:
            return artifact_preparer.pin_external_contents(snapshot, modules)
    configuration = ConfigurationService(
        repository,
        CatalogConfigurationAdapter(package_store.catalog, platform_name=package_store.installer.platform_name),
        active_server_settings=host_settings,
        change_guard=lambda: package_references_lock,
        profile_versions=package_store,
    )
    actuation_manager = ActuationProcessManager(
        allow_process_termination=allow_process_termination, record_execution=execution_history.record,
        controller_roots=controller_roots,
    )
    stimulation_manager = StimulationProcessManager(
        allow_process_termination=allow_process_termination, record_execution=execution_history.record,
        controller_roots=controller_roots,
    )

    # Processes are single-use, so every restart requires a fresh engine graph.
    container: AppContainer | None = None

    def startup_snapshot():
        try:
            engine_settings = repository.get_engine()
        except (ValueError, KeyError, RuntimeError, OSError) as exc:
            raise RuntimeError(f"Engine configuration is invalid: {exc}") from exc
        if engine_settings is None:
            with package_references_lock:
                if repository.get_engine() is None:
                    try:
                        repository.save_engine(configuration.propose_engine(ENGINE_SETTING_DEFAULTS), expected_revision=None)
                    finally:
                        if container is not None and container.runtime_configuration is not None:
                            container.runtime_configuration.notify_section_changed("engine")
        return accepted_runtime_settings(profiles=configuration, active_kinds=set())

    engine_service = NeuroEngineService(
        engine_factory=lambda snapshot: NeuroEngineBuilder(
            settings_snapshot=snapshot, allow_process_termination=allow_process_termination,
            execution_history_root=repository.root, controller_roots=controller_roots,
        ).build(),
        snapshot_provider=startup_snapshot,
        plugin_preparer=prepare_plugins,
    )
    await engine_service.startup()
    runtime_view = EngineRuntimeView(engine_service)
    container = assemble(engine_service,
                         settings=host_settings, acquisition_settings=_RuntimeSettings(runtime_view, configuration),
                         actuation_process_manager=actuation_manager,
                         stimulation_process_manager=stimulation_manager,
                         ipc_runtime=IpcRuntime(record_execution=execution_history.record),
                         plugin_preparer=prepare_plugins,
                         external_content_pinner=pin_external_plugins,
                         stimulation_snapshot=lambda: configuration.materialize(configuration.selected_configuration(("stimulation",))),
                         actuation_snapshot=lambda: configuration.materialize(configuration.selected_configuration(("actuation",))),
                         admission=engine_service.admission,
                         runtime_view=runtime_view)
    container.configuration_service = configuration
    container.signal_setup_service = SignalSetupService(
        configuration, runtime_view, container.acquisition_service,
        container.command_results,
    )
    engine_service.configure_modules(
        container.acquisition_service, container.command_results, container.signal_setup_service,
        lambda module: accepted_runtime_settings(profiles=configuration, active_kinds=MODULE_KINDS[module]),
        stimulation=container.stimulation_service,
        actuation=container.actuation_service,
    )
    container.node_configuration = NodeConfigurationService(configuration, stimulation=container.stimulation_service,
                                                          actuation=container.actuation_service)
    packages: PluginPackageService
    runtime_configuration = RuntimeConfigurationService(
        configuration, engine_service, stimulation=container.stimulation_service, actuation=container.actuation_service,
        reference_guard=lambda: package_references_lock,
        package_epoch=lambda package_id, version: packages.package_mutation_epoch(package_id, version),
        executor=RuntimeApplyCoordinator(engine_service, configuration, container.acquisition_service,
                                          container.stimulation_service,
                                          container.command_results, repository=repository,
                                          actuation=container.actuation_service,
                                          signal_preparer=container.signal_setup_service.prepare,
                                          signal_detacher=container.signal_setup_service.detach,
                                          signal_try_preparer=container.signal_setup_service.try_prepare),
    )
    container.runtime_configuration = runtime_configuration
    packages = PluginPackageService(
        package_store, configuration_references=configuration.package_references,
        runtime_references=lambda: tuple(
            reference
            for snapshot in (*engine_service.runtime_package_snapshots, *container.stimulation_service.runtime_package_snapshots,
                             *(container.actuation_service.runtime_package_snapshots if container.actuation_service is not None else ()),
                             *runtime_configuration.pending_package_snapshots)
            for reference in package_references_from_settings(snapshot)
        ),
        admission_guard=lambda: package_references_lock,
    )
    container.plugin_package_service = packages
    container.plugin_market_service = configured_market_service(packages)
    container.controller_roots = controller_roots
    return container


def _acquisition_binding(engine):
    """Resolve the running source, never a saved selection awaiting Apply."""
    return EngineRuntimeView(engine).acquisition_binding()


class _RuntimeSettings:
    """Status metadata follows the running snapshot, including after saved edits."""
    def __init__(self, engine, profiles):
        self.engine = engine
        self.profiles = profiles

    def get(self, key, default=None):
        snapshot = self.engine.applied_snapshot
        if snapshot is None or not self.engine.is_engine_ready:
            try:
                accepted = self.profiles.selected_configuration(("acquisition",))
                snapshot = self.profiles.materialize(accepted)
            except (ValueError, KeyError, RuntimeError, OSError):
                # Optional status metadata must not block configuration repair.
                return default
        return snapshot.get(key, default)


# ---------------------------------------------------------------------------
# EventBus listener registration
# ---------------------------------------------------------------------------

def register_engine_listeners(
    container: AppContainer,
    extra_subscriptions: Iterable[tuple[EventType, Callable]] = (),
) -> int:
    """
    Subscribe read-model and any extra (e.g. presentation) listeners to the
    engine's EventBus. The service must be initialised; subscriptions are
    replayed when the graph is built at the actual engine start.

    Application-level subscriptions (read-model sync) are owned here; the caller
    supplies presentation-level ones (e.g. WebSocket broadcaster) via
    ``extra_subscriptions`` so this module need not import the presentation layer.

    Returns the number of subscriptions registered (0 if the service is not initialised).
    """
    engine = container.engine_service
    if not engine.is_initialized:
        logger.warning("register_engine_listeners: engine not initialised — skipped")
        return 0

    def forward_trial(event):
        generation = getattr(event.data, "generation", None)
        def engine_current():
            return engine.is_engine_ready and generation == engine.generation

        if engine_current():
            if container.actuation_service is not None:
                container.actuation_service.on_trial_completed(event, engine_current)
            container.stimulation_service.on_trial_completed(event)

    subscriptions: list[tuple[EventType, Callable]] = [
        *(
            ((EventType.CommandResult, container.command_results.on_result),)
            if container.command_results is not None
            else ()
        ),
        (EventType.TrialCompleted, container.results_service.on_trial_completed),
        (EventType.TrialCompleted, forward_trial),
        (EventType.EpochProcessed, container.results_service.on_epoch_processed),
        (EventType.AcquisitionState, container.acquisition_service.on_acquisition_state),
        *(
            ((EventType.ProcessingInputFault, container.signal_setup_service.on_input_fault),)
            if container.signal_setup_service is not None
            else ()
        ),
        *extra_subscriptions,
    ]
    for event_type, handler in subscriptions:
        engine.subscribe(event_type, handler)

    logger.info("Engine listeners registered: %d", len(subscriptions))
    return len(subscriptions)
