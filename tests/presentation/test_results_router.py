"""Decoded results remain readable without creating an experiment session."""

from datetime import datetime, timezone

import pytest

from omnibci.presentation.dependencies import get_results_service


def test_results_snapshot_has_engine_generation_and_decoded_trials(api_client):
    class Results:
        def snapshot(self):
            return {"generation": "engine-7", "trials": [{
                "generation": "engine-7", "trial_number": 4, "target_id": 2,
                "event_id": 8, "confidence": 0.9, "forced": False,
                "produced_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
                "processing_revision": "configuration-2", "acquisition_revision": "source-1",
            }]}

    api_client.app.dependency_overrides[get_results_service] = Results
    try:
        response = api_client.get("/api/v1/results")
    finally:
        api_client.app.dependency_overrides.pop(get_results_service, None)
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["generation"] == "engine-7"
    assert data["trials"][0] == {
        "generation": "engine-7", "trial_number": 4, "target_id": 2,
        "event_id": 8, "confidence": 0.9, "forced": False,
        "produced_at": "2026-01-01T00:00:00Z", "processing_revision": "configuration-2", "acquisition_revision": "source-1",
    }


def test_results_are_empty_before_engine_start(api_client):
    response = api_client.get("/api/v1/results")
    assert response.status_code == 200
    assert response.json()["data"] == {"generation": None, "trials": []}


def test_epoch_page_includes_unclassified_processing_records(api_client):
    class Results:
        def epochs(self, *, offset, limit):
            assert (offset, limit) == (25, 25)
            return {"generation": "run", "total": 26, "offset": offset, "limit": limit, "epochs": [{
                "generation": "run", "epoch_number": 1, "event_id": 8,
                "processing_revision": "revision", "acquisition_revision": "source-1", "status": "no_result", "reason": "end_marker",
                "sample_rate": 1000, "channel_count": 9, "sample_count": 20,
                "pre_trigger_samples": 5, "trial_number": None, "result": None, "error": None,
                "started_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
                "completed_at": datetime(2026, 1, 1, 0, 0, 1, tzinfo=timezone.utc),
            }]}

    api_client.app.dependency_overrides[get_results_service] = Results
    try:
        response = api_client.get("/api/v1/results/epochs?offset=25&limit=25")
    finally:
        api_client.app.dependency_overrides.pop(get_results_service, None)
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["total"] == 26
    assert data["epochs"][0]["status"] == "no_result"
    assert data["epochs"][0]["result"] is None
    assert data["epochs"][0]["sample_count"] == 20
    assert "data" not in data["epochs"][0]


def test_epoch_page_is_empty_before_engine_start(api_client):
    response = api_client.get("/api/v1/results/epochs")
    assert response.status_code == 200
    assert response.json()["data"] == {"generation": None, "total": 0, "offset": 0, "limit": 25, "epochs": []}


@pytest.mark.parametrize("query", ["offset=-1", "limit=0", "limit=101"])
def test_epoch_page_rejects_invalid_selection(api_client, query):
    assert api_client.get(f"/api/v1/results/epochs?{query}").status_code == 422


def test_epoch_page_returns_empty_200_for_sys_maxsize_offset(api_client):
    from omnibci.application.events import EpochProcessed
    from omnibci.application.services.results_service import ResultsService
    from omnibci.shared.events import Event, EventType

    service = ResultsService(lambda: "run")
    service.on_epoch_processed(Event(EventType.EpochProcessed, EpochProcessed(
        generation="run", epoch_number=1, event_id=8,
        processing_revision="rev", sample_rate=1000, channel_count=9,
        sample_count=100, pre_trigger_samples=10,
        started_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        completed_at=datetime(2026, 1, 1, 0, 0, 1, tzinfo=timezone.utc),
        status="no_result", reason="end_marker",
    )))
    api_client.app.dependency_overrides[get_results_service] = lambda: service
    try:
        response = api_client.get("/api/v1/results/epochs?offset=9223372036854775807&limit=25")
    finally:
        api_client.app.dependency_overrides.pop(get_results_service, None)
    assert response.status_code == 200, response.text
    assert response.json()["data"] == {
        "generation": "run",
        "total": 1,
        "offset": 9223372036854775807,
        "limit": 25,
        "epochs": [],
    }


