"""External nodes obtain one role projection from the settled server graph."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnibci.application.plugin_management.identity import PluginSelection
from omnibci.application.configuration.definitions import PreparedModuleConfig
from omnibci.application.configuration.models import ActivationSet, ModuleActivation, ProfileBinding, EngineSettings
from omnibci.application.services.engine_service import NeuroEngineService
from omnibci.application.services.node_configuration_service import NodeConfigurationService
from omnibci.presentation.errors import register_exception_handlers
from omnibci.presentation.routers.runtime_config import router


def binding(slot, kind, parameters=None):
    return ProfileBinding(slot=slot, kind=kind, profile_id=None,
                          selection=PluginSelection(f"test.{kind}", kind, "1.0.0"),
                          parameters=parameters or {}).to_dict()


@pytest.fixture
def node_api(stimulation_host, actuation_service):
    from omnibci.application.services.stimulation_service import StimulationAppService
    snapshot = {
        "CONFIG.module_revisions": {'acquisition': "a" * 64, 'processing': "a" * 64, 'stimulation': "a" * 64, 'actuation': "a" * 64}, "CONFIG.engine_revision": "c" * 64,
        "STIMULATION.auto_spawn": False, "ACTUATION.auto_spawn": False, "ACTUATION.enabled": True,
        "STIMULATION.server_ip": "127.0.0.1", "STIMULATION.server_port": 9000,
        "ACTUATION.server_ip": "127.0.0.1", "ACTUATION.server_port": 9001,
        "PLUGINS.bindings": [
            binding("acquisition.source", "acquisition", {"sample_rate": 500, "channel_count": 2,
                                                          "data_file_path": "private.cnt"}),
            binding("stimulation.paradigm", "paradigm"), binding("stimulation.trigger", "trigger"),
            binding("actuation.effector", "effector"),
        ],
    }
    engine = NeuroEngineService(engine_factory=Mock())
    profiles = SimpleNamespace(materialize=lambda _: snapshot, selected_configuration=lambda modules: ActivationSet(
        {role: ModuleActivation(role, {}, ()) for role in modules}, EngineSettings({})))
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(router, prefix="/api/v1")
    def pin_external(snap, modules):
        return {
            **snap,
            "PLUGINS.expected_content_sha256": {
                item["slot"]: "e" * 64
                for item in snap.get("PLUGINS.bindings", ())
                if item["slot"].split(".", 1)[0] in modules
            },
        }

    actuation_service._external_content_pinner = pin_external
    stimulation = StimulationAppService(
        stimulation_host, admission=engine.admission, external_content_pinner=pin_external,
    )
    app.state.container = SimpleNamespace(stimulation=stimulation, actuation=actuation_service,
        node_configuration=NodeConfigurationService(profiles, stimulation=stimulation, actuation=actuation_service))
    with TestClient(app) as client:
        yield client, engine, snapshot, profiles


@pytest.mark.parametrize("role,kinds", [("stimulation", {"paradigm", "trigger"}), ("actuation", {"effector"})])
def test_node_api_selected_then_running_uses_applied_inputs(node_api, role, kinds):
    client, engine, saved, profiles = node_api
    response = client.get(f"/api/v1/config/nodes/{role}")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["state"] == "selected"
    assert data["configuration"]["format_version"] == 1
    assert data["configuration"]["generation"] is None
    assert {item["kind"] for item in data["configuration"]["bindings"]} == kinds
    assert "private.cnt" not in response.text
    engine._engine = Mock(node_operation_id=Mock(return_value="prepare-1"))
    engine._running = engine._accepting_commands = True
    engine._engine_thread = SimpleNamespace(is_alive=lambda: True)
    engine._applied_config = PreparedModuleConfig.from_snapshot({**saved, "CONFIG.generation": "run-1"})
    import asyncio
    owner = getattr(client.app.state.container, role)
    asyncio.run(owner.prepare_external(saved))
    generation = owner.owner_identity()[1]
    profiles.materialize = Mock(side_effect=AssertionError("running publication read saved data"))
    data = client.get(f"/api/v1/config/nodes/{role}").json()["data"]
    assert data["state"] == "running"
    assert data["configuration"]["generation"] == generation
    assert data["configuration"]["module_revisions"] == {role: "a" * 64}
    assert data["configuration"]["engine_revision"] is None


def test_transition_recovery_and_managed_modes_reject_node_publication(node_api):
    client, engine, saved, _ = node_api
    url = "/api/v1/config/nodes/stimulation"
    engine._transitioning = True
    assert client.get(url).status_code == 200
    engine._transitioning = False
    engine.admission.quarantine("uncertain Engine stop", "engine")
    assert client.get(url).status_code == 200
    reservation = engine.admission.reserve_transition("stimulation")
    try:
        assert client.get(url).status_code == 409
    finally:
        engine.admission.release_reservation(reservation)
    engine.admission.clear_quarantine()
    saved["STIMULATION.auto_spawn"] = True
    assert client.get(url).status_code == 409
    assert client.get("/api/v1/config/nodes/engine").status_code == 422
    client.app.state.container.node_configuration = None
    assert client.get(url).status_code == 503


@pytest.mark.parametrize("role", ["stimulation", "actuation"])
def test_output_node_configuration_is_available_with_no_acquisition_or_processing(node_api, role):
    client, engine, saved, _ = node_api
    saved.pop("ACTUATION.enabled")
    saved["PLUGINS.bindings"] = [binding for binding in saved["PLUGINS.bindings"]
                                 if binding["slot"].startswith(f"{role}.")]
    engine._engine = Mock(node_operation_id=Mock(return_value="prepare-1"))
    engine._running = engine._accepting_commands = True
    engine._engine_thread = SimpleNamespace(is_alive=lambda: True)
    engine._applied_config = PreparedModuleConfig.from_snapshot({**saved, "CONFIG.generation": "foundation"})
    import asyncio
    owner = getattr(client.app.state.container, role)
    asyncio.run(owner.prepare_external(saved))
    generation = owner.owner_identity()[1]
    response = client.get(f"/api/v1/config/nodes/{role}")
    assert response.status_code == 200
    configuration = response.json()["data"]["configuration"]
    assert configuration["generation"] == generation
    assert all(binding["slot"].startswith(f"{role}.") for binding in configuration["bindings"])
    assert not any(key.startswith("ACQUISITION.") for key in configuration["settings"])
