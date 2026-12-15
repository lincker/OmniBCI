"""Actuation owns enablement, confirmed settlement and the retained external session."""
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from omnibci.application.configuration.errors import ConfigProfileConflictError, ProfileRevisionConflict
from omnibci.application.events import TrialOutcome
from omnibci.domain.classification import Classification
from omnibci.shared.events import Event, EventType


def selection(managed=False, revision="a"):
    return {"ACTUATION.auto_spawn": managed, "CONFIG.module_revisions": {"actuation": revision * 64}}


@pytest.mark.asyncio
async def test_managed_process_and_listener_own_one_identity_until_stop(actuation_service, actuation_host):
    owner = actuation_service
    actuation_host.is_peer_connected.return_value = True
    assert not owner.is_active and not owner.process_alive
    assert await owner.start(selection(True)) == "started"
    first = owner.applied_snapshot
    assert first["CONFIG.engine_revision"] is None
    actuation_host.ensure_peer_ready.assert_awaited_with("actuation", first)
    owner._process_manager.start.assert_called_once_with(settings_snapshot=first)
    assert await owner.start(selection(True)) == "started" and owner.is_active
    await owner.stop()
    owner._command_results.request.assert_awaited_once_with(EventType.SettleActuation)
    owner._process_manager.stop.assert_called_once()
    assert not owner.is_active and not owner.process_alive and owner.applied_snapshot is None
    await owner.start(selection(True))
    assert owner.applied_snapshot["CONFIG.generation"] != first["CONFIG.generation"]


@pytest.mark.asyncio
async def test_external_settle_and_resume_keep_identity_and_invalidate_queued_trials(actuation_service, actuation_host):
    owner = actuation_service
    assert await owner.start(selection()) == "prepared"
    first = owner.applied_snapshot
    actuation_host.cancel_unaccepted_peer.return_value = False
    actuation_host.is_peer_connected.return_value = True
    assert await owner.start(selection()) == "started"
    event = Event(EventType.TrialCompleted, TrialOutcome("graph", 1, Classification(1, 1)))
    owner.on_trial_completed(event, lambda: True)
    guard = actuation_host.forward_to_peer.call_args.args[-1]
    assert guard()
    await owner.stop()
    assert owner.owner_identity() == ("prepared", first["CONFIG.generation"], "a" * 64)
    assert owner.is_connected and not guard()
    await owner.stop()
    assert await owner.start(selection()) == "started" and not guard()
    assert owner._command_results.request.call_args_list == [
        call(EventType.ResumeActuation), call(EventType.SettleActuation), call(EventType.ResumeActuation)]
    assert owner.applied_snapshot == first
    actuation_host.close_peer.assert_not_awaited()
    owner._process_manager.start.assert_not_called()
    actuation_host.peer_connection_token.side_effect = lambda _: "new-socket"
    assert not owner.is_active
    assert await owner.start(selection()) == "started"


@pytest.mark.asyncio
async def test_prepared_listener_can_be_cancelled_without_command(actuation_service, actuation_host):
    owner = actuation_service
    await owner.prepare_external(selection())
    await owner.stop()
    actuation_host.cancel_unaccepted_peer.assert_awaited_once_with("actuation")
    owner._command_results.request.assert_not_awaited()
    assert owner.owner_identity() == ("stopped", None, None)


@pytest.mark.asyncio
async def test_disconnected_unsettled_session_pins_configuration_through_recovery(actuation_service, actuation_host):
    owner = actuation_service
    actuation_host.cancel_unaccepted_peer.return_value = False
    await owner.start(selection())
    original = owner.applied_snapshot
    with pytest.raises(RuntimeError, match="Reconnect"):
        await owner.stop()
    assert owner._admission.recovery_status.keys() == {"actuation"}
    assert owner.runtime_package_snapshots == (original,)
    owner._snapshot_provider = Mock(side_effect=AssertionError("Recovery must use retained settings"))
    await owner.prepare_external()
    assert owner.node_configuration_snapshot(Mock()) == ("running", original)
    with pytest.raises(ProfileRevisionConflict):
        await owner.start(selection())
    actuation_host.is_peer_connected.return_value = True
    await owner.stop()
    assert not owner._admission.recovery_required
    with pytest.raises(ConfigProfileConflictError, match="Disconnect"):
        await owner.release()
    actuation_host.is_peer_connected.return_value = False
    await owner.release()
    assert not owner.runtime_package_snapshots


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [EventType.ResumeActuation, EventType.SettleActuation])
async def test_wrong_receipt_retains_external_owner_for_settlement_retry(actuation_service, actuation_host, command):
    owner = actuation_service
    await owner.start(selection())
    actuation_host.is_peer_connected.return_value = True
    actuation_host.cancel_unaccepted_peer.return_value = False
    if command == EventType.SettleActuation:
        await owner.start(selection())
    request = owner._command_results.request
    valid = request.side_effect
    request.side_effect = lambda _: SimpleNamespace(data={"generation": "wrong", "resumed": True})
    with pytest.raises(RuntimeError, match="did not confirm"):
        if command == EventType.ResumeActuation:
            await owner.start(selection())
        else:
            await owner.stop()
    assert not owner.is_active and owner._admission.requires_recovery("actuation")
    request.side_effect = valid
    await owner.stop()
    assert not owner._admission.requires_recovery("actuation") and owner.is_connected


