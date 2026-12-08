"""Command10 FBCCA decoder and SSVEP paradigm discovery, packaging, and decoding."""
import inspect
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pytest

from omnibci.application.plugin_management.identity import PluginSelection
from omnibci.application.plugin_management.schema import validate_parameters
from omnibci.domain.signal import SignalChunk
from omnibci.infrastructure.plugin_management.catalog import PluginCatalog, PluginRoot
from omnibci.infrastructure.plugin_management.installer import PluginPackageInstaller
from omnibci.infrastructure.plugin_management.loader import PluginLoadError, PluginLoader
from omnibci.infrastructure.plugin_management.project_tools import package_project, validate_project
from omnibci.infrastructure.plugins.algorithms.decoders.command10_fbcca.decoder import (
    Command10FBCCA,
    _basis,
    _reference_signals,
)
from omnibci.infrastructure.plugins.algorithms.decoders.command10_fbcca.targets import TARGETS
from omnibci.infrastructure.signal_processing.epoch.epoch_processor import EpochProcessor
from omnibci.sdk import (
    Abstention,
    ChannelDescriptor,
    DecodeInfo,
    Decoder,
    Paradigm,
    RenderSurface,
    SignalInfo,
    SourceChunk,
    TextureHandle,
    TriggerOutput,
)

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "omnibci/infrastructure/plugins/algorithms/decoders/command10_fbcca"
PARADIGM_PACKAGE = ROOT / "omnibci/infrastructure/plugins/paradigms/command10SSVEP"
DEFAULTS = {"window_duration": 3.0, "offset_time": 0.14, "min_score": 0.3, "min_margin": 0.05}
PROTOCOL = (
    (8.0, 0), (8.8, 0.5), (9.6, 1), (10.4, 1.5), (11.2, 0),
    (12.0, 0.5), (12.8, 1), (13.6, 1.5), (14.4, 0), (15.2, 0.5),
)
DECODER_SELECTION = PluginSelection("omnibci.command10_fbcca", "default", "0.1.0")
PARADIGM_SELECTION = PluginSelection("omnibci.command10_ssvep", "default", "0.1.0")


def signal_info(rate=250, channels=3, signal_type="eeg"):
    return SignalInfo(sample_rate=rate, channels=tuple(
        ChannelDescriptor(i, f"EEG{i}", channel_id=f"channel-{i}", signal_type=signal_type, unit="uV")
        for i in range(channels)
    ))


def synthetic(target_id, rate=250, *, channels=3, delay=0.11, noise=0.2):
    frequency, phase_pi = PROTOCOL[target_id - 1]
    t = np.arange(4 * rate) / rate - delay
    rng = np.random.default_rng(1000 + target_id)
    return np.array([
        sum(np.sin(h * (2 * np.pi * frequency * t + phase_pi * np.pi) + 0.2 * channel) / h
            for h in range(1, 6)) + noise * rng.normal(size=t.size)
        for channel in range(channels)
    ])


def make_decoder(rate=250, channels=3, **parameters):
    from omnibci.sdk import ProcessingContext
    return Command10FBCCA(ProcessingContext(
        parameters={**DEFAULTS, **parameters}, resource_root=PACKAGE,
        input_signal=signal_info(rate, channels),
    ))


@pytest.fixture
def decoder():
    instance = make_decoder()
    instance.setup()
    instance.begin_epoch()
    yield instance
    instance.teardown()


def test_protocol_is_identical_in_both_independent_packages():
    paradigm = PARADIGM_PACKAGE / "targets.py"
    assert (PACKAGE / "targets.py").read_bytes() == paradigm.read_bytes()
    assert [target.target_id for target in TARGETS] == list(range(1, 11))
    for target, (frequency, phase_pi) in zip(TARGETS, PROTOCOL):
        assert target.frequency_hz == frequency
        assert target.phase_rad == pytest.approx(phase_pi * np.pi)


@pytest.mark.parametrize("target_id", range(1, 11))
@pytest.mark.parametrize("rate", [200, 250, 500, 1000])
def test_all_ten_noisy_delayed_targets_decode_to_matching_ids(target_id, rate):
    instance = make_decoder(rate)
    try:
        instance.setup()
        instance.begin_epoch()
        data = synthetic(target_id, rate)
        assert instance.should_decode(data)
        result = instance.decode(data, DecodeInfo(is_final=False))
        assert result is not None
        assert result.target_id == target_id
        assert 0.3 <= result.confidence <= 1
    finally:
        instance.teardown()


