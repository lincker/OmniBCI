"""Thread-safe request/result correlation for subprocess control commands."""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from omnibci.application.configuration.definitions import PreparedModuleConfig
from omnibci.application.events import (
    CommandFailureKind,
    CommandRequest,
    CommandResult,
)
from omnibci.application.services.command_result_service import (
    CommandExecutionError,
    CommandRejectedError,
    CommandResultBroker,
    CommandTimeoutError,
)
from omnibci.shared.events import Event, EventType


class _Engine:
    is_engine_ready = True

    @property
    def is_ready(self):
        return self.is_engine_ready

    def is_command_ready(self, event_type):
        return self.is_engine_ready

    def __init__(self) -> None:
        self.dispatched: list[Event] = []
        self.on_dispatch = None

    def dispatch(self, event: Event) -> None:
        self.dispatched.append(event)
        if self.on_dispatch is not None:
            self.on_dispatch(event)


def _result(
    request_event: Event,
    *,
    ok: bool,
    message=None,
    error_code=None,
    failure_kind=None,
):
    request = request_event.data
    assert isinstance(request, CommandRequest)
    return Event(
        EventType.CommandResult,
        CommandResult(
            command_id=request.command_id,
            command=request_event.type.name,
            ok=ok,
            message=message,
            error_code=error_code,
            failure_kind=failure_kind,
        ),
    )


@pytest.mark.asyncio
async def test_success_returns_only_after_matching_result():
    engine = _Engine()
    broker = CommandResultBroker(engine, timeout_s=0.2)
    engine.on_dispatch = lambda event: broker.on_result(_result(event, ok=True))

    result = await broker.request(EventType.ConnectDataProvider)

    assert result.ok is True
    assert result.command == "ConnectDataProvider"
    assert broker.pending_count == 0


@pytest.mark.asyncio
async def test_rejection_preserves_consumer_detail():
    engine = _Engine()
    broker = CommandResultBroker(engine, timeout_s=0.2)
    engine.on_dispatch = lambda event: broker.on_result(_result(
        event,
        ok=False,
        message="not connected",
        error_code="DATA_SOURCE_NOT_CONNECTED",
    ))

    with pytest.raises(CommandRejectedError) as raised:
        await broker.request(EventType.StartStream)

    assert str(raised.value) == "not connected"
    assert raised.value.result.error_code == "DATA_SOURCE_NOT_CONNECTED"
    assert broker.pending_count == 0


@pytest.mark.asyncio
async def test_mismatched_command_name_is_execution_failure():
    engine = _Engine()
    broker = CommandResultBroker(engine, timeout_s=0.2)

    def respond_with_wrong_command(event: Event) -> None:
        request = event.data
        assert isinstance(request, CommandRequest)
        broker.on_result(Event(
            EventType.CommandResult,
            CommandResult(
                command_id=request.command_id,
                command="StopAndDrain",
                ok=True,
            ),
        ))

    engine.on_dispatch = respond_with_wrong_command

    with pytest.raises(CommandExecutionError) as raised:
        await broker.request(EventType.StartStream)

    assert raised.value.result.error_code == "COMMAND_RESULT_MISMATCH"


@pytest.mark.asyncio
async def test_execution_failure_is_distinct_from_rejection():
    engine = _Engine()
    broker = CommandResultBroker(engine, timeout_s=0.2)
    engine.on_dispatch = lambda event: broker.on_result(_result(
        event,
        ok=False,
        message="device unavailable",
        error_code="OSError",
        failure_kind=CommandFailureKind.EXECUTION_FAILED,
    ))

    with pytest.raises(CommandExecutionError) as raised:
        await broker.request(EventType.ConnectDataProvider)

    assert raised.value.result.error_code == "OSError"


@pytest.mark.asyncio
async def test_first_terminal_result_wins_over_duplicate():
    engine = _Engine()
    broker = CommandResultBroker(engine, timeout_s=0.2)

    def respond_twice(event: Event) -> None:
        broker.on_result(_result(event, ok=True))
        broker.on_result(_result(
            event,
            ok=False,
            message="late duplicate",
            error_code="DUPLICATE",
        ))

    engine.on_dispatch = respond_twice

    result = await broker.request(EventType.StartStream)

    assert result.ok is True


