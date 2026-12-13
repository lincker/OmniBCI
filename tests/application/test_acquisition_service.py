"""
Unit tests for AcquisitionAppService.
"""
from copy import deepcopy
from omnibci.application.source_metadata import source_descriptor
from omnibci.domain.ports.acquisition import SourceObservation
import pytest
from unittest.mock import AsyncMock, MagicMock, call

from omnibci.application.commands.acquisition_commands import (
    ConnectDataProviderCommand,
    DisconnectDataProviderCommand,
    StartStreamCommand,
    StopStreamCommand,
)
from omnibci.application.configuration.definitions import PreparedModuleConfig
from omnibci.application.events import AcquisitionSnapshot, CommandResult, StreamDrainReceipt
from omnibci.application.queries.acquisition_queries import GetAcquisitionStatusQuery
from omnibci.shared.events import Event, EventType
from omnibci.application.services.acquisition_service import AcquisitionAppService


@pytest.fixture(autouse=True)
def _running_engine(engine_service):
    """Command-focused tests exercise a runtime-ready EnginePort."""
    engine_service._running = True
    engine_service._accepting_commands = True
    engine_service._engine_thread = MagicMock()
    engine_service._engine_thread.is_alive.return_value = True


def test_command_executor_is_required():
    with pytest.raises(TypeError):
        AcquisitionAppService()


class TestAcquisitionConnect:
    @pytest.mark.asyncio
    async def test_connect_dispatches_event(self, acquisition_service, mock_engine):
        await acquisition_service.handle_connect(ConnectDataProviderCommand())
        events = [call.args[0].type for call in mock_engine.dispatch.call_args_list]
        assert events == [EventType.ConnectDataProvider, EventType.GetSourceMetadata]

    @pytest.mark.asyncio
    async def test_connect_does_not_guess_state(self, acquisition_service):
        # Projection semantics: commands dispatch intent; only worker-reported
        # AcquisitionState events (on_acquisition_state) move the flags.
        await acquisition_service.handle_connect(ConnectDataProviderCommand())
        assert acquisition_service.handle_get_status(GetAcquisitionStatusQuery()).connected is False

    @pytest.mark.asyncio
    async def test_disconnect_dispatches_event(self, acquisition_service, mock_engine):
        await acquisition_service.handle_disconnect(DisconnectDataProviderCommand())
        event = mock_engine.dispatch.call_args[0][0]
        assert event.type == EventType.DisconnectDataProvider


class TestAcquisitionStream:
    @pytest.mark.asyncio
    async def test_start_stream_dispatches_event(self, acquisition_service, mock_engine):
        await acquisition_service.handle_start_stream(StartStreamCommand())
        assert [item.args[0].type for item in mock_engine.dispatch.call_args_list] == [
            EventType.GetSourceMetadata, EventType.StartStream,
        ]

    @pytest.mark.asyncio
    async def test_start_stream_does_not_guess_state(self, acquisition_service):
        await acquisition_service.handle_start_stream(StartStreamCommand())
        assert acquisition_service.handle_get_status(GetAcquisitionStatusQuery()).streaming is False

    @pytest.mark.asyncio
    async def test_stop_stream_waits_for_processing_drain(self):
        executor = MagicMock()
        receipt = StreamDrainReceipt("generation", "revision", 3, 2, False)
        executor.request = AsyncMock(return_value=CommandResult("stop", "StopAndDrain", True, data=receipt.to_dict()))
        service = AcquisitionAppService(executor)
        await service.handle_stop_stream(StopStreamCommand())
        executor.request.assert_awaited_once_with(EventType.StopAndDrain, timeout_s=None)

    @pytest.mark.asyncio
    async def test_stop_stream_rejects_missing_drain_evidence(self):
        executor = MagicMock()
        executor.request = AsyncMock(return_value=CommandResult("stop", "StopAndDrain", True))
        service = AcquisitionAppService(executor)
        with pytest.raises(RuntimeError, match="valid stream drain evidence"):
            await service.handle_stop_stream(StopStreamCommand())

    @pytest.mark.asyncio
    async def test_source_start_does_not_require_processing_receipt(self):
        executor = MagicMock()
        executor.request = AsyncMock(return_value=CommandResult("drain", "StopAndDrain", True,
            data=StreamDrainReceipt(None, None, -1, 0, False).to_dict()))
        service = AcquisitionAppService(executor)
        receipt = {"connection_id": "connection"}
        preparer = AsyncMock(return_value=receipt)
        service.set_signal_preparer(preparer)
        await service.handle_start_stream(StartStreamCommand())
        preparer.assert_awaited_once_with()
        assert executor.request.call_args_list == [
            call(EventType.GetSourceMetadata, {"refresh": True}, timeout_s=5.0), call(EventType.StartStream, None),
        ]

    @pytest.mark.asyncio
    async def test_start_during_streaming_keeps_the_current_epoch(self):
        executor = MagicMock()
        executor.request = AsyncMock()
        service = AcquisitionAppService(executor)
        service.on_acquisition_state(Event(EventType.AcquisitionState, AcquisitionSnapshot(True, True)))
        await service.handle_start_stream(StartStreamCommand())
        assert executor.request.call_args_list[-1] == call(EventType.StartStream, None)
        assert all(item.args[0] != EventType.StopAndDrain for item in executor.request.call_args_list)

    @pytest.mark.asyncio
    async def test_source_read_failure_is_still_reported(self):
        executor = MagicMock()
        executor.request = AsyncMock(side_effect=RuntimeError("source unavailable"))
        service = AcquisitionAppService(executor)
        with pytest.raises(RuntimeError, match="source unavailable"):
            await service.handle_start_stream(StartStreamCommand())
        assert executor.request.call_args_list[-1] == call(EventType.StartStream, None)

    @pytest.mark.asyncio
    async def test_failed_processing_preparation_does_not_block_source(self):
        executor = MagicMock()
        executor.request = AsyncMock()
        service = AcquisitionAppService(executor)
        preparer = AsyncMock(side_effect=ValueError("Missing C3"))
        service.set_signal_preparer(preparer)
        await service.handle_start_stream(StartStreamCommand())
        preparer.assert_awaited_once_with()
        assert executor.request.call_args_list[-1] == call(EventType.StartStream, None)
        assert all(item.args[0] != EventType.StopAndDrain for item in executor.request.call_args_list)



