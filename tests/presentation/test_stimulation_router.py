"""
Tests for /api/v1/stimulation endpoints.
"""
from unittest.mock import MagicMock

import pytest

from omnibci.application.events import CommandResult
from omnibci.application.services.command_result_service import CommandRejectedError

@pytest.fixture(autouse=True)
def _running_engine(engine_service):
    engine_service._running = True
    engine_service._accepting_commands = True
    engine_service._engine_thread = MagicMock()
    engine_service._engine_thread.is_alive.return_value = True


class TestStimulationStop:
    @pytest.mark.parametrize("execution_unknown", [False, True])
    def test_delivery_failure_returns_503_with_known_outcome(
        self, api_client, stimulation_service, execution_unknown,
    ):
        from omnibci.application.services.command_result_service import CommandDeliveryError

        stimulation_service.stop = MagicMock(side_effect=CommandDeliveryError(
            "stim-stop", "StopStimulation", "Peer connection failed",
            execution_unknown=execution_unknown,
        ))

        response = api_client.post("/api/v1/stimulation/stop")

        assert response.status_code == 503
        assert response.json()["code"] == "PEER_DELIVERY_FAILED"
        assert response.json()["detail"]["execution_unknown"] is execution_unknown

    def test_stop_returns_200(self, api_client, mock_engine):
        resp = api_client.post("/api/v1/stimulation/stop")
        assert resp.status_code == 200

    def test_stop_without_engine_is_idempotent(self, api_client, engine_service):
        engine_service._engine = None
        resp = api_client.post("/api/v1/stimulation/stop")
        assert resp.status_code == 200


class TestStimulationTrial:
    @pytest.fixture(autouse=True)
    def enabled(self, stimulation_service, stimulation_host, stimulation_snapshot):
        import asyncio
        from omnibci.application.commands.stimulation_commands import StartStimulationCommand
        stimulation_host.is_peer_connected.return_value = True
        asyncio.run(
            stimulation_service.handle_start_stimulation(StartStimulationCommand(), settings_snapshot=stimulation_snapshot)
        )

    def test_trial_start_returns_200(self, api_client, mock_engine):
        resp = api_client.post("/api/v1/stimulation/trial/start", json={"trial_params": [{"event_id": 0}]})
        assert resp.status_code == 200

    def test_trial_start_with_params(self, api_client, mock_engine):
        resp = api_client.post(
            "/api/v1/stimulation/trial/start",
            json={"n_trials": 1, "trial_params": [{"event_id": 7}]},
        )
        assert resp.status_code == 200

    def test_trial_dispatches_event_with_spec(self, api_client, stimulation_host):
        api_client.post(
            "/api/v1/stimulation/trial/start",
            json={"n_trials": 1, "trial_params": [{"event_id": 2}]},
        )
        from omnibci.shared.events import EventType
        calls = stimulation_host.dispatch.call_args_list
        trial_calls = [c for c in calls if c[0][0].type == EventType.StartStimTrial]
        assert len(trial_calls) == 1
        assert trial_calls[0][0][0].data == {"n_trials": 1, "trial_params": [{"event_id": 2}]}

    def test_renderer_rejection_is_not_reported_as_started(
        self, api_client, stimulation_service
    ):
        stimulation_service.handle_start_trial = AsyncMock(side_effect=
            CommandRejectedError(CommandResult(
                command_id="stim-command",
                command="StartStimTrial",
                ok=False,
                message="stimulation window closed",
                error_code="STIMULATION_WINDOW_CLOSED",
            ))
        )

        resp = api_client.post("/api/v1/stimulation/trial/start", json={"trial_params": [{"event_id": 0}]})

        assert resp.status_code == 409
        assert resp.json()["code"] == "COMMAND_REJECTED"
        assert resp.json()["detail"]["error_code"] == "STIMULATION_WINDOW_CLOSED"


def test_trial_endpoint_requires_explicit_stimulation_start(api_client, mock_engine):
    response = api_client.post("/api/v1/stimulation/trial/start", json={"trial_params": [{"event_id": 0}]})
    assert response.status_code == 503
    assert response.json()["message"] == "Start stimulation before starting a trial"
    mock_engine.dispatch.assert_not_called()


from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from omnibci.presentation.dependencies import get_runtime_configuration


