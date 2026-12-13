"""Direct unit tests for EpochProcessingEngine and SignalCommandController."""
from __future__ import annotations

from queue import Queue
from types import SimpleNamespace

import numpy as np
import pytest

from omnibci.application.events import CommandRequest, SignalPreparationReceipt
from omnibci.domain.ports.algorithm import Abstention, Decoder, EpochBoundary, EpochDetector, Filter, Prediction
from omnibci.infrastructure.signal_processing.epoch_engine import EpochProcessingEngine
from omnibci.infrastructure.signal_processing.signal_processor import (
    SignalProcessor,
    SignalProcessorCommand,
)
from omnibci.shared.events import Event, EventType
from tests.processing_helpers import make_chunk, make_processor, marker_boundaries


class _RecordingDetector(EpochDetector):
    def __init__(self, trace: list[str]) -> None:
        self._trace = trace

    def detect(self, chunk) -> tuple[EpochBoundary, ...]:
        self._trace.append("detect")
        return marker_boundaries(chunk)


class _RecordingFilter(Filter):
    def __init__(self, name: str, trace: list[str], *, offset: float = 10.0) -> None:
        self._name = name
        self._trace = trace
        self._offset = offset

    def setup(self) -> None:
        self._trace.append(f"setup:{self._name}")

    def apply(self, data: np.ndarray, pre_trigger: np.ndarray) -> np.ndarray:
        self._trace.append(f"filter:{self._name}:pre={pre_trigger.shape[1]}:win={data.shape[1]}")
        return data + self._offset

    def teardown(self) -> None:
        self._trace.append(f"teardown:{self._name}")


class _RecordingDecoder(Decoder):
    def __init__(self, trace: list[str], *, ready_samples: int = 4, abstain: bool = False) -> None:
        self._trace = trace
        self._ready_samples = ready_samples
        self._abstain = abstain

    def setup(self) -> None:
        self._trace.append("setup:decoder")

    def begin_epoch(self) -> None:
        self._trace.append("begin_epoch")

    def should_decode(self, data: np.ndarray) -> bool:
        # Readiness must be checked on the raw (unfiltered) window before epoch filters run.
        self._trace.append(f"should_decode:mean={float(data.mean()):.1f}:len={data.shape[1]}")
        return data.shape[1] >= self._ready_samples

    def decode(self, data: np.ndarray, is_final: bool = False) -> Prediction | Abstention | None:
        self._trace.append(f"decode:mean={float(data.mean()):.1f}:final={is_final}")
        if self._abstain:
            return Abstention(detail="low_snr")
        return Prediction(target_id=int(round(float(data.mean()))), confidence=0.9)

    def teardown(self) -> None:
        self._trace.append("teardown:decoder")


