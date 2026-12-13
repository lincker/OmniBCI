"""Preview use cases preserve worker identity and separate diagnostic delivery."""
import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock

import pytest

from omnibci.application.acquisition_preview import PreviewSelection, limits
from omnibci.application.command_contracts import command_contract
from omnibci.application.commands.acquisition_commands import StopStreamCommand
from omnibci.application.events import CommandResult, StreamDrainReceipt
from omnibci.application.configuration.definitions import PreparedModuleConfig
from omnibci.application.configuration.errors import ProfileRevisionConflict
from omnibci.application.services.acquisition_service import AcquisitionAppService
from omnibci.application.services.command_result_service import CommandExecutionError, CommandRejectedError
from omnibci.shared.events import EventType


def snapshot(**changes):
    return {"capture_id": "capture", "generation": "generation", "acquisition_revision": "a" * 64, "engine_revision": "engine",
            "source_id": "source", "connection_id": "connection", "status": "finished", "reason": "chunk_limit",
            "selection": PreviewSelection().to_dict(), "observed": 32, "enqueued": 2, "dropped": 30,
            "oversized": 0, "enqueued_bytes": 256, "last_enqueued_sequence": 5, "limits": limits(),
            "stream_chunk_count": 40, "stream_sample_count": 5120, "last_sequence": 39, **changes}


@pytest.mark.parametrize(("enqueued", "tail"), [(1, None), (0, 0), (1, -1), (1, True)])
def test_invalid_preview_tail_receipts_are_rejected(enqueued, tail):
    receipt = snapshot(continuous=True, enqueued=enqueued, last_enqueued_sequence=tail)
    with pytest.raises(ValueError):
        command_contract(EventType.GetAcquisitionPreview).parse_result(receipt)


@pytest.fixture
def harness():
    executor = MagicMock()
    state = snapshot()
    executor.request = AsyncMock(side_effect=lambda event, payload: CommandResult("command", event.name, True, data=deepcopy(state)))
    cache = MagicMock(return_value={"available": True, "cache_errors": 0, "received": 1,
                                   "retained_bytes": 128, "chunks": []})
    generation = MagicMock(return_value="generation")
    service = AcquisitionAppService(executor, preview_provider=cache, generation_provider=generation)
    return service, executor, cache, generation, state


@pytest.mark.asyncio
@pytest.mark.parametrize("continuous", [False, True])
async def test_start_generates_capture_id_and_sends_pinned_selection(harness, continuous):
    service, executor, cache, _, state = harness
    def request(event, payload):
        state.update(capture_id=payload["capture_id"], status="capturing", reason=None)
        return CommandResult("start", event.name, True, data=deepcopy(state))
    executor.request.side_effect = request
    result = await service.start_preview(generation="generation", expected_revision="a" * 64,
                                         connection_id="connection", selection={"rows": [2, 0], "sample_count": 2},
                                         continuous=continuous)
    event, payload = executor.request.call_args.args
    assert event is EventType.StartAcquisitionPreview
    assert payload["capture_id"] and payload["capture_id"] == result["capture_id"]
    assert payload["generation"] == "generation" and payload["connection_id"] == "connection"
    assert payload["expected_revision"] == "a" * 64
    assert payload["selection"] == PreviewSelection(rows=(2, 0), sample_count=2).to_dict()
    assert payload["continuous"] is continuous
    cache.assert_called_once_with(result["capture_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("continuous", [1, "true", None])
async def test_invalid_continuous_flag_never_dispatches(harness, continuous):
    service, executor, _, _, _ = harness
    with pytest.raises(ValueError):
        await service.start_preview(generation="generation", expected_revision="a" * 64,
                                    connection_id="connection", continuous=continuous)
    executor.request.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", [
    {"rows": [0, 0]}, {"rows": [True]}, {"rows": [-1]}, {"rows": list(range(17))},
    {"rows": [], "include_trigger": False}, {"sample_count": 513}, {"chunk_count": 33},
    {"sample_start": -1}, {"rows": list(range(16)), "sample_count": 512}, {"unknown": 1},
])
async def test_invalid_selection_never_dispatches(harness, selection):
    service, executor, cache, _, _ = harness
    with pytest.raises(ValueError):
        await service.start_preview(generation="generation", expected_revision="a" * 64,
                                    connection_id="connection", selection=selection)
    executor.request.assert_not_called()
    cache.assert_not_called()