class TestAcquisitionStatus:
    def test_initial_status(self, acquisition_service):
        result = acquisition_service.handle_get_status(GetAcquisitionStatusQuery())
        assert result.connected is False
        assert result.streaming is False

    def test_status_reflects_worker_snapshots(self, acquisition_service):
        acquisition_service.on_acquisition_state(
            Event(EventType.AcquisitionState,
                  AcquisitionSnapshot(connected=True, streaming=True)))
        result = acquisition_service.handle_get_status(GetAcquisitionStatusQuery())
        assert result.connected is True
        assert result.streaming is True

    def test_snapshot_can_clear_state(self, acquisition_service):
        acquisition_service.on_acquisition_state(
            Event(EventType.AcquisitionState,
                  AcquisitionSnapshot(connected=True, streaming=True)))
        # e.g. file playback EOF: worker reports stream closed
        acquisition_service.on_acquisition_state(
            Event(EventType.AcquisitionState,
                  AcquisitionSnapshot(connected=True, streaming=False)))
        result = acquisition_service.handle_get_status(GetAcquisitionStatusQuery())
        assert result.connected is True
        assert result.streaming is False

    def test_bad_payload_is_rejected(self, acquisition_service):
        acquisition_service.on_acquisition_state(
            Event(EventType.AcquisitionState,
                  AcquisitionSnapshot(connected=True, streaming=True)))
        acquisition_service.on_acquisition_state(
            Event(EventType.AcquisitionState, {"streaming": False}))  # wrong type
        result = acquisition_service.handle_get_status(GetAcquisitionStatusQuery())
        assert result.streaming is True   # projection untouched

    def test_reset_clears_projection(self, acquisition_service):
        acquisition_service.on_acquisition_state(
            Event(EventType.AcquisitionState,
                  AcquisitionSnapshot(connected=True, streaming=True)))
        acquisition_service.reset()
        result = acquisition_service.handle_get_status(GetAcquisitionStatusQuery())
        assert result.connected is False
        assert result.streaming is False

    @pytest.mark.asyncio
    async def test_metadata_is_confirmed_then_invalidated_on_disconnect(self):
        from omnibci.domain.signal_info import ChannelDescriptor, SignalInfo
        metadata = source_descriptor(SourceObservation(native_text="native", signal_info=SignalInfo(sample_rate=250, channels=(ChannelDescriptor("C3", index=0, channel_id="channel-0"),)), native_event="final-row", provenance="device-reported"), source_id="test", connection_id="connection")
        executor = MagicMock()
        executor.request = AsyncMock()
        executor.request.return_value.data = _metadata_response(metadata)
        service = AcquisitionAppService(executor)
        result = await service.get_metadata(refresh=True)
        assert {key: result[key] for key in ("source_id", "connection_id", "metadata", "descriptor")} == {
            key: _metadata_response(metadata)[key]
            for key in ("source_id", "connection_id", "metadata", "descriptor")}
        assert result["comparison"]["status"] == "unconfirmed"
        executor.request.assert_awaited_once_with(EventType.GetSourceMetadata, {"refresh": True}, timeout_s=5.0)
        assert service.cached_descriptor == deepcopy(metadata)
        status = service.handle_get_status(GetAcquisitionStatusQuery())
        assert status.sample_rate == 250 and status.channel_count == 1
        assert status.metadata_available and status.metadata_provenance == "device-reported"
        service.on_acquisition_state(Event(EventType.AcquisitionState, AcquisitionSnapshot(False, False)))
        assert service.cached_descriptor is None

    def test_configured_dimensions_are_not_reported_as_source_metadata(self):
        service = AcquisitionAppService(MagicMock(), settings={
            "PLUGINS.bindings": [{
                "slot": "acquisition.source", "kind": "acquisition",
                "selection": {"package_id": "test.source", "contribution_id": "default", "version": "1.0.0"},
                "parameters": {},
            }],
            "ACQUISITION.channel_count": 9,
            "ACQUISITION.sample_rate": 1000,
        })
        status = service.handle_get_status(GetAcquisitionStatusQuery())
        assert status.source == "test.source/default@1.0.0"
        assert status.channel_count is None
        assert status.sample_rate is None
        assert status.metadata_available is False


def _metadata_response(metadata):
    return {"source_id": metadata["source_id"], "connection_id": metadata["connection_id"],
            "metadata": "Test amplifier\nVendor status: recording enabled\n<unknown />\n",
            "descriptor": deepcopy(metadata), "descriptor_error": None}


def _metadata_service():
    from omnibci.application.events import CommandResult
    from omnibci.application.plugin_management.identity import PluginSelection
    from omnibci.application.configuration.models import ProfileBinding
    from omnibci.domain.signal_info import ChannelDescriptor, SignalInfo
    metadata = source_descriptor(SourceObservation(native_text="native", signal_info=SignalInfo(sample_rate=250, channels=(ChannelDescriptor("C3", unit="uV", index=0, channel_id="channel-0"),)), native_event="final-row", provenance="device-reported"), source_id="test", connection_id="connection")
    response = _metadata_response(metadata)
    executor = MagicMock()
    executor.request = AsyncMock(return_value=CommandResult("read", "GetSourceMetadata", True, data=response))
    service = AcquisitionAppService(executor)
    binding = ProfileBinding("acquisition.source", "acquisition",
        "00000000-0000-0000-0000-000000000001", PluginSelection("test.source", "default", "1"),
        {"sample_rate": 250, "channel_count": 2}, profile_revision=1)
    provider = MagicMock(return_value=binding.to_dict())
    service.set_metadata_binding(provider)
    return service, executor, provider, binding, metadata, response


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [
    "", "Test amplifier\r\n  Vendor field: <unknown /> & value\n",
    '{"sample_rate": 999, "channel_count": 99, "provenance": "vendor-text"}',
])
async def test_metadata_preserves_opaque_plugin_text_and_exposes_acquisition_descriptor(raw):
    service, executor, provider, _, metadata, response = _metadata_service()
    response["metadata"] = raw
    value = await service.get_metadata(refresh=True)
    assert value == {
        **{key: response[key] for key in ("source_id", "connection_id", "metadata", "descriptor")},
        "comparison": {"status": "matched", "sample_rate": {"expected": 250, "actual": 250},
                       "channel_count": {"expected": 2, "actual": 2}},
    }
    assert value["metadata"] == raw
    value["metadata"] = "changed by caller"
    value["descriptor"]["channels"][0]["name"] = "changed by caller"
    assert service.observe().raw_metadata["metadata"] == raw
    assert service.observe().raw_metadata["descriptor"]["channels"][0]["name"] == "C3"
    assert service.cached_descriptor == deepcopy(metadata)
    status = service.handle_get_status(GetAcquisitionStatusQuery())
    assert status.sample_rate == 250 and status.channel_count == 1
    assert status.metadata_provenance == "device-reported"
    # Consulted at metadata read start and again in the publication guard; not re-read by status.
    assert provider.call_args_list == [call(), call()]
    executor.request.assert_awaited_once_with(EventType.GetSourceMetadata, {"refresh": True}, timeout_s=5.0)


