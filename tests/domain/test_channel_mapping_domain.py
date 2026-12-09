"""Channel mapping only selects, orders, renames, and declares unknown types."""
from dataclasses import FrozenInstanceError, replace
import json
import pickle

import numpy as np
import pytest

from omnibci.domain.signal_info import SignalInfo, ChannelDescriptor
from omnibci.domain.channel_mapping import (
    ChannelBinding,
    ProcessingInput,
    ResolvedSignalPlan,
    compile_processing_plan,
)
from omnibci.domain.decoder_input import DecoderChannelRequirements
from omnibci.domain.ports.acquisition import SourceChunk
from omnibci.domain.signal import SignalChunk


def source(names=("C3", "C4", "AUX"), **overrides):
    values = dict(
        sample_rate=500,
        channels=tuple(
            ChannelDescriptor(name, signal_type="unknown", unit="uV", index=i, channel_id=f"id-{name}")
            for i, name in enumerate(names)
        ),
    )
    values.update(overrides)
    return SignalInfo(**values)


def test_mapping_preserves_values_trigger_dtype_and_source_metadata():
    observed = source()
    mapping = ProcessingInput(outputs=(ChannelBinding("Right", "id-C4", "eeg"),
                                       ChannelBinding("Left", "id-C3", "eeg")))
    plan = compile_processing_plan(observed, mapping, "revision")
    samples = np.array([[1, 2, 3], [4, 5, 6], [20, 30, 40]], dtype=np.int16)
    events = np.array([0, 7, 0], dtype=np.int64)
    before = samples.copy()
    chunk = SignalChunk(123, 17, SourceChunk(samples=samples, events=events))
    result = plan.apply(chunk)
    assert plan.source_indices == (1, 0)
    assert [c.name for c in plan.output_channels] == ["Right", "Left"]
    assert [c.signal_type for c in plan.output_channels] == ["eeg", "eeg"]
    assert [c.signal_type for c in observed.channels] == ["unknown"] * 3
    assert all(c.unit == "uV" for c in plan.output_channels)
    np.testing.assert_array_equal(result.samples, before[[1, 0], :])
    np.testing.assert_array_equal(result.events, events)
    np.testing.assert_array_equal(samples, before)
    assert result.samples.dtype == samples.dtype
    assert (result.timestamp, result.sequence_id) == (123, 17)
    assert not np.shares_memory(result.samples, samples)
    assert not plan.is_identity
    DecoderChannelRequirements(signal_type="eeg", min_count=2).validate_channels(plan.output_channels)


def test_mapping_tracks_channel_ids_after_source_reordering():
    mapping = ProcessingInput(outputs=(ChannelBinding("Right", "id-C4"), ChannelBinding("Left", "id-C3")))
    first = compile_processing_plan(source(), mapping)
    second = compile_processing_plan(source(("C4", "AUX", "C3")), mapping)
    assert first.source_indices == (1, 0)
    assert second.source_indices == (0, 2)
    assert first.output_channels == second.output_channels
    with pytest.raises(ValueError, match="C4"):
        compile_processing_plan(source(("C3",)), mapping)


def test_manual_rows_resolve_custom_channel_ids_and_preserve_the_event_row():
    mapping = ProcessingInput.from_dict({"schema_version": 2, "outputs": [
        {"name": "Right", "source_channel_index": 1, "signal_type": "eeg"},
        {"name": "Left", "source_channel_index": 0, "signal_type": "eeg"},
    ]})
    observed = source()
    plan = compile_processing_plan(observed, mapping)
    assert plan.source_indices == (1, 0)
    assert [channel.channel_id for channel in plan.output_channels] == ["id-C4", "id-C3"]
    assert [channel.name for channel in plan.output_channels] == ["Right", "Left"]
    samples = np.array([[1, 2, 3], [4, 5, 6], [20, 30, 40]])
    events = np.array([0, 7, 255], dtype=np.int64)
    chunk = plan.apply(SignalChunk(123, 17, SourceChunk(samples=samples, events=events)))
    np.testing.assert_array_equal(chunk.samples, samples[[1, 0], :])
    np.testing.assert_array_equal(chunk.events, events)
    assert ResolvedSignalPlan.from_dict(plan.to_dict()) == plan
    assert ProcessingInput.from_dict(mapping.to_dict()) == mapping
    assert all("source_channel_id" not in row for row in mapping.to_dict()["outputs"])