@pytest.mark.asyncio
async def test_worker_rejection_does_not_start_a_signal_stream(harness):
    service, executor, cache, _, _ = harness
    executor.request.side_effect = CommandRejectedError(CommandResult(
        "start", "StartAcquisitionPreview", False, message="Start the signal stream before capturing a preview"))
    with pytest.raises(CommandRejectedError):
        await service.start_preview(generation="generation", expected_revision="a" * 64, connection_id="connection")
    assert [call.args[0] for call in executor.request.call_args_list] == [EventType.StartAcquisitionPreview]
    cache.assert_not_called()


@pytest.mark.asyncio
async def test_read_does_not_query_metadata_or_hide_pending_delivery(harness):
    service, executor, _, _, _ = harness
    result = await service.get_preview(generation="generation")
    executor.request.assert_awaited_once_with(EventType.GetAcquisitionPreview, {"generation": "generation"})
    assert result["enqueued"] == 2 and result["received"] == 1
    assert "complete" not in result


@pytest.mark.asyncio
async def test_read_keeps_independent_counter_snapshots_and_capture_time_identity(harness):
    service, _, cache, _, state = harness
    from omnibci.application.events import AcquisitionSnapshot
    from omnibci.shared.events import Event as BusEvent

    state.update(status="capturing", connection_id="old-connection", acquisition_revision="b" * 64)
    cache.return_value["received"] = 3
    service.on_acquisition_state(BusEvent(EventType.AcquisitionState, AcquisitionSnapshot(True, True, "new-connection")))
    result = await service.get_preview(generation="generation", capture_id="capture")
    assert result["received"] == 3 and result["enqueued"] == 2
    assert result["connection_id"] == "old-connection" and result["acquisition_revision"] == "b" * 64


@pytest.mark.asyncio
async def test_stale_generation_is_rejected_before_dispatch(harness):
    service, executor, cache, _, _ = harness
    with pytest.raises(ProfileRevisionConflict):
        await service.get_preview(generation="old-generation")
    executor.request.assert_not_called()
    cache.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["worker", "cache"])
async def test_generation_change_during_read_is_rejected(harness, stage):
    service, _, _, generation, _ = harness
    generation.side_effect = ["generation", "new-generation"] if stage == "worker" else ["generation", "generation", "new-generation"]
    with pytest.raises(ProfileRevisionConflict):
        await service.get_preview(generation="generation")


@pytest.mark.asyncio
async def test_worker_capture_mismatch_never_reads_cache(harness):
    service, _, cache, _, _ = harness
    with pytest.raises(ProfileRevisionConflict):
        await service.get_preview(generation="generation", capture_id="old-capture")
    cache.assert_not_called()


@pytest.mark.asyncio
async def test_missing_chunk_is_a_lookup_error(harness):
    service, _, cache, _, _ = harness
    cache.return_value["chunk"] = None
    with pytest.raises(LookupError):
        await service.get_preview_chunk(5, generation="generation", capture_id="capture")
    cache.assert_called_once_with("capture", 5)


@pytest.mark.asyncio
async def test_detail_preserves_selected_values_and_pinned_descriptor(harness):
    service, _, cache, _, state = harness
    detail = {key: state[key] for key in ("capture_id", "generation", "acquisition_revision", "engine_revision", "source_id", "connection_id")}
    detail.update(sequence_id=5, timestamp_ns="1780000000000000001", original_shape=[3, 4], dtype="float64",
                  row_indices=[1, 2], sample_start=1, sample_count=3, trigger_row_index=2,
                  values=[[1.5, "NaN", "Infinity"], ["9007199254740993", "-Infinity", True]], descriptor=None)
    cache.return_value["chunk"] = detail
    result = await service.get_preview_chunk(5, generation="generation", capture_id="capture")
    assert result == detail
    result["values"][0][0] = 0
    assert detail["values"][0][0] == 1.5