@pytest.mark.parametrize("target", TARGETS)
def test_reference_harmonics_include_the_protocol_phase_and_sample_offset(target):
    actual = _reference_signals(target, 250, 40, 35)
    time = np.arange(35, 75) / 250
    for harmonic in range(1, 6):
        phase = harmonic * (2 * np.pi * target.frequency_hz * time + target.phase_rad)
        np.testing.assert_allclose(actual[2 * harmonic - 2], np.sin(phase))
        np.testing.assert_allclose(actual[2 * harmonic - 1], np.cos(phase))


def test_exact_readiness_and_forced_short_windows(decoder):
    data = synthetic(10)
    end = 35 + 750
    assert not decoder.should_decode(data[:, :end - 1])
    assert decoder.decode(data[:, :end - 1], DecodeInfo(is_final=False)) is None
    assert decoder.decode(data[:, :end - 1], DecodeInfo(is_final=True)) is None
    assert decoder.should_decode(data[:, :end])
    assert decoder.decode(data[:, :end], DecodeInfo(is_final=False)).target_id == 10


@pytest.mark.parametrize("target_id", range(1, 11))
def test_minimum_window_and_single_eeg_channel(target_id):
    instance = make_decoder(200, 1, window_duration=1, offset_time=0)
    try:
        instance.setup()
        instance.begin_epoch()
        data = synthetic(target_id, 200, channels=1)[:, :200]
        assert instance.decode(data, DecodeInfo(is_final=False)).target_id == target_id
    finally:
        instance.teardown()


def test_offset_and_fixed_window_ignore_excluded_samples(decoder):
    data = synthetic(6)
    data[:, :35] = 1e6
    data[:, 785:] = synthetic(1)[:, 785:]
    assert decoder.decode(data, DecodeInfo(is_final=False)).target_id == 6


@pytest.mark.parametrize("kind", ["zero", "constant", "noise", "nan", "inf", "shared_harmonic"])
def test_unusable_or_ambiguous_windows_abstain(decoder, kind):
    data = synthetic(2)
    if kind == "zero":
        data[:] = 0
    elif kind == "constant":
        data[:] = np.array([1, 200, -10])[:, None]
    elif kind == "noise":
        data = np.random.default_rng(42).normal(size=data.shape)
    elif kind in ("nan", "inf"):
        data[0, 200] = float(kind)
    else:
        data[:] = np.sin(2 * np.pi * 24 * np.arange(data.shape[1]) / 250)
    result = decoder.decode(data, DecodeInfo(is_final=False))
    assert isinstance(result, Abstention)
    assert result.detail


@pytest.mark.parametrize("parameter", ["min_score", "min_margin"])
def test_explicit_rejection_thresholds_are_applied(parameter):
    instance = make_decoder(**{parameter: 1})
    try:
        instance.setup()
        instance.begin_epoch()
        data = synthetic(7)
        result = instance.decode(data, DecodeInfo(is_final=False))
        assert isinstance(result, Abstention)
        assert parameter in result.detail
    finally:
        instance.teardown()


def test_duplicate_and_flat_channels_do_not_create_spurious_cca_dimensions(decoder):
    signal = synthetic(4, channels=1)[0]
    data = np.vstack((signal, signal, np.full(signal.size, 123.0)))
    assert _basis(data).shape[1] == 1
    assert _basis(np.zeros_like(data)).shape[1] == 0
    assert decoder.decode(data, DecodeInfo(is_final=False)).target_id == 4


def test_readonly_inputs_are_unchanged_and_epoch_reset_reuses_resources(decoder):
    data = synthetic(9)
    before = data.copy()
    data.setflags(write=False)
    references, filters = decoder._references, decoder._filters
    for _ in range(2):
        decoder.begin_epoch()
        assert decoder.decode(data, DecodeInfo(is_final=False)).target_id == 9
    np.testing.assert_array_equal(data, before)
    assert decoder._references is references and decoder._filters is filters


@pytest.mark.parametrize("scale", [1e-6, 1e6])
def test_channel_units_and_order_do_not_change_prediction(decoder, scale):
    data = synthetic(8)[::-1] * scale
    assert decoder.decode(data, DecodeInfo(is_final=False)).target_id == 8