@pytest.mark.asyncio
async def test_timeout_removes_waiter_and_late_result_is_ignored(caplog):
    engine = _Engine()
    broker = CommandResultBroker(engine, timeout_s=0.01)

    with pytest.raises(CommandTimeoutError):
        await broker.request(EventType.StartStream)

    assert broker.pending_count == 0
    broker.on_result(_result(engine.dispatched[0], ok=True))
    assert "Late or unknown command result ignored" in caplog.text


@pytest.mark.asyncio
async def test_engine_failure_completes_pending_command_before_its_deadline():
    engine = _Engine()
    broker = CommandResultBroker(engine, timeout_s=2)
    dispatched = asyncio.Event()
    engine.on_dispatch = lambda event: dispatched.set()
    task = asyncio.create_task(broker.request(EventType.StartStream))
    await asyncio.wait_for(dispatched.wait(), timeout=1)
    engine.is_engine_ready = False
    with pytest.raises(CommandExecutionError) as raised:
        await asyncio.wait_for(task, timeout=0.5)

    assert raised.value.result.command_id == engine.dispatched[0].data.command_id
    assert raised.value.result.command == EventType.StartStream.name
    assert raised.value.result.error_code == "ENGINE_STOPPED"
    assert broker.pending_count == 0


@pytest.mark.asyncio
async def test_received_result_wins_when_engine_stops_at_the_same_time():
    engine = _Engine()
    broker = CommandResultBroker(engine, timeout_s=0.2)

    def respond_and_stop(event):
        broker.on_result(_result(event, ok=True))
        engine.is_engine_ready = False

    engine.on_dispatch = respond_and_stop
    assert (await broker.request(EventType.StartStream)).ok
    assert broker.pending_count == 0


@pytest.mark.asyncio
async def test_result_arriving_during_engine_failure_check_wins():
    class StoppingEngine(_Engine):
        @property
        def is_engine_ready(self):
            broker.on_result(_result(self.dispatched[0], ok=True))
            return False

    engine = StoppingEngine()
    broker = CommandResultBroker(engine, timeout_s=0.5)

    assert (await broker.request(EventType.StartStream)).ok
    assert broker.pending_count == 0


@pytest.mark.asyncio
async def test_concurrent_results_do_not_cross_requests():
    engine = _Engine()
    broker = CommandResultBroker(engine, timeout_s=1.0)
    both_dispatched = asyncio.Event()

    def on_dispatch(_event: Event) -> None:
        if len(engine.dispatched) == 2:
            both_dispatched.set()

    engine.on_dispatch = on_dispatch
    first = asyncio.create_task(broker.request(EventType.ConnectDataProvider))
    second = asyncio.create_task(broker.request(EventType.StartStream))
    await asyncio.wait_for(both_dispatched.wait(), timeout=1.0)
    assert len(engine.dispatched) == 2

    # Complete in reverse order; command_id correlation must keep results apart.
    for event in reversed(engine.dispatched):
        broker.on_result(_result(event, ok=True))
    connect_res, stream_res = await asyncio.wait_for(asyncio.gather(first, second), timeout=1.0)

    assert connect_res.command == "ConnectDataProvider"
    assert stream_res.command == "StartStream"
    assert broker.pending_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("unsent", [False, True])
async def test_peer_delivery_failure_distinguishes_unsent_from_unknown(unsent):
    from omnibci.application.services.command_result_service import CommandDeliveryError

    engine = _Engine()
    broker = CommandResultBroker(engine, timeout_s=2)

    def fail(event):
        broker.on_peer_delivery_fault(Event(EventType.PeerDeliveryFault, {
            "peer": "stimulation", "reason": "outbound queue full",
            "unsent_command_ids": [event.data.command_id] if unsent else [],
        }))

    engine.on_dispatch = fail
    with pytest.raises(CommandDeliveryError) as raised:
        await broker.request(EventType.StopStimulation)
    assert raised.value.execution_unknown is not unsent
    assert raised.value.command_id == engine.dispatched[0].data.command_id
    assert broker.pending_count == 0


