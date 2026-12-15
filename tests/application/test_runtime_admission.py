"""Transitions exclude whole commands while nested internal commands remain usable."""
import asyncio
from threading import Event, Thread

import pytest

from omnibci.application.configuration.errors import ProfileRevisionConflict
from omnibci.application.runtime_admission import RuntimeAdmission, admitted


def test_active_operation_blocks_transition_until_all_nested_commands_finish():
    gate = RuntimeAdmission()
    with gate.command():
        with gate.command():
            assert sum(kind == "command" for _, kind in gate._owners.values()) == 1
        with pytest.raises(ProfileRevisionConflict):
            with gate.transition():
                pass
    with gate.transition():
        with gate.command():
            assert sum(kind == "command" for _, kind in gate._owners.values()) == 0


@pytest.mark.asyncio
async def test_transition_owner_passes_to_worker_thread_but_external_calls_reject():
    gate = RuntimeAdmission()
    rejected = Event()

    def external():
        try:
            with gate.command():
                pass
        except ProfileRevisionConflict:
            rejected.set()

    def internal():
        with gate.command():
            return gate.is_transition_owner

    with gate.transition():
        thread = Thread(target=external)
        thread.start()
        thread.join()
        assert rejected.is_set()
        assert await asyncio.to_thread(internal)
    with gate.command():
        pass


@pytest.mark.asyncio
async def test_async_admission_does_not_hold_thread_lock_and_releases_on_failure():
    gate = RuntimeAdmission()
    def probe():
        with gate._lock:
            return True

    class Service:
        _admission = gate

        @admitted
        async def command(self):
            assert await asyncio.to_thread(probe)
            raise ValueError("failed command")
    with pytest.raises(ValueError):
        await Service().command()
    assert not gate._owners


def test_unrelated_modules_can_transition_and_recovery_is_scoped():
    gate = RuntimeAdmission()
    reservation = gate.reserve_transition("processing")
    with gate.command("stimulation"):
        pass
    with gate.transition("actuation"):
        pass
    with pytest.raises(ProfileRevisionConflict):
        with gate.command("processing"):
            pass
    gate.release_reservation(reservation)
    gate.quarantine("Unknown output result", "actuation")
    with gate.command("stimulation"):
        pass
    with pytest.raises(ProfileRevisionConflict):
        with gate.command("actuation"):
            pass
    with gate.command("actuation", recovery=True):
        with gate.command("actuation"):
            pass


@pytest.mark.asyncio
async def test_stop_waits_for_owner_and_blocks_new_work_without_blocking_other_modules():
    gate = RuntimeAdmission()
    reservation = gate.reserve_transition("processing")
    stopped = asyncio.Event()

    async def stop():
        async with gate.stop_transition("processing"):
            stopped.set()

    task = asyncio.create_task(stop())
    await asyncio.sleep(0)
    assert not stopped.is_set()
    with pytest.raises(ProfileRevisionConflict):
        gate.reserve_transition("processing")
    with gate.transition("stimulation"):
        pass
    with gate.transition("processing", reservation=reservation):
        assert await asyncio.to_thread(lambda: nested_command(gate))
    await asyncio.wait_for(task, 1)
    assert stopped.is_set()
    with gate.transition("processing"):
        pass


def nested_command(gate):
    with gate.command("processing"):
        return gate.is_transition_owner


def test_nested_command_cannot_expand_its_owners_scope():
    gate = RuntimeAdmission()
    with gate.transition("stimulation"):
        with pytest.raises(ProfileRevisionConflict):
            with gate.command("actuation"):
                pass


@pytest.mark.parametrize("role", ["stimulation", "actuation"])
def test_engine_scope_excludes_outputs_but_server_shutdown_includes_them(role):
    gate = RuntimeAdmission()
    reservation = gate.reserve_transition(role)
    with gate.transition("engine"):
        assert not gate.owns("actuation") and not gate.owns("stimulation")
    with pytest.raises(ProfileRevisionConflict):
        gate.reserve_transition("all")
    gate.release_reservation(reservation)
    with gate.transition("engine"):
        assert gate.owns("processing")


@pytest.mark.asyncio
async def test_async_stop_waits_for_owner_and_preserves_internal_stops():
    gate = RuntimeAdmission()
    reservation = gate.reserve_transition("stimulation")
    waiting, stopped = asyncio.Event(), asyncio.Event()

    async def stop():
        waiting.set()
        async with gate.stop_transition("stimulation"):
            stopped.set()

    task = asyncio.create_task(stop())
    await asyncio.wait_for(waiting.wait(), 1)
    await asyncio.sleep(0)
    with gate.transition("stimulation", reservation=reservation):
        async with gate.stop_transition("stimulation"):
            assert not stopped.is_set()
    await asyncio.wait_for(task, 1)
    assert stopped.is_set()
    assert not gate._owners
    assert not gate._stopping
    assert not gate._waiters