@pytest.mark.parametrize("parameters", [
    {"window_duration": 0}, {"window_duration": 0.5}, {"window_duration": 4.1},
    {"window_duration": True}, {"window_duration": float("nan")}, {"window_duration": "3"},
    {"offset_time": -1}, {"offset_time": float("inf")}, {"offset_time": True},
    {"window_duration": 4, "offset_time": 0.14}, {"window_duration": 3.5, "offset_time": 0.6},
    {"min_score": -1}, {"min_score": 1.1}, {"min_margin": -1}, {"min_margin": True},
    {"frequencies": [8]},
])
def test_invalid_parameters_fail_before_setup(parameters):
    with pytest.raises(ValueError):
        make_decoder(**parameters)


@pytest.mark.parametrize("metadata", [None, signal_info(199), signal_info(signal_type="eog"),
                                      signal_info(signal_type="unknown")])
def test_incompatible_input_metadata_is_rejected(metadata):
    from omnibci.sdk import ProcessingContext
    with pytest.raises((TypeError, ValueError)):
        Command10FBCCA(ProcessingContext(parameters=DEFAULTS, resource_root=PACKAGE, input_signal=metadata))


@pytest.mark.parametrize("data", [np.zeros(1000), np.zeros((2, 1000)), np.zeros((4, 1000)),
                                  np.zeros((3, 1000), dtype=complex), np.zeros((3, 1000), dtype=bool)])
def test_invalid_window_shape_or_dtype_is_rejected(decoder, data):
    with pytest.raises(ValueError):
        decoder.should_decode(data)
    with pytest.raises(ValueError):
        decoder.decode(data, DecodeInfo(is_final=False))


def test_decode_requires_decode_info(decoder):
    data = synthetic(1)
    with pytest.raises(TypeError, match="DecodeInfo"):
        decoder.decode(data, None)


def test_setup_teardown_and_reinitialization():
    instance = make_decoder()
    with pytest.raises(RuntimeError, match="setup"):
        instance.begin_epoch()
    instance.setup()
    with pytest.raises(RuntimeError, match="initialized"):
        instance.setup()
    instance.teardown()
    instance.teardown()
    assert instance._filters is None and instance._references is None
    with pytest.raises(RuntimeError, match="setup"):
        instance.should_decode(synthetic(1))
    instance.setup()
    instance.begin_epoch()
    data = synthetic(1)
    assert instance.decode(data, DecodeInfo(is_final=False)).target_id == 1
    instance.teardown()


def test_rejected_epoch_can_be_followed_by_a_valid_epoch(decoder):
    result = decoder.decode(np.zeros((3, 1000)), DecodeInfo(is_final=False))
    assert isinstance(result, Abstention)
    decoder.begin_epoch()
    data = synthetic(3)
    assert decoder.decode(data, DecodeInfo(is_final=False)).target_id == 3


def test_partial_setup_failure_can_be_cleaned_up_and_retried(monkeypatch):
    from omnibci.infrastructure.plugins.algorithms.decoders.command10_fbcca import decoder as module

    instance = make_decoder()
    original = module._reference_signals

    def broken(*args):
        raise RuntimeError("reference preparation failed")

    monkeypatch.setattr(module, "_reference_signals", broken)
    with pytest.raises(RuntimeError, match="preparation"):
        instance.setup()
    instance.teardown()
    monkeypatch.setattr(module, "_reference_signals", original)
    instance.setup()
    instance.teardown()


def test_builtin_manifest_defaults_and_channel_requirements():
    descriptor = PluginCatalog().resolve_selection("decoder", DECODER_SELECTION)
    assert descriptor.location == PACKAGE
    assert descriptor.api_version == "1"
    assert descriptor.channel_requirements.signal_type == "eeg"
    assert descriptor.channel_requirements.min_count == 1
    assert validate_parameters(descriptor.configuration_schema, {}) == DEFAULTS


@pytest.mark.parametrize("parameters", [
    {"window_duration": 0.9}, {"window_duration": 5}, {"offset_time": -1}, {"offset_time": True},
    {"min_score": -1}, {"min_score": 2}, {"min_margin": "0.05"}, {"min_margin": float("nan")},
    {"target_frequencies": [8]},
])
def test_schema_rejects_invalid_parameters_before_execution(parameters):
    descriptor = PluginCatalog().resolve_selection("decoder", DECODER_SELECTION)
    with pytest.raises(ValueError):
        validate_parameters(descriptor.configuration_schema, parameters)


def test_loader_rejects_window_extending_past_stimulation():
    descriptor = PluginCatalog().resolve_selection("decoder", DECODER_SELECTION)
    with pytest.raises(PluginLoadError, match="four-second"):
        PluginLoader.instantiate(descriptor, Decoder, input_signal=signal_info(),
                                 parameters={"window_duration": 4, "offset_time": 0.14})