def test_epoch_processing_engine_runs_synchronously_without_queues_and_preserves_decode_order() -> None:
    trace: list[str] = []
    events: list[Event] = []
    detector = _RecordingDetector(trace)
    flt = _RecordingFilter("f1", trace, offset=10.0)
    decoder = _RecordingDecoder(trace, ready_samples=4)

    engine = EpochProcessingEngine(
        detector=detector,
        decoder=decoder,
        event_bus=SimpleNamespace(put_event=events.append),
        sample_rate=100.0,
        baseline_duration=0.02,  # 2 pre-trigger samples
        filters=[flt],
        generation="gen-direct",
        processing_revision="proc-v1",
        acquisition_revision="acq-v1",
    )
    assert trace == ["setup:f1", "setup:decoder"]

    # Chunk 0: 3 baseline samples (values = 1.0), no trigger.
    engine.process_chunk(make_chunk(np.ones((2, 3), dtype=np.float32), sequence_id=0))
    assert engine.current_epoch is None

    # Chunk 1: start marker at index 1 with 2 post-trigger samples (values = 2.0) — not ready yet (2 < 4).
    engine.process_chunk(make_chunk(np.full((2, 3), 2.0, dtype=np.float32), [0, 7, 0], sequence_id=1))
    assert engine.current_epoch is not None
    assert engine.current_epoch.pre_trigger_samples == 2
    assert engine.current_epoch.sample_count == 2

    # Chunk 2: 2 more samples (values = 2.0) -> total 4 -> raw readiness passes, filter adds +10.0 -> decode sees 12.0.
    engine.process_chunk(make_chunk(np.full((2, 2), 2.0, dtype=np.float32), sequence_id=2))
    assert engine.current_epoch is None
    assert engine.completed_trials == 1

    trials = [ev.data for ev in events if ev.type is EventType.TrialCompleted]
    records = [ev.data for ev in events if ev.type is EventType.EpochProcessed]
    assert len(trials) == 1
    assert trials[0].classification.target_id == 12
    assert trials[0].generation == "gen-direct"
    assert trials[0].processing_revision == "proc-v1"
    assert trials[0].acquisition_revision == "acq-v1"
    assert len(records) == 1
    assert records[0].status == "decoded"
    assert records[0].reason == "prediction"
    assert records[0].pre_trigger_samples == 2

    # Verify exact order: detect -> begin_epoch -> should_decode(raw=2.0) -> filter -> decode(filtered=12.0).
    assert trace == [
        "setup:f1",
        "setup:decoder",
        "detect",
        "detect",
        "begin_epoch",
        "should_decode:mean=2.0:len=2",
        "detect",
        "should_decode:mean=2.0:len=4",
        "filter:f1:pre=2:win=4",
        "decode:mean=12.0:final=False",
    ]

    # Reverse-order plugin teardown on release_all_owned().
    engine.release_all_owned()
    assert trace[-2:] == ["teardown:decoder", "teardown:f1"]


def test_epoch_processing_engine_drain_handles_ready_abstained_and_interrupted_epochs() -> None:
    events: list[Event] = []
    trace: list[str] = []
    engine = EpochProcessingEngine(
        detector=_RecordingDetector(trace),
        decoder=_RecordingDecoder(trace, ready_samples=4, abstain=True),
        event_bus=SimpleNamespace(put_event=events.append),
        sample_rate=100.0,
        baseline_duration=0.02,
        filters=[_RecordingFilter("f1", trace, offset=5.0)],
        generation="gen-drain",
    )

    # Open epoch with 2 samples (< 4 ready): drain marks it interrupted and clears pretrigger.
    engine.process_chunk(make_chunk(np.ones((2, 2), dtype=np.float32), [1, 0], sequence_id=0))
    assert engine.pretrigger.take_pre_trigger_data(np.empty((2, 0), dtype=np.float32)).shape[1] == 2
    assert engine.drain_active_epoch("stream_stop") is True
    assert engine.current_epoch is None
    assert engine.pretrigger.take_pre_trigger_data(np.empty((2, 0), dtype=np.float32)).shape[1] == 0
    assert events[-1].type is EventType.EpochProcessed
    assert events[-1].data.status == "interrupted"
    assert events[-1].data.reason == "stream_stop"

    # Closing marker forces abstention without TrialCompleted.
    engine.process_chunk(make_chunk(np.ones((2, 3), dtype=np.float32), [1, 0, 255], sequence_id=1))
    assert engine.completed_trials == 0
    assert events[-1].type is EventType.EpochProcessed
    assert events[-1].data.status == "no_result"
    assert events[-1].data.reason == "decoder_abstained"
    assert events[-1].data.detail == "low_snr"
    engine.release_all_owned()


