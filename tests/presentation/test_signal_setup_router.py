"""The processing editor previews channel mappings without changing runtime."""
from copy import deepcopy
from omnibci.application.source_metadata import source_descriptor
from omnibci.domain.ports.acquisition import SourceObservation
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from omnibci.application.configuration.models import ActivationSet
from omnibci.application.services.signal_setup_service import SignalSetupService
from omnibci.domain.signal_info import SignalInfo, ChannelDescriptor
from omnibci.presentation.errors import register_exception_handlers
from omnibci.presentation.routers.signal_setup import router
from omnibci.presentation.schemas.signal_setup import ProcessingInputModel


@pytest.fixture
def signal_client(tmp_path):
    service = SignalSetupService(
        SimpleNamespace(selected_configuration=lambda modules: ActivationSet({}, None), materialize=lambda _: {}),
        SimpleNamespace(admission=None, applied_snapshot=None, is_engine_ready=False,
                        is_module_running=lambda module: False),
        SimpleNamespace(cached_descriptor_for=lambda binding: None), None,
    )
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(router)
    app.state.container = SimpleNamespace(signal_setup_service=service)
    with TestClient(app) as client:
        yield client


def test_processing_request_accepts_explicit_mapping_and_offline_source_rows():
    by_id = {"schema_version": 2, "outputs": [{"source_channel_id": "channel-0", "name": "Oz", "signal_type": "eeg"}]}
    assert ProcessingInputModel.model_validate(by_id).model_dump(exclude_none=True) == by_id

    by_index = {"schema_version": 2, "outputs": [
        {"source_channel_index": 0, "name": "Oz", "signal_type": "eeg"},
        {"source_channel_index": 3, "name": "Eye", "signal_type": "eog"},
    ]}
    assert ProcessingInputModel.model_validate(by_index).model_dump(exclude_none=True) == by_index


@pytest.mark.parametrize("reference", [
    {}, {"source_channel_id": None}, {"source_channel_index": None},
    {"source_channel_id": "channel-0", "source_channel_index": 0},
    {"source_channel_index": -1}, {"source_channel_index": True},
    {"source_channel_index": 1.0}, {"source_channel_index": "1"},
])
def test_processing_request_rejects_invalid_or_ambiguous_source_rows(reference):
    with pytest.raises(ValueError):
        ProcessingInputModel.model_validate({"outputs": [{"name": "Input", **reference}]})


@pytest.mark.parametrize("patch", [
    {"schema_version": True}, {"schema_version": 2.0}, {"schema_version": 1},
    {"future_driver": {}},
    {"outputs": ["Oz"]}, {"outputs": [{"name": "Oz", "source": "CH1"}]},
    {"outputs": [{"name": "Oz", "source_channel_id": 1}]},
    {"outputs": [{"name": "Oz", "source_channel_id": ""}]},
    {"outputs": [{"name": "Oz", "source_channel_id": "channel-0", "signal_type": "trigger"}]},
    {"outputs": [{"name": "Oz", "source_channel_id": "channel-0"},
                 {"name": "O1", "source_channel_id": "channel-0"}]},
])
def test_malformed_drafts_are_rejected_without_writes(signal_client, patch):
    initial = signal_client.get("/config/signal").json()["data"]
    response = signal_client.post("/config/signal/preview", json={"processing_input": patch})
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"
    assert signal_client.get("/config/signal").json()["data"] == initial


def connected_descriptor(signal_client, signal_type="unknown"):
    service = signal_client.app.state.container.signal_setup_service
    service.engine.is_engine_ready = True
    service.engine.applied_snapshot = {"PLUGINS.bindings": [{"slot": "acquisition.source", "kind": "acquisition", "selection": {"package_id": "test.source", "contribution_id": "default", "version": "1"}, "parameters": {}}]}
    descriptor = source_descriptor(SourceObservation(native_text="native", signal_info=SignalInfo(sample_rate=500, channels=(
        ChannelDescriptor("CH1", signal_type=signal_type, unit="uV", index=0, channel_id="port-0"),
        ChannelDescriptor("CH1", signal_type="unknown", unit="uV", index=1, channel_id="port-1"),
    )), native_event="final-row", provenance="protocol-defined"), source_id="test.source/default@1", connection_id="current-connection")
    service.acquisition.cached_descriptor_for = lambda binding: deepcopy(descriptor)
    return descriptor


@pytest.mark.parametrize("source", [{"source_channel_id": "port-1"}, {"source_channel_index": 1}])
def test_preview_uses_channel_identity_and_preserves_acquisition_properties(signal_client, source):
    descriptor = connected_descriptor(signal_client)
    before = signal_client.get("/config/signal").json()["data"]
    channel_input = {"schema_version": 2, "outputs": [
        {"name": "Oz", **source, "signal_type": "eeg"}]}
    response = signal_client.post("/config/signal/preview", json={
        "processing_input": channel_input, "expected_source_revision": before["source_revision"],
    })
    assert response.status_code == 200
    plan = response.json()["data"]["plan"]
    assert plan["source_indices"] == [1]
    assert plan["output_channels"] == [{"channel_id": "port-1", "index": 0, "name": "Oz",
                                        "signal_type": "eeg", "unit": "uV"}]
    assert plan["processing_input"] == channel_input
    assert plan["source"] == deepcopy(descriptor)
    assert not {"setup", "coefficients", "warnings"} & plan.keys()
    assert signal_client.get("/config/signal").json()["data"] == before


def test_declared_type_cannot_override_known_acquisition_type(signal_client):
    connected_descriptor(signal_client, signal_type="eog")
    response = signal_client.post("/config/signal/preview", json={"processing_input": {"outputs": [
        {"name": "Oz", "source_channel_id": "port-0", "signal_type": "eeg"}]}})
    assert response.status_code == 422
    assert "conflicts" in response.json()["message"]


def test_preview_rejects_caller_supplied_acquisition_properties(signal_client):
    response = signal_client.post("/config/signal/preview", json={
        "processing_input": {}, "acquisition_descriptor": {},
    })
    assert response.status_code == 422


def test_preview_rejects_stale_acquisition_context(signal_client):
    response = signal_client.post("/config/signal/preview", json={
        "processing_input": {}, "expected_source_revision": "old-source",
    })
    assert response.status_code == 409


def test_preview_passes_exact_edited_decoder_selection(signal_client):
    service = signal_client.app.state.container.signal_setup_service
    received = []
    service.preview_input = lambda value, **kwargs: (received.append(kwargs) or {
        "plan": {}, "warnings": [], "source_revision": "current"})
    selection = {"package_id": "author.decoder", "contribution_id": "decode", "version": "1.0.0"}
    response = signal_client.post("/config/signal/preview", json={
        "processing_input": {"outputs": []}, "decoder_selection": selection,
    })
    assert response.status_code == 200
    assert received[0]["decoder_selection"] == selection
    response = signal_client.post("/config/signal/preview", json={
        "processing_input": {}, "decoder_selection": {**selection, "unknown": True},
    })
    assert response.status_code == 422