def test_stimulation_start_uses_single_server_operation(api_client):
    operation_id = "00000000-0000-0000-0000-000000000001"
    configuration = {"expected_revision": "previous", "settings": {}, "bindings": []}
    result = {
        "module": "stimulation", "affected_modules": ["stimulation"], "operation_id": operation_id,
        "plan_id": "internal", "target_revisions": {"stimulation": "current"},
        "status": "succeeded", "stage": "complete", "error": None, "rolled_back": False,
        "result": {"configuration_applied": True, "action": "started"},
    }
    runtime = SimpleNamespace(execute_current=AsyncMock(return_value=result))
    api_client.app.dependency_overrides[get_runtime_configuration] = lambda: runtime
    try:
        response = api_client.post("/api/v1/stimulation/start", json={
            "operation_id": operation_id, "configuration": configuration,
        })
    finally:
        api_client.app.dependency_overrides.pop(get_runtime_configuration, None)
    assert response.status_code == 200
    assert response.json()["data"] == result
    runtime.execute_current.assert_awaited_once_with(
        "stimulation", "start", operation_id=operation_id, configuration=configuration,
    )


def test_stimulation_start_requires_configuration(api_client):
    api_client.app.dependency_overrides[get_runtime_configuration] = lambda: SimpleNamespace()
    try:
        assert api_client.post("/api/v1/stimulation/start").status_code == 422
    finally:
        api_client.app.dependency_overrides.pop(get_runtime_configuration, None)


def test_stimulation_prepare_targets_only_stimulation_module(api_client, stimulation_service):
    with patch.object(stimulation_service, "prepare_external") as operation:
        response = api_client.post("/api/v1/stimulation/prepare")
    assert response.status_code == 200
    operation.assert_awaited_once_with()


def test_stimulation_stop_targets_only_stimulation_module(api_client, stimulation_service):
    with patch.object(stimulation_service, "stop") as operation:
        response = api_client.post("/api/v1/stimulation/stop")
    assert response.status_code == 200
    operation.assert_awaited_once_with()


async def _make_async_stimulation_app(*, timeout_s: float = 0.2):
    import asyncio
    from omnibci.application.commands.stimulation_commands import StartStimulationCommand
    from omnibci.application.events import CommandResult
    from omnibci.application.runtime_admission import RuntimeAdmission
    from omnibci.application.services.command_result_service import CommandResultBroker
    from omnibci.application.services.stimulation_service import StimulationAppService
    from omnibci.presentation.dependencies import get_stimulation_service
    from omnibci.presentation.main import create_app
    from omnibci.shared.events import Event, EventType

    admission = RuntimeAdmission()
    dispatched: list[Event] = []
    dispatched_events: list[asyncio.Event] = []

    class _FakeStimulationHost:
        is_ready = True

        def is_command_ready(self, _event_type):
            return True

        def is_peer_connected(self, role):
            return role == "stimulation"

        def is_peer_ready(self, role):
            return role == "stimulation"

        async def cancel_unaccepted_peer(self, _role):
            return False

        async def close_peer(self, _role):
            pass

        async def ensure_peer_ready(self, _role, _snapshot):
            pass

        def dispatch(self, event: Event):
            dispatched.append(event)
            for waiter in list(dispatched_events):
                waiter.set()

    host = _FakeStimulationHost()
    broker = CommandResultBroker(host, timeout_s=timeout_s, admission=admission, dispatcher_name="Stimulation")
    snapshot = {
        "CONFIG.module_revisions": {"stimulation": "a" * 64},
        "STIMULATION.auto_spawn": False,
    }
    service = StimulationAppService(host, None, broker, admission, snapshot_provider=lambda: snapshot)
    await service.handle_start_stimulation(StartStimulationCommand(), settings_snapshot=snapshot)

    app = create_app()
    app.dependency_overrides[get_stimulation_service] = lambda: service

    async def wait_dispatched(count: int) -> None:
        while len(dispatched) < count:
            flag = asyncio.Event()
            dispatched_events.append(flag)
            try:
                if len(dispatched) >= count:
                    return
                await asyncio.wait_for(flag.wait(), timeout=1.0)
            finally:
                dispatched_events.remove(flag)

    def complete(index: int, *, ok: bool = True) -> None:
        event = dispatched[index]
        req = event.data
        broker.on_result(Event(
            EventType.CommandResult,
            CommandResult(command_id=req.command_id, command=event.type.name, ok=ok),
        ))

    return app, service, broker, admission, dispatched, wait_dispatched, complete


