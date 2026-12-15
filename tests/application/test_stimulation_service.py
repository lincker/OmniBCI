"""The renderer belongs to one independent, recoverable Stimulation session."""
import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock

import pytest

from omnibci.application.commands.stimulation_commands import StartStimulationCommand, StartStimTrialCommand
from omnibci.application.configuration.errors import ProfileRevisionConflict
from omnibci.application.services.command_result_service import CommandDeliveryError, CommandTimeoutError
from omnibci.shared.events import Event, EventType


async def start(service, snapshot):
    return await service.handle_start_stimulation(StartStimulationCommand(), settings_snapshot=snapshot)


@pytest.mark.asyncio
async def test_prepare_connect_enable_and_restart_preserve_or_replace_the_correct_identity(
    stimulation_service, stimulation_host, stimulation_snapshot, engine_service,
):
    svc = stimulation_service
    assert isinstance(svc._commands_lock, asyncio.Lock)
    await svc.prepare_external()
    first = svc.applied_snapshot
    assert first["CONFIG.engine_revision"] is None
    assert not engine_service.is_engine_ready
    assert await start(svc, stimulation_snapshot) == "prepared"
    await svc.prepare_external()
    assert svc.applied_snapshot == first
    stimulation_host.is_peer_connected.return_value = True
    assert svc.is_connected and not svc.is_active
    with pytest.raises(RuntimeError, match="Start stimulation"):
        await svc.handle_start_trial(StartStimTrialCommand(trial_params=[{}]))
    assert await start(svc, stimulation_snapshot) == "started"
    assert await start(svc, stimulation_snapshot) == "started"
    assert svc.runtime_package_snapshots == (first,)
    svc._process_manager.start.assert_not_called()
    engine_service.admission.quarantine("Engine recovery", "engine")
    await svc.handle_start_trial(StartStimTrialCommand(trial_params=[{"event_id": 7}]))
    assert svc._command_results.requests == [(EventType.StartStimTrial, {"n_trials": 1, "trial_params": [{"event_id": 7}]})]
    stimulation_host.cancel_unaccepted_peer.return_value = False
    await svc.stop()
    assert svc._command_results.requests[-1] == (EventType.StopStimulation, None)
    assert svc.owner_identity() == ("stopped", None, None)
    await svc.stop()
    await svc.prepare_external()
    assert svc.applied_snapshot["CONFIG.generation"] != first["CONFIG.generation"]
    assert svc.applied_snapshot["CONFIG.operation_id"] != first["CONFIG.operation_id"]


@pytest.mark.asyncio
async def test_listener_only_stop_skips_renderer_and_remains_idempotent(stimulation_service, stimulation_host):
    await stimulation_service.prepare_external()
    await stimulation_service.stop()
    await stimulation_service.stop()
    assert not stimulation_service.runtime_package_snapshots
    assert not stimulation_service._command_results.requests
    stimulation_host.cancel_unaccepted_peer.assert_awaited_once_with("stimulation")


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [EventType.StopStimulation, EventType.StartStimTrial])
@pytest.mark.parametrize("unknown", [True, False])
async def test_delivery_failure_preserves_ownership_and_scopes_recovery(
    stimulation_service, stimulation_snapshot, stimulation_host, engine_service, command, unknown,
):
    svc = stimulation_service
    stimulation_host.is_peer_connected.return_value = True
    stimulation_host.cancel_unaccepted_peer.return_value = False
    await start(svc, stimulation_snapshot)
    old = svc.applied_snapshot
    svc._command_results.request = AsyncMock(side_effect=CommandDeliveryError("request", command.name,
                                                                              "write failed", execution_unknown=unknown))
    with pytest.raises(CommandDeliveryError):
        if command == EventType.StopStimulation:
            await svc.stop()
        else:
            await svc.request(command, {"n_trials": 1, "trial_params": [{}]})
    assert svc.applied_snapshot == old
    assert engine_service.admission.requires_recovery("stimulation") == (unknown or command == EventType.StopStimulation)
    assert not engine_service.admission.requires_recovery("engine")
    svc._command_results.request.side_effect = None
    await svc.stop()
    assert not engine_service.admission.recovery_required


