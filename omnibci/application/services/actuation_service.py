"""Own the Effector session, controller activation and confirmed device settlement."""
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import logging

from omnibci.application.commands.actuation_commands import intent_from_trial
from omnibci.application.configuration.definitions import (
    PreparedModuleConfig,
    RuntimeSnapshot,
)
from omnibci.application.configuration.errors import ConfigProfileConflictError, ProfileRevisionConflict
from omnibci.application.ports.ipc_port import ACTUATION_PEER
from omnibci.application.ports.output_process import ActuationProcess
from omnibci.application.services.output_session import OutputSession
from omnibci.domain.classification import MAX_SAFE_TARGET_ID
from omnibci.shared.events import Event, EventType

logger = logging.getLogger(__name__)


class ActuationAppService(OutputSession[ActuationProcess]):
    role = ACTUATION_PEER
    _VALID_ACK_STATUSES = frozenset({"ok", "superseded", "stale", "cancelled", "unmapped"})
    _enabled_connection = None
    _activation = None
    _settled_connection = None
    _unsettled = False
    _last_command_fault = None
    _last_fault = None
    _last_state = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._telemetry_listeners = []

    def add_telemetry_listener(self, callback) -> None:
        """Register a non-blocking callback for session-validated fault and state events."""
        with self._state_lock:
            if callback not in self._telemetry_listeners:
                self._telemetry_listeners.append(callback)

    def _emit_telemetry(self, event: Event) -> None:
        with self._state_lock:
            listeners = tuple(self._telemetry_listeners)
        for listener in listeners:
            try:
                listener(event)
            except Exception:
                logger.exception("Actuation telemetry listener failed")

    @property
    def last_command_fault(self):
        with self._state_lock:
            return dict(self._last_command_fault) if self._last_command_fault is not None else None

    @property
    def last_fault(self):
        with self._state_lock:
            return deepcopy(self._last_fault)

    @property
    def last_state(self):
        with self._state_lock:
            return deepcopy(self._last_state)

    @property
    def current_effector(self):
        return self._process_manager.current_effector if self._process_manager else None

    def _accepts_intents(self):
        with self._state_lock:
            if not self._enabled or self._config is None:
                return False
            managed = self._config.is_auto_spawn(self.role)
            enabled_connection = self._enabled_connection
        return bool(self.is_connected and (managed or self._host.peer_connection_token(self.role) == enabled_connection))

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
        return self._accepts_intents()

    def status(self, engine_ready):
        epoch = self._admission.quarantine_epoch(self.role)
        with self._state_lock:
            config = self._config
            enabled = self._enabled
            last_fault = deepcopy(self._last_fault)
            last_state = deepcopy(self._last_state)
        # Read process state outside _state_lock so IPC loop eligibility checks
        # (_accepts_intents) never block on _process_manager._lifecycle_lock.
        process_alive = self.process_alive
        effector = self.current_effector
        managed = config is not None and config.is_auto_spawn(self.role)
        if managed and enabled and not process_alive:
            self._observe_managed_exit(process_alive=False, expected_epoch=epoch)
        connected = self.is_connected
        active = bool(enabled and (process_alive if managed else self._accepts_intents()))
        return {"active": active, "connected": connected,
                "engine_linked": bool(engine_ready and active and self._admitted_for_status()),
                "process_alive": process_alive, "effector": effector,
                "last_fault": last_fault, "last_state": last_state}

    def _admitted_for_status(self) -> bool:
        return self._admission.can_admit_command(self.role) and self._accepts_intents()

    def _can_forward(self):
        try:
            with self._admission.command(self.role):
                return self._accepts_intents()
        except ProfileRevisionConflict:
            return False

    def on_trial_completed(self, event, engine_current):
        try:
            with self._admission.command(self.role):
                if not self._accepts_intents() or not engine_current():
                    return
                with self._state_lock:
                    session = self._config.generation if self._config is not None else None
                    activation = self._activation
                connection = self._host.peer_connection_token(self.role)
                intent = intent_from_trial(event.data)

                def eligible():
                    return self._activation is activation and engine_current() and self._can_forward()

                self._host.forward_to_peer(self.role, Event(EventType.ActuationCommand, intent),
                                           session, connection, eligible)
        except ProfileRevisionConflict:
            return
        except (ValueError, RuntimeError) as exc:
            logger.warning("Actuation trial forwarding failed: %s", exc)

    async def start(self, selected: PreparedModuleConfig | RuntimeSnapshot):
        with self._admission.transition(self.role):
            config = await self._prepare(selected)
            if self.is_active:
                return "started"
            managed = config.is_auto_spawn(self.role)
            connection = None if managed else self._host.peer_connection_token(self.role)
            if not managed and not connection:
                return "prepared"
            with self._state_lock:
                self._stop_confirmed = False
                self._settled_connection = None
                self._unsettled = True
            if managed:
                try:
                    if self._process_manager is None:
                        raise RuntimeError("No managed Actuation process is available")
                    await asyncio.to_thread(self._process_manager.start, settings_snapshot=config.to_dict())
                except BaseException as exc:
                    try:
                        await self._release_session()
                    except BaseException as cleanup:
                        raise RuntimeError(f"Actuation startup failed: {exc}. Cleanup failed: {cleanup}") from exc
                    raise
            else:
                try:
                    await self._control(EventType.ResumeActuation, config, "resumed")
                    if self._host.peer_connection_token(self.role) != connection:
                        raise RuntimeError("Actuation connection changed during activation")
                except Exception as exc:
                    self._admission.quarantine(str(exc), self.role)
                    raise
            with self._state_lock:
                if self._admission.requires_recovery(self.role):
                    raise RuntimeError("Actuation requires settlement after a fault during startup")
                self._enabled_connection = connection
                self._enabled = True
                self._activation = object()
            self._notify_state_changed()
            return "started"

    def _verify_control_receipt(self, data, config: PreparedModuleConfig, *flags: str) -> None:
        if not config.identity.matches_receipt(data, *flags, module=self.role):
            raise RuntimeError("Actuation did not confirm the requested boundary")

    async def _control(self, command, config: PreparedModuleConfig, *flags: str) -> None:
        if self._command_results is None:
            raise RuntimeError("No Actuation command broker is configured")
        result = await self._command_results.request(command)
        self._verify_control_receipt(result.data, config, *flags)

    async def stop(self):
        await self._stop(release=False)

    async def release(self):
        await self._release_session()

    def _clear(self):
        with self._state_lock:
            self._activation = self._enabled_connection = self._settled_connection = None
            self._unsettled = False
            self._last_command_fault = None
            self._last_fault = None
            self._last_state = None
            super()._clear()

    @staticmethod
    def _fault_record(fault: dict, *, quarantined: bool, session: str | None) -> dict:
        code = fault.get("code")
        target_id = fault.get("target_id")
        return {
            "code": code if isinstance(code, str) and code else "UNKNOWN",
            "source": fault.get("source") if isinstance(fault.get("source"), str) else None,
            "command_id": fault.get("command_id") if isinstance(fault.get("command_id"), str) else None,
            "target_id": target_id if type(target_id) is int and 0 <= target_id <= MAX_SAFE_TARGET_ID else None,
            "message": fault.get("message") if isinstance(fault.get("message"), str) else None,
            "quarantined": quarantined,
            "session": session,
            "received_at": datetime.now(timezone.utc).isoformat(),
        }

    def on_actuation_fault(self, event):
        fault = event.data
        if not isinstance(fault, dict) or fault.get("peer") != self.role:
            return
        code = fault.get("code")
        execution = fault.get("execution")
        emitted = None
        with self._state_lock:
            config = self._config
            if config is None or not self._host.is_current_peer_channel(self.role, fault.get("channel_id")):
                return
            session = config.generation
            if isinstance(execution, dict) and (
                execution.get("generation") != session
                or execution.get("operation_id") != config.operation_id
            ):
                return
            # Only validation failures are known to precede the device call.
            if code == "INVALID_COMMAND":
                self._last_command_fault = {
                    "code": code,
                    "command_id": fault.get("command_id"),
                    "message": fault.get("message"),
                }
                record = self._fault_record(fault, quarantined=False, session=session)
                self._last_fault = record
                emitted = Event(EventType.ActuationFault, deepcopy(record))
            else:
                if not self._unsettled and (code == "LINK_LOST" or not self._enabled):
                    return
                self._enabled = False
                self._enabled_connection = None
                self._activation = None
                message = fault.get("message")
                reason = (f"Actuation fault ({code}): {message}" if isinstance(message, str) and message
                          else f"Actuation fault ({code or 'UNKNOWN'}) requires settlement confirmation")
                self._admission.quarantine(reason, self.role)
                record = self._fault_record(fault, quarantined=True, session=session)
                self._last_fault = record
                emitted = Event(EventType.ActuationFault, deepcopy(record))
        if emitted is not None:
            self._emit_telemetry(emitted)
            self._notify_state_changed()

    def on_actuation_state(self, event):
        state = event.data
        if not isinstance(state, dict) or state.get("peer") != self.role:
            return
        emitted = None
        with self._state_lock:
            config = self._config
            if config is None or not self._host.is_current_peer_channel(self.role, state.get("channel_id")):
                return
            cleaned = {
                key: deepcopy(value)
                for key, value in state.items()
                if key not in {"peer", "channel_id"}
            }
            if not cleaned:
                return
            is_heartbeat = set(cleaned) == {"heartbeat"} and cleaned.get("heartbeat") is True
            if is_heartbeat and self._last_state is not None:
                return
            self._last_state = cleaned
            emitted = Event(EventType.ActuationState, {
                "state": deepcopy(cleaned),
                "session": config.generation,
                "received_at": datetime.now(timezone.utc).isoformat(),
            })
        if emitted is not None:
            self._emit_telemetry(emitted)
            self._notify_state_changed()

    def on_actuation_ack(self, event) -> None:
        data = event.data
        if not isinstance(data, dict):
            logger.warning("Ignoring actuation acknowledgement with non-dict payload")
            return
        peer = data.get("peer")
        if peer is not None and peer != self.role:
            return
        status = data.get("status")
        command_id = data.get("command_id")
        if (
            not isinstance(status, str)
            or status not in self._VALID_ACK_STATUSES
            or not isinstance(command_id, str)
            or not command_id
            or command_id != command_id.strip()
        ):
            logger.warning("Ignoring actuation acknowledgement without a valid status and command identity")
            return
        target_id = data.get("target_id")
        message = data.get("message")
        if isinstance(message, str) and message:
            logger.info(
                "Actuation ack command_id=%s status=%s target_id=%s message=%s",
                command_id, status, target_id, message,
            )
        else:
            logger.info(
                "Actuation ack command_id=%s status=%s target_id=%s",
                command_id, status, target_id,
            )

    async def _release_session(self):
        await self._stop(release=True)

    async def _stop(self, *, release: bool):
        async with self._admission.stop_transition(self.role):
            config = self.applied_config
            if config is None:
                self._clear()
                return
            managed = config.is_auto_spawn(self.role)
            if release and not managed and self.is_connected:
                raise ConfigProfileConflictError("Disconnect the settled external Actuation node before replacement")
            with self._state_lock:
                self._enabled = False
                self._enabled_connection = None
                self._activation = None
            try:
                if managed:
                    settle_error = None
                    try:
                        if self.process_alive and self.is_connected:
                            await self._settle(config)
                    except BaseException as exc:
                        settle_error = exc
                    try:
                        if self._process_manager:
                            await asyncio.to_thread(self._process_manager.stop)
                    except BaseException as stop_exc:
                        if settle_error is not None:
                            settle_error.add_note(f"Actuation process stop also failed: {stop_exc}")
                            raise settle_error
                        raise
                    if settle_error is not None:
                        raise settle_error
                    await self._host.close_peer(self.role)
                elif await self._keep_external_online(config, release):
                    with self._state_lock:
                        if self._last_fault is not None and self._last_fault.get("quarantined"):
                            self._last_fault = None
                    self._admission.clear_quarantine(self.role)
                    self._notify_state_changed()
                    return
            except BaseException as exc:
                self._admission.quarantine(str(exc), self.role)
                raise
            self._clear()

    async def _settle(self, config: PreparedModuleConfig):
        await self._control(EventType.SettleActuation, config, "paused", "execution_complete", "outputs_settled")

    async def _keep_external_online(self, config: PreparedModuleConfig, release: bool):
        if await self._host.cancel_unaccepted_peer(self.role):
            return False
        connection = self._host.peer_connection_token(self.role)
        if connection is None:
            if self._stop_confirmed and await self._host.close_settled_peer(self.role, self._settled_connection):
                return False
            raise RuntimeError("Reconnect the external Actuation node to confirm settlement")
        if release:
            raise ConfigProfileConflictError("Disconnect the external Actuation node before replacement")
        if not self._stop_confirmed or self._settled_connection != connection:
            self._stop_confirmed = False
            await self._settle(config)
            if self._host.peer_connection_token(self.role) != connection:
                raise RuntimeError("Actuation connection changed during settlement")
            with self._state_lock:
                self._settled_connection = connection
                self._stop_confirmed = True
                self._unsettled = False
        return True