@pytest.mark.parametrize("index", [3, 4, 100])
def test_manual_rows_reject_the_event_row_and_missing_rows(index):
    mapping = ProcessingInput(outputs=(ChannelBinding("Manual", source_channel_index=index),))
    with pytest.raises(ValueError, match="missing or is the trigger row"):
        compile_processing_plan(source(), mapping)


def test_manual_rows_validate_types_and_duplicates_against_live_channels():
    observed = source()
    observed = replace(observed, channels=(*observed.channels[:2], replace(observed.channels[2], signal_type="eog")))
    with pytest.raises(ValueError, match="conflicts.*id-AUX"):
        compile_processing_plan(observed, ProcessingInput(outputs=(
            ChannelBinding("Eye", signal_type="eeg", source_channel_index=2),
        )))
    with pytest.raises(ValueError, match="Source indices must be unique"):
        compile_processing_plan(observed, ProcessingInput(outputs=(
            ChannelBinding("First", "id-C3"), ChannelBinding("Repeated", source_channel_index=0),
        )))
    with pytest.raises(ValueError, match="cannot be mapped more than once"):
        ProcessingInput(outputs=(ChannelBinding("First", source_channel_index=0),
                                 ChannelBinding("Repeated", source_channel_index=0)))


@pytest.mark.parametrize("reference", [
    {}, {"source_channel_id": None}, {"source_channel_index": None},
    {"source_channel_id": "id-C3", "source_channel_index": 0},
    {"source_channel_index": -1}, {"source_channel_index": True},
    {"source_channel_index": 1.0}, {"source_channel_index": "1"},
])
def test_manual_rows_require_exactly_one_valid_source_reference(reference):
    with pytest.raises(ValueError):
        ChannelBinding.from_dict({"name": "Input", **reference})


@pytest.mark.parametrize("channel_ids, requires_data_mapping", [
    ((), False),
    (("id-C3", "id-C4", "id-AUX"), False),
    (("id-C4", "id-C3", "id-AUX"), True),
    (("id-C3", "id-C4"), True),
])
def test_data_mapping_requirement_depends_only_on_complete_physical_order(channel_ids, requires_data_mapping):
    mapping = ProcessingInput(outputs=tuple(
        ChannelBinding(f"Input {index}", channel_id, "eeg")
        for index, channel_id in enumerate(channel_ids)
    ))
    plan = compile_processing_plan(source(), mapping, "revision")
    assert plan.requires_data_mapping is requires_data_mapping
    assert plan.is_identity is (not channel_ids)
    restored = ResolvedSignalPlan.from_dict(json.loads(json.dumps(plan.to_dict())))
    assert restored.requires_data_mapping is requires_data_mapping
    assert restored.fingerprint == plan.fingerprint
    assert replace(plan, acquisition_revision="new-revision").requires_data_mapping is requires_data_mapping
    with pytest.raises(FrozenInstanceError):
        plan.requires_data_mapping = not requires_data_mapping


@pytest.mark.parametrize("dtype", [np.float32, np.float64])
def test_identity_preserves_nan_infinity_and_large_event_codes(dtype):
    observed = source(("C3",))
    plan = compile_processing_plan(observed, ProcessingInput())
    samples = np.array([[np.nan, np.inf, -0.0]], dtype=dtype)
    events = np.array([0, 16_777_217, 2**53 - 1], dtype=np.int64)
    mapped = plan.apply(SignalChunk(1, 2, SourceChunk(samples=samples, events=events)))
    assert plan.is_identity
    assert plan.output_channels == observed.channels
    assert mapped.samples.dtype == dtype
    assert mapped.samples.tobytes() == samples.tobytes()
    np.testing.assert_array_equal(mapped.events, events)


def test_type_declaration_fills_unknown_without_overriding_reported_type():
    observed = source(("C3", "AUX"))
    observed = replace(observed, channels=(observed.channels[0], replace(observed.channels[1], signal_type="eog")))
    plan = compile_processing_plan(observed, ProcessingInput(outputs=(ChannelBinding("Eye", "id-AUX", "eog"),)))
    assert plan.output_channels[0].signal_type == "eog"
    assert plan.source == observed
    with pytest.raises(ValueError, match="conflicts.*AUX"):
        compile_processing_plan(observed, ProcessingInput(outputs=(ChannelBinding("Eye", "id-AUX", "eeg"),)))
    with pytest.raises(ValueError, match="incompatible channels"):
        DecoderChannelRequirements(signal_type="eeg").validate_channels(plan.output_channels)


