"""
StimulationAppService — Application Service.

Manages stimulation paradigm lifecycle through domain events.
"""
import asyncio

from omnibci.application.commands.stimulation_commands import StartStimulationCommand, StopStimulationCommand, StartStimTrialCommand
from omnibci.application.configuration.definitions import PreparedModuleConfig, RuntimeSnapshot
from omnibci.application.ports.ipc_port import STIMULATION_PEER
from omnibci.application.ports.output_process import StimulationProcess
from omnibci.application.services.command_result_service import (
    CommandDeliveryError,
    CommandTimeoutError,
)
from omnibci.application.services.output_session import OutputSession
from omnibci.shared.events import Event, EventType


class StimulationAppService(OutputSession[StimulationProcess]):
    """Own one prepared or active stimulation session until cleanup is confirmed."""
    role = STIMULATION_PEER

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._commands_lock = asyncio.Lock()
        self._command_tasks: set[asyncio.Task] = set()

    @property
    def current_paradigm(self):
        return self._process_manager.current_paradigm if self._process_manager else None

    def status(self, engine_ready):
        epoch = self._admission.quarantine_epoch(self.role)
        with self._state_lock:
            config = self._config
            enabled = self._enabled
        # Read process state outside _state_lock so slow child join() calls
        # cannot stall callers that only inspect in-memory session state.
        process_alive = self.process_alive
        paradigm = self.current_paradigm
        managed = config is not None and config.is_auto_spawn(self.role)
        if managed and enabled and not process_alive:
            self._observe_managed_exit(process_alive=False, expected_epoch=epoch)
        connected = self.is_connected
        active = bool(enabled and (process_alive if managed else connected))
        return {"active": active, "connected": connected, "process_alive": process_alive,
                "engine_linked": bool(engine_ready and active and connected and self._admitted_for_feedback()),
                "paradigm": paradigm}

    async def handle_start_stimulation(
        self, cmd: StartStimulationCommand, *, settings_snapshot: PreparedModuleConfig | RuntimeSnapshot,
    ):
        with self._admission.transition(STIMULATION_PEER):
            config = await self._prepare(settings_snapshot)
            if self.is_active:
                return "started"
            if config.is_auto_spawn(self.role):
                try:
                    if self._process_manager is None:
                        raise RuntimeError("No managed Stimulation process is configured")
                    await asyncio.to_thread(self._process_manager.start, settings_snapshot=config.to_dict())
                except BaseException as exc:
                    try:
                        await self.stop()
                    except BaseException as cleanup:
                        exc.add_note(f"Stimulation cleanup also failed: {cleanup}")
                    raise
            elif not self.is_connected:
                return "prepared"
            with self._state_lock:
                self._enabled = True
            self._notify_state_changed()
            return "started"

    async def _release_session(self):
        await self.stop()

    async def stop(self):
        async with self._admission.stop_transition(STIMULATION_PEER):
            config = self.applied_config
            if config is None:
                self._clear()
                return
            with self._state_lock:
                self._enabled = False
            try:
                if config.is_auto_spawn(self.role):
                    dispatch_error = None
                    try:
                        if self.is_connected:
                            self._host.dispatch(Event(EventType.StopStimulation))
                    except BaseException as exc:
                        dispatch_error = exc
                    try:
                        if self._process_manager is not None:
                            await asyncio.to_thread(self._process_manager.stop)
                    except BaseException as stop_exc:
                        if dispatch_error is not None:
                            dispatch_error.add_note(f"Stimulation process stop also failed: {stop_exc}")
                            raise dispatch_error
                        raise
                    if dispatch_error is not None:
                        raise dispatch_error
                elif not self._stop_confirmed:
                    if await self._host.cancel_unaccepted_peer(STIMULATION_PEER):
                        self._clear()
                        return
                    if not self._host.is_peer_ready(STIMULATION_PEER):
                        await self._host.ensure_peer_ready(STIMULATION_PEER, config.to_dict())
                    if self._command_results is None:
                        raise RuntimeError("No Stimulation command broker is configured")
                    await self._command_results.request(EventType.StopStimulation)
                    self._stop_confirmed = True
                await self._host.close_peer(STIMULATION_PEER)
            except BaseException as exc:
                self._admission.quarantine(str(exc) or "Stimulation stop was interrupted", STIMULATION_PEER)
                raise
            self._clear()

    async def handle_stop_stimulation(self, cmd: StopStimulationCommand):
        await self.stop()

    async def request(self, event_type, payload=None):
        await self._commands_lock.acquire()
        reservation = None
        started = False
        entered = False
        try:
            reservation = self._admission.reserve_command(STIMULATION_PEER)
            command_results = self._command_results
            if command_results is None:
                raise RuntimeError("No Stimulation command broker is configured")
            if not self.is_active or not self.is_connected:
                raise RuntimeError("Start stimulation before starting a trial" if event_type == EventType.StartStimTrial
                                   else "Start stimulation before sending a command")

            async def run():
                nonlocal entered
                entered = True
                try:
                    with self._admission.command(STIMULATION_PEER, reservation=reservation):
                        try:
                            return await command_results.request(event_type, payload)
                        except (CommandTimeoutError, CommandDeliveryError) as exc:
                            if isinstance(exc, CommandTimeoutError) or exc.execution_unknown:
                                self._admission.quarantine(str(exc), STIMULATION_PEER)
                            raise
                finally:
                    self._commands_lock.release()

            task = asyncio.create_task(run())
            self._command_tasks.add(task)

            def finish(done: asyncio.Task) -> None:
                self._command_tasks.discard(done)
                if not entered:
                    if reservation is not None:
                        self._admission.release_reservation(reservation)
                    self._commands_lock.release()
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(finish)
            started = True
        finally:
            if not started:
                if reservation is not None:
                    self._admission.release_reservation(reservation)
                self._commands_lock.release()
        return await asyncio.shield(task)

    async def handle_start_trial(self, cmd: StartStimTrialCommand):
        await self.request(EventType.StartStimTrial, {"n_trials": cmd.n_trials, "trial_params": cmd.trial_params})

    def _admitted_for_feedback(self) -> bool:
        return self._admission.can_admit_command(STIMULATION_PEER)

    def _forward_feedback(self, event=None):
        try:
            with self._admission.command(STIMULATION_PEER):
                if not self.is_active or not self.is_connected:
                    return False
                if event is not None:
                    self._host.dispatch(event)
                return True
        except RuntimeError:
            return False

    def on_trial_completed(self, event):
        self._forward_feedback(event)