@pytest.mark.asyncio
async def test_managed_settlement_failure_still_reaps_child_and_keeps_pins(actuation_service, actuation_host):
    owner = actuation_service
    actuation_host.is_peer_connected.return_value = True
    await owner.start(selection(True))
    owner._command_results.request.side_effect = RuntimeError("settlement timed out")
    with pytest.raises(RuntimeError, match="timed out"):
        await owner.stop()
    assert not owner.process_alive and owner.runtime_package_snapshots
    assert owner._admission.recovery_status.keys() == {"actuation"}
    assert owner.owner_identity() == ("stopped", None, None)
    await owner.stop()
    assert not owner.runtime_package_snapshots


@pytest.mark.asyncio
async def test_managed_settlement_error_is_preserved_when_process_stop_also_fails(actuation_service, actuation_host):
    owner = actuation_service
    actuation_host.is_peer_connected.return_value = True
    await owner.start(selection(True))
    owner._command_results.request.side_effect = RuntimeError("quiesce failed")
    owner._process_manager.stop.side_effect = OSError("child stop failed")
    with pytest.raises(RuntimeError, match="quiesce failed") as exc_info:
        await owner.stop()
    assert any("child stop failed" in note for note in getattr(exc_info.value, "__notes__", ()))


@pytest.mark.asyncio
async def test_exited_managed_actuation_reports_stopped_with_recovery_and_mints_fresh_identity(
    actuation_service, actuation_host,
):
    owner = actuation_service
    actuation_host.is_peer_connected.return_value = True
    await owner.start(selection(True))
    first = owner.applied_snapshot
    owner._process_manager.is_alive = False
    assert owner.owner_identity() == ("stopped", None, None)
    assert owner._admission.requires_recovery("actuation")
    assert owner.runtime_package_snapshots == (first,)
    with pytest.raises(ProfileRevisionConflict):
        await owner.start(selection(True))
    await owner.stop()
    assert not owner._admission.requires_recovery("actuation")
    await owner.start(selection(True))
    assert owner.applied_snapshot["CONFIG.generation"] != first["CONFIG.generation"]
    assert owner.applied_snapshot["CONFIG.operation_id"] != first["CONFIG.operation_id"]


@pytest.mark.asyncio
async def test_status_blocked_on_process_manager_lock_does_not_stall_ipc_eligibility(
    actuation_service, actuation_host,
):
    import threading
    import time

    owner = actuation_service
    actuation_host.is_peer_connected.return_value = True
    await owner.start(selection(True))
    lifecycle_lock = threading.Lock()
    entered = threading.Event()
    release = threading.Event()

    class BlockingManager:
        @property
        def is_alive(self):
            entered.set()
            with lifecycle_lock:
                return True

        @property
        def current_effector(self):
            with lifecycle_lock:
                return "effector"

    owner._process_manager = BlockingManager()
    event = Event(EventType.TrialCompleted, TrialOutcome("graph", 1, Classification(1, 1)))
    owner.on_trial_completed(event, lambda: True)
    eligible = actuation_host.forward_to_peer.call_args.args[-1]

    lifecycle_lock.acquire()
    status_done = threading.Event()

    def poll():
        owner.status(True)
        status_done.set()

    thread = threading.Thread(target=poll, daemon=True)
    thread.start()
    try:
        assert entered.wait(2.0)
        start_time = time.monotonic()
        assert eligible() is True
        elapsed = time.monotonic() - start_time
        assert elapsed < 0.15
    finally:
        lifecycle_lock.release()
        release.set()
        thread.join(2.0)
    assert status_done.is_set()


