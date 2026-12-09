"""Signal metadata fails early without changing sample ownership or snapshots."""
import numpy as np
import pytest

from omnibci.domain.ports.acquisition import SourceChunk
from omnibci.domain.signal import SignalChunk


def _valid_source_chunk() -> SourceChunk:
    return SourceChunk(samples=np.zeros((2, 3)), events=np.zeros(3, dtype=np.int64))


@pytest.mark.parametrize("field", ["timestamp", "sequence_id"])
@pytest.mark.parametrize("value", [True, np.bool_(False), -1, 0.0, 1.5, np.nan, np.inf, "1", np.array(1)])
def test_chunk_requires_nonnegative_integer_metadata(field, value):
    fields = {"timestamp": 0, "sequence_id": 0, "chunk": _valid_source_chunk()}
    fields[field] = value

    with pytest.raises(ValueError, match=field):
        SignalChunk(**fields)


def test_signal_chunk_requires_source_chunk():
    with pytest.raises(TypeError, match="SourceChunk"):
        SignalChunk(0, 0, np.zeros((2, 3)))


@pytest.mark.parametrize("dtype", [np.int16, np.uint32, np.float32, np.float64])
def test_chunk_keeps_borrowed_storage_and_views(dtype):
    backing = np.arange(8, dtype=dtype).reshape(2, 4)
    samples = backing[:, ::2]
    samples.flags.writeable = False
    events = np.array([0, 7], dtype=np.int64)
    events.flags.writeable = False

    chunk = SignalChunk(1_700_000_000_000_000_001, 0, SourceChunk(samples=samples, events=events))

    assert chunk.timestamp == 1_700_000_000_000_000_001
    assert chunk.samples is samples
    assert chunk.events is events
    assert np.shares_memory(chunk.data, backing)
    assert np.shares_memory(chunk.triggers, events)
    assert not chunk.samples.flags.writeable


def test_chunk_allows_nan_samples():
    samples = np.array([[np.nan, 1.0]])
    events = np.array([0, 7], dtype=np.int64)
    chunk = SignalChunk(0, 0, SourceChunk(samples=samples, events=events))

    assert np.isnan(chunk.data[0, 0])
    assert int(chunk.events[1]) == 7


def _layout():
    from omnibci.domain import signal_info

    return signal_info.SignalInfo(sample_rate=250, channels=(
        signal_info.ChannelDescriptor(channel_id="c3", index=0, name="C3"),
    ))


def test_layout_contains_only_rate_and_channels_without_legacy_matrix_rows():
    from dataclasses import fields, replace
    from omnibci.application.source_metadata import source_descriptor, source_fingerprint
    from omnibci.domain import signal_info
    from omnibci.domain.ports.acquisition import SourceObservation

    info = _layout()
    assert {field.name for field in fields(info)} == {"sample_rate", "channels"}
    assert info.signal_channel_count == 1
    assert not hasattr(info, "trigger_row_index")
    assert not hasattr(info, "output_row_count")
    assert signal_info.SignalInfo.from_dict(info.to_dict()) == info
    mapped = replace(info, channels=info.channels + (
        signal_info.ChannelDescriptor(channel_id="c4", index=1, name="C4"),
    ))
    assert mapped.signal_channel_count == 2

    desc_float = source_descriptor(
        SourceObservation(native_text="", signal_info=info, native_event="events", provenance="file-reported"),
        source_id="src", connection_id="conn-1",
    )
    desc_int = {**desc_float, "sample_rate": 250, "connection_id": "conn-2"}
    assert source_fingerprint(desc_float) == source_fingerprint(desc_int)


def test_channel_defaults_and_auto_indexing():
    from omnibci.domain import signal_info

    ch = signal_info.ChannelDescriptor("C3")
    assert ch.signal_type == "eeg" and ch.unit == "uV"
    assert ch.index is None and ch.channel_id is None
    with pytest.raises(ValueError, match="SignalInfo"):
        ch.to_dict()

    info = signal_info.SignalInfo(250, (signal_info.ChannelDescriptor("C3"), signal_info.ChannelDescriptor("C4")))
    assert [(c.index, c.channel_id, c.signal_type, c.unit) for c in info.channels] == [
        (0, "C3", "eeg", "uV"),
        (1, "C4", "eeg", "uV"),
    ]