@pytest.mark.asyncio
async def test_peer_fault_leaves_other_module_waiters_and_confirmed_results_intact():
    engine = _Engine()
    broker = CommandResultBroker(engine, timeout_s=0.2)

    def respond(event):
        fault = Event(EventType.PeerDeliveryFault, {
            "peer": "stimulation", "reason": "write failed", "unsent_command_ids": [],
        })
        if event.type == EventType.StartStream:
            broker.on_peer_delivery_fault(fault)
        broker.on_result(_result(event, ok=True))
        broker.on_peer_delivery_fault(fault)

    engine.on_dispatch = respond
    assert (await broker.request(EventType.StartStream)).ok
    assert (await broker.request(EventType.StopStimulation)).ok


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type,payload", [
    (EventType.ConnectDataProvider, {"ignored": True}),
    (EventType.GetSourceMetadata, {"refresh": "yes"}),
    (EventType.AttachProcessingInput, {"input_id": "unprepared"}),
    (EventType.DetachProcessingInput, {"generation": "g", "engine_revision": "e", "expected_revision": "a", "drain": "false"}),
    (EventType.PrepareSignalProcessing, {"plan": {}, "receipt": {}}),
    (EventType.PauseStimulation, {"ignored": True}),
    (EventType.SettleActuation, {"ignored": True}),
    (EventType.StartStimTrial, {"n_trials": True, "trial_params": [{}]}),
    (EventType.TrialCompleted, None),
    (EventType.AcquisitionState, None),
])
async def test_invalid_command_never_reaches_execution(event_type, payload):
    engine = _Engine()
    broker = CommandResultBroker(engine)
    engine.on_dispatch = lambda event: broker.on_result(Event(EventType.CommandResult,
        CommandResult(event.data.command_id, event.type.name, True)))
    with pytest.raises(ValueError):
        await broker.request(event_type, payload)
    assert not engine.dispatched
    assert broker.pending_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type,data", [
    (EventType.StopAndDrain, {"outputs_settled": True}),
    (EventType.PauseStimulation, {"paused": True}),
    (EventType.SettleActuation, {"paused": True, "execution_complete": True, "outputs_settled": False}),
])
async def test_malformed_success_is_an_execution_failure_not_confirmation(event_type, data):
    engine = _Engine()
    broker = CommandResultBroker(engine)
    engine.on_dispatch = lambda event: broker.on_result(Event(EventType.CommandResult,
        CommandResult(event.data.command_id, event.type.name, True, data=data)))
    with pytest.raises(CommandExecutionError) as raised:
        await broker.request(event_type)
    assert raised.value.result.error_code == "INVALID_COMMAND_RESULT"
    assert len(engine.dispatched) == 1
    assert broker.pending_count == 0


@pytest.mark.asyncio
async def test_accepted_result_is_detached_from_the_event_producer():
    from omnibci.application.events import StreamDrainReceipt

    engine = _Engine()
    broker = CommandResultBroker(engine)
    data = StreamDrainReceipt("g", "a", 1, 2, False, processing_revision="p", engine_revision="e").to_dict()

    def respond(event):
        broker.on_result(Event(EventType.CommandResult,
            CommandResult(event.data.command_id, event.type.name, True, data=data)))
        data["completed_trials"] = 99

    engine.on_dispatch = respond
    assert (await broker.request(EventType.StopAndDrain)).data["completed_trials"] == 2


def test_queries_and_cross_module_attachment_have_explicit_owners():
    from omnibci.application.command_contracts import command_contract

    for query in (EventType.GetSourceMetadata, EventType.GetAcquisitionPreview):
        assert command_contract(query).owner == "acquisition"
        assert command_contract(query).scopes == ()
    for event_type in (EventType.AttachProcessingInput, EventType.DetachProcessingInput):
        assert command_contract(event_type).owner == "acquisition"
        assert command_contract(event_type).scopes == ("processing",)
    with pytest.raises(ValueError):
        command_contract(EventType.CommandResult)
    with pytest.raises(ValueError):
        command_contract(199)


@pytest.mark.asyncio
async def test_request_wakes_immediately_on_result(monkeypatch):
    from omnibci.application.services import command_result_service

    monkeypatch.setattr(command_result_service, "_STATE_POLL_S", 1.0)
    engine = _Engine()
    broker = CommandResultBroker(engine, timeout_s=2.0)

    def complete_from_thread(event: Event) -> None:
        def deliver() -> None:
            time.sleep(0.01)
            broker.on_result(_result(event, ok=True))
        threading.Thread(target=deliver, daemon=True).start()

    engine.on_dispatch = complete_from_thread
    started = time.monotonic()
    result = await broker.request(EventType.ConnectDataProvider)
    elapsed = time.monotonic() - started

    assert result.ok is True
    assert result.command == "ConnectDataProvider"
    assert elapsed < 0.4
    assert broker.pending_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("unsent", [False, True])