@pytest.mark.asyncio
async def test_cache_cannot_return_a_chunk_from_another_capture(harness):
    service, _, cache, _, _ = harness
    cache.return_value["chunk"] = {"capture_id": "other", "generation": "generation"}
    with pytest.raises(ProfileRevisionConflict):
        await service.get_preview_chunk(5, generation="generation", capture_id="capture")


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", [False, True])
@pytest.mark.parametrize("action", ["start", "stop"])
async def test_inflight_preview_read_does_not_reject_source_controls(harness, engine_service, detail, action):
    service, executor, cache, _, state = harness
    from omnibci.application.services.acquisition_service import AcquisitionObservation
    from omnibci.domain.signal_info import ChannelDescriptor, SignalInfo

    service._admission = engine_service.admission
    service._observation = AcquisitionObservation(
        connected=True,
        connection_id="connection",
        source_id="source",
        descriptor=SignalInfo(
            sample_rate=250,
            channels=(ChannelDescriptor("C3", index=0, channel_id="channel-0"),),
        ),
        raw_metadata={"source_id": "source", "descriptor": {"provenance": "protocol-defined"}},
    )
    engine_service._acquisition = service
    engine_service._running = engine_service._accepting_commands = True
    engine_service._engine_thread = MagicMock()
    engine_service._engine_thread.is_alive.return_value = True
    engine_service._applied_config = PreparedModuleConfig.from_snapshot({
        "CONFIG.generation": "generation", "CONFIG.module_revisions": {"acquisition": "a" * 64},
    })
    cache.return_value["chunk"] = {**state, "sequence_id": 5}
    entered, released = asyncio.Event(), asyncio.Event()
    events = []

    async def request(event, payload=None, **kwargs):
        events.append(event)
        if event is EventType.GetAcquisitionPreview:
            entered.set()
            await asyncio.wait_for(released.wait(), 5)
            data = deepcopy(state)
        else:
            data = StreamDrainReceipt(None, None, -1, 0, False).to_dict()
        return CommandResult("command", event.name, True, data=data)

    executor.request.side_effect = request
    preview = asyncio.create_task(
        service.get_preview_chunk(5, generation="generation", capture_id="capture")
        if detail
        else service.get_preview(generation="generation")
    )
    control = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        control = asyncio.create_task(
            engine_service.start_reading(expected_revision="a" * 64, generation="generation", connection_id="connection")
            if action == "start" else service.handle_stop_stream(StopStreamCommand())
        )
        await asyncio.sleep(0)
        assert not control.done(), "Source controls should wait for the bounded read, not reject it"
        assert events == [EventType.GetAcquisitionPreview]
    finally:
        released.set()
        await asyncio.wait_for(preview, 2)
        if control is not None:
            await asyncio.wait_for(control, 2)
    assert events == [EventType.GetAcquisitionPreview,
                      EventType.StartStream if action == "start" else EventType.StopAndDrain]


@pytest.mark.asyncio
@pytest.mark.parametrize("detail", [False, True])
async def test_preview_read_reports_worker_exit_without_returning_cached_data(harness, detail):
    service, executor, cache, _, _ = harness
    executor.request.side_effect = CommandExecutionError(CommandResult(
        "command", "GetAcquisitionPreview", False,
        message="Module stopped before confirming command execution", error_code="MODULE_STOPPED",
    ))
    with pytest.raises(CommandExecutionError, match="Module stopped"):
        if detail:
            await service.get_preview_chunk(5, generation="generation", capture_id="capture")
        else:
            await service.get_preview(generation="generation")
    cache.assert_not_called()