@pytest.mark.parametrize("signal_type", ["trigger", "stim", "ground"])
def test_non_signal_rows_cannot_be_mapped_or_disguised(signal_type):
    observed = source(("event",))
    observed = replace(observed, channels=(replace(observed.channels[0], signal_type=signal_type),))
    for mapping in (ProcessingInput(), ProcessingInput(outputs=(ChannelBinding("EEG", "id-event", "eeg"),)),
                    ProcessingInput(outputs=(ChannelBinding("EEG", signal_type="eeg", source_channel_index=0),))):
        with pytest.raises(ValueError, match="cannot be mapped"):
            compile_processing_plan(observed, mapping)


@pytest.mark.parametrize("value", [
    {"schema_version": 1}, {"schema_version": True}, {"schema_version": 3},
    {"outputs": ["C3"]}, {"outputs": "C3"}, {"outputs": None},
    {"outputs": [{"name": "C3"}]}, {"outputs": [{"source_channel_id": "id-C3"}]},
    {"outputs": [{"source_channel_id": "id-C3", "name": " "}]},
    {"outputs": [{"source_channel_id": "id-C3", "name": "C3", "signal_type": "unknown"}]},
    {"outputs": [{"source_channel_id": "id-C3", "name": "C3", "signal_type": "stim"}]},
    {"outputs": [{"source_channel_id": "id-C3", "name": "C3", "signal_type": []}]},
    {"outputs": [{"source_channel_id": "id-C3", "name": "C3", "unit": "V"}]},
    {"outputs": [{"source_channel_id": "id-C3", "name": "Left"}, {"source_channel_id": "id-C3", "name": "Right"}]},
    {"outputs": [{"source_channel_id": "id-C3", "name": "EEG"}, {"source_channel_id": "id-C4", "name": "EEG"}]},
])
def test_processing_input_rejects_invalid_bindings(value):
    with pytest.raises(ValueError):
        ProcessingInput.from_dict(value)


def test_mapping_and_plan_round_trip_and_freeze():
    mapping = ProcessingInput.from_dict({"schema_version": 2, "outputs": [
        {"name": "Left", "source_channel_id": "id-C3", "signal_type": "eeg"},
    ]})
    assert ProcessingInput.from_dict(mapping.to_dict()) == mapping
    with pytest.raises(FrozenInstanceError):
        mapping.outputs = ()
    plan = compile_processing_plan(source(), mapping, "revision")
    assert ResolvedSignalPlan.from_dict(json.loads(json.dumps(plan.to_dict()))) == plan
    assert pickle.loads(pickle.dumps(plan)) == plan
    assert SignalInfo.from_dict(json.loads(json.dumps(plan.source.to_dict()))) == plan.source


@pytest.mark.parametrize("field,value", [
    ("source_indices", [1]), ("coefficients", [[1, 0, 0]]), ("setup", {}),
    ("requires_data_mapping", False),
    ("output_channels", [{"index": 0, "name": "Wrong", "signal_type": "eeg"}]),
])
def test_plan_deserialization_rejects_tampering_without_fingerprint(field, value):
    plan = compile_processing_plan(source(), ProcessingInput(outputs=(ChannelBinding("Left", "id-C3", "eeg"),)))
    payload = plan.to_dict(include_fingerprint=False)
    payload[field] = value
    with pytest.raises(ValueError):
        ResolvedSignalPlan.from_dict(payload)


def test_fingerprints_bind_semantics_without_connection_or_runtime_revision():
    observed = source()
    mapping = ProcessingInput(outputs=(ChannelBinding("Left", "id-C3", "eeg"),))
    plan = compile_processing_plan(observed, mapping, "revision")
    reconnected = compile_processing_plan(observed, mapping, "new-revision")
    assert plan.fingerprint == reconnected.fingerprint
    assert plan.fingerprint != compile_processing_plan(observed, ProcessingInput()).fingerprint
    changed = plan.to_dict()
    changed["fingerprint"] = "wrong"
    with pytest.raises(ValueError, match="fingerprint"):
        ResolvedSignalPlan.from_dict(changed)


def test_invalid_source_dimensions_are_rejected():
    observed = source()
    for key, value in (("sample_rate", True), ("sample_rate", 0), ("trigger_row_index", 2),
                       ("output_row_count", 3), ("signal_channel_count", 4)):
        data = observed.to_dict()
        data[key] = value
        with pytest.raises(ValueError):
            SignalInfo.from_dict(data)