@pytest.mark.asyncio
async def test_epoch_page_exposes_ordinary_and_forced_abstentions_without_500(api_client):
    from queue import Queue
    from pathlib import Path
    import numpy as np
    from omnibci.application.services.results_service import ResultsService
    from omnibci.infrastructure.ipc.data_manager import DataManager
    from omnibci.infrastructure.signal_processing.signal_processor import SignalProcessor
    from omnibci.sdk import (
        Abstention, ChannelDescriptor, DecodeInfo, Decoder, EpochBoundary,
        EpochDetector, PluginContext, Prediction, ProcessingContext, SignalInfo, SourceChunk,
    )
    from omnibci.domain.signal import SignalChunk
    from omnibci.shared.events import EventType

    current_generation = "gen-1"
    service = ResultsService(lambda: current_generation)

    def publish(event):
        if event.type is EventType.TrialCompleted:
            service.on_trial_completed(event)
        elif event.type is EventType.EpochProcessed:
            service.on_epoch_processed(event)

    class ScriptedDetector(EpochDetector):
        def detect(self, chunk: SourceChunk):
            out = []
            for idx, code in enumerate(chunk.events.tolist()):
                if code == 255:
                    out.append(EpochBoundary(offset=idx, kind="end", event_id=None))
                elif code > 0:
                    out.append(EpochBoundary(offset=idx, kind="start", event_id=int(code)))
            return tuple(out)

    long_detail = "d" * 256
    responses = iter([
        Abstention(detail=""),           # ordinary abstention with empty detail
        Abstention(detail=long_detail),  # forced abstention with 256-char detail
        Prediction(target_id=4, confidence=0.75),  # decoded epoch (non-abstention)
    ])

    class ScriptedDecoder(Decoder):
        def __init__(self, ctx):
            super().__init__(ctx)
            self._epoch = 0

        def begin_epoch(self):
            self._epoch += 1

        def should_decode(self, raw_window):
            # Epoch 2 waits for forced closing boundary; epochs 1 and 3 decide immediately.
            return self._epoch != 2

        def decode(self, filtered_window, info: DecodeInfo):
            return next(responses)

    ctx = PluginContext(parameters={}, resource_root=Path("."))
    pctx = ProcessingContext(
        parameters={}, resource_root=Path("."),
        input_signal=SignalInfo(100.0, (ChannelDescriptor(0, "C1", channel_id="c1"),)),
    )
    data = DataManager(Queue())
    processor = SignalProcessor(
        ScriptedDetector(ctx), ScriptedDecoder(pctx), Queue(), data,
        type("Bus", (), {"put_event": staticmethod(publish)})(),
        sample_rate=100.0, generation=current_generation,
    )
    processor._input_attached = True
    try:
        # 1) ordinary abstention (empty detail), 2) forced abstention (256-char detail), 3) decoded trial.
        data.put_data(SignalChunk(1, 0, SourceChunk(samples=np.ones((1, 2)), events=np.array([1, 0], dtype=np.int64))))
        data.put_data(SignalChunk(2, 1, SourceChunk(samples=np.ones((1, 3)), events=np.array([2, 0, 255], dtype=np.int64))))
        data.put_data(SignalChunk(3, 2, SourceChunk(samples=np.ones((1, 2)), events=np.array([3, 0], dtype=np.int64))))
        for _ in range(3):
            await processor._current_state.run()
    finally:
        processor._close_pipelines()

    api_client.app.dependency_overrides[get_results_service] = lambda: service
    try:
        mixed = api_client.get("/api/v1/results/epochs?offset=0&limit=25")
        assert mixed.status_code == 200, mixed.text
        payload = mixed.json()["data"]
        assert payload["total"] == 3
        epochs = payload["epochs"]
        # Newest-first order: epoch 3 (decoded), epoch 2 (forced abstention), epoch 1 (ordinary abstention).
        assert [e["epoch_number"] for e in epochs] == [3, 2, 1]
        assert epochs[0]["status"] == "decoded" and epochs[0]["reason"] == "prediction"
        assert epochs[0]["detail"] is None and epochs[0]["error"] is None
        assert epochs[1]["status"] == "no_result" and epochs[1]["reason"] == "decoder_abstained"
        assert epochs[1]["detail"] == long_detail and epochs[1]["result"] is None and epochs[1]["error"] is None
        assert epochs[2]["status"] == "no_result" and epochs[2]["reason"] == "decoder_abstained"
        assert epochs[2]["detail"] == "" and epochs[2]["result"] is None and epochs[2]["error"] is None

        # Pagination page containing only abstentions returns HTTP 200.
        page2 = api_client.get("/api/v1/results/epochs?offset=1&limit=2")
        assert page2.status_code == 200, page2.text
        assert [e["epoch_number"] for e in page2.json()["data"]["epochs"]] == [2, 1]

        # Generation reset clears old abstentions cleanly.
        current_generation = "gen-2"
        reset_page = api_client.get("/api/v1/results/epochs")
        assert reset_page.status_code == 200
        assert reset_page.json()["data"]["total"] == 0 and reset_page.json()["data"]["epochs"] == []
    finally:
        api_client.app.dependency_overrides.pop(get_results_service, None)


