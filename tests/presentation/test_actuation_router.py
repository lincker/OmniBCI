"""Tests for /api/v1/actuation endpoints."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from omnibci.application.services.command_result_service import CommandDeliveryError
from omnibci.presentation.dependencies import get_runtime_configuration


def test_actuation_status_mirrors_stimulation_status_contract(
    api_client, engine_service, actuation_service, actuation_host
):
    engine_service._running = True
    engine_service._accepting_commands = True
    engine_service._engine_thread = MagicMock(is_alive=lambda: True)
    actuation_host.is_peer_connected.return_value = True
    actuation_service._process_manager.current_effector = "omnibci.logger/default@0.1.0"
    asyncio.run(actuation_service.start({"CONFIG.module_revisions": {"actuation": "a" * 64}}))
    response = api_client.get("/api/v1/actuation/status")
    assert response.status_code == 200
    assert response.json()["data"] == {
        "active": True,
        "process_alive": True,
        "engine_connected": True,
        "engine_linked": True,
        "connected": True,
        "effector": "omnibci.logger/default@0.1.0",
        "last_fault": None,
        "last_state": None,
    }


def test_actuation_status_exposes_session_scoped_fault_and_device_state(
    api_client, engine_service, actuation_service, actuation_host
):
    from omnibci.shared.events import Event, EventType

    engine_service._running = True
    engine_service._accepting_commands = True
    engine_service._engine_thread = MagicMock(is_alive=lambda: True)
    actuation_host.is_peer_connected.return_value = True
    actuation_host.is_current_peer_channel.side_effect = lambda role, cid: role == "actuation" and cid == "ch-1"
    asyncio.run(actuation_service.start({"CONFIG.module_revisions": {"actuation": "a" * 64}}))
    session = actuation_service.applied_snapshot["CONFIG.generation"]

    actuation_service.on_actuation_state(Event(EventType.ActuationState, {
        "peer": "actuation",
        "channel_id": "ch-1",
        "position": 42,
        "armed": True,
    }))
    actuation_service.on_actuation_fault(Event(EventType.ActuationFault, {
        "peer": "actuation",
        "channel_id": "ch-1",
        "code": "COMMAND_FAILED",
        "source": "actuation_subsystem",
        "command_id": "cmd-1",
        "target_id": 2,
        "message": "overload",
    }))

    response = api_client.get("/api/v1/actuation/status")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["active"] is False
    assert data["last_state"] == {"position": 42, "armed": True}
    assert data["last_fault"]["code"] == "COMMAND_FAILED"
    assert data["last_fault"]["command_id"] == "cmd-1"
    assert data["last_fault"]["target_id"] == 2
    assert data["last_fault"]["message"] == "overload"
    assert data["last_fault"]["quarantined"] is True
    assert data["last_fault"]["session"] == session
    assert data["last_fault"]["received_at"]

    # Stopping the managed session clears session-scoped telemetry.
    assert api_client.post("/api/v1/actuation/stop").status_code == 200
    cleared = api_client.get("/api/v1/actuation/status").json()["data"]
    assert cleared["last_fault"] is None
    assert cleared["last_state"] is None


def test_actuation_start_uses_single_server_operation(api_client):
    operation_id = "00000000-0000-0000-0000-000000000001"
    configuration = {"expected_revision": "previous", "settings": {}, "bindings": []}
    result = {
        "module": "actuation", "affected_modules": ["actuation"], "operation_id": operation_id,
        "plan_id": "internal", "target_revisions": {"actuation": "current"},
        "status": "succeeded", "stage": "complete", "error": None, "rolled_back": False,
        "result": {"configuration_applied": True, "action": "started"},
    }
    runtime = SimpleNamespace(execute_current=AsyncMock(return_value=result))
    api_client.app.dependency_overrides[get_runtime_configuration] = lambda: runtime
    try:
        response = api_client.post("/api/v1/actuation/start", json={
            "operation_id": operation_id, "configuration": configuration,
        })
    finally:
        api_client.app.dependency_overrides.pop(get_runtime_configuration, None)
    assert response.status_code == 200
    assert response.json()["data"] == result
    runtime.execute_current.assert_awaited_once_with(
        "actuation", "start", operation_id=operation_id, configuration=configuration,
    )


def test_actuation_start_requires_configuration(api_client):
    api_client.app.dependency_overrides[get_runtime_configuration] = lambda: SimpleNamespace()
    try:
        assert api_client.post("/api/v1/actuation/start").status_code == 422
    finally:
        api_client.app.dependency_overrides.pop(get_runtime_configuration, None)


def test_actuation_prepare_targets_only_actuation_module(api_client, actuation_service):
    with patch.object(actuation_service, "prepare_external") as operation:
        response = api_client.post("/api/v1/actuation/prepare")
    assert response.status_code == 200
    operation.assert_awaited_once_with()


def test_actuation_stop_targets_only_actuation_module(api_client, actuation_service):
    with patch.object(actuation_service, "stop", new_callable=AsyncMock) as operation:
        response = api_client.post("/api/v1/actuation/stop")
    assert response.status_code == 200
    operation.assert_awaited_once_with()


@pytest.mark.parametrize("execution_unknown", [False, True])
def test_output_delivery_failure_reports_uncertainty(api_client, actuation_service, execution_unknown):
    error = CommandDeliveryError(
        "output-command", "SettleActuation",
        "Peer connection failed", execution_unknown=execution_unknown,
    )
    with patch.object(actuation_service, "stop", new_callable=AsyncMock, side_effect=error):
        response = api_client.post("/api/v1/actuation/stop")

    assert response.status_code == 503
    assert response.json()["code"] == "PEER_DELIVERY_FAILED"
    assert response.json()["detail"]["execution_unknown"] is execution_unknown