@pytest.mark.asyncio
async def test_invalid_command_fault_is_recorded_without_quarantining_session(actuation_service, actuation_host):
    owner = actuation_service
    actuation_host.is_peer_connected.return_value = True
    actuation_host.is_current_peer_channel.side_effect = lambda role, cid: role == "actuation" and cid == "ch-current"
    assert await owner.start(selection()) == "started"

    owner.on_actuation_fault(Event(EventType.ActuationFault, {
        "peer": "actuation",
        "channel_id": "ch-current",
        "code": "INVALID_COMMAND",
        "command_id": "cmd-bad-1",
        "message": "confidence out of range",
    }))
    assert not owner._admission.requires_recovery("actuation")
    assert owner.last_command_fault == {
        "code": "INVALID_COMMAND",
        "command_id": "cmd-bad-1",
        "message": "confidence out of range",
    }

    trial = Event(EventType.TrialCompleted, TrialOutcome("graph", 1, Classification(2, 1)))
    owner.on_trial_completed(trial, lambda: True)
    actuation_host.forward_to_peer.assert_called_once()


@pytest.mark.asyncio
async def test_link_lost_quarantines_unsettled_session_even_after_reconnect_but_ignores_settled_or_stale_channel(
    actuation_service, actuation_host,
):
    owner = actuation_service
    actuation_host.cancel_unaccepted_peer.return_value = False
    actuation_host.is_peer_connected.return_value = True
    actuation_host.is_current_peer_channel.side_effect = lambda role, cid: role == "actuation" and cid == "ch-1"
    assert await owner.start(selection()) == "started"

    # Alarm from a replaced channel is ignored.
    owner.on_actuation_fault(Event(EventType.ActuationFault, {
        "peer": "actuation",
        "channel_id": "ch-old",
        "code": "LINK_LOST",
        "message": "heartbeat timeout",
    }))
    assert owner.is_active and not owner._admission.requires_recovery("actuation")

    # Watchdog marks channel disconnected first, then emits LINK_LOST for ch-1.
    actuation_host.is_peer_connected.return_value = False
    assert not owner.is_active
    owner.on_actuation_fault(Event(EventType.ActuationFault, {
        "peer": "actuation",
        "channel_id": "ch-1",
        "code": "LINK_LOST",
        "message": "heartbeat timeout (1.100s)",
    }))
    assert owner._admission.requires_recovery("actuation")

    # Even if the external peer reconnects before settlement, zero new intents forward.
    actuation_host.is_peer_connected.return_value = True
    owner.on_trial_completed(Event(EventType.TrialCompleted, TrialOutcome("graph", 2, Classification(1, 1))), lambda: True)
    actuation_host.forward_to_peer.assert_not_called()

    # Stop settles and clears recovery; a subsequent LINK_LOST after settlement is ignored.
    await owner.stop()
    assert not owner._admission.requires_recovery("actuation")
    actuation_host.is_peer_connected.return_value = False
    owner.on_actuation_fault(Event(EventType.ActuationFault, {
        "peer": "actuation",
        "channel_id": "ch-1",
        "code": "LINK_LOST",
        "message": "link lost",
    }))
    assert not owner._admission.requires_recovery("actuation")


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["COMMAND_FAILED", "COMMAND_INTERRUPTED"])
async def test_device_execution_fault_quarantines_session_without_optional_flags(actuation_service, actuation_host, code):
    owner = actuation_service
    actuation_host.is_peer_connected.return_value = True
    actuation_host.is_current_peer_channel.side_effect = lambda role, cid: role == "actuation" and cid == "ch-1"
    assert await owner.start(selection(True)) == "started"

    owner.on_actuation_fault(Event(EventType.ActuationFault, {
        "peer": "actuation",
        "channel_id": "ch-1",
        "code": code,
        "command_id": "cmd-7",
        "message": "Device completion is unconfirmed",
    }))
    assert owner._admission.requires_recovery("actuation")
    assert not owner.is_active
    owner.on_trial_completed(Event(EventType.TrialCompleted, TrialOutcome("graph", 2, Classification(1, 1))), lambda: True)
    actuation_host.forward_to_peer.assert_not_called()


@pytest.mark.asyncio
async def test_fault_arriving_during_managed_start_cannot_be_overwritten_by_readiness(actuation_service, actuation_host):
    owner = actuation_service
    actuation_host.is_current_peer_channel.return_value = True
    def lose_link(*, settings_snapshot):
        owner.on_actuation_fault(Event(EventType.ActuationFault, {
            "peer": "actuation", "channel_id": "current", "code": "LINK_LOST",
        }))
    owner._process_manager.start.side_effect = lose_link
    with pytest.raises(RuntimeError, match="settlement"):
        await owner.start(selection(True))
    assert owner._admission.requires_recovery("actuation")
    assert not owner.is_active