async def test_request_wakes_immediately_on_delivery_fault(monkeypatch, unsent):
    from omnibci.application.services import command_result_service
    from omnibci.application.services.command_result_service import CommandDeliveryError

    monkeypatch.setattr(command_result_service, "_STATE_POLL_S", 1.0)
    engine = _Engine()
    broker = CommandResultBroker(engine, timeout_s=2.0)

    def fail_from_thread(event: Event) -> None:
        def deliver() -> None:
            time.sleep(0.01)
            broker.on_peer_delivery_fault(Event(EventType.PeerDeliveryFault, {
                "peer": "stimulation",
                "reason": "outbound queue full",
                "unsent_command_ids": [event.data.command_id] if unsent else [],
            }))
        threading.Thread(target=deliver, daemon=True).start()

    engine.on_dispatch = fail_from_thread
    started = time.monotonic()
    with pytest.raises(CommandDeliveryError) as raised:
        await broker.request(EventType.StopStimulation)
    elapsed = time.monotonic() - started

    assert raised.value.execution_unknown is not unsent
    assert raised.value.command_id == engine.dispatched[0].data.command_id
    assert elapsed < 0.4
    assert broker.pending_count == 0


@pytest.mark.asyncio
async def test_request_wakes_immediately_on_dispatcher_stop(monkeypatch):
    from omnibci.application.services import command_result_service

    monkeypatch.setattr(command_result_service, "_STATE_POLL_S", 1.0)
    engine = _Engine()
    broker = CommandResultBroker(engine, timeout_s=2.0)

    def stop_from_thread(event: Event) -> None:
        def stop() -> None:
            time.sleep(0.01)
            engine.is_engine_ready = False
            broker.notify_state_changed()
        threading.Thread(target=stop, daemon=True).start()

    engine.on_dispatch = stop_from_thread
    started = time.monotonic()
    with pytest.raises(CommandExecutionError) as raised:
        await broker.request(EventType.StartStream)
    elapsed = time.monotonic() - started

    assert raised.value.result.error_code == "ENGINE_STOPPED"
    assert elapsed < 0.4
    assert broker.pending_count == 0


@pytest.mark.asyncio
async def test_request_wakes_immediately_on_module_stop(monkeypatch):
    from omnibci.application.services import command_result_service

    monkeypatch.setattr(command_result_service, "_STATE_POLL_S", 1.0)

    class _ModuleStopEngine(_Engine):
        module_ready = True

        def is_command_ready(self, event_type):
            return self.is_engine_ready and self.module_ready

    engine = _ModuleStopEngine()
    broker = CommandResultBroker(engine, timeout_s=2.0)

    def stop_module_from_thread(event: Event) -> None:
        def stop() -> None:
            time.sleep(0.01)
            engine.module_ready = False
            broker.notify_state_changed("acquisition")
        threading.Thread(target=stop, daemon=True).start()

    engine.on_dispatch = stop_module_from_thread
    started = time.monotonic()
    with pytest.raises(CommandExecutionError) as raised:
        await broker.request(EventType.StartStream)
    elapsed = time.monotonic() - started

    assert raised.value.result.error_code == "MODULE_STOPPED"
    assert elapsed < 0.4
    assert broker.pending_count == 0


@pytest.mark.asyncio
async def test_request_timeout_cancellation_and_result_races():
    engine = _Engine()
    broker = CommandResultBroker(engine, timeout_s=0.02)
    with pytest.raises(CommandTimeoutError):
        await broker.request(EventType.StartStream)
    assert broker.pending_count == 0

    dispatched = asyncio.Event()
    engine.on_dispatch = lambda _event: dispatched.set()
    task = asyncio.create_task(broker.request(EventType.StartStream, timeout_s=2.0))
    await asyncio.wait_for(dispatched.wait(), timeout=0.5)
    assert broker.pending_count == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert broker.pending_count == 0

    # Result arriving simultaneously with dispatcher stop wins.
    def respond_and_stop(event: Event) -> None:
        broker.on_result(_result(event, ok=True))
        engine.is_engine_ready = False
        broker.notify_state_changed()

    engine.on_dispatch = respond_and_stop
    assert (await broker.request(EventType.StartStream, timeout_s=0.5)).ok is True
    assert broker.pending_count == 0