@pytest.mark.asyncio
async def test_cached_signal_metadata_belongs_to_the_running_acquisition_binding():
    from dataclasses import replace
    service, _, _, binding, metadata, _ = _metadata_service()
    await service.get_metadata()
    assert service.cached_descriptor_for(binding.to_dict()) == deepcopy(metadata)
    other_profile = replace(binding, profile_id="00000000-0000-0000-0000-000000000002")
    assert service.cached_descriptor_for(other_profile.to_dict()) == deepcopy(metadata)
    current = replace(binding, profile_id=None, profile_revision=0)
    assert service.cached_descriptor_for(current.to_dict()) == deepcopy(metadata)
    assert service.cached_descriptor_for(replace(binding, parameters={"sample_rate": 500}).to_dict()) is None
    assert service.cached_descriptor_for(None) is None
    assert service.cached_descriptor_for(replace(binding, profile_revision=2).to_dict()) == deepcopy(metadata)


@pytest.mark.asyncio
@pytest.mark.parametrize("invalidation", ["disconnect", "reset", "worker-disconnect", "failed-read"])
async def test_raw_and_signal_metadata_are_cleared_with_the_connection(invalidation):
    service, executor, _, binding, _, _ = _metadata_service()
    await service.get_metadata()
    if invalidation == "disconnect":
        await service.handle_disconnect(DisconnectDataProviderCommand())
    elif invalidation == "reset":
        service.reset()
    elif invalidation == "worker-disconnect":
        service.on_acquisition_state(Event(EventType.AcquisitionState, AcquisitionSnapshot(False, False)))
    else:
        executor.request.side_effect = RuntimeError("Metadata unavailable")
        with pytest.raises(RuntimeError, match="unavailable"):
            await service.get_metadata()
    assert service.cached_descriptor_for(binding.to_dict()) is None
    assert service.observe().raw_metadata is None
    assert service.handle_get_status(GetAcquisitionStatusQuery()).metadata_available is False


@pytest.mark.asyncio
async def test_raw_metadata_remains_available_when_processing_cannot_normalize_it():
    from omnibci.application.services.command_result_service import CommandRejectedError
    service, _, _, _, _, response = _metadata_service()
    response["descriptor"] = None
    response["descriptor_error"] = "Source does not report a sample rate"
    result = await service.get_metadata()
    assert result["metadata"] == response["metadata"]
    assert result["comparison"] is None
    assert service.handle_get_status(GetAcquisitionStatusQuery()).metadata_available is True
    with pytest.raises(CommandRejectedError, match="sample rate") as rejected:
        await service.get_descriptor()
    assert rejected.value.result.error_code == "INVALID_ACQUISITION_DESCRIPTOR"
    assert service.observe().raw_metadata["metadata"] == response["metadata"]
    assert service.cached_descriptor is None


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [
    "sample_rate: 1000\nchannel_count: 64\nprovenance: device-reported",
    '{"sample_rate": 1000, "channel_count": 64, "provenance": "device-reported"}',
])
async def test_status_does_not_extract_dimensions_or_provenance_from_metadata_text(raw):
    service, _, _, _, _, response = _metadata_service()
    response["descriptor"] = None
    response["descriptor_error"] = "Source does not describe signal rows"
    response["metadata"] = raw
    await service.get_metadata()
    status = service.handle_get_status(GetAcquisitionStatusQuery())
    assert status.sample_rate is None
    assert status.channel_count is None
    assert status.metadata_provenance is None
    assert status.metadata_available is True


@pytest.mark.asyncio
async def test_status_does_not_present_configuration_metadata_as_device_dimensions():
    service, _, _, _, _, response = _metadata_service()
    response["descriptor"]["provenance"] = "user-declared"
    response["metadata"] = "This source does not support querying metadata."
    await service.get_metadata()
    status = service.handle_get_status(GetAcquisitionStatusQuery())
    assert status.sample_rate is None
    assert status.channel_count is None
    assert status.metadata_available is True
    assert status.metadata_provenance == "user-declared"


@pytest.mark.asyncio
async def test_processing_receives_only_normalized_signal_metadata():
    service, _, _, _, metadata, _ = _metadata_service()
    assert await service.get_descriptor() == deepcopy(metadata)


@pytest.mark.asyncio
async def test_reconnect_changes_status_identity_and_invalidates_previous_connection_metadata():
    service, _, _, binding, _, _ = _metadata_service()
    await service.get_metadata()
    assert service.handle_get_status(GetAcquisitionStatusQuery()).connection_id == "connection"
    service.on_acquisition_state(Event(EventType.AcquisitionState, AcquisitionSnapshot(True, False, "connection")))
    assert service.cached_descriptor_for(binding.to_dict()) is not None
    service.on_acquisition_state(Event(EventType.AcquisitionState, AcquisitionSnapshot(True, False, "reconnected")))
    status = service.handle_get_status(GetAcquisitionStatusQuery())
    assert status.connected is True
    assert status.connection_id == "reconnected"
    assert status.metadata_available is False
    assert service.cached_descriptor_for(binding.to_dict()) is None
    assert service.observe().raw_metadata is None
    service.on_acquisition_state(Event(EventType.AcquisitionState, AcquisitionSnapshot(False, False)))
    assert service.handle_get_status(GetAcquisitionStatusQuery()).connection_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"metadata": []}, {"metadata": {"sample_rate": 250}}, {"metadata": None},
    {"connection_id": ""}, {"source_id": None}, {"descriptor_error": []},
    {"descriptor": {"invalid": True}},
])
async def test_invalid_worker_metadata_is_rejected(change):
    service, _, _, _, _, response = _metadata_service()
    response.update(change)
    with pytest.raises(RuntimeError, match="invalid acquisition"):
        await service.get_metadata()
    assert service.cached_descriptor is None
    assert service.observe().raw_metadata is None


@pytest.mark.asyncio
async def test_signal_metadata_must_match_the_raw_metadata_connection():
    service, _, _, _, _, response = _metadata_service()
    response["descriptor"]["connection_id"] = "stale"
    with pytest.raises(RuntimeError, match="different source connection"):
        await service.get_metadata()
    assert service.cached_descriptor is None


@pytest.mark.asyncio
async def test_connect_captures_metadata_for_later_processing_without_starting_stream():
    service, executor, provider, *_ = _metadata_service()
    await service.handle_connect(ConnectDataProviderCommand())
    assert executor.request.call_args_list == [
        call(EventType.ConnectDataProvider, None),
        call(EventType.GetSourceMetadata, {"refresh": True}, timeout_s=5.0),
    ]
    assert provider.call_args_list == [call(), call()]
    assert service.cached_descriptor is not None
    assert not service.is_streaming