@pytest.mark.asyncio
async def test_recovery_prepares_retained_listener_and_stop_retries_only_unconfirmed_cleanup(
    stimulation_service, stimulation_host, stimulation_snapshot,
):
    svc = stimulation_service
    stimulation_host.is_peer_connected.return_value = True
    stimulation_host.cancel_unaccepted_peer.return_value = False
    await start(svc, stimulation_snapshot)
    retained = svc.applied_snapshot
    svc._command_results.request = AsyncMock(side_effect=CommandTimeoutError("lost", "StopStimulation", .01))
    with pytest.raises(CommandTimeoutError):
        await svc.stop()
    with pytest.raises(ProfileRevisionConflict):
        await start(svc, stimulation_snapshot)
    changed = {**stimulation_snapshot, "CONFIG.module_revisions": {"stimulation": "b" * 64}}
    await svc.prepare_external(changed)
    assert svc.applied_snapshot == retained
    svc._command_results.request.side_effect = None
    stimulation_host.close_peer.side_effect = OSError("close failed")
    with pytest.raises(OSError):
        await svc.stop()
    stimulation_host.close_peer.side_effect = None
    await svc.stop()
    assert svc._command_results.request.call_count == 2


@pytest.mark.asyncio
async def test_managed_renderer_starts_once_stops_after_engine_failure_and_preserves_uncertain_cleanup(
    stimulation_service, stimulation_host, stimulation_snapshot, engine_service,
):
    svc = stimulation_service
    selected = {**stimulation_snapshot, "STIMULATION.auto_spawn": True}
    await start(svc, selected)
    await start(svc, selected)
    svc._process_manager.start.assert_called_once_with(settings_snapshot=svc.applied_snapshot)
    assert svc.is_active
    engine_service.admission.quarantine("Engine crashed", "engine")
    stimulation_host.is_peer_connected.return_value = True
    stimulation_host.dispatch.side_effect = OSError("cannot send")
    with pytest.raises(OSError):
        await svc.stop()
    svc._process_manager.stop.assert_called_once()
    assert svc.runtime_package_snapshots
    stimulation_host.dispatch.side_effect = None
    await svc.stop()
    assert not svc.runtime_package_snapshots


@pytest.mark.asyncio
async def test_failed_managed_launch_cleans_process_and_listener(stimulation_service, stimulation_host, stimulation_snapshot):
    svc = stimulation_service
    svc._process_manager.start.side_effect = RuntimeError("renderer unavailable")
    with pytest.raises(RuntimeError, match="renderer unavailable"):
        await start(svc, {**stimulation_snapshot, "STIMULATION.auto_spawn": True})
    svc._process_manager.stop.assert_called_once()
    stimulation_host.close_peer.assert_awaited_once_with("stimulation")
    assert not svc.is_active and not svc.runtime_package_snapshots


@pytest.mark.asyncio
async def test_changed_external_configuration_replaces_only_after_confirmed_cleanup(
    stimulation_service, stimulation_host, stimulation_snapshot,
):
    svc = stimulation_service
    await svc.prepare_external()
    old = svc.applied_snapshot
    candidate = deepcopy(stimulation_snapshot)
    candidate["CONFIG.module_revisions"]["stimulation"] = "b" * 64
    await svc.prepare_external(candidate)
    assert svc.owner_identity()[2] == "b" * 64
    assert svc.owner_identity()[1] != old["CONFIG.generation"]
    stimulation_host.cancel_unaccepted_peer.assert_awaited_once_with("stimulation")


@pytest.mark.asyncio
async def test_feedback_requires_activation_and_connection(stimulation_service, stimulation_host, stimulation_snapshot):
    svc = stimulation_service
    feedback = Event(EventType.TrialCompleted, {})
    await svc.prepare_external()
    stimulation_host.is_peer_connected.return_value = True
    svc.on_trial_completed(feedback)
    stimulation_host.dispatch.assert_not_called()
    await start(svc, stimulation_snapshot)
    svc.on_trial_completed(feedback)
    stimulation_host.dispatch.assert_called_once_with(feedback)
    stimulation_host.is_peer_connected.return_value = False
    svc.on_trial_completed(feedback)
    assert stimulation_host.dispatch.call_count == 1