@pytest.mark.asyncio
async def test_request_preserves_rejection_and_validation_errors():
    engine = _Engine()
    broker = CommandResultBroker(engine, timeout_s=0.5)
    engine.on_dispatch = lambda event: broker.on_result(_result(
        event, ok=False, message="not connected", error_code="DATA_SOURCE_NOT_CONNECTED",
    ))
    with pytest.raises(CommandRejectedError) as rejected:
        await broker.request(EventType.StartStream)
    assert rejected.value.result.error_code == "DATA_SOURCE_NOT_CONNECTED"

    engine.on_dispatch = lambda event: broker.on_result(Event(
        EventType.CommandResult,
        CommandResult(event.data.command_id, EventType.StopAndDrain.name, True, data={"outputs_settled": True}),
    ))
    with pytest.raises(CommandExecutionError) as malformed:
        await broker.request(EventType.StopAndDrain)
    assert malformed.value.result.error_code == "INVALID_COMMAND_RESULT"
    assert broker.pending_count == 0


@pytest.mark.asyncio
async def test_broker_request_coordinates_admission_with_concurrent_stop_on_result_and_cancellation():
    from omnibci.application.configuration.errors import ProfileRevisionConflict
    from omnibci.application.runtime_admission import RuntimeAdmission

    gate = RuntimeAdmission()
    engine = _Engine()
    broker = CommandResultBroker(engine, timeout_s=2.0, admission=gate)

    dispatched = asyncio.Event()
    engine.on_dispatch = lambda _event: dispatched.set()

    # 1. In-flight request holds acquisition admission until result arrives, blocking stop_transition.
    req = asyncio.create_task(broker.request(EventType.StartStream))
    await asyncio.wait_for(dispatched.wait(), timeout=1.0)
    stop_entered = asyncio.Event()

    async def stop_acquisition():
        async with gate.stop_transition("acquisition"):
            stop_entered.set()

    stop_task = asyncio.create_task(stop_acquisition())
    await asyncio.sleep(0.02)
    assert not stop_entered.is_set()
    with pytest.raises(ProfileRevisionConflict, match="stop is in progress"):
        await broker.request(EventType.StartStream)

    broker.on_result(_result(engine.dispatched[0], ok=True))
    assert (await asyncio.wait_for(req, timeout=1.0)).ok is True
    await asyncio.wait_for(stop_task, timeout=1.0)
    assert stop_entered.is_set()
    assert broker.pending_count == 0
    assert not gate._owners and not gate._stopping and not gate._waiters

    # 2. Cancelling an in-flight request immediately cleans up pending waiter and releases admission for stop.
    dispatched.clear()
    stop_entered.clear()
    req2 = asyncio.create_task(broker.request(EventType.StartStream))
    await asyncio.wait_for(dispatched.wait(), timeout=1.0)
    stop_task2 = asyncio.create_task(stop_acquisition())
    await asyncio.sleep(0.02)
    assert not stop_entered.is_set()

    req2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await req2
    await asyncio.wait_for(stop_task2, timeout=1.0)
    assert stop_entered.is_set()
    assert broker.pending_count == 0
    assert not gate._owners and not gate._stopping and not gate._waiters


def test_centralized_snapshot_helpers():
    from omnibci.application.configuration.definitions import (
        snapshot_bindings,
        snapshot_engine_revision,
        snapshot_generation,
        snapshot_identity,
        snapshot_is_auto_spawn,
        snapshot_matches_receipt,
        snapshot_module_revision,
        snapshot_module_revisions,
        snapshot_operation_id,
    )

    snapshot = {
        "CONFIG.generation": "gen-1",
        "CONFIG.engine_revision": "eng-1",
        "CONFIG.operation_id": "op-1",
        "CONFIG.module_revisions": {"acquisition": "acq-1", "actuation": "act-1"},
        "PLUGINS.bindings": [{"slot": "acquisition.data_provider"}],
        "ACTUATION.auto_spawn": False,
    }
    assert snapshot_generation(snapshot) == "gen-1"
    assert snapshot_engine_revision(snapshot) == "eng-1"
    assert snapshot_operation_id(snapshot) == "op-1"
    assert snapshot_module_revisions(snapshot) == {"acquisition": "acq-1", "actuation": "act-1"}
    assert snapshot_module_revision(snapshot, "actuation") == "act-1"
    assert snapshot_bindings(snapshot) == ({"slot": "acquisition.data_provider"},)
    assert snapshot_is_auto_spawn(snapshot, "actuation") is False
    assert snapshot_is_auto_spawn(snapshot, "stimulation") is True
    assert snapshot_identity(snapshot, "acquisition") == {
        "generation": "gen-1",
        "engine_revision": "eng-1",
        "expected_revision": "acq-1",
    }
    receipt = {
        "generation": "gen-1",
        "engine_revision": "eng-1",
        "module_revision": "act-1",
        "paused": True,
        "outputs_settled": True,
    }
    assert snapshot_matches_receipt(receipt, snapshot, "paused", "outputs_settled", module="actuation") is True
    assert snapshot_matches_receipt({**receipt, "outputs_settled": False}, snapshot, "paused", "outputs_settled", module="actuation") is False
    assert snapshot_matches_receipt(receipt, None, "paused") is False
    assert snapshot_generation(None) is None
    assert snapshot_module_revisions(None) == {}
    assert snapshot_is_auto_spawn(None, "actuation") is True


