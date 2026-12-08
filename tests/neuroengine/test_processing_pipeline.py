"""Contract tests for ProcessingPipeline filter and decoder composition."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from omnibci.domain.ports import algorithm
from omnibci.domain.ports.acquisition import SourceChunk
from omnibci.domain.ports.algorithm import Abstention, DecodeInfo, DecodeResult, Decoder, Filter, FilterInfo, Prediction
from omnibci.domain.signal import SignalChunk
from omnibci.infrastructure.plugins.algorithms.epoch.detector import DefaultEpochDetector
from omnibci.infrastructure.signal_processing.epoch.epoch_processor import EpochProcessor
from omnibci.infrastructure.signal_processing.epoch.pipeline import ProcessingPipeline
from omnibci.infrastructure.signal_processing.processing_state import ProcessingState
from tests.processing_helpers import make_chunk, prepared_signal


class _SpyDecoder(Decoder):
    def __init__(self, ready=True, target=5):
        self._ready = ready
        self._target = target
        self.seen_data = None
        self.seen_info = None

    def should_decode(self, data) -> bool:
        return self._ready

    def decode(self, data, info: DecodeInfo) -> DecodeResult:
        self.seen_data = data
        self.seen_info = info
        if self._ready:
            return Prediction(target_id=self._target, confidence=0.9)
        return None


class _AddFilter(Filter):
    """Adds a constant; records the FilterInfo it was handed."""
    def __init__(self, k):
        self._k = k
        self.seen_info = None

    def apply(self, data, info: FilterInfo):
        self.seen_info = info
        return data + self._k


class TestPipelineNoFilters:
    def test_empty_pipeline_equals_direct_decode(self):
        dec = _SpyDecoder(ready=True, target=9)
        pipe = ProcessingPipeline(decoder=dec, filters=None)
        epoch = np.ones((3, 5))
        pred = pipe.run(epoch)
        assert pred == Prediction(target_id=9, confidence=0.9)
        assert np.array_equal(dec.seen_data, epoch)
        assert dec.seen_info == DecodeInfo(is_final=False)

    def test_decline_returns_none(self):
        dec = _SpyDecoder(ready=False)
        pipe = ProcessingPipeline(decoder=dec)
        epoch = np.ones((2, 4))
        assert pipe.run(epoch, is_final=True) is None
        assert dec.seen_info == DecodeInfo(is_final=True)


class TestPipelineWithFilters:
    def test_filters_apply_in_order_before_decode(self):
        dec = _SpyDecoder()
        pipe = ProcessingPipeline(decoder=dec, filters=[_AddFilter(1), _AddFilter(10)])
        pipe.run(np.zeros((2, 3)))
        assert np.all(dec.seen_data == 11)   # 0 + 1 + 10

    def test_filter_receives_empty_2d_pre_trigger_when_absent(self):
        dec = _SpyDecoder()
        f = _AddFilter(0)
        pipe = ProcessingPipeline(decoder=dec, filters=[f])
        pipe.run(np.ones((2, 2), dtype=np.float32))
        assert isinstance(f.seen_info, FilterInfo)
        assert f.seen_info.pre_trigger_data.shape == (2, 0)
        assert f.seen_info.pre_trigger_data.dtype == np.float32
        assert not f.seen_info.pre_trigger_data.flags.writeable

    def test_whole_window_filter_equivalence(self):
        from omnibci.infrastructure.plugins.algorithms.filters.baseline_correction import BaselineCorrection
        from omnibci.sdk import ProcessingContext

        flt = BaselineCorrection(ProcessingContext(parameters={}, resource_root=Path(__file__).parent, input_signal=prepared_signal(250)))
        ref = np.array([[1.0, 3.0], [10.0, 20.0]])
        w1 = np.array([[5.0, 7.0], [30.0, 40.0]])
        w2 = np.array([[5.0, 7.0, 9.0], [30.0, 40.0, 50.0]])
        info = FilterInfo(pre_trigger_data=ref)
        _ = flt.apply(w1, info)
        after_second = flt.apply(w2, info)
        fresh = BaselineCorrection(ProcessingContext(parameters={}, resource_root=Path(__file__).parent, input_signal=prepared_signal(250)))
        np.testing.assert_array_equal(after_second, fresh.apply(w2, info))


class _ContractDecoder:
    def __init__(self):
        self.seen = []
        self.begins = 0

    def setup(self):
        pass

    def begin_epoch(self):
        self.begins += 1

    def should_decode(self, raw_window):
        assert not raw_window.flags.writeable
        return True

    def decode(self, filtered_window, info):
        assert not filtered_window.flags.writeable
        assert isinstance(info, DecodeInfo)
        self.seen.append((filtered_window.copy(), info))
        return algorithm.Prediction(1)

    def teardown(self):
        pass


def boundary(offset=0, kind="start", event_id=7):
    cls = getattr(algorithm, "EpochBoundary", None)
    assert cls is not None
    return cls(offset=offset, kind=kind, event_id=event_id)


def test_default_detector_returns_every_nonzero_marker_without_host_metadata():
    chunk = SourceChunk(samples=np.array([[10., 11., 12., 13.]]), events=np.array([7, 0, 9, 9], dtype=np.int64))
    from omnibci.sdk import ProcessingContext
    detector = DefaultEpochDetector(ProcessingContext(resource_root=Path(__file__).parent, parameters={}, input_signal=prepared_signal(250)))
    result = detector.detect(chunk)
    assert [(b.offset, b.kind, b.event_id) for b in result] == [(0, "start", 7), (2, "start", 9), (3, "start", 9)]
    empty_marker = SourceChunk(samples=np.array([[11.]]), events=np.array([0], dtype=np.int64))
    assert detector.detect(empty_marker) == ()


def test_host_calls_detector_with_readonly_source_chunk_and_int64_events():
    samples = np.zeros((2, 6), dtype=np.float32)
    events = np.array([0, 16_777_217, 0, 9, 0, 0], dtype=np.uint64)
    expected = (boundary(1, "start", 16_777_217), boundary(3, "end", None), boundary(3, "start", 9))
    calls = []

    def detect(value):
        assert isinstance(value, SourceChunk)
        assert np.shares_memory(value.samples, samples)
        assert not value.samples.flags.writeable
        assert not value.events.flags.writeable
        assert value.events.dtype == np.int64
        assert int(value.events[1]) == 16_777_217
        calls.append(value)
        return expected

    state = ProcessingState(SimpleNamespace(detector=SimpleNamespace(detect=detect)))
    chunk = SignalChunk(0, 0, SourceChunk(samples=samples, events=events))
    assert state._boundaries(chunk) == expected
    assert len(calls) == 1 and samples.flags.writeable


@pytest.mark.parametrize("case", ["outside", "order", "duplicate", "tie", "list", "wrong_type", "too_many"])
def test_invalid_boundary_batches_are_rejected_before_processing(case):
    start, end = boundary(1), boundary(1, "end", None)
    values = {"outside": (boundary(4),), "order": (boundary(2), start),
              "duplicate": (start, start), "tie": (start, end),
              "list": [start], "wrong_type": ((1, "start", 7),), "too_many": (start,) * 9}
    state = ProcessingState(SimpleNamespace(detector=SimpleNamespace(detect=lambda chunk: values[case])))
    with pytest.raises((TypeError, ValueError), match="[Bb]oundar"):
        state._boundaries(make_chunk(np.zeros((1, 4))))


@pytest.mark.parametrize("output", [np.zeros((1, 4)), np.zeros((2, 3)), np.zeros(4),
                                   np.zeros((2, 4), dtype=bool), np.zeros((2, 4), dtype=complex),
                                   np.zeros((2, 4), dtype=object), [[0] * 4] * 2,
                                   np.ma.array(np.zeros((2, 4)), mask=False)])
def test_bad_filter_outputs_do_not_reach_decoder(output):
    decoder = _ContractDecoder()
    stage = SimpleNamespace(apply=lambda data, info: output)
    pipeline = ProcessingPipeline(decoder, [stage])
    with pytest.raises((TypeError, ValueError), match="[Ff]ilter"):
        pipeline.run(np.zeros((2, 4)))
    assert decoder.seen == []


@pytest.mark.parametrize("target", ["data", "pre_trigger_data"])
def test_filter_cannot_modify_host_storage(target):
    data, reference = np.ones((2, 4)), np.ones((2, 2))
    def apply(value, info):
        (value if target == "data" else info.pre_trigger_data)[0, 0] = 99
        return value
    pipeline = ProcessingPipeline(_ContractDecoder(), [SimpleNamespace(apply=apply)])
    with pytest.raises(ValueError, match="read-only"):
        pipeline.run(data, pre_trigger_data=reference)
    np.testing.assert_array_equal(data, np.ones((2, 4)))
    np.testing.assert_array_equal(reference, np.ones((2, 2)))
    assert data.flags.writeable and reference.flags.writeable


def test_filters_share_original_reference_and_decoder_receives_decode_info():
    data, reference = np.ones((2, 4)), np.full((2, 2), 5.)
    decoder, seen = _ContractDecoder(), []
    def apply(value, info):
        assert not value.flags.writeable and not info.pre_trigger_data.flags.writeable
        assert np.shares_memory(info.pre_trigger_data, reference)
        seen.append(info.pre_trigger_data.copy())
        return (value + 2).astype(np.float32)
    ProcessingPipeline(decoder, [SimpleNamespace(apply=apply)] * 2).run(
        data, pre_trigger_data=reference, is_final=True)
    assert len(seen) == 2
    np.testing.assert_array_equal(decoder.seen[0][0], np.full((2, 4), 5.))
    assert decoder.seen[0][1] == DecodeInfo(is_final=True)


def test_epoch_reset_occurs_for_repeated_event_ids_and_gate_receives_readonly_raw_window():
    decoder = _ContractDecoder()
    chunk = make_chunk([[3., 4.]], [7, 0])
    for _ in range(2):
        epoch = EpochProcessor(decoder)
        epoch.initialize_epoch(chunk, 0, 7)
        assert epoch.decode_if_ready()[0]
        assert not epoch.decode_if_ready()[0]
    assert decoder.begins == 2 and len(decoder.seen) == 2


def test_empty_window_skips_all_plugin_calls():
    decoder = _ContractDecoder()
    stage = SimpleNamespace(apply=lambda *args, **kwargs: pytest.fail("empty filter call"))
    assert ProcessingPipeline(decoder, [stage]).run(np.zeros((2, 0))) is None
    assert decoder.seen == []


@pytest.mark.parametrize("result", [None, 1, "ready", np.array([True]), object()])
def test_invalid_readiness_result_fails_before_decoding(result):
    decoder = _ContractDecoder()
    decoder.should_decode = lambda window: result
    epoch = EpochProcessor(decoder)
    epoch.initialize_epoch(make_chunk(np.zeros((1, 3))), 0, 7)
    with pytest.raises(TypeError, match="should_decode.*bool"):
        epoch.decode_if_ready()
    assert decoder.seen == []


@pytest.mark.parametrize("result", [False, True, np.bool_(False), np.bool_(True)])
def test_readiness_accepts_boolean_scalars(result):
    decoder = _ContractDecoder()
    decoder.should_decode = lambda window: result
    epoch = EpochProcessor(decoder)
    epoch.initialize_epoch(make_chunk(np.zeros((1, 3))), 0, 7)
    assert epoch.should_decode() is bool(result)
