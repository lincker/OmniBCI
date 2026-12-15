"""Session identity, external preparation and retained ownership shared by output services."""
from abc import ABC, abstractmethod
import asyncio
from collections.abc import Callable
from threading import RLock
from typing import Any, Generic, TypeVar
from uuid import uuid4

from omnibci.application.configuration.definitions import (
    PreparedModuleConfig,
    RuntimeIdentity,
    RuntimeSnapshot,
)
from omnibci.application.configuration.errors import ConfigProfileConflictError
from omnibci.application.ports.ipc_port import PeerHostPort
from omnibci.application.ports.output_process import OutputProcess
from omnibci.application.runtime_admission import RuntimeAdmission
from omnibci.application.services.command_result_service import CommandExecutor


Process = TypeVar("Process", bound=OutputProcess)


class OutputSession(ABC, Generic[Process]):
    role: str

    def __init__(self, ipc_host: PeerHostPort, process_manager: Process | None = None,
                 command_results: CommandExecutor | None = None, admission=None, *,
                 plugin_preparer=None, external_content_pinner=None, snapshot_provider=None):
        self.auto_spawn_key = f"{self.role.upper()}.auto_spawn"
        self._host = ipc_host
        self._process_manager = process_manager
        self._command_results = command_results
        self._admission = admission or RuntimeAdmission()
        self._plugin_preparer = plugin_preparer
        self._external_content_pinner = external_content_pinner
        self._snapshot_provider = snapshot_provider
        self._state_lock = RLock()
        self._state_listeners: list[Callable[[], Any]] = []
        self._config: PreparedModuleConfig | None = None
        self._enabled = False
        self._stop_confirmed = False
        set_exit_listener = getattr(self._process_manager, "set_exit_listener", None)
        if callable(set_exit_listener):
            set_exit_listener(self.on_managed_process_exit)

    def add_state_listener(self, callback) -> None:
        """Register a non-blocking callback invoked when output session state changes."""
        with self._state_lock:
            if callback not in self._state_listeners:
                self._state_listeners.append(callback)

    def _notify_state_changed(self) -> None:
        with self._state_lock:
            listeners = tuple(self._state_listeners)
        for listener in listeners:
            try:
                listener()
            except Exception:
                pass

    def _bind_managed_exit_listener(self) -> None:
        set_exit_listener = getattr(self._process_manager, "set_exit_listener", None)
        if callable(set_exit_listener):
            epoch = self._admission.quarantine_epoch(self.role)
            set_exit_listener(
                lambda expected_epoch=epoch: self.on_managed_process_exit(expected_epoch=expected_epoch)
            )

    def on_managed_process_exit(self, *, expected_epoch: int | None = None) -> None:
        """Handle an autonomous managed-child exit detected by the process manager."""
        current_epoch = self._admission.quarantine_epoch(self.role)
        if expected_epoch is not None and current_epoch != expected_epoch:
            return
        epoch = current_epoch if expected_epoch is None else expected_epoch
        self._observe_managed_exit(process_alive=False, expected_epoch=epoch)
        notify_cmd = getattr(self._command_results, "notify_state_changed", None)
        if callable(notify_cmd):
            notify_cmd(self.role)
        self._notify_state_changed()

    @property
    def applied_config(self) -> PreparedModuleConfig | None:
        with self._state_lock:
            return self._config

    @property
    def runtime_identity(self) -> RuntimeIdentity | None:
        with self._state_lock:
            return self._config.identity if self._config is not None else None

    @property
    def applied_snapshot(self) -> RuntimeSnapshot | None:
        with self._state_lock:
            return self._config.to_runtime_snapshot() if self._config is not None else None

    def _observe_managed_exit(
        self, *, process_alive: bool, expected_epoch: int | None = None,
    ) -> bool:
        with self._state_lock:
            exited = (self._config is not None
                      and self._config.is_auto_spawn(self.role)
                      and self._enabled and not process_alive)
        if exited and not self._admission.requires_recovery(self.role):
            if self._admission.quarantine(
                f"{self.role.title()} subprocess exited unexpectedly; stop {self.role} to confirm cleanup",
                self.role,
                expected_epoch=expected_epoch,
            ):
                self._notify_state_changed()
        return exited

    def owner_identity(self):
        epoch = self._admission.quarantine_epoch(self.role)
        with self._state_lock:
            config = self._config
            enabled = self._enabled
        if config is None:
            return "stopped", None, None
        if config.is_auto_spawn(self.role):
            if not enabled:
                return "stopped", None, None
            alive = self.process_alive
            if alive:
                return "active", config.generation, config.module_revision(self.role)
            self._observe_managed_exit(process_alive=False, expected_epoch=epoch)
            return "stopped", None, None
        return ("active" if self.is_active else "prepared", config.generation,
                config.module_revision(self.role))

    @property
    def runtime_package_snapshots(self):
        snapshot = self.applied_snapshot
        return (snapshot,) if snapshot is not None else ()

    @property
    def is_connected(self):
        return self._host.is_peer_connected(self.role)

    @property
    def is_active(self):
        epoch = self._admission.quarantine_epoch(self.role)
        with self._state_lock:
            if not self._enabled or self._config is None:
                return False
            managed = self._config.is_auto_spawn(self.role)
        if managed:
            alive = self.process_alive
            if not alive:
                self._observe_managed_exit(process_alive=False, expected_epoch=epoch)
            return alive
        return self.is_connected

    @property
    def process_alive(self):
        return self._process_manager is not None and self._process_manager.is_alive

    def _build_prepared_config(self, selected: PreparedModuleConfig | RuntimeSnapshot) -> PreparedModuleConfig:
        config = PreparedModuleConfig.from_snapshot(selected).for_module(self.role).with_identity(
            generation=str(uuid4()),
            operation_id=uuid4().hex,
            engine_revision=None,
        )
        if config.is_auto_spawn(self.role):
            if self._plugin_preparer is not None:
                config = PreparedModuleConfig.from_snapshot(
                    self._plugin_preparer(config.to_runtime_snapshot(), (self.role,))
                )
        elif self._external_content_pinner is not None:
            config = PreparedModuleConfig.from_snapshot(
                self._external_content_pinner(config.to_runtime_snapshot(), (self.role,))
            )
        return config

    async def _prepare(self, selected: PreparedModuleConfig | RuntimeSnapshot) -> PreparedModuleConfig:
        revision = RuntimeIdentity.from_snapshot(selected).module_revision(self.role)
        if not revision:
            raise ConfigProfileConflictError(f"Select {self.role.title()} configuration before preparation")
        current = self.applied_config
        if current is not None:
            same_revision = current.module_revision(self.role) == revision
            managed_exited = current.is_auto_spawn(self.role) and self._enabled and not self.process_alive
            if same_revision and not managed_exited:
                await self._host.ensure_peer_ready(self.role, current.to_dict())
                if current.is_auto_spawn(self.role):
                    self._bind_managed_exit_listener()
                return current
            await self._release_session()
        if self._plugin_preparer is None and self._external_content_pinner is None:
            config = self._build_prepared_config(selected)
        else:
            config = await asyncio.to_thread(self._build_prepared_config, selected)
        with self._state_lock:
            self._config = config
        try:
            await self._host.ensure_peer_ready(self.role, config.to_dict())
        except BaseException as exc:
            try:
                await self._release_session()
            except BaseException as cleanup:
                exc.add_note(f"{self.role.title()} cleanup also failed: {cleanup}")
            raise
        if config.is_auto_spawn(self.role):
            self._bind_managed_exit_listener()
        self._notify_state_changed()
        return config

    def _resolve_external_config(self, snapshot: PreparedModuleConfig | RuntimeSnapshot | None) -> PreparedModuleConfig:
        if self._admission.requires_recovery(self.role):
            config = self.applied_config
            if config is None:
                raise ConfigProfileConflictError(f"No retained external {self.role.title()} session to recover")
        elif snapshot is None:
            if self._snapshot_provider is None:
                raise ConfigProfileConflictError(f"Select an external {self.role.title()} configuration before preparation")
            config = PreparedModuleConfig.from_snapshot(self._snapshot_provider())
        else:
            config = PreparedModuleConfig.from_snapshot(snapshot)
        if config.is_auto_spawn(self.role):
            raise ConfigProfileConflictError(f"{self.role.title()} is managed by the server")
        return config

    async def prepare_external(self, snapshot=None):
        with self._admission.transition(self.role, recovery=True):
            if snapshot is None and self._snapshot_provider is not None and not self._admission.requires_recovery(self.role):
                selected = await asyncio.to_thread(self._resolve_external_config, snapshot)
            else:
                selected = self._resolve_external_config(snapshot)
            await self._prepare(selected)

    def node_configuration_snapshot(self, selected_snapshot):
        with self._admission.command(self.role, recovery=True):
            config = self.applied_config
            if config is None:
                if self._admission.requires_recovery(self.role):
                    raise ConfigProfileConflictError(f"Stop {self.role.title()} before preparing an external session")
                return "selected", selected_snapshot()
            if (not self._host.is_peer_ready(self.role) or
                    not config.is_auto_spawn(self.role) and
                    self._host.node_operation_id(self.role) != config.operation_id):
                raise ConfigProfileConflictError(f"Prepare the retained {self.role.title()} session before reconnecting")
            return "running", config.to_runtime_snapshot()

    @abstractmethod
    async def _release_session(self):
        """Retire this session and release its listener before preparing another."""

    def _clear(self):
        with self._state_lock:
            self._config = None
            self._enabled = False
            self._stop_confirmed = False
        self._admission.clear_quarantine(self.role)
        self._notify_state_changed()

    def on_peer_delivery_fault(self, event):
        fault = event.data
        if not (isinstance(fault, dict) and fault.get("peer") == self.role
                and isinstance(fault.get("reason"), str)):
            return
        epoch = self._admission.quarantine_epoch(self.role)
        if not self._host.is_current_peer_channel(self.role, fault.get("channel_id")):
            return
        if self._admission.quarantine(fault["reason"], self.role, expected_epoch=epoch):
            on_fault = getattr(self._command_results, "on_peer_delivery_fault", None)
            if callable(on_fault):
                on_fault(event)
            self._notify_state_changed()

    @property
    def execution_receipt(self):
        config = self.applied_config
        if config is None:
            return None
        if config.is_auto_spawn(self.role):
            return self._process_manager.execution_receipt if self._process_manager else None
        return self._host.execution_receipt(self.role)