def test_only_current_stimulation_delivery_fault_can_quarantine(stimulation_service, engine_service):
    svc = stimulation_service
    svc._command_results = MagicMock()
    for role, channel in [("actuation", "current"), ("stimulation", "old")]:
        svc.on_peer_delivery_fault(Event(EventType.PeerDeliveryFault, {"peer": role, "channel_id": channel, "reason": "lost"}))
    assert not engine_service.admission.recovery_required
    event = Event(EventType.PeerDeliveryFault, {"peer": "stimulation", "channel_id": "current", "reason": "lost"})
    svc.on_peer_delivery_fault(event)
    assert engine_service.admission.recovery_status == {"stimulation": "lost"}
    svc._command_results.on_peer_delivery_fault.assert_called_once_with(event)


@pytest.mark.asyncio
async def test_feedback_status_matches_admission_during_recovery(stimulation_service, stimulation_host, stimulation_snapshot, engine_service):
    stimulation_host.is_peer_connected.return_value = True
    await start(stimulation_service, stimulation_snapshot)
    assert stimulation_service.status(True)["engine_linked"]
    engine_service.admission.quarantine("Unconfirmed trial", "stimulation")
    assert not stimulation_service.status(True)["engine_linked"]
    stimulation_service.on_trial_completed(Event(EventType.TrialCompleted))
    stimulation_host.dispatch.assert_not_called()


@pytest.mark.asyncio
async def test_publication_requires_the_current_listener_operation(stimulation_service, stimulation_host):
    from omnibci.application.configuration.errors import ConfigProfileConflictError
    await stimulation_service.prepare_external()
    stimulation_host.node_operation_id.side_effect = lambda role: "different-operation"
    with pytest.raises(ConfigProfileConflictError, match="retained"):
        stimulation_service.node_configuration_snapshot(lambda: {})


@pytest.mark.asyncio
async def test_exited_managed_stimulation_reports_stopped_with_recovery_and_mints_fresh_identity(
    stimulation_service, stimulation_host, stimulation_snapshot, engine_service,
):
    svc = stimulation_service
    selected = {**stimulation_snapshot, "STIMULATION.auto_spawn": True}
    await start(svc, selected)
    first = svc.applied_snapshot
    # Simulate an unexpected clean exit (exitcode=0): process dies without stop().
    svc._process_manager.is_alive = False
    assert svc.owner_identity() == ("stopped", None, None)
    assert engine_service.admission.requires_recovery("stimulation")
    assert svc.runtime_package_snapshots == (first,)
    with pytest.raises(ProfileRevisionConflict):
        await start(svc, selected)
    # Confirmed clean stop releases the old session and clears recovery.
    await svc.stop()
    assert not engine_service.admission.requires_recovery("stimulation")
    assert svc.owner_identity() == ("stopped", None, None)
    await start(svc, selected)
    assert svc.applied_snapshot["CONFIG.generation"] != first["CONFIG.generation"]
    assert svc.applied_snapshot["CONFIG.operation_id"] != first["CONFIG.operation_id"]


@pytest.mark.asyncio
async def test_exited_managed_stimulation_with_failed_cleanup_retains_recovery_and_snapshot(
    stimulation_service, stimulation_snapshot, engine_service,
):
    svc = stimulation_service
    selected = {**stimulation_snapshot, "STIMULATION.auto_spawn": True}
    await start(svc, selected)
    first = svc.applied_snapshot
    svc._process_manager.is_alive = False
    svc._process_manager.stop.side_effect = RuntimeError("Stimulation cleanup was not confirmed (exitcode=1)")
    assert svc.owner_identity() == ("stopped", None, None)
    assert engine_service.admission.requires_recovery("stimulation")
    with pytest.raises(RuntimeError, match="exitcode=1"):
        await svc.stop()
    assert engine_service.admission.requires_recovery("stimulation")
    assert svc.runtime_package_snapshots == (first,)