@pytest.mark.asyncio
async def test_actuation_telemetry_is_session_scoped_deduplicates_heartbeats_and_notifies_listeners(
    actuation_service, actuation_host,
):
    owner = actuation_service
    actuation_host.cancel_unaccepted_peer.return_value = False
    actuation_host.is_peer_connected.return_value = True
    actuation_host.is_current_peer_channel.side_effect = lambda role, cid: role == "actuation" and cid == "ch-1"
    received: list[Event] = []
    owner.add_telemetry_listener(received.append)

    assert await owner.start(selection()) == "started"
    session = owner.applied_snapshot["CONFIG.generation"]

    # Stale channel state is ignored.
    owner.on_actuation_state(Event(EventType.ActuationState, {
        "peer": "actuation", "channel_id": "ch-old", "position": 99,
    }))
    assert owner.last_state is None
    assert received == []

    # Initial heartbeat is recorded once; duplicate heartbeats are suppressed.
    owner.on_actuation_state(Event(EventType.ActuationState, {
        "peer": "actuation", "channel_id": "ch-1", "heartbeat": True,
    }))
    owner.on_actuation_state(Event(EventType.ActuationState, {
        "peer": "actuation", "channel_id": "ch-1", "heartbeat": True,
    }))
    assert owner.last_state == {"heartbeat": True}
    assert len(received) == 1
    assert received[0].type == EventType.ActuationState
    assert received[0].data["state"] == {"heartbeat": True}
    assert received[0].data["session"] == session

    # Rich device state updates last_state and subsequent heartbeats do not clobber it.
    owner.on_actuation_state(Event(EventType.ActuationState, {
        "peer": "actuation", "channel_id": "ch-1", "position": 3.5, "mode": "closed_loop",
    }))
    owner.on_actuation_state(Event(EventType.ActuationState, {
        "peer": "actuation", "channel_id": "ch-1", "heartbeat": True,
    }))
    assert owner.last_state == {"position": 3.5, "mode": "closed_loop"}
    assert len(received) == 2

    # Non-quarantining fault is emitted without quarantining.
    owner.on_actuation_fault(Event(EventType.ActuationFault, {
        "peer": "actuation", "channel_id": "ch-1",
        "code": "INVALID_COMMAND", "command_id": "c-1", "message": "bad target",
    }))
    assert owner.last_fault["code"] == "INVALID_COMMAND"
    assert owner.last_fault["quarantined"] is False
    assert not owner._admission.requires_recovery("actuation")
    assert received[-1].type == EventType.ActuationFault
    assert received[-1].data["quarantined"] is False

    # Quarantining fault updates status, quarantines, emits telemetry, and clears after confirmed settlement.
    owner.on_actuation_fault(Event(EventType.ActuationFault, {
        "peer": "actuation", "channel_id": "ch-1",
        "code": "COMMAND_FAILED", "command_id": "c-2", "target_id": 1, "message": "jammed",
    }))
    assert owner.last_fault["code"] == "COMMAND_FAILED"
    assert owner.last_fault["quarantined"] is True
    assert owner._admission.requires_recovery("actuation")
    assert received[-1].type == EventType.ActuationFault
    assert received[-1].data["quarantined"] is True

    status = owner.status(True)
    assert status["last_fault"]["code"] == "COMMAND_FAILED"
    assert status["last_state"] == {"position": 3.5, "mode": "closed_loop"}

    await owner.stop()
    assert not owner._admission.requires_recovery("actuation")
    assert owner.last_fault is None


@pytest.mark.asyncio
async def test_actuation_deferred_eligible_rejects_once_stop_transition_begins(
    actuation_service, actuation_host,
):
    import asyncio

    owner = actuation_service
    actuation_host.cancel_unaccepted_peer.return_value = False
    actuation_host.is_peer_connected.return_value = True
    assert await owner.start(selection()) == "started"

    event = Event(EventType.TrialCompleted, TrialOutcome("graph", 1, Classification(1, 1)))
    owner.on_trial_completed(event, lambda: True)
    eligible = actuation_host.forward_to_peer.call_args.args[-1]
    actuation_host.is_peer_connected.side_effect = lambda role: owner._admission.owns(role)
    assert eligible() is True
    actuation_host.is_peer_connected.side_effect = None
    actuation_host.is_peer_connected.return_value = True

    # Hold an active actuation command so stop_transition closes admission and waits.
    reservation = owner._admission.reserve_command("actuation")
    stop_entered = asyncio.Event()
    release_stop = asyncio.Event()

    async def hold_stop():
        async with owner._admission.stop_transition("actuation"):
            stop_entered.set()
            await release_stop.wait()

    stop_task = asyncio.create_task(hold_stop())
    await asyncio.sleep(0)
    assert not stop_entered.is_set()
    assert eligible() is False
    assert owner.status(True)["engine_linked"] is False

    owner._admission.release_reservation(reservation)
    await asyncio.wait_for(stop_entered.wait(), timeout=1.0)
    release_stop.set()
    await asyncio.wait_for(stop_task, timeout=1.0)