@pytest.mark.parametrize("bad_channel", [
    {"name": "C3", "channel_id": "C3"},
    {"index": 0, "name": "C3"},
    {"index": None, "name": "C3", "channel_id": "C3"},
    {"index": True, "name": "C3", "channel_id": "C3"},
    {"index": "0", "name": "C3", "channel_id": "C3"},
    {"index": -1, "name": "C3", "channel_id": "C3"},
    {"index": 0, "name": "C3", "channel_id": None},
    {"index": 0, "name": "C3", "channel_id": ""},
    {"index": 0, "name": "C3", "channel_id": "   "},
    {"index": 0, "name": "C3", "channel_id": 0},
])
def test_channel_deserialization_rejects_missing_null_or_mistyped_identities(bad_channel):
    from omnibci.application.source_metadata import metadata_receipt, source_descriptor, source_fingerprint
    from omnibci.domain.ports.acquisition import SourceObservation
    from omnibci.domain.signal_info import ChannelDescriptor, SignalInfo

    valid = SignalInfo(250, (ChannelDescriptor("Oz"), ChannelDescriptor("O1")))
    valid_desc = source_descriptor(
        SourceObservation(native_text="", signal_info=valid, native_event="events", provenance="file-reported"),
        source_id="src", connection_id="conn-1",
    )
    round_tripped = SignalInfo.from_dict(valid.to_dict())
    assert round_tripped == valid
    rt_desc = source_descriptor(
        SourceObservation(native_text="", signal_info=round_tripped, native_event="events", provenance="file-reported"),
        source_id="src", connection_id="conn-1",
    )
    assert source_fingerprint(rt_desc) == source_fingerprint(valid_desc)

    with pytest.raises(ValueError):
        ChannelDescriptor.from_dict(bad_channel)
    with pytest.raises(ValueError):
        SignalInfo.from_dict({"sample_rate": 250, "channels": [bad_channel]})
    tampered = {**valid_desc, "channels": [bad_channel, valid_desc["channels"][1]]}
    with pytest.raises(ValueError, match="invalid acquisition descriptor"):
        metadata_receipt({
            "source_id": "src",
            "connection_id": "conn-1",
            "metadata": "",
            "descriptor": tampered,
            "descriptor_error": None,
        })


@pytest.mark.parametrize("field", ["source_id", "connection_id", "native_event", "provenance", "trigger_row_index"])
def test_layout_does_not_accept_host_or_derived_fields(field):
    from omnibci.domain import signal_info

    with pytest.raises(ValueError, match="Unknown"):
        signal_info.SignalInfo.from_dict({**_layout().to_dict(), field: "host-value"})


def test_observation_preserves_native_text_and_partial_layout_diagnostic():
    from omnibci.domain.ports import acquisition

    observation = acquisition.SourceObservation(
        native_text="  native\r\n", signal_info=None, native_event="annotations",
        provenance="file-reported", layout_error="Unsupported channel layout",
    )
    assert observation.native_text == "  native\r\n"
    assert observation.signal_info is None


@pytest.mark.parametrize("changes", [
    {"native_text": b"binary"}, {"signal_info": {}}, {"native_event": ""},
    {"provenance": "guessed"}, {"layout_error": "unexpected diagnostic"},
    {"signal_info": None}, {"signal_info": None, "layout_error": " "},
    {"signal_info": None, "layout_error": "x" * 4097},
])
def test_observation_rejects_inconsistent_or_invalid_values(changes):
    from omnibci.domain.ports import acquisition

    values = dict(native_text="native", signal_info=_layout(), native_event="final-row",
                  provenance="device-reported", layout_error=None)
    with pytest.raises(ValueError):
        acquisition.SourceObservation(**{**values, **changes})


def test_checkpoint_copies_nested_json_state():
    from omnibci.domain.ports import acquisition

    state = {"position": {"next_sample": 10}, "tags": ["file"]}
    checkpoint = acquisition.SourceCheckpoint(resource_id="file", resource_revision="rev", state=state)
    state["position"]["next_sample"] = 20
    state["tags"].append("changed")
    assert checkpoint.state == {"position": {"next_sample": 10}, "tags": ["file"]}


@pytest.mark.parametrize("changes", [
    {"resource_id": ""}, {"resource_revision": " "}, {"state": []},
    {"state": {"nan": float("nan")}}, {"state": {"bytes": b"data"}},
    {"state": {1: "non-string key"}}, {"state": {"tuple": (1, 2)}},
    {"state": {"large": "x" * 65537}},
])
def test_checkpoint_rejects_invalid_or_unbounded_state(changes):
    from omnibci.domain.ports import acquisition

    with pytest.raises(ValueError):
        acquisition.SourceCheckpoint(**{**dict(resource_id="file", resource_revision="rev", state={}), **changes})