@pytest.mark.asyncio
async def test_failed_managed_launch_preserves_original_error_when_rollback_also_fails(
    stimulation_service, stimulation_snapshot,
):
    svc = stimulation_service
    svc._process_manager.start.side_effect = RuntimeError("renderer init failed")
    svc._process_manager.stop.side_effect = OSError("cleanup failed")
    with pytest.raises(RuntimeError, match="renderer init failed") as exc_info:
        await start(svc, {**stimulation_snapshot, "STIMULATION.auto_spawn": True})
    assert any("cleanup failed" in note for note in getattr(exc_info.value, "__notes__", ()))


@pytest.mark.asyncio
async def test_shielded_request_handoff_serializes_waiters_and_coordinates_concurrent_stop(
    stimulation_service, stimulation_host, stimulation_snapshot, engine_service,
):
    from types import SimpleNamespace
    from omnibci.application.events import CommandResult

    svc = stimulation_service
    stimulation_host.is_peer_connected.return_value = True
    stimulation_host.cancel_unaccepted_peer.return_value = False
    await start(svc, stimulation_snapshot)

    entered = asyncio.Event()
    release = asyncio.Event()
    dispatched = []

    async def request(event_type, payload=None, *, timeout_s=None):
        dispatched.append(event_type)
        if event_type is EventType.StartStimTrial:
            entered.set()
            await release.wait()
        return CommandResult("cmd", event_type.name, True)

    svc._command_results = SimpleNamespace(request=request)

    caller = asyncio.create_task(svc.request(EventType.StartStimTrial, {"n_trials": 1, "trial_params": [{}]}))
    await asyncio.wait_for(entered.wait(), timeout=2.0)

    # Cancelling the HTTP caller must NOT cancel the shielded task or release _commands_lock early.
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert svc._commands_lock.locked()
    assert len(svc._command_tasks) == 1

    # A second request queues behind _commands_lock, and concurrent stop waits for active reservation.
    queued = asyncio.create_task(svc.request(EventType.StartStimTrial, {"n_trials": 1, "trial_params": [{}]}))
    await asyncio.sleep(0)
    assert not queued.done()
    stop_task = asyncio.create_task(svc.stop())
    await asyncio.sleep(0)
    assert not stop_task.done()

    release.set()
    with pytest.raises(ProfileRevisionConflict):
        await asyncio.wait_for(queued, timeout=2.0)
    await asyncio.wait_for(stop_task, timeout=2.0)

    assert not svc._commands_lock.locked()
    assert not svc._command_tasks
    assert dispatched == [EventType.StartStimTrial, EventType.StopStimulation]
    with engine_service.admission.transition("stimulation"):
        assert engine_service.admission.owns("stimulation")


@pytest.mark.asyncio
async def test_shielded_request_cleans_up_when_cancelled_before_entry_or_timed_out(
    stimulation_service, stimulation_host, stimulation_snapshot, engine_service,
):
    from types import SimpleNamespace

    svc = stimulation_service
    stimulation_host.is_peer_connected.return_value = True
    stimulation_host.cancel_unaccepted_peer.return_value = False
    await start(svc, stimulation_snapshot)

    # 1. Cancel the inner shielded task before its coroutine begins executing.
    created_tasks = []
    real_create_task = asyncio.create_task

    def intercept_create_task(coro, *args, **kwargs):
        task = real_create_task(coro, *args, **kwargs)
        created_tasks.append(task)
        task.cancel()
        return task

    svc._command_results = SimpleNamespace(request=AsyncMock())
    original = asyncio.create_task
    asyncio.create_task = intercept_create_task
    try:
        with pytest.raises(asyncio.CancelledError):
            await svc.request(EventType.StartStimTrial, {"n_trials": 1, "trial_params": [{}]})
    finally:
        asyncio.create_task = original
    await asyncio.sleep(0)
    assert len(created_tasks) == 1
    assert not svc._commands_lock.locked()
    assert not svc._command_tasks
    svc._command_results.request.assert_not_awaited()
    with engine_service.admission.transition("stimulation"):
        assert engine_service.admission.owns("stimulation")

    # 2. Timeout during shielded request quarantines stimulation and releases lock + admission.
    async def timeout_request(event_type, payload=None, *, timeout_s=None):
        raise CommandTimeoutError("stim-timeout", event_type.name, 0.1)

    svc._command_results = SimpleNamespace(request=timeout_request)
    with pytest.raises(CommandTimeoutError, match="stim-timeout"):
        await svc.request(EventType.StartStimTrial, {"n_trials": 1, "trial_params": [{}]})
    assert not svc._commands_lock.locked()
    assert not svc._command_tasks
    assert engine_service.admission.requires_recovery("stimulation")
    with engine_service.admission.transition("stimulation", recovery=True):
        assert engine_service.admission.owns("stimulation")