def test_defaults_round_trip_as_json():
    import json

    selection = PreviewSelection.from_value({})
    assert selection == PreviewSelection()
    assert selection.to_dict() == {
        "rows": [0], "sample_start": 0, "sample_count": 128,
        "include_trigger": True, "chunk_count": 32,
    }
    assert PreviewSelection.from_value(json.loads(json.dumps(selection.to_dict()))) == selection


def test_rows_preserve_order_and_do_not_share_mutable_input_or_output():
    value = {
        "rows": [9, 2, 1000], "sample_start": 2048, "sample_count": 3,
        "include_trigger": False, "chunk_count": 2,
    }
    selection = PreviewSelection.from_value(value)
    value["rows"].append(4)
    exported = selection.to_dict()
    exported["rows"].reverse()
    assert selection.rows == (9, 2, 1000)
    assert selection.sample_start == 2048
    assert selection.sample_count == 3
    assert selection.include_trigger is False
    assert selection.chunk_count == 2


@pytest.mark.parametrize("value", [None, [], (), "", 1, True])
def test_selection_requires_an_object(value):
    with pytest.raises(ValueError):
        PreviewSelection.from_value(value)


@pytest.mark.parametrize("value", [
    {"unknown": 1}, {"rows": None}, {"rows": "0"}, {"rows": (0,)},
    {"rows": [0, 0]}, {"rows": [-1]}, {"rows": [True]}, {"rows": [1.0]},
    {"rows": ["1"]}, {"rows": [[]]}, {"rows": list(range(17))},
    {"rows": [], "include_trigger": False},
    {"sample_start": -1}, {"sample_start": False}, {"sample_start": 0.0},
    {"sample_start": "0"}, {"sample_start": None},
    {"sample_count": 0}, {"sample_count": 513}, {"sample_count": True},
    {"sample_count": 1.0}, {"sample_count": "1"}, {"sample_count": None},
    {"include_trigger": 0}, {"include_trigger": 1}, {"include_trigger": "true"},
    {"include_trigger": None},
    {"chunk_count": 0}, {"chunk_count": 33}, {"chunk_count": True},
    {"chunk_count": 1.0}, {"chunk_count": "1"}, {"chunk_count": None},
    {"rows": list(range(16)), "sample_count": 512, "include_trigger": True},
])
def test_invalid_fields_are_rejected_without_coercion(value):
    with pytest.raises(ValueError):
        PreviewSelection.from_value(value)


@pytest.mark.parametrize("value", [
    {"rows": list(range(16)), "sample_count": 512, "include_trigger": False},
    {"rows": list(range(15)), "sample_count": 512, "include_trigger": True},
    {"rows": [], "sample_count": 512, "include_trigger": True, "chunk_count": 1},
])
def test_value_budget_includes_the_trigger_and_accepts_exact_boundaries(value):
    selection = PreviewSelection.from_value(value)
    assert selection.to_dict() == {**PreviewSelection().to_dict(), **value}


@pytest.mark.parametrize("fields", [
    {"rows": [0]}, {"rows": (0, 0)}, {"rows": (False,)},
    {"rows": (), "include_trigger": False}, {"sample_count": 0},
    {"chunk_count": 33}, {"include_trigger": 1},
])
def test_direct_construction_enforces_the_same_constraints(fields):
    with pytest.raises(ValueError):
        PreviewSelection(**fields)


def test_limits_are_json_values_and_do_not_share_mutable_state():
    import json

    expected = {
        "max_chunks": 32, "max_rows": 16, "max_samples": 512, "max_values": 8192,
        "max_frame_bytes": 128 * 1024, "max_cache_bytes": 4 * 1024 * 1024,
        "preview_queue_size": 8, "capture_timeout_seconds": 10.0,
    }
    actual = limits()
    assert json.loads(json.dumps(actual)) == expected
    actual["max_chunks"] = 0
    assert limits() == expected