def _boundary(**changes):
    from omnibci.domain.ports import algorithm

    return algorithm.EpochBoundary(**{"offset": 0, "kind": "start", "event_id": 7, **changes})


def test_start_and_end_have_only_position_kind_and_optional_start_event():
    start = _boundary()
    end = _boundary(kind="end", event_id=None)
    assert start.offset == end.offset == 0
    assert start.event_id == 7 and end.event_id is None
    assert set(start.__dataclass_fields__) == {"offset", "kind", "event_id"}


@pytest.mark.parametrize("changes", [
    {"offset": True}, {"offset": -1}, {"offset": 1.5}, {"kind": "unknown"},
    {"event_id": None}, {"event_id": 0}, {"event_id": -1}, {"event_id": 2**53},
    {"event_id": True}, {"event_id": 1.5}, {"kind": "end", "event_id": 7},
])
def test_invalid_boundary_values_fail(changes):
    with pytest.raises(ValueError):
        _boundary(**changes)


def test_signal_info_normalizes_float_sample_rate_and_microvolt_units():
    from omnibci.domain.signal_info import ChannelDescriptor, SignalInfo, fingerprint

    info_int = SignalInfo(250, (
        ChannelDescriptor("Oz", index=0, channel_id="oz", unit="\u00b5V"),
        ChannelDescriptor("Pz", index=1, channel_id="pz", unit="\u03bcV"),
        ChannelDescriptor("Cz", index=2, channel_id="cz", unit="mV"),
    ))
    info_float = SignalInfo(250.0, (
        ChannelDescriptor("Oz", index=0, channel_id="oz", unit="uV"),
        ChannelDescriptor("Pz", index=1, channel_id="pz", unit="uV"),
        ChannelDescriptor("Cz", index=2, channel_id="cz", unit="mV"),
    ))
    assert type(info_int.sample_rate) is float and info_int.sample_rate == 250.0
    assert [c.unit for c in info_int.channels] == ["uV", "uV", "mV"]
    assert info_int == info_float
    assert fingerprint(info_int.to_dict()) == fingerprint(SignalInfo.from_dict({"sample_rate": 250, "channels": info_int.to_dict()["channels"]}).to_dict())

    fractional = SignalInfo(1925.926, (ChannelDescriptor("Oz", index=0, channel_id="oz"),))
    assert fractional.sample_rate == pytest.approx(1925.926)
    assert SignalInfo.from_dict(fractional.to_dict()) == fractional

    for bad_rate in (True, False, 0, -250, float("nan"), float("inf"), float("-inf"), "250", 10**400):
        with pytest.raises(ValueError, match="sample_rate"):
            SignalInfo(bad_rate, (ChannelDescriptor("Oz", index=0, channel_id="oz"),))


@pytest.mark.parametrize("sample_dtype", [
    np.int8, np.int16, np.int32, np.int64,
    np.uint8, np.uint16, np.uint32, np.uint64,
    np.float16, np.float32, np.float64,
])
@pytest.mark.parametrize("event_dtype", [
    np.int8, np.int16, np.int32, np.int64,
    np.uint8, np.uint16, np.uint32, np.uint64,
])
def test_source_chunk_accepts_all_canonical_sample_and_event_dtypes(sample_dtype, event_dtype):
    from omnibci.sdk import SourceChunk

    samples = np.ones((2, 4), dtype=sample_dtype)
    events = np.array([0, 1, 0, 7], dtype=event_dtype)
    chunk = SourceChunk(samples=samples, events=events)
    assert chunk.samples.dtype == np.dtype(sample_dtype)
    assert chunk.events.dtype == np.dtype(event_dtype)


def test_source_chunk_supports_fortran_strided_nan_and_safe_max_events():
    import pickle
    from omnibci.sdk import SourceChunk

    base = np.asfortranarray(np.arange(24, dtype=np.float32).reshape(3, 8))
    base[0, 0] = np.nan
    strided = base[:, ::2]
    events = np.array([0, 16_777_217, 2**53 - 1, 0], dtype=np.uint64)
    chunk = SourceChunk(samples=strided, events=events)
    restored = pickle.loads(pickle.dumps(chunk))
    assert np.isnan(restored.samples[0, 0])
    assert int(restored.events[2]) == 2**53 - 1