@pytest.mark.asyncio
async def test_metadata_comparison_uses_the_pinned_profile_without_replacing_its_expectations():
    from dataclasses import replace
    service, _, provider, binding, _, response = _metadata_service()
    changed = replace(binding, parameters={"sample_rate": 1000, "channel_count": 65}).to_dict()
    provider.return_value = changed
    response["metadata"] = '{"sample_rate": 1000, "channel_count": 65}'
    result = await service.get_metadata()
    assert result["comparison"] == {
        "status": "mismatched",
        "sample_rate": {"expected": 1000, "actual": 250},
        "channel_count": {"expected": 65, "actual": 2},
    }
    result["comparison"]["sample_rate"]["expected"] = 250
    assert changed["parameters"] == {"sample_rate": 1000, "channel_count": 65}
    assert service.observe().raw_metadata["comparison"]["sample_rate"]["expected"] == 1000


@pytest.mark.asyncio
async def test_scan45_declared_dimensions_are_not_presented_as_a_verified_match():
    service, _, _, _, _, response = _metadata_service()
    response["descriptor"]["provenance"] = "user-declared"
    assert (await service.get_metadata())["comparison"]["status"] == "unverified"


def _checkpoint(resource="input", revision="content-1", cursor=100):
    from omnibci.domain.ports.acquisition import SourceCheckpoint

    return SourceCheckpoint(resource_id=resource, resource_revision=revision, state={"cursor": cursor})


def test_same_resource_and_revision_restores_old_cursor_with_independent_copy():
    from omnibci.application.source_checkpoint import checkpoint_for_restore

    previous = _checkpoint(cursor=120)
    restored = checkpoint_for_restore(previous, _checkpoint(cursor=0))
    assert restored == previous
    restored.state["cursor"] = 0
    assert previous.state["cursor"] == 120


def test_different_resource_begins_new_timeline():
    from omnibci.application.source_checkpoint import checkpoint_for_restore

    assert checkpoint_for_restore(_checkpoint(), _checkpoint(resource="different-input")) is None


def test_changed_content_at_same_resource_is_not_silently_rewound():
    from omnibci.application.source_checkpoint import checkpoint_for_restore

    with pytest.raises(ValueError, match="changed"):
        checkpoint_for_restore(_checkpoint(), _checkpoint(revision="content-2"))


@pytest.mark.parametrize("previous,current", [
    ({"cursor": 120}, "current"), ("previous", {"cursor": 0}),
    ({"cursor": 120}, None),
])
def test_missing_identity_is_rejected(previous, current):
    from omnibci.application.source_checkpoint import checkpoint_for_restore

    prev_val = _checkpoint(cursor=120) if previous == "previous" else previous
    curr_val = _checkpoint(cursor=0) if current == "current" else current
    with pytest.raises(ValueError):
        checkpoint_for_restore(prev_val, curr_val)


def test_no_previous_checkpoint_needs_no_restore():
    from omnibci.application.source_checkpoint import checkpoint_for_restore

    assert checkpoint_for_restore(None, _checkpoint()) is None


@pytest.mark.parametrize("identity", ["input", {}, {"resource_id": "input", "revision": 1}])
def test_invalid_identity_fails_closed(identity):
    from omnibci.application.source_checkpoint import checkpoint_for_restore

    with pytest.raises(ValueError, match="SourceCheckpoint"):
        checkpoint_for_restore(_checkpoint(), {"source_identity": identity})


def _expectation_source_info(provenance="device-reported"):
    from omnibci.domain.signal_info import ChannelDescriptor, SignalInfo

    return source_descriptor(
        SourceObservation(
            native_text="native",
            signal_info=SignalInfo(
                sample_rate=500,
                channels=(
                    ChannelDescriptor("C3", index=0, channel_id="channel-0"),
                    ChannelDescriptor("C4", index=1, channel_id="channel-1"),
                ),
            ),
            native_event="final-row",
            provenance=provenance,
        ),
        source_id="source",
        connection_id="connection",
    )


def _expectation_source_binding(**parameters):
    return {"slot": "acquisition.source", "parameters": parameters}


@pytest.mark.parametrize("provenance", ["device-reported", "file-reported"])
def test_matching_expectations_include_the_native_event_row(provenance):
    from omnibci.application.source_expectations import compare_source_expectations, validate_source_expectations

    binding = _expectation_source_binding(sample_rate=500, channel_count=3)
    original = deepcopy(binding)
    info = _expectation_source_info(provenance)
    assert compare_source_expectations(binding, info) == {
        "status": "matched",
        "sample_rate": {"expected": 500, "actual": 500},
        "channel_count": {"expected": 3, "actual": 3},
    }
    validate_source_expectations({"PLUGINS.bindings": [binding]}, info)
    assert binding == original


@pytest.mark.parametrize("parameters", [{}, {"sample_rate": 500}, {"channel_count": 3}])
def test_unspecified_expectations_use_observed_values_without_changing_the_profile(parameters):
    from omnibci.application.source_expectations import compare_source_expectations, validate_source_expectations

    binding = _expectation_source_binding(**parameters)
    original = deepcopy(binding)
    comparison = compare_source_expectations(binding, _expectation_source_info())
    assert comparison["status"] == "unconfirmed"
    validate_source_expectations({"PLUGINS.bindings": [binding]}, _expectation_source_info())
    assert binding == original


def test_flat_settings_and_other_plugins_do_not_override_observed_source_values():
    from omnibci.application.source_expectations import compare_source_expectations, validate_source_expectations

    snapshot = {
        "ACQUISITION.sample_rate": 1000, "ACQUISITION.channel_count": 65,
        "PLUGINS.bindings": [{"slot": "processing.decoder", "parameters": {
            "sample_rate": 500, "channel_count": 3,
        }}],
    }
    assert compare_source_expectations(None, _expectation_source_info())["status"] == "unconfirmed"
    validate_source_expectations(snapshot, _expectation_source_info())


@pytest.mark.parametrize(("parameters", "difference"), [
    ({"sample_rate": 250, "channel_count": 3}, "sample rate \\(Hz\\): expected 250, observed 500"),
    ({"sample_rate": 500, "channel_count": 2}, "output rows \\(including event row\\): expected 2, observed 3"),
    ({"sample_rate": 250}, "sample rate \\(Hz\\): expected 250, observed 500"),
    ({"channel_count": 2}, "output rows \\(including event row\\): expected 2, observed 3"),
])
def test_mismatch_reports_expected_and_observed_values_without_modifying_them(parameters, difference):
    from omnibci.application.source_expectations import compare_source_expectations, validate_source_expectations

    binding = _expectation_source_binding(**parameters)
    info = _expectation_source_info()
    original = deepcopy(binding)
    assert compare_source_expectations(binding, info)["status"] == "mismatched"
    with pytest.raises(ValueError, match=difference + ".*Adjust the source.*save and apply") as error:
        validate_source_expectations({"PLUGINS.bindings": [binding]}, info)
    assert "expected None" not in str(error.value)
    assert binding == original
    assert info["sample_rate"] == 500 and info["output_row_count"] == 3


