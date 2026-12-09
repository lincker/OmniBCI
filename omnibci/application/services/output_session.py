"""Session identity, external preparation and retained ownership shared by output services."""
from abc import ABC, abstractmethod
import asyncio
from copy import deepcopy
from threading import RLock
from typing import Generic, TypeVar
from uuid import uuid4

from omnibci.application.configuration.definitions import (
    RuntimeSnapshot,
    module_runtime_settings,
    snapshot_generation,
    snapshot_is_auto_spawn,
    snapshot_module_revision,
    snapshot_operation_id,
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
        self._state_listeners = []
        self._snapshot = None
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

    def on_managed_process_exit(self) -> None:
        """Handle an autonomous managed-child exit detected by the process manager."""
        self._observe_managed_exit(process_alive=False)
        notify_cmd = getattr(self._command_results, "notify_state_changed", None)
        if callable(notify_cmd):
            notify_cmd(self.role)
        self._notify_state_changed()

    @property
    def applied_snapshot(self) -> RuntimeSnapshot | None:
        with self._state_lock:
            return deepcopy(self._snapshot)

    def _observe_managed_exit(self, *, process_alive: bool) -> bool:
        with self._state_lock:
            exited = (self._snapshot is not None
                      and snapshot_is_auto_spawn(self._snapshot, self.role)
                      and self._enabled and not process_alive)
        if exited and not self._admission.requires_recovery(self.role):
            self._admission.quarantine(
                f"{self.role.title()} subprocess exited unexpectedly; stop {self.role} to confirm cleanup",
                self.role,
            )
            self._notify_state_changed()
        return exited

    def owner_identity(self):
        with self._state_lock:
            snapshot = self._snapshot
            enabled = self._enabled
        if snapshot is None:
            return "stopped", None, None
        if snapshot_is_auto_spawn(snapshot, self.role):
            alive = self.process_alive
            if enabled and alive:
                return "active", snapshot_generation(snapshot), snapshot_module_revision(snapshot, self.role)
            if enabled and not alive:
                self._observe_managed_exit(process_alive=False)
            return "stopped", None, None
        return ("active" if self.is_active else "prepared", snapshot_generation(snapshot),
                snapshot_module_revision(snapshot, self.role))

    @property
    def runtime_package_snapshots(self):
        snapshot = self.applied_snapshot
        return (snapshot,) if snapshot is not None else ()

    @property
    def is_connected(self):
        return self._host.is_peer_connected(self.role)

    @property
    def is_active(self):
        with self._state_lock:
            if not self._enabled or self._snapshot is None:
                return False
            managed = snapshot_is_auto_spawn(self._snapshot, self.role)
        if managed:
            alive = self.process_alive
            if not alive:
                self._observe_managed_exit(process_alive=False)
            return alive
        return self.is_connected

    @property
    def process_alive(self):
        return self._process_manager is not None and self._process_manager.is_alive

    def _build_prepared_snapshot(self, selected: RuntimeSnapshot) -> RuntimeSnapshot:
        snapshot = module_runtime_settings(selected, self.role)
        snapshot.update({"CONFIG.generation": str(uuid4()), "CONFIG.operation_id": uuid4().hex,
                         "CONFIG.engine_revision": None})
        if snapshot_is_auto_spawn(snapshot, self.role):
            if self._plugin_preparer is not None:
                snapshot = self._plugin_preparer(snapshot, (self.role,))
        elif self._external_content_pinner is not None:
            snapshot = self._external_content_pinner(snapshot, (self.role,))
        return snapshot

    def _prepare(self, selected: RuntimeSnapshot) -> RuntimeSnapshot:
        revision = snapshot_module_revision(selected, self.role)
        if not revision:
            raise ConfigProfileConflictError(f"Select {self.role.title()} configuration before preparation")
        current = self.applied_snapshot
        if current is not None:
            same_revision = snapshot_module_revision(current, self.role) == revision
            managed_exited = snapshot_is_auto_spawn(current, self.role) and self._enabled and not self.process_alive
            if same_revision and not managed_exited:
                self._host.ensure_peer_ready_sync(self.role, current)
                return current
            self._release_session()
        snapshot = self._build_prepared_snapshot(selected)
        with self._state_lock:
            self._snapshot = snapshot
        try:
            self._host.ensure_peer_ready_sync(self.role, snapshot)
        except BaseException as exc:
            try:
                self._release_session()
            except BaseException as cleanup:
                exc.add_note(f"{self.role.title()} cleanup also failed: {cleanup}")
            raise
        self._notify_state_changed()
        return snapshot

    async def _prepare_async(self, selected: RuntimeSnapshot) -> RuntimeSnapshot:
        revision = snapshot_module_revision(selected, self.role)
        if not revision:
            raise ConfigProfileConflictError(f"Select {self.role.title()} configuration before preparation")
        current = self.applied_snapshot
        if current is not None:
            same_revision = snapshot_module_revision(current, self.role) == revision
            managed_exited = snapshot_is_auto_spawn(current, self.role) and self._enabled and not self.process_alive
            if same_revision and not managed_exited:
                await self._host.ensure_peer_ready(self.role, current)
                return current
            await self._release_session_async()
        snapshot = self._build_prepared_snapshot(selected)
        with self._state_lock:
            self._snapshot = snapshot
        try:
            await self._host.ensure_peer_ready(self.role, snapshot)
        except BaseException as exc:
            try:
                await self._release_session_async()
            except BaseException as cleanup:
                exc.add_note(f"{self.role.title()} cleanup also failed: {cleanup}")
            raise
        self._notify_state_changed()
        return snapshot

    def _resolve_external_snapshot(self, snapshot: RuntimeSnapshot | None) -> RuntimeSnapshot:
        if self._admission.requires_recovery(self.role):
            snapshot = self.applied_snapshot
            if snapshot is None:
                raise ConfigProfileConflictError(f"No retained external {self.role.title()} session to recover")
        elif snapshot is None:
            if self._snapshot_provider is None:
                raise ConfigProfileConflictError(f"Select an external {self.role.title()} configuration before preparation")
            snapshot = self._snapshot_provider()
        if snapshot_is_auto_spawn(snapshot, self.role):
            raise ConfigProfileConflictError(f"{self.role.title()} is managed by the server")
        return snapshot

    def prepare_external(self, snapshot=None):
        with self._admission.transition(self.role, recovery=True):
            self._prepare(self._resolve_external_snapshot(snapshot))

    async def prepare_external_async(self, snapshot=None):
        with self._admission.transition(self.role, recovery=True):
            await self._prepare_async(self._resolve_external_snapshot(snapshot))

    def node_configuration_snapshot(self, selected_snapshot):
        with self._admission.command(self.role, recovery=True):
            snapshot = self.applied_snapshot
            if snapshot is None:
                if self._admission.requires_recovery(self.role):
                    raise ConfigProfileConflictError(f"Stop {self.role.title()} before preparing an external session")
                return "selected", selected_snapshot()
            if (not self._host.is_peer_ready(self.role) or
                    not snapshot_is_auto_spawn(snapshot, self.role) and
                    self._host.node_operation_id(self.role) != snapshot_operation_id(snapshot)):
                raise ConfigProfileConflictError(f"Prepare the retained {self.role.title()} session before reconnecting")
            return "running", snapshot

    @abstractmethod
    def _release_session(self):
        """Retire this session and release its listener before preparing another."""

    async def _release_session_async(self):
        """Async release hook; subclasses with async stop override this."""
        await asyncio.to_thread(self._release_session)

    def _clear(self):
        with self._state_lock:
            self._snapshot = None
            self._enabled = False
            self._stop_confirmed = False
        self._admission.clear_quarantine(self.role)
        self._notify_state_changed()

    def on_peer_delivery_fault(self, event):
        fault = event.data
        if (isinstance(fault, dict) and fault.get("peer") == self.role
                and isinstance(fault.get("reason"), str)
                and self._host.is_current_peer_channel(self.role, fault.get("channel_id"))):
            self._admission.quarantine(fault["reason"], self.role)
            self._command_results.on_peer_delivery_fault(event)
            self._notify_state_changed()

    @property
    def execution_receipt(self):
        snapshot = self.applied_snapshot
        if snapshot is None:
            return None
        if snapshot.get(self.auto_spawn_key, True):
            return self._process_manager.execution_receipt if self._process_manager else None
        return self._host.execution_receipt(self.role)