@pytest.mark.parametrize("samples,events,exc", [
    ([[1.0]], np.array([0], dtype=np.int64), TypeError),
    (np.ones((1, 2)), [0, 1], TypeError),
    (np.ones((2,)), np.array([0, 1], dtype=np.int64), ValueError),
    (np.ones((0, 2)), np.array([0, 1], dtype=np.int64), ValueError),
    (np.ones((2, 0)), np.array([], dtype=np.int64), ValueError),
    (np.ones((2, 3)), np.array([0, 1], dtype=np.int64), ValueError),
    (np.ones((2, 2), dtype=bool), np.array([0, 1], dtype=np.int64), ValueError),
    (np.ones((2, 2), dtype=np.complex64), np.array([0, 1], dtype=np.int64), ValueError),
    (np.ones((2, 2), dtype=object), np.array([0, 1], dtype=np.int64), ValueError),
    (np.ones((2, 2)), np.array([False, True], dtype=bool), ValueError),
    (np.ones((2, 2)), np.array([0.0, 1.0], dtype=np.float64), ValueError),
    (np.ones((2, 2)), np.array([-1, 0], dtype=np.int64), ValueError),
    (np.ones((2, 2)), np.array([0, 2**53], dtype=np.int64), ValueError),
    (np.ones((2, 2)), np.array([0, 2**63], dtype=np.uint64), ValueError),
    (np.ma.array([[1.0, 2.0]], mask=[[False, True]]), np.array([0, 1], dtype=np.int64), TypeError),
    (np.ones((2, 2)), np.ma.array([0, 2**63], mask=[False, True], dtype=np.uint64), TypeError),
    (np.ones((2, 2)), np.ma.array([0, -1], mask=[False, True], dtype=np.int64), TypeError),
])
def test_source_chunk_rejects_invalid_shapes_dtypes_and_event_bounds(samples, events, exc):
    from omnibci.sdk import SourceChunk

    with pytest.raises(exc):
        SourceChunk(samples=samples, events=events)


def test_source_chunk_validates_underlying_ndarray_for_subclasses():
    from omnibci.sdk import SourceChunk

    class LyingEvents(np.ndarray):
        def min(self, *args, **kwargs):
            return 0

        def max(self, *args, **kwargs):
            return 0

    for bad_values, dtype in (([0, -1], np.int64), ([0, 2**63], np.uint64), ([0, 2**53], np.int64)):
        wrapped = np.array(bad_values, dtype=dtype).view(LyingEvents)
        with pytest.raises(ValueError):
            SourceChunk(samples=np.ones((1, 2)), events=wrapped)


def test_role_constructor_and_abstention_invariants(tmp_path):
    from omnibci.domain.ports.effector import ActionCommand
    from omnibci.sdk import Abstention, Decoder, Effector

    class _Eff(Effector):
        def execute(self, action_id, confidence=None): pass
        def quiesce(self): pass

    class _Dec(Decoder):
        def decode(self, window, is_final=False): return None

    info = _layout()
    eff = _Eff(parameters={"a": 1}, resource_root=tmp_path)
    dec = _Dec(input_signal=info, parameters={"a": 1}, resource_root=tmp_path)
    assert eff.parameters == {"a": 1} and eff.resource_root == tmp_path
    assert dec.input_signal == info
    with pytest.raises(TypeError):
        _Eff(parameters=[], resource_root=tmp_path)
    with pytest.raises(TypeError):
        _Eff(parameters={}, resource_root=str(tmp_path))
    with pytest.raises(TypeError):
        _Dec(input_signal=None, parameters={}, resource_root=tmp_path)

    assert Abstention().detail == ""
    assert Abstention("low snr").detail == "low snr"
    assert len(Abstention("x" * 256).detail) == 256
    with pytest.raises(ValueError):
        Abstention("x" * 257)
    for bad_detail in (None, 1, b"text"):
        with pytest.raises(TypeError):
            Abstention(bad_detail)

    cmd = ActionCommand(action_id="move_up", confidence=0.5)
    assert cmd.action_id == "move_up" and cmd.confidence == 0.5
    assert ActionCommand(action_id="stop").confidence is None
    with pytest.raises(ValueError):
        ActionCommand(action_id="BadAction")
    with pytest.raises(ValueError):
        ActionCommand(action_id="move_up", confidence=1.5)