@pytest.mark.parametrize("provenance", ["user-declared", "protocol-defined"])
@pytest.mark.parametrize("parameters", [{}, {"sample_rate": 500, "channel_count": 3},
                                        {"sample_rate": 1000, "channel_count": 10}])
def test_declared_information_cannot_independently_verify_a_profile(provenance, parameters):
    from omnibci.application.source_expectations import compare_source_expectations, validate_source_expectations

    binding = _expectation_source_binding(**parameters)
    info = _expectation_source_info(provenance)
    assert compare_source_expectations(binding, info)["status"] == "unverified"
    validate_source_expectations({"PLUGINS.bindings": [binding]}, info)


@pytest.mark.asyncio
async def test_inherited_and_runtime_default_provenance_remain_unverified_when_echoing_config():
    from queue import Queue
    from omnibci.application.events import CommandRequest
    from omnibci.application.source_expectations import compare_source_expectations
    from omnibci.domain.signal_info import ChannelDescriptor, SignalInfo
    from omnibci.infrastructure.acquisition.acquisition import AcquisitionCommand, AcquisitionRuntime
    from omnibci.sdk import SignalSource

    class EchoSource(SignalSource):
        trigger_mode = "events"

        async def connect(self) -> None: pass
        async def observe(self) -> SignalInfo:
            rate = float(self.parameters["sample_rate"])
            count = int(self.parameters["channel_count"]) - 1
            return SignalInfo(rate, tuple(ChannelDescriptor(f"E{i}") for i in range(count)))
        async def start_stream(self) -> None: pass
        async def read_chunk(self): return None
        async def stop_stream(self) -> None: pass
        async def disconnect(self) -> None: pass

    class BareDuckSource:
        trigger_mode = "events"
        resume_mode = "restart-only"

        async def connect(self) -> None: pass
        async def observe(self) -> SignalInfo:
            return SignalInfo(250, (ChannelDescriptor("Oz"), ChannelDescriptor("O1")))
        def native_metadata(self) -> str: return ""
        async def disconnect(self) -> None: pass

    binding = _expectation_source_binding(sample_rate=250, channel_count=3)
    for src in (EchoSource(parameters={"sample_rate": 250, "channel_count": 3}), BareDuckSource()):
        events = []
        runtime = AcquisitionRuntime(
            src, Queue(), MagicMock(),
            event_bus=type("Bus", (), {"put_event": staticmethod(events.append)})(),
            source_id="echo.source/default@1.0.0",
        )
        await runtime._on_connect()
        await runtime.execute((AcquisitionCommand.get_metadata, CommandRequest("meta")))
        descriptor = events[-1].data.data["descriptor"]
        assert descriptor["provenance"] == "user-declared"
        assert compare_source_expectations(binding, descriptor)["status"] == "unverified"


def _async_acquisition_harness(*, connection_id="conn-1"):
    from omnibci.application.configuration.models import ProfileBinding
    from omnibci.application.plugin_management.identity import PluginSelection
    from omnibci.application.runtime_admission import RuntimeAdmission
    from omnibci.domain.signal_info import ChannelDescriptor, SignalInfo

    metadata = source_descriptor(
        SourceObservation(
            native_text="native",
            signal_info=SignalInfo(
                sample_rate=250,
                channels=(ChannelDescriptor("C3", unit="uV", index=0, channel_id="channel-0"),),
            ),
            native_event="final-row",
            provenance="device-reported",
        ),
        source_id="test.source/default@1",
        connection_id=connection_id,
    )
    response = _metadata_response(metadata)
    binding = ProfileBinding(
        "acquisition.source",
        "acquisition",
        "00000000-0000-0000-0000-000000000001",
        PluginSelection("test.source", "default", "1"),
        {"sample_rate": 250, "channel_count": 2},
        profile_revision=1,
    )
    admission = RuntimeAdmission()
    calls = []

    class _AsyncExecutor:
        def __init__(self) -> None:
            self.on_command = None

        async def request(self, event_type, payload=None, *, timeout_s=None):
            calls.append((event_type, deepcopy(payload), timeout_s))
            if self.on_command is not None:
                result = self.on_command(event_type, payload, timeout_s)
                if result is not None:
                    return result
            if event_type is EventType.GetSourceMetadata:
                return CommandResult("meta", "GetSourceMetadata", True, data=deepcopy(response))
            return CommandResult("cmd", event_type.name, True)

    executor = _AsyncExecutor()
    service = AcquisitionAppService(executor, admission=admission)
    service.set_metadata_binding(lambda: binding.to_dict())
    return service, executor, admission, binding, metadata, response, calls


@pytest.mark.asyncio
async def test_async_connect_captures_descriptor_updates_status_and_prepares_processing():
    from dataclasses import replace

    service, executor, admission, binding, metadata, _, calls = _async_acquisition_harness()
    notifications = []
    preparer_observations = []
    service.add_state_listener(lambda: notifications.append(service.handle_get_status(GetAcquisitionStatusQuery())))

    def on_command(event_type, payload, timeout_s):
        if event_type is EventType.ConnectDataProvider:
            assert admission.owns("acquisition")
            service.on_acquisition_state(
                Event(EventType.AcquisitionState, AcquisitionSnapshot(True, False, "conn-1"))
            )
        return None

    async def prepare_async():
        preparer_observations.append({
            "owns_acquisition": admission.owns("acquisition"),
            "descriptor": service.cached_descriptor_for(binding.to_dict()),
        })

    executor.on_command = on_command
    service.set_signal_preparer(prepare_async)

    await service.handle_connect(ConnectDataProviderCommand())

    assert [event for event, _, _ in calls] == [EventType.ConnectDataProvider, EventType.GetSourceMetadata]
    assert calls[1][1] == {"refresh": True}
    assert preparer_observations == [{"owns_acquisition": False, "descriptor": deepcopy(metadata)}]
    status = service.handle_get_status(GetAcquisitionStatusQuery())
    assert status.connected is True
    assert status.streaming is False
    assert status.connection_id == "conn-1"
    assert status.metadata_available is True
    assert status.metadata_provenance == "device-reported"
    assert status.sample_rate == 250
    assert status.channel_count == 1
    assert service.cached_descriptor_for(binding.to_dict()) == deepcopy(metadata)
    assert service.cached_descriptor_for(replace(binding, parameters={"sample_rate": 500}).to_dict()) is None
    assert notifications

    preparer_observations.clear()
    await service.handle_connect(ConnectDataProviderCommand(), prepare_processing=False)
    assert preparer_observations == []