@pytest.mark.asyncio
async def test_stimulation_startup_status_interleaving_k2_no_false_quarantine(
    stimulation_service, stimulation_snapshot, engine_service,
):
    import threading

    svc = stimulation_service
    selected = {**stimulation_snapshot, "STIMULATION.auto_spawn": True}
    start_entered = threading.Event()
    allow_start_finish = threading.Event()
    start_completed = threading.Event()

    class RacingManager:
        current_paradigm = None

        def __init__(self):
            self._alive = False
            self._raced = False

        @property
        def is_alive(self):
            if not self._raced and start_entered.is_set():
                self._raced = True
                # Let start() finish and set _enabled=True while status() holds a stale False reading.
                allow_start_finish.set()
                assert start_completed.wait(timeout=2.0)
                return False
            return self._alive

        def start(self, **kwargs):
            start_entered.set()
            assert allow_start_finish.wait(timeout=2.0)
            self._alive = True

        def stop(self):
            self._alive = False

    svc._process_manager = RacingManager()

    async def run_start():
        await start(svc, selected)
        start_completed.set()

    start_task = asyncio.create_task(run_start())
    assert await asyncio.to_thread(start_entered.wait, 2.0)

    mid = await asyncio.to_thread(svc.status, True)
    await asyncio.wait_for(start_task, timeout=2.0)

    assert mid["process_alive"] is False
    assert mid["active"] is False
    assert not engine_service.admission.requires_recovery("stimulation")

    after = svc.status(True)
    assert after["process_alive"] is True
    assert after["active"] is True
    assert not engine_service.admission.requires_recovery("stimulation")


@pytest.mark.asyncio
@pytest.mark.parametrize("reader_name", ["status", "owner_identity", "is_active"])
async def test_stimulation_stale_exit_across_stop_restart_rejected_by_epoch(
    stimulation_service, stimulation_snapshot, engine_service, reader_name,
):
    import threading

    svc = stimulation_service
    selected = {**stimulation_snapshot, "STIMULATION.auto_spawn": True}
    await start(svc, selected)

    # Simulate old child exiting, reader sampling process_alive=False, then pausing before quarantine.
    svc._process_manager.is_alive = False
    observed_dead = threading.Event()
    resume_reader = threading.Event()
    real_observe = svc._observe_managed_exit

    def paused_observe(*, process_alive: bool, expected_epoch: int | None = None) -> bool:
        observed_dead.set()
        assert resume_reader.wait(timeout=2.0)
        return real_observe(process_alive=process_alive, expected_epoch=expected_epoch)

    svc._observe_managed_exit = paused_observe

    def run_reader():
        if reader_name == "status":
            svc.status(True)
        elif reader_name == "owner_identity":
            svc.owner_identity()
        else:
            _ = svc.is_active

    reader = threading.Thread(target=run_reader, daemon=True)
    reader.start()
    try:
        assert await asyncio.to_thread(observed_dead.wait, 2.0)
        # Meanwhile stop() clears quarantine (advancing epoch) and a fresh healthy child starts.
        await svc.stop()
        await start(svc, selected)
        assert svc._process_manager.is_alive is True
        resume_reader.set()
        await asyncio.to_thread(reader.join, 2.0)
    finally:
        resume_reader.set()
        svc._observe_managed_exit = real_observe

    assert not engine_service.admission.requires_recovery("stimulation")
    assert svc.is_active is True


