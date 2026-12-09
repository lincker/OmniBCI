"""Epoch boundaries depend on marker order, not acquisition chunk sizes."""

from queue import Queue
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

from tests.processing_helpers import make_chunk, marker_boundaries, make_processor
from omnibci.application.events import CommandRequest
from omnibci.domain.ports.algorithm import Decoder, EpochDetector, EpochBoundary, Filter, Prediction
from omnibci.domain.signal import SignalChunk
from omnibci.infrastructure.ipc.data_manager import DataManager
from omnibci.infrastructure.signal_processing import configuration_transactions as transactions_module
from omnibci.infrastructure.signal_processing.pipeline_configuration import ConfiguredPipeline
from omnibci.infrastructure.signal_processing.signal_processor import SignalProcessorCommand
from omnibci.shared.events import EventType


class Markers(EpochDetector):
    def __init__(self):
        pass

    def detect(self, chunk):
        return marker_boundaries(chunk)


class RecordingDecoder(Decoder):
    def setup(self):
        pass

    def teardown(self):
        pass

    def __init__(self, instances):
        self.instances = instances
        self.windows = []
        self.infos = []

    def begin_epoch(self):
        record = SimpleNamespace(windows=[], infos=[])
        self.instances.append(record)
        self.windows, self.infos = record.windows, record.infos

    def should_decode(self, window):
        return False

    def decode(self, window, is_final=False):
        self.windows.append(window.copy())
        self.infos.append(is_final)
        return Prediction(1)


@pytest.mark.asyncio
@pytest.mark.parametrize("chunk_size", [1, 2, 100])
@pytest.mark.parametrize("markers,expected", [
    ([7, 0, 255, 0], [(7, [1, 2])]),
    ([7, 0, 9, 0, 255], [(7, [1, 2]), (9, [3, 4])]),
    ([7, 255, 9, 255], [(7, [1]), (9, [3])]),
    ([255, 0, 7, 0, 255], [(7, [3, 4])]),
    ([7, 0, 255, 9, 0, 255, 0], [(7, [1, 2]), (9, [4, 5])]),
])
async def test_all_markers_form_the_same_epochs_for_any_chunk_size(markers, expected, chunk_size):
    instances, events = [], []
    processor = make_processor(
        detector=Markers(), decoder=RecordingDecoder(instances), command_queue=Queue(),
        data_manager=DataManager(buffer=Queue()), event_bus=SimpleNamespace(put_event=events.append),
        sample_rate=1000,
    )
    samples = np.arange(1, len(markers) + 1)[None, :]
    events_arr = np.asarray(markers, dtype=np.int64)
    original = samples.copy()
    for offset in range(0, len(markers), chunk_size):
        processor.data_manager.put_data(
            make_chunk(samples[:, offset:offset + chunk_size], events_arr[offset:offset + chunk_size], timestamp=1, sequence_id=offset)
        )
        await processor._current_state.run()

    assert [trial.classification.event_id for trial in [event.data for event in events if event.type is EventType.TrialCompleted]] == [item[0] for item in expected]
    assert len(instances) == len(expected)
    for decoder, (_, expected_samples) in zip(instances, expected, strict=True):
        assert len(decoder.windows) == 1
        np.testing.assert_array_equal(decoder.windows[0], [expected_samples])
    assert processor.current_epoch is None
    assert processor._current_state is processor._awaiting_state
    np.testing.assert_array_equal(samples, original)


class CaptureBaseline(Filter):
    def __init__(self):
        self.baselines = []

    def apply(self, data, pre_trigger_data):
        self.baselines.append(pre_trigger_data.copy())
        return data


@pytest.mark.asyncio
@pytest.mark.parametrize("chunk_size", [1, 2, 100])
@pytest.mark.parametrize("markers,expected", [
    ([0, 0, 7, 0, 255, 0, 9, 255], [[1, 2], [4, 5, 6]]),
    ([0, 0, 7, 0, 9, 255], [[1, 2], [2, 3, 4]]),
])
async def test_reopened_epoch_baselines_are_independent_of_chunk_size(markers, expected, chunk_size):
    events = []
    baseline = CaptureBaseline()
    processor = make_processor(
        detector=Markers(), decoder=RecordingDecoder([]), command_queue=Queue(),
        data_manager=DataManager(buffer=Queue()), event_bus=SimpleNamespace(put_event=events.append),
        sample_rate=1000, baseline_duration=0.003, filters=[baseline],
    )
    samples = np.arange(1, len(markers) + 1)[None, :]
    events_arr = np.asarray(markers, dtype=np.int64)
    for offset in range(0, len(markers), chunk_size):
        processor.data_manager.put_data(
            make_chunk(samples[:, offset:offset + chunk_size], events_arr[offset:offset + chunk_size], timestamp=1, sequence_id=offset)
        )
        await processor._current_state.run()

    assert len(baseline.baselines) == len(expected)
    for captured, samples in zip(baseline.baselines, expected, strict=True):
        np.testing.assert_array_equal(captured, [samples])