@pytest.mark.asyncio
async def test_asyncio_to_thread_executor_saturation_does_not_block_async_control_path():
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from omnibci.application.commands.acquisition_commands import ConnectDataProviderCommand, StopStreamCommand
    from omnibci.application.commands.stimulation_commands import StartStimTrialCommand
    from omnibci.application.services.acquisition_service import AcquisitionAppService
    from omnibci.application.services.actuation_service import ActuationAppService
    from omnibci.application.services.stimulation_service import StimulationAppService

    loop = asyncio.get_running_loop()
    pool = ThreadPoolExecutor(max_workers=2)
    loop.set_default_executor(pool)

    entered = threading.Barrier(3)
    release = threading.Event()

    def occupy_worker() -> None:
        entered.wait(timeout=2.0)
        release.wait(timeout=5.0)

    blockers = [asyncio.create_task(asyncio.to_thread(occupy_worker)) for _ in range(2)]
    try:
        # Wait until all 2 default executor worker threads are occupied.
        await asyncio.wait_for(
            asyncio.get_running_loop().run_in_executor(None, lambda: None) if False else asyncio.sleep(0),
            timeout=1.0,
        )
        entered.wait(timeout=2.0)

        # Verify a genuine asyncio.to_thread call cannot run while the pool is saturated.
        probe = asyncio.create_task(asyncio.to_thread(lambda: "blocked"))
        await asyncio.sleep(0.03)
        assert not probe.done()

        # 1. CommandResultBroker.request completes without using the threadpool.
        engine = _Engine()
        broker = CommandResultBroker(engine, timeout_s=1.0)
        engine.on_dispatch = lambda event: threading.Thread(
            target=lambda: broker.on_result(_result(event, ok=True)), daemon=True,
        ).start()
        res = await asyncio.wait_for(broker.request(EventType.StartStream), timeout=0.5)
        assert res.ok is True

        # 2. AcquisitionAppService async connect & stop_stream complete without the threadpool.
        from omnibci.application.events import StreamDrainReceipt

        acq_engine = _Engine()
        acq_broker = CommandResultBroker(acq_engine, timeout_s=1.0)

        def acq_respond_pool(event: Event) -> None:
            data = None
            if event.type == EventType.StopAndDrain:
                data = StreamDrainReceipt("g1", "a1", 0, 0, False, processing_revision="p1", engine_revision="e1").to_dict()
            elif event.type == EventType.GetSourceMetadata:
                data = {
                    "source_id": "src-1",
                    "connection_id": "conn-1",
                    "metadata": "ok",
                    "descriptor": None,
                    "descriptor_error": None,
                }
            threading.Thread(
                target=lambda: acq_broker.on_result(Event(
                    EventType.CommandResult,
                    CommandResult(event.data.command_id, event.type.name, True, data=data),
                )),
                daemon=True,
            ).start()

        acq_engine.on_dispatch = acq_respond_pool
        acq = AcquisitionAppService(acq_broker)
        await asyncio.wait_for(acq.handle_connect(ConnectDataProviderCommand()), timeout=0.5)
        await asyncio.wait_for(acq.handle_stop_stream(StopStreamCommand()), timeout=0.5)

        # 3. StimulationAppService async trial start completes without the threadpool.
        stim_host = MagicMock()
        stim_host.is_peer_connected.return_value = True
        stim_host.is_peer_ready.return_value = True
        stim_host.ensure_peer_ready = AsyncMock()
        stim_host.close_peer = AsyncMock()
        stim_host.cancel_unaccepted_peer = AsyncMock(return_value=False)
        stim_engine = _Engine()
        stim_broker = CommandResultBroker(stim_engine, timeout_s=1.0)
        stim_engine.on_dispatch = lambda event: threading.Thread(
            target=lambda: stim_broker.on_result(_result(event, ok=True)), daemon=True,
        ).start()
        stim = StimulationAppService(stim_host, command_results=stim_broker)
        stim._config = PreparedModuleConfig.from_snapshot(
            {"CONFIG.module_revisions": {"stimulation": "rev-1"}, "STIMULATION.auto_spawn": False}
        )
        stim._enabled = True
        await asyncio.wait_for(
            stim.handle_start_trial(StartStimTrialCommand(n_trials=1, trial_params=[{"target": 1}])),
            timeout=0.5,
        )

        # 4. ActuationAppService external start/stop complete without the threadpool.
        act_host = MagicMock()
        act_host.is_peer_connected.return_value = True
        act_host.is_peer_ready.return_value = True
        act_host.peer_connection_token.return_value = "conn-1"
        act_host.ensure_peer_ready = AsyncMock()
        act_host.close_peer = AsyncMock()
        act_host.cancel_unaccepted_peer = AsyncMock(return_value=False)
        act_host.close_settled_peer = AsyncMock(return_value=False)
        act_engine = _Engine()
        act_broker = CommandResultBroker(act_engine, timeout_s=1.0)
        act = ActuationAppService(act_host, command_results=act_broker)

        def act_respond(event: Event) -> None:
            snap = act.applied_snapshot
            base = {
                "generation": snap["CONFIG.generation"],
                "engine_revision": snap["CONFIG.engine_revision"],
                "module_revision": snap["CONFIG.module_revisions"]["actuation"],
            }
            if event.type == EventType.ResumeActuation:
                receipt = {**base, "resumed": True, "paused": False}
            else:
                receipt = {
                    **base,
                    "paused": True,
                    "execution_complete": True,
                    "outputs_settled": True,
                    "pending_cancelled": 0,
                }
            threading.Thread(
                target=lambda: act_broker.on_result(Event(
                    EventType.CommandResult,
                    CommandResult(event.data.command_id, event.type.name, True, data=receipt),
                )),
                daemon=True,
            ).start()

        act_engine.on_dispatch = act_respond
        selected = {
            "CONFIG.module_revisions": {"actuation": "act-1"},
            "ACTUATION.auto_spawn": False,
            "PLUGINS.bindings": [],
        }
        assert await asyncio.wait_for(act.start(selected), timeout=0.5) == "started"
        await asyncio.wait_for(act.stop(), timeout=0.5)

        release.set()
        assert await asyncio.wait_for(probe, timeout=1.0) == "blocked"
    finally:
        release.set()
        await asyncio.gather(*blockers, return_exceptions=True)
        pool.shutdown(wait=True)