@pytest.mark.asyncio
async def test_async_descriptor_and_metadata_lookup_preserve_copies_and_reject_missing_descriptor():
    from omnibci.application.services.command_result_service import CommandRejectedError

    service, _, _, binding, metadata, response, calls = _async_acquisition_harness()
    notifications = []
    service.add_state_listener(lambda: notifications.append("changed"))
    service.on_acquisition_state(
        Event(EventType.AcquisitionState, AcquisitionSnapshot(True, False, "conn-1"))
    )
    notifications.clear()

    descriptor = await service.get_descriptor(refresh=False)
    assert calls[-1] == (EventType.GetSourceMetadata, {"refresh": False}, 5.0)
    assert descriptor == deepcopy(metadata)
    descriptor["channels"][0]["name"] = "mutated"
    assert service.cached_descriptor == deepcopy(metadata)
    assert service.cached_descriptor_for(binding.to_dict()) == deepcopy(metadata)
    assert notifications

    raw = await service.get_metadata(refresh=True)
    assert calls[-1] == (EventType.GetSourceMetadata, {"refresh": True}, 5.0)
    assert raw["connection_id"] == "conn-1"
    raw["descriptor"]["channels"][0]["name"] = "mutated-again"
    assert service.cached_descriptor_for(binding.to_dict()) == deepcopy(metadata)

    response["descriptor"] = None
    response["descriptor_error"] = "Source does not report a sample rate"
    with pytest.raises(CommandRejectedError, match="sample rate") as exc_info:
        await service.get_descriptor(refresh=True)
    assert exc_info.value.result.error_code == "INVALID_ACQUISITION_DESCRIPTOR"
    assert service.cached_descriptor is None
    assert service.cached_descriptor_for(binding.to_dict()) is None
    assert service.handle_get_status(GetAcquisitionStatusQuery()).metadata_available is True


@pytest.mark.asyncio
async def test_descriptor_lookup_returns_independent_copy_for_owning_binding_and_uses_asyncio_lock():
    import asyncio
    from dataclasses import replace

    service, _, _, binding, metadata, response = _metadata_service()
    assert isinstance(service._lifecycle_lock, asyncio.Lock)
    assert not hasattr(service, "lifecycle_lock")
    metadata["source_id"] = "test.source/default@1"
    response["source_id"] = "test.source/default@1"
    response["descriptor"]["source_id"] = "test.source/default@1"
    service.on_acquisition_state(
        Event(EventType.AcquisitionState, AcquisitionSnapshot(True, False, "connection"))
    )
    descriptor = await service.get_descriptor(refresh=False)
    assert descriptor == deepcopy(metadata)
    descriptor["channels"][0]["name"] = "mutated"
    assert service.cached_descriptor == deepcopy(metadata)
    assert service.cached_descriptor_for(binding.to_dict()) == deepcopy(metadata)
    assert service.cached_descriptor_for(replace(binding, parameters={"sample_rate": 1000}).to_dict()) is None


@pytest.mark.asyncio
async def test_async_disconnect_clears_metadata_before_dispatch_and_accepts_worker_disconnect():
    service, executor, admission, binding, _, _, calls = _async_acquisition_harness()
    notifications = []
    service.add_state_listener(lambda: notifications.append(service.handle_get_status(GetAcquisitionStatusQuery())))

    service.on_acquisition_state(
        Event(EventType.AcquisitionState, AcquisitionSnapshot(True, False, "conn-1"))
    )
    await service.get_descriptor(refresh=True)
    assert service.cached_descriptor_for(binding.to_dict()) is not None
    service.on_acquisition_state(
        Event(EventType.AcquisitionState, AcquisitionSnapshot(True, True, "conn-1"))
    )
    assert service.cached_descriptor_for(binding.to_dict()) is not None

    observed_during_disconnect = {}

    def on_command(event_type, payload, timeout_s):
        if event_type is EventType.DisconnectDataProvider:
            observed_during_disconnect["transition_owner"] = admission.is_transition_owner
            observed_during_disconnect["owns_acquisition"] = admission.owns("acquisition")
            observed_during_disconnect["descriptor"] = service.cached_descriptor_for(binding.to_dict())
            observed_during_disconnect["metadata_available"] = (
                service.handle_get_status(GetAcquisitionStatusQuery()).metadata_available
            )
            service.on_acquisition_state(
                Event(EventType.AcquisitionState, AcquisitionSnapshot(False, False))
            )
        return None

    executor.on_command = on_command
    notifications.clear()

    await service.handle_disconnect(DisconnectDataProviderCommand())

    assert calls[-1][0] is EventType.DisconnectDataProvider
    assert observed_during_disconnect == {
        "transition_owner": True,
        "owns_acquisition": True,
        "descriptor": None,
        "metadata_available": False,
    }
    status = service.handle_get_status(GetAcquisitionStatusQuery())
    assert status.connected is False
    assert status.streaming is False
    assert status.connection_id is None
    assert status.metadata_available is False
    assert service.cached_descriptor is None
    assert service.cached_descriptor_for(binding.to_dict()) is None
    assert notifications and notifications[-1].connected is False