@pytest.mark.asyncio
async def test_engine_stop_waits_for_existing_module_stop():
    gate = RuntimeAdmission()
    entered, release = asyncio.Event(), asyncio.Event()
    order = []

    async def stop_module():
        async with gate.stop_transition("processing"):
            entered.set()
            await release.wait()
            order.append("module")

    async def stop_engine():
        async with gate.stop_transition("engine"):
            order.append("engine")

    module = asyncio.create_task(stop_module())
    await entered.wait()
    engine = asyncio.create_task(stop_engine())
    await asyncio.sleep(0)
    assert not engine.done()
    release.set()
    await asyncio.gather(module, engine)
    assert order == ["module", "engine"]


def test_clearing_foundation_recovery_preserves_unconfirmed_module_state():
    gate = RuntimeAdmission()
    gate.quarantine("External output not settled", "actuation")
    gate.quarantine("Foundation not stopped", "engine")
    gate.clear_quarantine("engine")
    assert gate.recovery_status == {"actuation": "External output not settled"}
    gate.clear_quarantine()
    assert gate.recovery_status == {}


def test_public_recovery_flag_changes_only_when_quarantine_is_explicitly_cleared():
    gate = RuntimeAdmission()
    assert gate.recovery_required is False
    gate.quarantine("Unconfirmed device state")
    assert gate.recovery_required is True
    with gate.command(recovery=True):
        pass
    assert gate.recovery_required is True
    gate.clear_quarantine()
    assert gate.recovery_required is False


@pytest.mark.asyncio
async def test_reserved_command_handoff_and_async_lock_survive_caller_cancellation():
    gate = RuntimeAdmission()
    lock = asyncio.Lock()
    entered = asyncio.Event()
    release = asyncio.Event()
    stop_entered = asyncio.Event()

    await lock.acquire()
    reservation = gate.reserve_command("stimulation")
    assert reservation is not None

    async def owned_work():
        try:
            with gate.command("stimulation", reservation=reservation):
                entered.set()
                await release.wait()
        finally:
            lock.release()

    async def await_shielded():
        return await asyncio.shield(op_task)

    async def concurrent_stop():
        async with gate.stop_transition("stimulation"):
            stop_entered.set()

    op_task = asyncio.create_task(owned_work())
    caller = asyncio.create_task(await_shielded())
    await asyncio.wait_for(entered.wait(), timeout=1.0)

    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller

    # Both the command reservation and async lock stay held until owned_work finishes.
    with pytest.raises(ProfileRevisionConflict):
        gate.reserve_transition("stimulation")
    waiter = asyncio.create_task(lock.acquire())
    stop_task = asyncio.create_task(concurrent_stop())
    await asyncio.sleep(0.02)
    assert not waiter.done()
    assert not stop_entered.is_set()
    # A queued caller cannot bypass the waiting stop_transition once stop closes admission.
    with pytest.raises(ProfileRevisionConflict, match="stop is in progress"):
        gate.reserve_command("stimulation")

    release.set()
    await asyncio.wait_for(op_task, timeout=1.0)
    await asyncio.wait_for(stop_task, timeout=1.0)
    await asyncio.wait_for(waiter, timeout=1.0)
    lock.release()
    assert stop_entered.is_set()
    assert not lock.locked()
    assert not gate._owners
    assert not gate._stopping
    assert not gate._waiters
    with gate.transition("stimulation"):
        pass


def test_can_admit_command_enforces_nested_and_ordinary_rules_without_mutating_owners():
    import contextvars

    gate = RuntimeAdmission()

    class TrackedOwners(dict):
        mutations = 0

        def __setitem__(self, key, value):
            self.mutations += 1
            super().__setitem__(key, value)

        def pop(self, *args):
            self.mutations += 1
            return super().pop(*args)

    tracked = TrackedOwners()
    gate._owners = tracked

    with gate.transition("stimulation"):
        assert gate.can_admit_command("stimulation") is True
        assert gate.can_admit_command(None) is True
        # Nested expansion must fail immediately instead of falling back to idle ordinary check.
        assert gate.can_admit_command("actuation") is False
        assert contextvars.Context().run(gate.can_admit_command, "stimulation") is False
        assert contextvars.Context().run(gate.can_admit_command, "actuation") is True

    gate.quarantine("Unconfirmed output", "actuation")
    assert gate.can_admit_command("actuation") is False
    assert gate.can_admit_command("actuation", recovery=True) is True
    assert gate.can_admit_command("stimulation") is True

    with pytest.raises(ValueError, match="Unsupported runtime scope"):
        gate.can_admit_command("unknown")

    before = tracked.mutations
    assert gate.can_admit_command("stimulation") is True
    assert gate.can_admit_command("actuation") is False
    assert tracked.mutations == before