def test_standalone_zip_installs_with_all_protocol_files_and_decodes(tmp_path):
    archive = tmp_path / "command10-fbcca.zip"
    validated = validate_project(PACKAGE)
    assert package_project(PACKAGE, archive) == validated
    assert validated["contributions"] == {"default": "decoder"}
    assert set(validated["files"]) == {"__init__.py", "decoder.py", "targets.py", "README.md",
                                       "manifest.toml", "default.schema.json"}
    installed = PluginPackageInstaller(tmp_path / "installed").install(archive)
    catalog = PluginCatalog({"decoder": lambda: [PluginRoot(installed.location, "user", 0)]})
    descriptor = catalog.resolve_selection("decoder", DECODER_SELECTION)
    instance = PluginLoader.instantiate(descriptor, Decoder, parameters={}, input_signal=signal_info())
    assert Path(inspect.getfile(type(instance))).is_relative_to(installed.location)
    try:
        instance.setup()
        for target_id in range(1, 11):
            instance.begin_epoch()
            data = synthetic(target_id)
            result = instance.decode(data, DecodeInfo(is_final=False))
            assert result.target_id == target_id
    finally:
        instance.teardown()


def test_epoch_host_keeps_cue_labels_separate_and_resets_repeated_free_choice():
    descriptor = PluginCatalog().resolve_selection("decoder", DECODER_SELECTION)
    dec = PluginLoader.instantiate(descriptor, Decoder, parameters={}, input_signal=signal_info())
    try:
        dec.setup()
        for event_id, target_id in ((1, 9), (11, 5), (11, 10)):
            data = synthetic(target_id)
            markers = np.zeros(data.shape[1], dtype=np.int64)
            markers[0] = event_id
            epoch = EpochProcessor(dec, sample_rate=250)
            epoch.initialize_epoch(SignalChunk(1, 0, SourceChunk(samples=data[:, :300], events=markers[:300])), 0, event_id)
            assert epoch.decode_if_ready() == (False, None)
            complete, classification = epoch.process_chunk(
                SignalChunk(2, 1, SourceChunk(samples=data[:, 300:785], events=markers[300:785])),
            )
            assert complete
            assert classification.event_id == event_id
            assert classification.target_id == target_id
            assert 0 <= classification.confidence <= 1
            assert not classification.forced
            assert epoch.decode_if_ready() == (False, None)
        short = EpochProcessor(dec, sample_rate=250)
        short.initialize_epoch(SignalChunk(3, 0, SourceChunk(samples=data[:, :100], events=markers[:100])), 0, 11)
        assert short.force_decode_at_boundary() == (False, None)
    finally:
        dec.teardown()


@pytest.mark.asyncio
@pytest.mark.parametrize("splits", [(250,), (100, 150)])
async def test_command10_abstains_on_250_sample_window_in_real_processor(splits):
    from queue import Queue
    from types import SimpleNamespace
    from omnibci.infrastructure.ipc.data_manager import DataManager
    from omnibci.infrastructure.plugins.algorithms.epoch.detector import DefaultEpochDetector
    from omnibci.infrastructure.signal_processing.signal_processor import SignalProcessor, SignalProcessorCommand
    from omnibci.sdk import PluginContext
    from omnibci.shared.events import EventType

    dec = make_decoder(rate=250, channels=3, window_duration=1.0, offset_time=0.0)
    detector = DefaultEpochDetector(PluginContext(parameters={}, resource_root=PACKAGE))
    events = []
    data = DataManager(Queue())
    processor = SignalProcessor(
        detector, dec, Queue(), data, SimpleNamespace(put_event=events.append),
        sample_rate=250.0,
    )
    processor._input_attached = True
    try:
        flat = np.zeros((3, 250), dtype=np.float64)
        markers = np.zeros(250, dtype=np.int64)
        markers[0] = 5
        offset = 0
        seq = 0
        for size in splits:
            data.put_data(SignalChunk(1, seq, SourceChunk(
                samples=flat[:, offset:offset + size], events=markers[offset:offset + size],
            )))
            await processor._current_state.run()
            offset += size
            seq += 1

        # Closed immediately at 250 samples with buffer released.
        assert processor.current_epoch is None
        assert processor._current_state is processor._awaiting_state
        epochs = [e.data for e in events if e.type is EventType.EpochProcessed]
        trials = [e.data for e in events if e.type is EventType.TrialCompleted]
        assert len(epochs) == 1 and not trials
        assert epochs[0].status == "no_result"
        assert epochs[0].reason == "decoder_abstained"
        assert epochs[0].detail == "Flat signal in decode window"
        assert epochs[0].sample_count == 250

        # Four more unmarked blocks + stop produce zero additional records or interruptions.
        for _ in range(4):
            data.put_data(SignalChunk(2, seq, SourceChunk(
                samples=np.zeros((3, 25), dtype=np.float64), events=np.zeros(25, dtype=np.int64),
            )))
            await processor._current_state.run()
            seq += 1
        assert len([e for e in events if e.type is EventType.EpochProcessed]) == 1

        # A new start still opens a fresh epoch and decodes cleanly.
        valid = synthetic(3, rate=250)[:, :250]
        next_markers = np.zeros(250, dtype=np.int64)
        next_markers[0] = 6
        data.put_data(SignalChunk(3, seq, SourceChunk(samples=valid, events=next_markers)))
        await processor._current_state.run()
        trials = [e.data for e in events if e.type is EventType.TrialCompleted]
        assert len(trials) == 1 and trials[0].classification.target_id == 3
        assert processor.current_epoch is None

        processor._execute((SignalProcessorCommand.should_stop, None))
        await processor.serve()
        all_epochs = [e.data for e in events if e.type is EventType.EpochProcessed]
        assert len(all_epochs) == 2
        assert all(item.status != "interrupted" for item in all_epochs)
    finally:
        processor._close_pipelines()


