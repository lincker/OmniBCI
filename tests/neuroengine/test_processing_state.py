"""Behavioral tests for the signal-processing state machine."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest

from tests.processing_helpers import make_processor, marker_boundaries
from omnibci.domain.classification import Classification
from omnibci.domain.ports.acquisition import SourceChunk
from omnibci.shared.events import EventType
from omnibci.domain.signal import SignalChunk
from omnibci.infrastructure.signal_processing.processing_state import (
    AssemblingEpochState,
    AwaitingEpochState,
    ProcessingState,
)


def _chunk(samples: int = 6, *, start=None, end=None) -> SignalChunk:
    signal = np.arange(2 * samples, dtype=float).reshape(2, samples)
    events = np.zeros(samples, dtype=np.int64)
    if start is not None:
        events[start[0]] = start[1]
    if end is not None:
        events[end] = 255
    return SignalChunk(
        timestamp=1,
        sequence_id=1,
        chunk=SourceChunk(samples=signal, events=events),
    )


def _classification(event_id: int = 7) -> Classification:
    return Classification(target_id=3, event_id=event_id, confidence=0.9)


def _context(chunk: SignalChunk | None):
    context = MagicMock()
    context.next_chunk = AsyncMock(return_value=chunk)
    context.detector.detect.side_effect = marker_boundaries
    context.current_epoch = MagicMock()
    context.new_epoch_processor.return_value = MagicMock(**{"decode_if_ready.return_value": (False, None)})
    return context


def _processor():
    processor = make_processor(
        detector=MagicMock(), decoder=MagicMock(), command_queue=MagicMock(),
        data_manager=MagicMock(), event_bus=MagicMock(),
        generation="run", processing_revision="processor-revision",
    )
    processor.detector.detect.side_effect = marker_boundaries
    processor.current_epoch = MagicMock(processing_revision="epoch-revision")
    processor.transition_to_assembling()
    return processor


class TestProcessingStateContract:
    @pytest.mark.asyncio
    async def test_base_state_requires_implementation(self):
        with pytest.raises(NotImplementedError):
            await ProcessingState(MagicMock()).run()


class TestAwaitingEpochState:
    @pytest.mark.asyncio
    async def test_timeout_leaves_state_unchanged(self):
        context = _context(None)

        await AwaitingEpochState(context).run()

        context.detector.detect.assert_not_called()
        context.pretrigger.push.assert_not_called()
        context.transition_to_assembling.assert_not_called()

    @pytest.mark.asyncio
    async def test_chunk_without_start_is_saved_as_pretrigger_history(self):
        chunk = _chunk()
        context = _context(chunk)

        await AwaitingEpochState(context).run()

        pushed = context.pretrigger.push.call_args.args[0]
        np.testing.assert_array_equal(pushed, chunk.data)
        context.new_epoch_processor.assert_not_called()
        context.transition_to_assembling.assert_not_called()

    @pytest.mark.asyncio
    async def test_start_builds_fresh_epoch_with_pretrigger_data(self):
        chunk = _chunk(start=(2, 7))
        pre_trigger_data = np.ones((2, 3))
        epoch_processor = MagicMock(**{"decode_if_ready.return_value": (False, None)})
        context = _context(chunk)
        context.pretrigger.take_pre_trigger_data.return_value = pre_trigger_data
        context.new_epoch_processor.return_value = epoch_processor

        await AwaitingEpochState(context).run()

        extra = context.pretrigger.take_pre_trigger_data.call_args.kwargs["extra"]
        np.testing.assert_array_equal(extra, chunk.data[:, :2])
        np.testing.assert_array_equal(context.pretrigger.push.call_args.args[0], chunk.data)
        context.pretrigger.clear.assert_not_called()
        assert context.current_epoch is epoch_processor
        args = epoch_processor.initialize_epoch.call_args.args
        kwargs = epoch_processor.initialize_epoch.call_args.kwargs
        assert args == (chunk, 2, 7)
        assert kwargs["pre_trigger_data"] is pre_trigger_data
        context.transition_to_assembling.assert_called_once_with()


class TestAssemblingEpochState:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("boundary", [False, True])
    async def test_publication_failure_preserves_active_epoch(self, boundary):
        processor = _processor()
        processor.next_chunk = AsyncMock(return_value=_chunk(end=3) if boundary else _chunk())
        current_epoch = processor.current_epoch
        current_epoch.process_chunk.return_value = (True, _classification())
        current_epoch.force_decode_at_boundary.return_value = (True, _classification())
        processor.event_bus.put_event.side_effect = OSError("publisher failed")

        with pytest.raises(OSError, match="publisher failed"):
            await processor._current_state.run()

        assert processor.current_epoch is current_epoch
        assert processor._current_state is processor._assembling_state
        assert processor.completed_trials == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("boundary", [False, True])
    async def test_completion_publishes_without_any_lifecycle_commands(self, boundary):
        processor = _processor()
        processor.next_chunk = AsyncMock(return_value=_chunk(end=3) if boundary else _chunk())
        classification = _classification()
        processor.current_epoch.process_chunk.return_value = (True, classification)
        processor.current_epoch.force_decode_at_boundary.return_value = (True, classification)

        await processor._current_state.run()

        assert processor.current_epoch is None
        assert processor._current_state is processor._awaiting_state
        assert processor.completed_trials == 1
        event = processor.event_bus.put_event.call_args.args[0]
        assert event.type is EventType.TrialCompleted
        assert event.data.classification is classification

    @pytest.mark.asyncio
    async def test_timeout_leaves_active_epoch_unchanged(self):
        context = _context(None)

        await AssemblingEpochState(context).run()

        context.detector.detect.assert_not_called()
        context.current_epoch.process_chunk.assert_not_called()

    @pytest.mark.asyncio
    async def test_normal_chunk_continues_when_decode_is_incomplete(self):
        chunk = _chunk()
        context = _context(chunk)
        context.current_epoch.process_chunk.return_value = (False, None)
        state = AssemblingEpochState(context)

        await state.run()

        assert context.current_epoch.process_chunk.call_args.args == (chunk,)
        context.complete_trial.assert_not_called()
        context.transition_to_awaiting.assert_not_called()

    @pytest.mark.asyncio
    async def test_normal_chunk_completes_trial_and_returns_to_awaiting(self):
        chunk = _chunk()
        classification = _classification()
        context = _context(chunk)
        context.current_epoch.process_chunk.return_value = (True, classification)
        state = AssemblingEpochState(context)

        await state.run()

        context.complete_trial.assert_called_once_with(classification)
        context.transition_to_awaiting.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_end_without_result_returns_to_awaiting(self):
        chunk = _chunk(end=3)
        context = _context(chunk)
        previous_epoch = context.current_epoch
        context.current_epoch.force_decode_at_boundary.return_value = (False, None)
        state = AssemblingEpochState(context)

        await state.run()

        assert previous_epoch.append_until_index.call_args.args == (chunk, 3)
        previous_epoch.force_decode_at_boundary.assert_called_once_with()
        context.complete_trial.assert_not_called()
        context.transition_to_awaiting.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_end_and_start_in_same_chunk_complete_and_reopen_epoch(self):
        chunk = _chunk(start=(4, 9), end=2)
        classification = _classification()
        pre_trigger_data = np.ones((2, 2))
        next_epoch = MagicMock(**{"decode_if_ready.return_value": (False, None)})
        context = _context(chunk)
        context.current_epoch.force_decode_at_boundary.return_value = (True, classification)
        context.pretrigger.take_pre_trigger_data.return_value = pre_trigger_data
        context.new_epoch_processor.return_value = next_epoch
        state = AssemblingEpochState(context)

        await state.run()

        context.complete_trial.assert_called_once_with(classification)
        context.pretrigger.take_pre_trigger_data.assert_called_once()
        assert context.current_epoch is next_epoch
        args = next_epoch.initialize_epoch.call_args.args
        kwargs = next_epoch.initialize_epoch.call_args.kwargs
        assert args == (chunk, 4, 9)
        assert kwargs["pre_trigger_data"] is pre_trigger_data
        context.transition_to_awaiting.assert_not_called()

    @pytest.mark.asyncio
    async def test_unexpected_start_without_result_still_reopens_epoch(self):
        chunk = _chunk(start=(3, 8))
        next_epoch = MagicMock(**{"decode_if_ready.return_value": (False, None)})
        context = _context(chunk)
        previous_epoch = context.current_epoch
        previous_epoch.force_decode_at_boundary.return_value = (False, None)
        context.new_epoch_processor.return_value = next_epoch
        state = AssemblingEpochState(context)

        await state.run()

        assert previous_epoch.append_until_index.call_args.args == (chunk, 3)
        context.complete_trial.assert_not_called()
        assert context.current_epoch is next_epoch
        context.transition_to_awaiting.assert_not_called()

    @pytest.mark.asyncio
    async def test_unexpected_start_completes_previous_trial_before_reopening(self):
        chunk = _chunk(start=(3, 8))
        classification = _classification()
        next_epoch = MagicMock(**{"decode_if_ready.return_value": (False, None)})
        context = _context(chunk)
        previous_epoch = context.current_epoch
        previous_epoch.force_decode_at_boundary.return_value = (True, classification)
        context.new_epoch_processor.return_value = next_epoch
        state = AssemblingEpochState(context)

        await state.run()

        context.complete_trial.assert_called_once_with(classification)
        assert context.current_epoch is next_epoch


class TestCompleteTrial:
    def test_returns_published_completion_with_epoch_revision(self):
        processor = _processor()

        completion = processor.complete_trial(_classification())

        assert processor.completed_trials == 1
        event = processor.event_bus.put_event.call_args.args[0]
        assert event.type is EventType.TrialCompleted
        assert completion is event.data
        assert completion.generation == "run"
        assert completion.trial_number == 1
        assert completion.processing_revision == "epoch-revision"

    def test_trial_numbers_increase_without_retaining_trial_history(self):
        processor = _processor()
        first = processor.complete_trial(_classification())
        second = processor.complete_trial(_classification(event_id=9))

        assert (first.trial_number, second.trial_number) == (1, 2)
        assert first.generation == second.generation == processor.generation
        assert processor.completed_trials == 2
        assert not hasattr(processor, "session_runtime")

    def test_failed_publication_does_not_advance_trial_count(self):
        processor = _processor()
        processor.event_bus.put_event.side_effect = OSError("publisher failed")

        with pytest.raises(OSError, match="publisher failed"):
            processor.complete_trial(_classification())

        assert processor.completed_trials == 0


def test_processor_uses_snapshot_generation_or_creates_one_stable_fallback():
    def build(snapshot=None):
        return make_processor(
            detector=MagicMock(), decoder=MagicMock(), command_queue=MagicMock(),
            data_manager=MagicMock(), event_bus=MagicMock(), settings_snapshot=snapshot,
        )

    configured = build({"CONFIG.generation": "configured-generation"})
    assert configured.generation == "configured-generation"
    first, second = build(), build()
    assert isinstance(first.generation, str) and first.generation
    assert first.generation != second.generation


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome_kind", ["prediction", "none", "abstention"])
@pytest.mark.parametrize("is_final", [False, True])
async def test_decode_decision_matrix_all_six_cells(outcome_kind, is_final):
    from pathlib import Path
    from queue import Queue
    from types import SimpleNamespace
    from omnibci.sdk import (
        Abstention, ChannelDescriptor, DecodeInfo, Decoder, EpochBoundary,
        EpochDetector, PluginContext, Prediction, ProcessingContext, SignalInfo, SourceChunk,
    )
    from omnibci.domain.signal import SignalChunk
    from omnibci.infrastructure.ipc.data_manager import DataManager

    seen_infos = []

    class MatrixDetector(EpochDetector):
        def detect(self, chunk: SourceChunk):
            boundaries = []
            for idx, code in enumerate(chunk.events.tolist()):
                if code == 1:
                    boundaries.append(EpochBoundary(offset=idx, kind="start", event_id=1))
                elif code == 2:
                    boundaries.append(EpochBoundary(offset=idx, kind="end", event_id=None))
            return tuple(boundaries)

    class MatrixDecoder(Decoder):
        def should_decode(self, raw_window):
            return (not is_final) and raw_window.shape[1] >= 4

        def decode(self, filtered_window, info: DecodeInfo):
            seen_infos.append(info)
            if outcome_kind == "prediction":
                return Prediction(target_id=7, confidence=0.8)
            if outcome_kind == "abstention":
                return Abstention(detail="ambiguous")
            return None

    ctx = PluginContext(parameters={}, resource_root=Path("."))
    pctx = ProcessingContext(
        parameters={}, resource_root=Path("."),
        input_signal=SignalInfo(100, (ChannelDescriptor(0, "C1", channel_id="c1"), ChannelDescriptor(1, "C2", channel_id="c2"))),
    )
    events = []
    data = DataManager(Queue())
    processor = make_processor(
        detector=MatrixDetector(ctx),
        decoder=MatrixDecoder(pctx),
        command_queue=Queue(),
        data_manager=data,
        event_bus=SimpleNamespace(put_event=events.append),
        sample_rate=100,
    )
    data.put_data(SignalChunk(1, 0, SourceChunk(
        samples=np.ones((2, 3), dtype=np.float32),
        events=np.array([1, 0, 0], dtype=np.int64),
    )))
    if is_final:
        data.put_data(SignalChunk(2, 1, SourceChunk(
            samples=np.ones((2, 2), dtype=np.float32),
            events=np.array([0, 2], dtype=np.int64),
        )))
    else:
        data.put_data(SignalChunk(2, 1, SourceChunk(
            samples=np.ones((2, 2), dtype=np.float32),
            events=np.array([0, 0], dtype=np.int64),
        )))

    await processor._current_state.run()
    await processor._current_state.run()

    assert seen_infos == [DecodeInfo(is_final=is_final)]
    trials = [e.data for e in events if e.type is EventType.TrialCompleted]
    epochs = [e.data for e in events if e.type is EventType.EpochProcessed]

    if outcome_kind == "prediction":
        assert len(trials) == 1
        assert trials[0].classification.target_id == 7
        assert trials[0].classification.forced is is_final
        assert len(epochs) == 1
        assert epochs[0].status == "decoded" and epochs[0].detail is None
        assert processor.current_epoch is None
    elif outcome_kind == "abstention":
        assert not trials
        assert len(epochs) == 1
        assert epochs[0].status == "no_result"
        assert epochs[0].reason == "decoder_abstained"
        assert epochs[0].detail == "ambiguous"
        assert processor.current_epoch is None
    else:
        assert not trials
        if is_final:
            assert len(epochs) == 1
            assert epochs[0].status == "no_result"
            assert epochs[0].reason == "end_marker"
            assert epochs[0].detail is None
            assert processor.current_epoch is None
        else:
            assert not epochs
            assert processor.current_epoch is not None


@pytest.mark.asyncio
async def test_fortran_strided_nan_float32_large_event_and_whole_window_filter_equivalence():
    from pathlib import Path
    from queue import Queue
    from types import SimpleNamespace
    from omnibci.sdk import (
        ChannelDescriptor, DecodeInfo, Decoder, EpochBoundary, EpochDetector,
        Filter, FilterInfo, PluginContext, Prediction, ProcessingContext, SignalInfo, SourceChunk,
    )
    from omnibci.domain.signal import SignalChunk
    from omnibci.infrastructure.ipc.data_manager import DataManager

    observed_detector_chunks = []
    filtered_windows = []

    class InspectDetector(EpochDetector):
        def detect(self, chunk: SourceChunk):
            assert isinstance(chunk, SourceChunk)
            assert chunk.events.dtype == np.int64
            assert not chunk.samples.flags.writeable
            assert not chunk.events.flags.writeable
            observed_detector_chunks.append((chunk.samples.dtype, chunk.events.tolist()))
            return tuple(
                EpochBoundary(offset=idx, kind="start", event_id=int(code))
                for idx, code in enumerate(chunk.events.tolist())
                if code > 0
            )

    class ReferenceOffsetFilter(Filter):
        def apply(self, data, info: FilterInfo):
            assert isinstance(info, FilterInfo)
            assert info.pre_trigger_data.ndim == 2
            offset = info.pre_trigger_data.mean(axis=1, keepdims=True) if info.pre_trigger_data.shape[1] else 0.0
            return data - offset

    class InspectDecoder(Decoder):
        def should_decode(self, raw_window):
            return raw_window.shape[1] >= 2

        def decode(self, filtered_window, info: DecodeInfo):
            filtered_windows.append(filtered_window.copy())
            if filtered_window.shape[1] < 3:
                return None
            return Prediction(target_id=16_777_217)

    ctx = PluginContext(parameters={}, resource_root=Path("."))
    pctx = ProcessingContext(
        parameters={}, resource_root=Path("."),
        input_signal=SignalInfo(10, (ChannelDescriptor(0, "C1", channel_id="c1"), ChannelDescriptor(1, "C2", channel_id="c2"))),
    )
    flt = ReferenceOffsetFilter(pctx)
    events = []
    data = DataManager(Queue())
    processor = make_processor(
        detector=InspectDetector(ctx),
        decoder=InspectDecoder(pctx),
        command_queue=Queue(),
        data_manager=data,
        event_bus=SimpleNamespace(put_event=events.append),
        sample_rate=10,
        baseline_duration=0.2,
        filters=[flt],
    )

    # Pre-trigger chunk (2 samples, mean = [10.0, 20.0]) + start chunk (1 sample) + Fortran/strided NaN chunk + 3rd sample.
    pre = SourceChunk(
        samples=np.array([[9.0, 11.0], [19.0, 21.0]], dtype=np.float32),
        events=np.array([0, 0], dtype=np.uint32),
    )
    base1 = np.asfortranarray(np.array([[1.0, 99.0], [5.0, 99.0]], dtype=np.float32))
    strided1 = base1[:, ::2]  # shape (2, 1), Fortran strided
    chunk1 = SourceChunk(samples=strided1, events=np.array([16_777_217], dtype=np.uint32))
    base2 = np.asfortranarray(np.array([[np.nan, 99.0], [6.0, 99.0]], dtype=np.float32))
    strided2 = base2[:, ::2]  # shape (2, 1), Fortran strided with NaN
    chunk2 = SourceChunk(samples=strided2, events=np.array([0], dtype=np.uint32))
    chunk3 = SourceChunk(samples=np.array([[3.0], [7.0]], dtype=np.float32), events=np.array([0], dtype=np.uint32))

    data.put_data(SignalChunk(1, 0, pre))
    data.put_data(SignalChunk(2, 1, chunk1))
    data.put_data(SignalChunk(3, 2, chunk2))
    data.put_data(SignalChunk(4, 3, chunk3))

    await processor._current_state.run()
    await processor._current_state.run()
    await processor._current_state.run()
    await processor._current_state.run()

    assert observed_detector_chunks == [
        (np.dtype(np.float32), [0, 0]),
        (np.dtype(np.float32), [16_777_217]),
        (np.dtype(np.float32), [0]),
        (np.dtype(np.float32), [0]),
    ]
    assert len(filtered_windows) == 2
    assert filtered_windows[0].shape == (2, 2)
    assert filtered_windows[1].shape == (2, 3)
    assert np.isnan(filtered_windows[1][0, 1])

    # Whole-window filter equivalence: filtering [1, 2, 3] from scratch matches the second call.
    full_window = np.concatenate((strided1, strided2, np.array([[3.0], [7.0]], dtype=np.float32)), axis=1)
    from_scratch = flt.apply(full_window, FilterInfo(pre_trigger_data=pre.samples))
    np.testing.assert_allclose(filtered_windows[1], from_scratch, equal_nan=True)

    trials = [e.data for e in events if e.type is EventType.TrialCompleted]
    assert len(trials) == 1
    assert trials[0].classification.event_id == 16_777_217
    assert trials[0].classification.target_id == 16_777_217