@pytest.mark.asyncio
async def test_anyio_sync_route_limiter_saturation_does_not_block_async_control_routes():
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    import anyio
    import httpx
    from fastapi import FastAPI

    from omnibci.application.services.acquisition_service import AcquisitionAppService
    from omnibci.application.services.actuation_service import ActuationAppService
    from omnibci.application.services.stimulation_service import StimulationAppService
    from omnibci.presentation.routers import acquisition as acq_router
    from omnibci.presentation.routers import actuation as act_router
    from omnibci.presentation.routers import stimulation as stim_router

    app = FastAPI()
    app.include_router(acq_router.router, prefix="/api/v1")
    app.include_router(stim_router.router, prefix="/api/v1")
    app.include_router(act_router.router, prefix="/api/v1")

    entered = threading.Event()
    release = threading.Event()

    @app.get("/_block_sync")
    def block_sync():
        entered.set()
        release.wait(timeout=5.0)
        return {"blocked": False}

    from omnibci.application.events import StreamDrainReceipt

    acq_engine = _Engine()
    acq_broker = CommandResultBroker(acq_engine, timeout_s=1.0)

    def acq_respond(event: Event) -> None:
        data = None
        if event.type == EventType.StopAndDrain:
            data = StreamDrainReceipt("g1", "a1", 0, 0, False, processing_revision="p1", engine_revision="e1").to_dict()
        elif event.type == EventType.GetSourceMetadata:
            data = {
                "source_id": "src-1",
                "connection_id": "conn-1",
                "metadata": "ok",
                "descriptor": None,
                "descriptor_error": None,
            }
        threading.Thread(
            target=lambda: acq_broker.on_result(Event(
                EventType.CommandResult,
                CommandResult(event.data.command_id, event.type.name, True, data=data),
            )),
            daemon=True,
        ).start()

    acq_engine.on_dispatch = acq_respond
    acq = AcquisitionAppService(acq_broker)

    stim_host = MagicMock()
    stim_host.is_peer_connected.return_value = True
    stim_host.is_peer_ready.return_value = True
    stim_host.ensure_peer_ready = AsyncMock()
    stim_host.close_peer = AsyncMock()
    stim_host.cancel_unaccepted_peer = AsyncMock(return_value=False)
    stim_engine = _Engine()
    stim_broker = CommandResultBroker(stim_engine, timeout_s=1.0)
    stim_engine.on_dispatch = lambda event: threading.Thread(
        target=lambda: stim_broker.on_result(_result(event, ok=True)), daemon=True,
    ).start()
    stim = StimulationAppService(stim_host, command_results=stim_broker)
    stim._config = PreparedModuleConfig.from_snapshot(
        {"CONFIG.module_revisions": {"stimulation": "rev-1"}, "STIMULATION.auto_spawn": False}
    )
    stim._enabled = True

    act_host = MagicMock()
    act_host.is_peer_connected.return_value = False
    act_host.is_peer_ready.return_value = True
    act_host.close_peer = AsyncMock()
    act_host.cancel_unaccepted_peer = AsyncMock(return_value=True)
    act = ActuationAppService(act_host, command_results=stim_broker)
    act._config = PreparedModuleConfig.from_snapshot(
        {"CONFIG.module_revisions": {"actuation": "act-1"}, "ACTUATION.auto_spawn": False}
    )

    # Wire via app.state so FastAPI exercises the real presentation/dependencies.py providers.
    app.state.acquisition_service = acq
    app.state.stimulation_service = stim
    app.state.actuation_service = act

    limiter = anyio.to_thread.current_default_thread_limiter()
    original_tokens = limiter.total_tokens
    limiter.total_tokens = 1
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            blocker_task = asyncio.create_task(client.get("/_block_sync"))
            # Wait until the sync route holds the only AnyIO worker limiter token.
            deadline = time.monotonic() + 2.0
            while not entered.is_set() and time.monotonic() < deadline:
                await asyncio.sleep(0.005)
            assert entered.is_set()
            assert limiter.available_tokens == 0

            # Async control routes must complete promptly despite 0 available AnyIO sync-route tokens.
            stop_resp = await asyncio.wait_for(client.post("/api/v1/acquisition/stream/stop"), timeout=0.5)
            assert stop_resp.status_code == 200

            meta_resp = await asyncio.wait_for(client.get("/api/v1/acquisition/metadata"), timeout=0.5)
            assert meta_resp.status_code == 200

            trial_resp = await asyncio.wait_for(
                client.post("/api/v1/stimulation/trial/start", json={"n_trials": 1, "trial_params": [{"target": 1}]}),
                timeout=0.5,
            )
            assert trial_resp.status_code == 200

            act_stop_resp = await asyncio.wait_for(client.post("/api/v1/actuation/stop"), timeout=0.5)
            assert act_stop_resp.status_code == 200

            release.set()
            blocked_resp = await asyncio.wait_for(blocker_task, timeout=1.0)
            assert blocked_resp.status_code == 200
    finally:
        release.set()
        limiter.total_tokens = original_tokens


@pytest.mark.asyncio
async def test_request_supports_legacy_is_engine_ready_dispatcher():
    from types import SimpleNamespace

    dispatcher = SimpleNamespace(
        is_engine_ready=True,
        is_command_ready=lambda _etype: True,
        dispatch=lambda event: broker.on_result(_result(event, ok=True)),
    )
    broker = CommandResultBroker(dispatcher, timeout_s=0.5)
    assert (await broker.request(EventType.StartStream)).ok is True

    dispatcher.is_engine_ready = False
    dispatcher.dispatch = lambda _event: None
    with pytest.raises(CommandExecutionError) as stopped:
        await broker.request(EventType.StartStream, timeout_s=0.5)
    assert stopped.value.result.error_code == "ENGINE_STOPPED"