def test_builtin_is_a_standalone_paradigm_with_generic_trial_controls():
    catalog = PluginCatalog()
    descriptor = catalog.resolve_selection("paradigm", PARADIGM_SELECTION)
    assert descriptor.location == PARADIGM_PACKAGE
    assert descriptor.api_version == "1"
    assert descriptor.controls["target_cue"]["payload_key"] == "cue_target_id"
    assert descriptor.controls["target_cue"]["default_sequence"] == "1-10"
    assert not any(item.identifier == PARADIGM_SELECTION.package_id for item in catalog.list_contributions("decoder"))
    assert validate_parameters(descriptor.configuration_schema, {}) == {}
    for cue in range(11):
        assert validate_parameters(descriptor.trial_schema, {"cue_target_id": cue}) == {"cue_target_id": cue}


@pytest.mark.parametrize("payload", [
    {}, {"event_id": 1}, {"cue_target_id": -1},
    {"cue_target_id": 11}, {"cue_target_id": True},
    {"cue_target_id": 1, "extra": 1},
])
def test_invalid_payloads_are_rejected_before_plugin_callbacks(payload):
    descriptor = PluginCatalog().resolve_selection("paradigm", PARADIGM_SELECTION)
    with pytest.raises(ValueError):
        validate_parameters(descriptor.trial_schema, payload, apply_defaults=False)


def test_installed_zip_is_complete_and_executes_without_source_resources(tmp_path):
    archive = tmp_path / "command10.zip"
    validated = validate_project(PARADIGM_PACKAGE)
    packaged = package_project(PARADIGM_PACKAGE, archive)
    assert packaged == validated
    assert packaged["contributions"] == {"default": "paradigm"}
    assert len([name for name in packaged["files"] if name.endswith(".png")]) == 11
    installed = PluginPackageInstaller(tmp_path / "installed").install(archive)
    catalog = PluginCatalog({"paradigm": lambda: [PluginRoot(installed.location, "user", 0)]})
    descriptor = catalog.resolve_selection("paradigm", PARADIGM_SELECTION)
    instance = PluginLoader.instantiate(descriptor, Paradigm, parameters={})
    assert instance._resource_root == installed.location
    from omnibci.sdk import FrameInfo, ParadigmCapabilities, Prediction
    renderer, trigger = MagicMock(spec=RenderSurface), MagicMock(spec=TriggerOutput)
    renderer.upload_texture.side_effect = lambda pixels: TextureHandle()
    try:
        instance.setup(ParadigmCapabilities(renderer=renderer, trigger=trigger))
        assert renderer.upload_texture.call_count == 11
        instance.present_trial({"cue_target_id": 0})
        instance.render_frame(FrameInfo(elapsed_seconds=0.0))
        trigger.send.assert_called_once_with(11)
        instance.present_result(Prediction(10))
        instance.render_frame(FrameInfo(elapsed_seconds=4.0))
        assert trigger.clear.call_count == 2
    finally:
        instance.teardown()
    assert renderer.release_texture.call_count == 11