@pytest.mark.asyncio
async def test_staged_configuration_applies_between_multiple_epochs_in_one_chunk(monkeypatch):
    events, original_instances, replacement_instances = [], [], []
    processor = make_processor(
        detector=Markers(), decoder=RecordingDecoder(original_instances), command_queue=Queue(),
        data_manager=DataManager(buffer=Queue()), event_bus=SimpleNamespace(put_event=events.append),
        sample_rate=1000, generation="run", processing_revision="old", settings_snapshot={"CONFIG.module_revisions": {"acquisition": "source-revision", "processing": "old"}, "CONFIG.engine_revision": "engine"},
    )
    processor.data_manager.put_data(make_chunk([[1, 2]], [7, 0], timestamp=1, sequence_id=0))
    await processor._current_state.run()
    candidate = ConfiguredPipeline(RecordingDecoder(replacement_instances), (), {"CONFIG.module_revisions": {"acquisition": "source-revision", "processing": "new"}, "CONFIG.engine_revision": "engine"})
    build = MagicMock(return_value=candidate)
    monkeypatch.setattr(transactions_module, "build_pipeline_update", build)
    processor._execute((SignalProcessorCommand.stage_configuration, CommandRequest("update", {
        "settings_snapshot": candidate.settings_snapshot, "expected_revision": "old", "generation": "run", "engine_revision": "engine", "boundary": "trial",
    })))
    processor.data_manager.put_data(make_chunk([[3, 4, 5, 6, 7]], [255, 9, 255, 10, 255], timestamp=2, sequence_id=1))
    await processor._current_state.run()

    assert [trial.classification.event_id for trial in [event.data for event in events if event.type is EventType.TrialCompleted]] == [7, 9, 10]
    assert [trial.processing_revision for trial in [event.data for event in events if event.type is EventType.TrialCompleted]] == ["old", "new", "new"]
    ordered = [event for event in events if event.type in (EventType.TrialCompleted, EventType.CommandResult)]
    assert [event.type for event in ordered] == [EventType.TrialCompleted, EventType.CommandResult,
                                                EventType.TrialCompleted, EventType.TrialCompleted]
    assert ordered[1].data.ok
    assert len(original_instances) == 1
    assert len(replacement_instances) == 2
    np.testing.assert_array_equal(original_instances[0].windows[0], [[1, 2]])
    assert original_instances[0].infos[0] is True
    build.assert_called_once()


@pytest.mark.asyncio
async def test_simultaneous_end_and_start_closes_previous_epoch_before_reopening():
    class SimultaneousMarkers(Markers):
        def detect(self, chunk):
            values = list(marker_boundaries(chunk))
            values.extend(EpochBoundary(offset=int(index), kind="end", event_id=None)
                          for index in np.flatnonzero(chunk.events == 9))
            return tuple(sorted(values, key=lambda item: (item.offset, item.kind == "start")))


    instances, events = [], []
    processor = make_processor(
        detector=SimultaneousMarkers(), decoder=RecordingDecoder(instances), command_queue=Queue(),
        data_manager=DataManager(buffer=Queue()), event_bus=SimpleNamespace(put_event=events.append),
        sample_rate=1000,
    )
    processor.data_manager.put_data(make_chunk([[1, 2, 3, 4, 5]], [7, 0, 9, 0, 255], timestamp=1, sequence_id=0))
    await processor._current_state.run()

    assert [trial.classification.event_id for trial in [event.data for event in events if event.type is EventType.TrialCompleted]] == [7, 9]
    np.testing.assert_array_equal(instances[0].windows[0], [[1, 2]])
    np.testing.assert_array_equal(instances[1].windows[0], [[3, 4]])
    assert processor.current_epoch is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["start", "end"])