@pytest.mark.asyncio
async def test_cancelled_trial_request_stays_tracked_until_receipt_before_allowing_next_trial():
    import asyncio
    import httpx

    app, _service, broker, admission, dispatched, wait_dispatched, complete = await _make_async_stimulation_app(timeout_s=0.5)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        req1 = asyncio.create_task(
            client.post("/api/v1/stimulation/trial/start", json={"n_trials": 1, "trial_params": [{"event_id": 1}]}),
        )
        await wait_dispatched(1)
        assert broker.pending_count == 1

        req1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await req1

        # Broker must still track the dispatched trial and hold the command lock.
        assert broker.pending_count == 1
        req2 = asyncio.create_task(
            client.post("/api/v1/stimulation/trial/start", json={"n_trials": 1, "trial_params": [{"event_id": 2}]}),
        )
        await asyncio.sleep(0.03)
        assert len(dispatched) == 1
        assert not req2.done()

        # Delivering the first receipt releases the lock so the second trial can run.
        complete(0, ok=True)
        await wait_dispatched(2)
        complete(1, ok=True)
        resp2 = await asyncio.wait_for(req2, timeout=1.0)
        assert resp2.status_code == 200
        assert broker.pending_count == 0
        assert not admission.recovery_required


@pytest.mark.asyncio
async def test_cancelled_trial_request_timeout_quarantines_and_blocks_subsequent_trial():
    import asyncio
    import httpx

    app, _service, broker, admission, dispatched, wait_dispatched, _complete = await _make_async_stimulation_app(timeout_s=0.1)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        req1 = asyncio.create_task(
            client.post("/api/v1/stimulation/trial/start", json={"n_trials": 1, "trial_params": [{"event_id": 1}]}),
        )
        await wait_dispatched(1)

        req1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await req1

        # A second trial arriving before timeout must wait and then be rejected once quarantine activates.
        req2 = asyncio.create_task(
            client.post("/api/v1/stimulation/trial/start", json={"n_trials": 1, "trial_params": [{"event_id": 2}]}),
        )
        resp2 = await asyncio.wait_for(req2, timeout=1.0)
        assert resp2.status_code == 409
        assert len(dispatched) == 1
        assert admission.requires_recovery("stimulation") is True
        assert "stimulation" in admission.recovery_status
        assert broker.pending_count == 0


@pytest.mark.asyncio
async def test_queued_trial_cancelled_before_dispatch_never_sends_command():
    import asyncio
    import httpx

    app, _service, broker, admission, dispatched, wait_dispatched, complete = await _make_async_stimulation_app(timeout_s=0.5)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        req1 = asyncio.create_task(
            client.post("/api/v1/stimulation/trial/start", json={"n_trials": 1, "trial_params": [{"event_id": 1}]}),
        )
        await wait_dispatched(1)

        req2 = asyncio.create_task(
            client.post("/api/v1/stimulation/trial/start", json={"n_trials": 1, "trial_params": [{"event_id": 2}]}),
        )
        await asyncio.sleep(0.03)
        assert len(dispatched) == 1

        req2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await req2

        complete(0, ok=True)
        resp1 = await asyncio.wait_for(req1, timeout=1.0)
        assert resp1.status_code == 200
        await asyncio.sleep(0.03)
        assert len(dispatched) == 1
        assert broker.pending_count == 0
        assert not admission.recovery_required


@pytest.mark.asyncio
async def test_cancelled_trial_timeout_quarantines_alone_and_stop_waits_for_settlement():
    import asyncio
    import httpx
    from omnibci.shared.events import EventType

    app, _service, broker, admission, dispatched, wait_dispatched, complete = await _make_async_stimulation_app(timeout_s=0.12)
    quarantine_events: list[dict] = []
    admission.add_state_listener(lambda: quarantine_events.append(dict(admission.recovery_status)))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        req1 = asyncio.create_task(
            client.post("/api/v1/stimulation/trial/start", json={"n_trials": 1, "trial_params": [{"event_id": 1}]}),
        )
        await wait_dispatched(1)

        req1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await req1

        # Stop arrives while the cancelled StartStimTrial is still waiting for its receipt.
        stop_req = asyncio.create_task(client.post("/api/v1/stimulation/stop"))
        await asyncio.sleep(0.03)
        # StopStimulation must wait until StartStimTrial settles or times out.
        assert [event.type for event in dispatched] == [EventType.StartStimTrial]
        assert not stop_req.done()

        # Once StartStimTrial times out, stimulation quarantines and StopStimulation proceeds as recovery.
        await wait_dispatched(2)
        assert [event.type for event in dispatched] == [EventType.StartStimTrial, EventType.StopStimulation]
        assert any("stimulation" in state and state["stimulation"] for state in quarantine_events)

        complete(1, ok=True)
        stop_resp = await asyncio.wait_for(stop_req, timeout=1.0)
        assert stop_resp.status_code == 200
        assert not admission.recovery_required
        assert broker.pending_count == 0