def test_stimulation_stale_exit_callback_and_peer_fault_after_clear_do_not_quarantine(
    stimulation_service, stimulation_host, engine_service,
):
    svc = stimulation_service
    svc._command_results = MagicMock()
    real_quarantine = engine_service.admission.quarantine

    def clear_before_quarantine(reason, scopes=None, *, expected_epoch=None):
        engine_service.admission.clear_quarantine("stimulation")
        return real_quarantine(reason, scopes, expected_epoch=expected_epoch)

    engine_service.admission.quarantine = clear_before_quarantine
    # 1. Stale peer delivery fault
    svc.on_peer_delivery_fault(Event(EventType.PeerDeliveryFault, {
        "peer": "stimulation", "channel_id": "current", "reason": "late write error",
    }))
    assert not engine_service.admission.requires_recovery("stimulation")
    svc._command_results.on_peer_delivery_fault.assert_not_called()

    # 2. Stale managed exit callback
    from omnibci.application.configuration.definitions import PreparedModuleConfig
    svc._config = PreparedModuleConfig.from_snapshot({
        "CONFIG.module_revisions": {"stimulation": "a" * 64}, "STIMULATION.auto_spawn": True,
    })
    svc._enabled = True
    svc.on_managed_process_exit()
    assert not engine_service.admission.requires_recovery("stimulation")


@pytest.mark.asyncio
async def test_delayed_old_managed_exit_listener_cannot_quarantine_replacement_session(
    stimulation_service, stimulation_snapshot, engine_service,
):
    svc = stimulation_service
    selected = {**stimulation_snapshot, "STIMULATION.auto_spawn": True}
    registered_listeners = []
    svc._process_manager.set_exit_listener = registered_listeners.append

    await start(svc, selected)
    assert len(registered_listeners) == 1
    old_listener = registered_listeners[0]

    # Stop old session (advancing epoch) and start a healthy replacement session.
    await svc.stop()
    await start(svc, selected)
    assert len(registered_listeners) == 2
    assert svc.is_active is True

    notifications = []
    svc.add_state_listener(lambda: notifications.append("changed"))
    svc._command_results = MagicMock()

    # Delayed watcher callback from the prior child fires AFTER replacement is active.
    old_listener()

    assert not engine_service.admission.requires_recovery("stimulation")
    assert svc.is_active is True
    assert not notifications
    svc._command_results.notify_state_changed.assert_not_called()


@pytest.mark.asyncio
async def test_output_session_offloads_prepare_and_external_resolution(
    stimulation_service, stimulation_snapshot,
):
    import threading

    svc = stimulation_service
    loop_tid = threading.get_ident()
    prep_entered, prep_release = threading.Event(), threading.Event()
    snap_entered, snap_release = threading.Event(), threading.Event()
    tids: dict[str, int] = {}

    def slow_preparer(snapshot, modules):
        tids["prepare"] = threading.get_ident()
        prep_entered.set()
        assert prep_release.wait(timeout=5.0)
        return snapshot

    def slow_snapshot():
        tids["external"] = threading.get_ident()
        snap_entered.set()
        assert snap_release.wait(timeout=5.0)
        return {**stimulation_snapshot, "STIMULATION.auto_spawn": False}

    svc._plugin_preparer = slow_preparer
    svc._snapshot_provider = slow_snapshot

    start_task = asyncio.create_task(start(svc, {**stimulation_snapshot, "STIMULATION.auto_spawn": True}))
    try:
        assert await asyncio.to_thread(prep_entered.wait, 2.0)
        assert tids["prepare"] != loop_tid
        for _ in range(3):
            await asyncio.sleep(0.01)
    finally:
        prep_release.set()
    await asyncio.wait_for(start_task, timeout=3.0)
    await svc.stop()

    ext_task = asyncio.create_task(svc.prepare_external())
    try:
        assert await asyncio.to_thread(snap_entered.wait, 2.0)
        assert tids["external"] != loop_tid
        for _ in range(3):
            await asyncio.sleep(0.01)
    finally:
        snap_release.set()
    await asyncio.wait_for(ext_task, timeout=3.0)