@pytest.mark.asyncio
async def test_signal_processor_composes_engine_and_command_controller_with_live_identity_and_fixture() -> None:
    events: list[Event] = []
    trace: list[str] = []
    queue_items = [
        make_chunk(np.ones((2, 4), dtype=np.float32), [1, 0, 0, 0], sequence_id=0),
    ]

    class _DataManager:
        def get_data(self, timeout: float = 0.05):
            return queue_items.pop(0) if queue_items else None

    processor = make_processor(
        _RecordingDetector(trace),
        _RecordingDecoder(trace, ready_samples=4),
        Queue(),
        _DataManager(),
        SimpleNamespace(put_event=events.append),
        sample_rate=100.0,
        filters=[_RecordingFilter("f1", trace, offset=10.0)],
        generation="gen-1",
        processing_revision="proc-1",
        acquisition_revision="acq-1",
        engine_revision="eng-1",
    )

    # Mutate live identity attributes on SignalProcessor after construction.
    processor.generation = "gen-2"
    processor.processing_revision = "proc-2"
    processor.acquisition_revision = "acq-2"
    processor.engine_revision = "eng-2"

    await processor._current_state.run()
    trial_events = [ev.data for ev in events if ev.type is EventType.TrialCompleted]
    assert len(trial_events) == 1
    assert trial_events[0].generation == "gen-2"
    assert trial_events[0].processing_revision == "proc-2"
    assert trial_events[0].acquisition_revision == "acq-2"

    # Command controller validates against live mutated identity.
    processor._signal_receipt = SignalPreparationReceipt(
        generation="gen-2",
        acquisition_revision="acq-2",
        processing_revision="proc-2",
        engine_revision="eng-2",
        connection_id="conn-1",
        source_fingerprint="0" * 64,
        plan_fingerprint="1" * 64,
        input_id="in-1",
    )
    processor._execute((
        SignalProcessorCommand.reset_input,
        CommandRequest("reset-stale", {"generation": "gen-1", "engine_revision": "eng-1", "expected_revision": "proc-1"}),
    ))
    assert events[-1].data.command_id == "reset-stale"
    assert events[-1].data.ok is False

    processor._execute((
        SignalProcessorCommand.reset_input,
        CommandRequest("reset-live", {"generation": "gen-2", "engine_revision": "eng-2", "expected_revision": "proc-2"}),
    ))
    assert events[-1].data.command_id == "reset-live"
    assert events[-1].data.ok is True
    assert events[-1].data.data["generation"] == "gen-2"
    assert events[-1].data.data["processing_revision"] == "proc-2"
    assert processor._decoder is None
    assert processor.detector is None


@pytest.mark.asyncio
async def test_reassigned_runtime_counters_stay_synchronized_across_processor_restart() -> None:
    from omnibci.application.services.results_service import ResultsService

    original_counters = [0, 0, -1]
    live_counters = [0, 0, -1]
    results = ResultsService(lambda: "gen-restart")

    def dispatch(event: Event) -> None:
        if event.type is EventType.TrialCompleted:
            results.on_trial_completed(event)
        elif event.type is EventType.EpochProcessed:
            results.on_epoch_processed(event)

    class _DataManager:
        def __init__(self, chunks) -> None:
            self._chunks = list(chunks)

        def get_data(self, timeout: float = 0.05):
            return self._chunks.pop(0) if self._chunks else None

    first = make_processor(
        _RecordingDetector([]),
        _RecordingDecoder([], ready_samples=4),
        Queue(),
        _DataManager([make_chunk(np.ones((2, 4), dtype=np.float32), [1, 0, 0, 0], sequence_id=0)]),
        SimpleNamespace(put_event=dispatch),
        sample_rate=100.0,
        generation="gen-restart",
        runtime_counters=original_counters,
    )
    first._runtime_counters = live_counters
    await first._current_state.run()
    assert original_counters == [0, 0, -1]
    assert live_counters == [1, 1, -1]

    restarted = make_processor(
        _RecordingDetector([]),
        _RecordingDecoder([], ready_samples=4),
        Queue(),
        _DataManager([make_chunk(np.ones((2, 4), dtype=np.float32), [1, 0, 0, 0], sequence_id=1)]),
        SimpleNamespace(put_event=dispatch),
        sample_rate=100.0,
        generation="gen-restart",
        runtime_counters=live_counters,
    )
    await restarted._current_state.run()
    assert live_counters == [2, 2, -1]
    snap = results.snapshot()
    epochs = results.epochs()
    assert [item["trial_number"] for item in snap["trials"]] == [1, 2]
    assert [item["epoch_number"] for item in epochs["epochs"]] == [2, 1]
    assert epochs["total"] == 2