@pytest.mark.asyncio
async def test_reset_clears_connection_and_metadata_while_isolating_listener_failures():
    service, _, _, binding, _, _, _ = _async_acquisition_harness()
    delivered = []

    def broken_listener():
        raise RuntimeError("listener failure")

    service.on_acquisition_state(
        Event(EventType.AcquisitionState, AcquisitionSnapshot(True, False, "conn-1"))
    )
    await service.get_descriptor(refresh=True)
    assert service.cached_descriptor_for(binding.to_dict()) is not None
    service.on_acquisition_state(
        Event(EventType.AcquisitionState, AcquisitionSnapshot(True, True, "conn-1"))
    )
    assert service.cached_descriptor_for(binding.to_dict()) is not None

    service.add_state_listener(broken_listener)
    service.add_state_listener(lambda: delivered.append(service.handle_get_status(GetAcquisitionStatusQuery())))

    service.reset()

    status = service.handle_get_status(GetAcquisitionStatusQuery())
    assert status.connected is False
    assert status.streaming is False
    assert status.connection_id is None
    assert status.metadata_available is False
    assert status.sample_rate is None
    assert status.channel_count is None
    assert status.metadata_provenance is None
    assert service.cached_descriptor is None
    assert service.cached_descriptor_for(binding.to_dict()) is None
    assert len(delivered) == 1
    assert delivered[0] == status


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "interruption",
    ["reconnect", "disconnect", "reset", "binding-change", "generation-change"],
)
async def test_stale_metadata_reply_never_restores_old_connection_async(interruption):
    import asyncio
    from dataclasses import replace
    from omnibci.application.configuration.errors import ProfileRevisionConflict

    service, executor, _, binding, _, response_a, _ = _async_acquisition_harness(connection_id="conn-A")
    current_binding = binding.to_dict()
    current_generation = "gen-1"
    service._generation_provider = lambda: current_generation
    service.set_metadata_binding(lambda: current_binding)
    service.on_acquisition_state(
        Event(EventType.AcquisitionState, AcquisitionSnapshot(True, False, "conn-A"))
    )

    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_request(event_type, payload=None, *, timeout_s=None):
        assert event_type is EventType.GetSourceMetadata
        entered.set()
        await release.wait()
        return CommandResult("meta-a", "GetSourceMetadata", True, data=deepcopy(response_a))

    executor.request = slow_request
    task = asyncio.create_task(service.get_metadata(refresh=True))
    await asyncio.wait_for(entered.wait(), timeout=2.0)

    if interruption == "reconnect":
        service.on_acquisition_state(
            Event(EventType.AcquisitionState, AcquisitionSnapshot(True, False, "conn-B"))
        )
    elif interruption == "disconnect":
        service.on_acquisition_state(
            Event(EventType.AcquisitionState, AcquisitionSnapshot(False, False))
        )
    elif interruption == "reset":
        service.reset()
    elif interruption == "binding-change":
        current_binding = replace(binding, parameters={"sample_rate": 500}).to_dict()
    elif interruption == "generation-change":
        current_generation = "gen-2"

    release.set()
    with pytest.raises(ProfileRevisionConflict):
        await asyncio.wait_for(task, timeout=2.0)

    status = service.handle_get_status(GetAcquisitionStatusQuery())
    assert service.cached_descriptor is None
    assert service.cached_descriptor_for(binding.to_dict()) is None
    assert status.metadata_available is False
    if interruption == "reconnect":
        assert status.connected is True
        assert status.connection_id == "conn-B"
    elif interruption in ("disconnect", "reset"):
        assert status.connected is False
        assert status.connection_id is None
    else:
        assert status.connected is True
        assert status.connection_id == "conn-A"


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["reconnect", "disconnect", "reset"])
async def test_stale_descriptor_reply_never_restores_old_connection_async(interruption):
    import asyncio
    from omnibci.application.configuration.errors import ProfileRevisionConflict

    service, executor, _, binding, _, response_a, _ = _async_acquisition_harness(connection_id="conn-A")
    service.on_acquisition_state(
        Event(EventType.AcquisitionState, AcquisitionSnapshot(True, False, "conn-A"))
    )

    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_request(event_type, payload=None, *, timeout_s=None):
        assert event_type is EventType.GetSourceMetadata
        entered.set()
        await release.wait()
        return CommandResult("meta-a", "GetSourceMetadata", True, data=deepcopy(response_a))

    executor.request = slow_request
    task = asyncio.create_task(service.get_descriptor(refresh=True))
    await asyncio.wait_for(entered.wait(), timeout=2.0)

    if interruption == "reconnect":
        service.on_acquisition_state(
            Event(EventType.AcquisitionState, AcquisitionSnapshot(True, False, "conn-B"))
        )
    elif interruption == "disconnect":
        service.on_acquisition_state(
            Event(EventType.AcquisitionState, AcquisitionSnapshot(False, False))
        )
    else:
        service.reset()

    release.set()
    with pytest.raises(ProfileRevisionConflict):
        await asyncio.wait_for(task, timeout=2.0)

    status = service.handle_get_status(GetAcquisitionStatusQuery())
    assert service.cached_descriptor is None
    assert service.cached_descriptor_for(binding.to_dict()) is None
    assert status.metadata_available is False
    if interruption == "reconnect":
        assert status.connected is True
        assert status.connection_id == "conn-B"
    else:
        assert status.connected is False
        assert status.connection_id is None


@pytest.mark.asyncio
async def test_metadata_publication_notifies_listeners_with_atomic_immutable_observation():
    from dataclasses import replace

    service, _, _, binding, metadata, _, _ = _async_acquisition_harness(connection_id="conn-1")
    nested_binding = replace(
        binding,
        parameters={"sample_rate": 250, "channel_count": 2, "tags": ["a", "b"]},
    )
    service.set_metadata_binding(lambda: nested_binding.to_dict())
    service.on_acquisition_state(
        Event(EventType.AcquisitionState, AcquisitionSnapshot(True, False, "conn-1"))
    )
    observed_in_listener = []

    def listener():
        observed_in_listener.append((
            service.handle_get_status(GetAcquisitionStatusQuery()),
            service.cached_descriptor_for(nested_binding.to_dict()),
        ))

    service.add_state_listener(listener)
    await service.get_descriptor(refresh=True)

    assert len(observed_in_listener) == 1
    status, descriptor = observed_in_listener[0]
    assert status.connected is True
    assert status.connection_id == "conn-1"
    assert status.metadata_available is True
    assert descriptor == deepcopy(metadata)

    observation = service.observe()
    with pytest.raises(TypeError):
        observation.raw_metadata["metadata"] = "mutated"
    with pytest.raises(TypeError):
        observation.raw_metadata["descriptor"]["channels"][0]["name"] = "mutated"
    with pytest.raises(TypeError):
        observation.descriptor_owner["parameters"]["sample_rate"] = 999
    assert isinstance(observation.descriptor_owner["parameters"]["tags"], tuple)
    assert service.cached_descriptor_for(nested_binding.to_dict()) == deepcopy(metadata)
    assert service.cached_descriptor_for(
        replace(nested_binding, parameters={"sample_rate": 250, "channel_count": 2, "tags": ["a", "c"]}).to_dict()
    ) is None