def test_generated_names_stay_marked_until_renamed():
    observed = source(("CH1",))
    observed = replace(observed, channels=(replace(observed.channels[0], name_provenance="generated"),))
    same = compile_processing_plan(observed, ProcessingInput(outputs=(ChannelBinding("CH1", "id-CH1"),)))
    renamed = compile_processing_plan(observed, ProcessingInput(outputs=(ChannelBinding("Left", "id-CH1"),)))
    assert same.output_channels[0].name_provenance == "generated"
    assert renamed.output_channels[0].name_provenance is None


def test_channel_ids_identify_duplicate_or_changed_display_names():
    observed = source(channels=(ChannelDescriptor("EEG", signal_type="unknown", index=0, channel_id="left"),
                                ChannelDescriptor("EEG", signal_type="unknown", index=1, channel_id="right")))
    assert compile_processing_plan(observed, ProcessingInput()).is_identity
    mapping = ProcessingInput(outputs=(ChannelBinding("Right", "right"),))
    plan = compile_processing_plan(observed, mapping)
    renamed = replace(observed, channels=(observed.channels[0], replace(observed.channels[1], name="Updated")))
    assert compile_processing_plan(renamed, mapping).source_indices == plan.source_indices == (1,)
    assert SignalInfo.from_dict(observed.to_dict()) == observed
    with pytest.raises(ValueError, match="IDs must be unique"):
        replace(observed, channels=(observed.channels[0], replace(observed.channels[1], channel_id="left")))


def test_explicit_channel_ids_are_immutable():
    channel = ChannelDescriptor("C3", index=3, channel_id="channel-3")
    assert channel.channel_id == "channel-3"
    with pytest.raises(FrozenInstanceError):
        channel.channel_id = "changed"


def test_canonical_channel_types_allow_matching_declarations():
    observed = source(channels=(ChannelDescriptor("C3", signal_type=" EEG ", index=0, channel_id="channel-0"),))
    plan = compile_processing_plan(observed, ProcessingInput(outputs=(ChannelBinding("Left", "channel-0", "eeg"),)))
    assert observed.channels[0].signal_type == plan.output_channels[0].signal_type == "eeg"


def _req_channels(*names, signal_type="eeg"):
    return tuple(
        ChannelDescriptor(index=index, name=name, signal_type=signal_type, unit="uV", channel_id=f"channel-{index}")
        for index, name in enumerate(names)
    )


def test_requirements_normalize_names_preserve_default_order_and_round_trip():
    from dataclasses import asdict

    requirements = DecoderChannelRequirements.from_dict({
        "description": " Occipital input ", "signal_type": " eeg ", "min_count": 2,
        "required_names": [" Oz "], "default_names": [" O2 ", "Oz", "O1"],
    })
    assert requirements.default_names == ("O2", "Oz", "O1")
    assert requirements.required_names == ("Oz",)
    assert requirements.description == "Occipital input"
    assert requirements.signal_type == "eeg"
    assert DecoderChannelRequirements.from_dict(asdict(requirements)) == requirements
    with pytest.raises(FrozenInstanceError):
        requirements.min_count = 3


@pytest.mark.parametrize("value", [
    [], {"unknown": 1}, {"description": 1}, {"description": " "}, {"signal_type": []},
    {"signal_type": ""}, {"min_count": True}, {"min_count": 0}, {"min_count": 1.5},
    {"min_count": "2"}, {"required_names": "Oz"}, {"default_names": "Oz"},
    {"required_names": ["Oz", " Oz "]}, {"default_names": ["Oz", "Oz"]},
    {"required_names": [""]}, {"default_names": [1]}, {"required_names": None},
    {"min_count": 2, "default_names": ["Oz"]},
    {"required_names": ["Oz"], "default_names": ["O1", "O2"]},
])
def test_invalid_requirements_are_rejected(value):
    with pytest.raises(ValueError):
        DecoderChannelRequirements.from_dict(value)