def test_clear_quarantine_unconditionally_advances_epochs_and_rejects_stale_quarantine():
    gate = RuntimeAdmission()
    notifications = []
    gate.add_state_listener(lambda: notifications.append(gate.recovery_status))

    for scope in ("engine", "acquisition", "processing", "stimulation", "actuation"):
        assert gate.quarantine_epoch(scope) == 0

    with pytest.raises(ValueError, match="Unsupported runtime scope"):
        gate.quarantine_epoch("unknown")

    # Unconditional advance even when _quarantine is empty.
    gate.clear_quarantine("processing")
    assert gate.quarantine_epoch("processing") == 1
    assert gate.quarantine_epoch("acquisition") == 0
    assert gate.quarantine_epoch("engine") == 0
    assert not notifications

    # Stale expected_epoch is rejected with False and no listener notification.
    assert gate.quarantine("late fault", "processing", expected_epoch=0) is False
    assert not gate.requires_recovery("processing")
    assert not notifications

    # Matching expected_epoch succeeds and notifies.
    assert gate.quarantine("current fault", "processing", expected_epoch=1) is True
    assert gate.requires_recovery("processing")
    assert len(notifications) == 1

    # clear_quarantine("engine") advances engine + acquisition + processing, not outputs.
    gate.clear_quarantine("engine")
    assert gate.quarantine_epoch("engine") == 1
    assert gate.quarantine_epoch("acquisition") == 1
    assert gate.quarantine_epoch("processing") == 2
    assert gate.quarantine_epoch("stimulation") == 0
    assert gate.quarantine_epoch("actuation") == 0

    # clear_quarantine("all") and None advance every scope.
    gate.clear_quarantine("all")
    assert gate.quarantine_epoch("engine") == 2
    assert gate.quarantine_epoch("stimulation") == 1
    assert gate.quarantine_epoch("actuation") == 1
    gate.clear_quarantine(None)
    assert gate.quarantine_epoch("engine") == 3
    assert gate.quarantine_epoch("processing") == 4
    assert gate.quarantine_epoch("actuation") == 2

    # Multi-scope expected_epoch is rejected explicitly.
    with pytest.raises(ValueError, match="single quarantine scope"):
        gate.quarantine("ambiguous", ("stimulation", "actuation"), expected_epoch=1)


@pytest.mark.asyncio
async def test_has_foreign_stop_or_transition_semantics_and_read_only():
    import asyncio
    import contextvars
    from unittest.mock import MagicMock

    gate = RuntimeAdmission()

    class TrackedOwners(dict):
        def __init__(self):
            super().__init__()
            self.mutations = 0

        def __setitem__(self, key, value):
            self.mutations += 1
            super().__setitem__(key, value)

        def pop(self, *args):
            self.mutations += 1
            return super().pop(*args)

    tracked = TrackedOwners()
    gate._owners = tracked
    mock_loop = MagicMock()
    waiter = (mock_loop, asyncio.Event())
    gate._waiters.add(waiter)

    def assert_predicate(expected: bool, *, ctx=None) -> None:
        before_mutations = tracked.mutations
        before_wakeups = mock_loop.call_soon_threadsafe.call_count
        actual = (
            ctx.run(gate.has_foreign_stop_or_transition, "acquisition")
            if ctx is not None
            else gate.has_foreign_stop_or_transition("acquisition")
        )
        assert actual is expected
        assert tracked.mutations == before_mutations
        assert mock_loop.call_soon_threadsafe.call_count == before_wakeups

    try:
        assert_predicate(False)

        # Nested inside own command("processing"): acquisition is NOT conflicted
        # (unlike can_admit_command("acquisition"), which returns False due to nested scope rules).
        with gate.command("processing"):
            assert gate.can_admit_command("acquisition") is False
            assert_predicate(False)

        # Inside own transition covering acquisition: NOT foreign; foreign context sees conflict.
        with gate.transition(("acquisition", "processing")):
            assert_predicate(False)
            assert_predicate(True, ctx=contextvars.Context())

        # Foreign command (non-transition) on acquisition is NOT a stop or transition conflict.
        with gate.command("acquisition"):
            assert_predicate(False, ctx=contextvars.Context())

        # Active stop_transition (both while waiting in _stopping and once acquired) conflicts.
        cmd_res = gate.reserve_command("acquisition")
        entered = asyncio.Event()
        release = asyncio.Event()

        async def hold_stop():
            async with gate.stop_transition("acquisition"):
                entered.set()
                await release.wait()

        stop_task = asyncio.create_task(hold_stop())
        await asyncio.sleep(0)
        assert not entered.is_set()
        assert_predicate(True)
        gate.release_reservation(cmd_res)
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        assert_predicate(True)
        release.set()
        await asyncio.wait_for(stop_task, timeout=1.0)
        assert_predicate(False)

        # Quarantined acquisition or engine conflicts.
        gate.quarantine("source fault", "acquisition")
        assert_predicate(True)
        gate.clear_quarantine("acquisition")
        gate.quarantine("engine fault", "engine")
        assert_predicate(True)
        gate.clear_quarantine("engine")
        assert_predicate(False)
    finally:
        gate._waiters.discard(waiter)