@pytest.mark.asyncio
async def test_same_generation_engine_owner_guard_rejects_stale_metadata_and_keeps_observe_unblocked():
    import asyncio
    from threading import Event as ThreadEvent, Thread
    from omnibci.application.configuration.errors import ProfileRevisionConflict
    from omnibci.application.services.engine_service import NeuroEngineService

    engine = NeuroEngineService(engine_factory=lambda _snap: MagicMock())
    engine._engine = MagicMock()
    engine._running = True
    engine._accepting_commands = True
    engine._engine_thread = MagicMock(is_alive=lambda: True)
    binding_a = {
        "slot": "acquisition.source",
        "kind": "acquisition",
        "selection": {"package_id": "test.source", "contribution_id": "default", "version": "1"},
        "parameters": {"sample_rate": 250, "channel_count": 2},
    }
    binding_b = {**binding_a, "parameters": {"sample_rate": 500, "channel_count": 2}}
    engine._applied_config = PreparedModuleConfig.from_snapshot({
        "CONFIG.generation": "gen-1",
        "CONFIG.engine_revision": "e" * 64,
        "CONFIG.module_revisions": {"acquisition": "a" * 64},
        "PLUGINS.bindings": [binding_a],
    })

    service, executor, _, _, _, response_a, _ = _async_acquisition_harness(connection_id="conn-A")
    service.set_metadata_binding(
        lambda: next(
            (item for item in (engine.applied_snapshot or {}).get("PLUGINS.bindings", ())
             if item.get("slot") == "acquisition.source"),
            None,
        ),
        owner_guard=engine.acquisition_owner_guard,
    )
    service.on_acquisition_state(
        Event(EventType.AcquisitionState, AcquisitionSnapshot(True, False, "conn-A"))
    )

    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_request(event_type, payload=None, *, timeout_s=None):
        assert event_type is EventType.GetSourceMetadata
        entered.set()
        await release.wait()
        return CommandResult("meta-a", "GetSourceMetadata", True, data=deepcopy(response_a))

    executor.request = slow_request
    task = asyncio.create_task(service.get_metadata(refresh=True))
    await asyncio.wait_for(entered.wait(), timeout=2.0)

    # Same generation, new acquisition binding acknowledged under engine._configuration_lock.
    with engine.admission.transition("acquisition"):
        engine.acknowledge_configuration(
            {
                "CONFIG.module_revisions": {"acquisition": "b" * 64},
                "PLUGINS.bindings": [binding_b],
            },
            modules=("acquisition",),
        )

    release.set()
    with pytest.raises(ProfileRevisionConflict):
        await asyncio.wait_for(task, timeout=2.0)
    assert service.cached_descriptor is None
    assert service.cached_descriptor_for(binding_a) is None
    assert service.cached_descriptor_for(binding_b) is None

    # Confirm engine._configuration_lock stays held across final owner validation and publication.
    pub_entered, release_pub = ThreadEvent(), ThreadEvent()
    lock_contended = []
    real_state_lock = service._state_lock

    class _PausingStateLock:
        def __init__(self):
            self.pause_next = False

        def __enter__(self):
            real_state_lock.__enter__()
            if self.pause_next:
                self.pause_next = False
                pub_entered.set()
                assert release_pub.wait(timeout=2.0)
            return self

        def __exit__(self, *args):
            return real_state_lock.__exit__(*args)

    pausing_lock = _PausingStateLock()
    service._state_lock = pausing_lock
    response_b = deepcopy(response_a)
    response_b["connection_id"] = "conn-B"
    response_b["descriptor"]["connection_id"] = "conn-B"
    service.on_acquisition_state(
        Event(EventType.AcquisitionState, AcquisitionSnapshot(True, False, "conn-B"))
    )

    async def reply_b(event_type, payload=None, *, timeout_s=None):
        pausing_lock.pause_next = True
        return CommandResult("meta-b", "GetSourceMetadata", True, data=deepcopy(response_b))

    executor.request = reply_b
    pub_errors = []

    def run_pub():
        try:
            asyncio.run(service.get_metadata(refresh=True))
        except BaseException as exc:
            pub_errors.append(exc)

    pub_thread = Thread(target=run_pub)
    pub_thread.start()
    try:
        assert pub_entered.wait(timeout=2.0)

        acquired = engine._configuration_lock.acquire(blocking=False)
        lock_contended.append(not acquired)
        if acquired:
            engine._configuration_lock.release()
        assert lock_contended == [True]
    finally:
        release_pub.set()
        pub_thread.join(timeout=2.0)
        service._state_lock = real_state_lock
    assert not pub_thread.is_alive()
    assert pub_errors == []
    assert service.cached_descriptor_for(binding_b) == deepcopy(response_b["descriptor"])

    # A slow binding provider must never block observe().
    provider_entered, release_provider = ThreadEvent(), ThreadEvent()
    slow_service, slow_exec, _, _, _, slow_resp, _ = _async_acquisition_harness(connection_id="conn-S")
    slow_exec.request = AsyncMock(
        return_value=CommandResult("meta-s", "GetSourceMetadata", True, data=deepcopy(slow_resp))
    )

    def blocking_provider():
        provider_entered.set()
        assert release_provider.wait(timeout=2.0)
        return deepcopy(binding_a)

    slow_service.set_metadata_binding(blocking_provider)
    worker = Thread(target=lambda: asyncio.run(slow_service.get_metadata(refresh=True)))
    worker.start()
    try:
        assert provider_entered.wait(timeout=2.0)
        obs_done = ThreadEvent()
        obs_thread = Thread(target=lambda: (slow_service.observe(), obs_done.set()))
        obs_thread.start()
        assert obs_done.wait(timeout=1.0), "observe() blocked behind metadata binding provider"
        obs_thread.join(timeout=1.0)
    finally:
        release_provider.set()
        worker.join(timeout=2.0)
        assert not worker.is_alive()


def test_status_from_observation_preserves_connected_source_identity_across_binding_change():
    binding_a = {
        "slot": "acquisition.source",
        "kind": "acquisition",
        "selection": {"package_id": "source.a", "contribution_id": "default", "version": "1.0.0"},
        "parameters": {},
    }
    binding_b = {
        "slot": "acquisition.source",
        "kind": "acquisition",
        "selection": {"package_id": "source.b", "contribution_id": "default", "version": "1.0.0"},
        "parameters": {},
    }
    current = [binding_a]
    service = AcquisitionAppService(MagicMock())
    service.set_metadata_binding(lambda: deepcopy(current[0]))

    # Disconnected status uses configured source fallback.
    disconnected_status = service.handle_get_status(GetAcquisitionStatusQuery())
    assert disconnected_status.connected is False
    assert disconnected_status.source == "source.a/default@1.0.0"

    # Connected observation captures source A even before metadata is queried.
    service.on_acquisition_state(
        Event(EventType.AcquisitionState, AcquisitionSnapshot(True, False, "conn-A"))
    )
    obs_a = service.observe()

    # Switch live configuration to source B and reconnect.
    current[0] = binding_b
    service.on_acquisition_state(
        Event(EventType.AcquisitionState, AcquisitionSnapshot(True, False, "conn-B"))
    )

    status_a = service.status_from_observation(obs_a)
    assert status_a.connected is True
    assert status_a.connection_id == "conn-A"
    assert status_a.source == "source.a/default@1.0.0"

    status_b = service.handle_get_status(GetAcquisitionStatusQuery())
    assert status_b.connected is True
    assert status_b.connection_id == "conn-B"
    assert status_b.source == "source.b/default@1.0.0"

    # After disconnect, status falls back to the currently configured source B.
    service.on_acquisition_state(
        Event(EventType.AcquisitionState, AcquisitionSnapshot(False, False))
    )
    assert service.handle_get_status(GetAcquisitionStatusQuery()).source == "source.b/default@1.0.0"