def test_rest_and_ws_schemas_enforce_safe_ids_and_v1_selection_versions():
    from pydantic import ValidationError
    from omnibci.domain.classification import MAX_SAFE_TARGET_ID
    from omnibci.presentation.schemas.actuation import ActuationFaultResponse
    from omnibci.presentation.schemas.plugin_config import DecoderTargetResponse
    from omnibci.presentation.schemas.plugin_market import InstallMarketPackageRequest
    from omnibci.presentation.schemas.plugin_packages import ProfileVersionRequest
    from omnibci.presentation.schemas.plugin_selection import PluginSelectionResponse
    from omnibci.presentation.schemas.results import EpochResult, EpochSummary, TrialResponse
    from omnibci.presentation.schemas.ws import ActuationFaultMessage, TrialCompletedMessage

    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    base_epoch = dict(
        generation="g", epoch_number=1, event_id=1, processing_revision=None,
        acquisition_revision=None, status="no_result", reason="end_marker",
        sample_rate=250.0, channel_count=1, sample_count=10, pre_trigger_samples=0,
        started_at=now, completed_at=now, trial_number=None, result=None, error=None,
    )
    # Safe boundaries succeed, including required nullable EpochSummary.event_id.
    assert TrialResponse(
        generation="g", trial_number=1, target_id=0, event_id=1, forced=False, produced_at=now,
    ).target_id == 0
    assert TrialResponse(
        generation="g", trial_number=1, target_id=MAX_SAFE_TARGET_ID, event_id=MAX_SAFE_TARGET_ID,
        forced=False, produced_at=now,
    ).target_id == MAX_SAFE_TARGET_ID
    assert EpochResult(target_id=MAX_SAFE_TARGET_ID, forced=False).target_id == MAX_SAFE_TARGET_ID
    assert EpochSummary(**{**base_epoch, "event_id": None}).event_id is None
    assert EpochSummary(**{**base_epoch, "event_id": MAX_SAFE_TARGET_ID}).event_id == MAX_SAFE_TARGET_ID
    with pytest.raises(ValidationError):
        EpochSummary(**{k: v for k, v in base_epoch.items() if k != "event_id"})
    assert TrialCompletedMessage(
        generation="g", trial_number=1, target_id=MAX_SAFE_TARGET_ID, event_id=MAX_SAFE_TARGET_ID, produced_at=now,
    ).target_id == MAX_SAFE_TARGET_ID
    assert ActuationFaultMessage(code="INVALID_COMMAND", target_id=MAX_SAFE_TARGET_ID, received_at=now).target_id == MAX_SAFE_TARGET_ID
    assert ActuationFaultResponse(code="INVALID_COMMAND", target_id=0, received_at=now).target_id == 0
    assert DecoderTargetResponse(target_id=MAX_SAFE_TARGET_ID, label="Max").target_id == MAX_SAFE_TARGET_ID

    max_comp = "a" * 64
    assert PluginSelectionResponse(package_id=f"{max_comp}.{max_comp}", contribution_id=max_comp, version="1").version == "1"
    assert InstallMarketPackageRequest(package_id="omnibci.logger", version="1.0.0").version == "1.0.0"
    assert ProfileVersionRequest(source_profile_id="p1", target_version="1.0.0").target_version == "1.0.0"

    # Out-of-range IDs and non-int types (bool/str/float) fail strict validation.
    for bad_target in (-1, MAX_SAFE_TARGET_ID + 1, True, "7", 1.0):
        with pytest.raises(ValidationError):
            TrialResponse(generation="g", trial_number=1, target_id=bad_target, event_id=1, forced=False, produced_at=now)
        with pytest.raises(ValidationError):
            EpochResult(target_id=bad_target, forced=False)
        with pytest.raises(ValidationError):
            TrialCompletedMessage(generation="g", trial_number=1, target_id=bad_target, event_id=1, produced_at=now)
        with pytest.raises(ValidationError):
            ActuationFaultMessage(code="INVALID_COMMAND", target_id=bad_target, received_at=now)
        with pytest.raises(ValidationError):
            ActuationFaultResponse(code="INVALID_COMMAND", target_id=bad_target, received_at=now)
        with pytest.raises(ValidationError):
            DecoderTargetResponse(target_id=bad_target, label="Bad")

    for bad_event in (0, -1, MAX_SAFE_TARGET_ID + 1, True, "7", 1.0):
        with pytest.raises(ValidationError):
            TrialResponse(generation="g", trial_number=1, target_id=0, event_id=bad_event, forced=False, produced_at=now)
        with pytest.raises(ValidationError):
            TrialCompletedMessage(generation="g", trial_number=1, target_id=0, event_id=bad_event, produced_at=now)
        with pytest.raises(ValidationError):
            EpochSummary(**{**base_epoch, "event_id": bad_event})

    for bad_pkg in ("abc", "OmniBCI.logger", "acme.dev/extra", "acme..dev", f"{'a' * 65}.dev", "acme.-dev"):
        with pytest.raises(ValidationError):
            PluginSelectionResponse(package_id=bad_pkg, contribution_id="default", version="1.0.0")
        with pytest.raises(ValidationError):
            InstallMarketPackageRequest(package_id=bad_pkg, version="1.0.0")

    for bad_cid in ("@bad", "Default", "a" * 65, "-lead"):
        with pytest.raises(ValidationError):
            PluginSelectionResponse(package_id="omnibci.logger", contribution_id=bad_cid, version="1.0.0")

    for bad_version in ("1beta", "1.2.3-rc.1", "1.0.0+build", "v1.0.0"):
        with pytest.raises(ValidationError):
            PluginSelectionResponse(package_id="omnibci.logger", contribution_id="default", version=bad_version)
        with pytest.raises(ValidationError):
            InstallMarketPackageRequest(package_id="omnibci.logger", version=bad_version)
        with pytest.raises(ValidationError):
            ProfileVersionRequest(source_profile_id="p1", target_version=bad_version)