async def test_detector_boundary_outside_chunk_is_rejected(kind):
    events = []
    detector = MagicMock(spec=EpochDetector)
    detector.detect.return_value = (EpochBoundary(offset=3, kind=kind, event_id=7 if kind == "start" else None),)
    processor = make_processor(
        detector=detector, decoder=RecordingDecoder([]), command_queue=Queue(),
        data_manager=DataManager(buffer=Queue()), event_bus=SimpleNamespace(put_event=events.append),
    )
    processor.data_manager.put_data(make_chunk([[1, 2, 3]], [0, 0, 0], timestamp=1, sequence_id=0))

    with pytest.raises(ValueError, match="boundary outside the signal chunk"):
        await processor._current_state.run()

    assert processor.current_epoch is None
    assert processor.completed_trials == 0


@pytest.mark.asyncio
async def test_first_trial_remains_published_when_later_epoch_in_chunk_fails():
    class FailingSecondDecoder(Decoder):
        def __init__(self):
            pass

        def setup(self):
            pass

        def begin_epoch(self):
            pass

        def teardown(self):
            pass

        def should_decode(self, window):
            return False

        def decode(self, window, is_final=False):
            if window[0, 0] == 3:
                raise RuntimeError("second epoch failed")
            return Prediction(1)

    events = []
    processor = make_processor(
        detector=Markers(), decoder=FailingSecondDecoder(), command_queue=Queue(),
        data_manager=DataManager(buffer=Queue()), event_bus=SimpleNamespace(put_event=events.append),
        sample_rate=1000,
    )
    processor.data_manager.put_data(make_chunk([[1, 2, 3, 4]], [7, 255, 9, 255], timestamp=1, sequence_id=0))

    with pytest.raises(RuntimeError, match="second epoch failed"):
        await processor._current_state.run()

    trials = [event.data for event in events if event.type is EventType.TrialCompleted]
    assert [trial.classification.event_id for trial in trials] == [7]
    published = [event.data for event in events if event.type is EventType.TrialCompleted]
    assert len(published) == 1
    assert published[0].trial_number == 1
    assert published[0].classification.event_id == 7


@pytest.mark.asyncio
async def test_dense_boundaries_validate_events_linearly_not_quadratically(monkeypatch):
    from omnibci.domain.ports import acquisition as acquisition_port

    validated_lengths = []
    original_validate = acquisition_port.SourceChunk.__post_init__

    def counting_validate(self):
        validated_lengths.append(int(self.events.shape[0]))
        return original_validate(self)

    monkeypatch.setattr(acquisition_port.SourceChunk, "__post_init__", counting_validate)

    async def run_stream(count, chunk_size):
        instances, events = [], []
        baseline = CaptureBaseline()
        processor = make_processor(
            detector=Markers(), decoder=RecordingDecoder(instances), command_queue=Queue(),
            data_manager=DataManager(buffer=Queue()), event_bus=SimpleNamespace(put_event=events.append),
            sample_rate=1000, baseline_duration=0.002, filters=[baseline],
        )
        samples = np.arange(1, count + 2, dtype=np.float64)[None, :]
        markers = np.asarray([*range(1, count + 1), 255], dtype=np.int64)
        validated_lengths.clear()
        for offset in range(0, len(markers), chunk_size):
            processor.data_manager.put_data(
                make_chunk(samples[:, offset:offset + chunk_size], markers[offset:offset + chunk_size],
                           timestamp=1, sequence_id=offset),
            )
            await processor._current_state.run()
        trials = [e.data.classification.event_id for e in events if e.type is EventType.TrialCompleted]
        windows = [inst.windows[0].tolist() for inst in instances]
        baselines = [b.tolist() for b in baseline.baselines]
        return sum(validated_lengths), trials, windows, baselines

    total_100, trials_100, windows_100, baselines_100 = await run_stream(100, 1000)
    _, trials_split, windows_split, baselines_split = await run_stream(100, 1)
    total_200, _, _, _ = await run_stream(200, 1000)

    # One SourceChunk creation for input + one borrowed read-only SourceChunk for detect(): linear in N.
    assert total_100 == 2 * 101
    assert total_200 == 2 * 201
    assert trials_100 == trials_split == list(range(1, 101))
    assert windows_100 == windows_split
    assert baselines_100 == baselines_split