def test_required_names_are_a_subset_and_do_not_prescribe_order():
    requirements = DecoderChannelRequirements(signal_type="eeg", min_count=2, required_names=("Oz", "O1"))
    requirements.validate_channels(_req_channels("O2", "O1", "Oz"))
    requirements.validate_channels(_req_channels("Oz", "O1"))
    with pytest.raises(ValueError, match="missing required channels: Oz"):
        requirements.validate_channels(_req_channels("O2", "O1"))
    with pytest.raises(ValueError, match="at least 2"):
        requirements.validate_channels(_req_channels("Oz"))
    with pytest.raises(ValueError, match="incompatible channels: Oz, O1"):
        requirements.validate_channels(_req_channels("Oz", "O1", signal_type="eog"))


def test_defaults_are_suggestions_and_empty_defaults_allow_required_names():
    DecoderChannelRequirements(default_names=("O1", "O2")).validate_channels(_req_channels("Oz"))
    requirements = DecoderChannelRequirements(required_names=("Oz",))
    assert requirements.default_names == ()
    requirements.validate_channels(_req_channels("Oz"))


def test_unselected_channels_and_trigger_do_not_satisfy_output_requirements():
    observed = SignalInfo(sample_rate=250, channels=_req_channels("O1", "Oz", "M1"))
    plan = compile_processing_plan(observed, ProcessingInput(outputs=(ChannelBinding("O1", "channel-0"),)))
    with pytest.raises(ValueError, match="at least 2"):
        DecoderChannelRequirements(min_count=2).validate_channels(plan.output_channels)
    with pytest.raises(ValueError, match="missing required channels: Oz"):
        DecoderChannelRequirements(required_names=("Oz",)).validate_channels(plan.output_channels)


def test_default_channel_identity_follows_reordered_names_and_rejects_positional_pretenders():
    import importlib.util
    from pathlib import Path

    starter_file = Path(__file__).resolve().parents[2] / "examples" / "decoder_plugin" / "decoder.py"
    spec = importlib.util.spec_from_file_location("starter_decoder_probe", starter_file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    OzPolarityDemo = module.OzPolarityDemo

    # 1. Unique named channels default channel_id to their electrode name.
    first_source = SignalInfo(250, (ChannelDescriptor("Oz"), ChannelDescriptor("O1")))
    assert [c.channel_id for c in first_source.channels] == ["Oz", "O1"]
    saved_mapping = ProcessingInput(outputs=(
        ChannelBinding("Oz", first_source.channels[0].channel_id),
    ))
    assert saved_mapping.outputs[0].source_channel_id == "Oz"

    # Replaying the saved mapping against reordered [O1, Oz] still selects Oz samples (target 1).
    reordered_source = SignalInfo(250, (ChannelDescriptor("O1"), ChannelDescriptor("Oz")))
    plan = compile_processing_plan(reordered_source, saved_mapping)
    assert plan.source_indices == (1,)
    raw_chunk = SignalChunk(0, 0, SourceChunk(
        samples=np.vstack([-5.0 * np.ones((1, 250)), 5.0 * np.ones((1, 250))]),
        events=np.zeros(250, dtype=np.int64),
    ))
    mapped_chunk = plan.apply(raw_chunk)
    mapped_input = SignalInfo(reordered_source.sample_rate, plan.output_channels)
    decoder = OzPolarityDemo(input_signal=mapped_input, parameters={"window_duration": 1.0})
    assert decoder.decode(mapped_chunk.samples, is_final=False).target_id == 1

    # Missing saved channel stops preparation rather than selecting row 0.
    missing_source = SignalInfo(250, (ChannelDescriptor("O1"), ChannelDescriptor("O2")))
    with pytest.raises(ValueError, match="Missing acquisition channel: Oz"):
        compile_processing_plan(missing_source, saved_mapping)

    # 2. Generated names and duplicate names without explicit IDs require row-index mode.
    generated_source = SignalInfo(250, (
        ChannelDescriptor("CH1", name_provenance="generated"),
        ChannelDescriptor("CH2", name_provenance="generated"),
    ))
    duplicate_source = SignalInfo(250, (
        ChannelDescriptor("EEG"),
        ChannelDescriptor("EEG"),
    ))
    for positional_source in (generated_source, duplicate_source):
        assert compile_processing_plan(positional_source, ProcessingInput()).is_identity
        with pytest.raises(ValueError, match="no stable channel_id"):
            compile_processing_plan(positional_source, ProcessingInput(outputs=(
                ChannelBinding("Selected", "channel-0"),
            )))
        row_plan = compile_processing_plan(positional_source, ProcessingInput(outputs=(
            ChannelBinding("Selected", source_channel_index=1),
        )))
        assert row_plan.source_indices == (1,)
