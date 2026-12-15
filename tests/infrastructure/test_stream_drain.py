"""Ordered acquisition/processing draining and direct result publication."""

from __future__ import annotations

import asyncio
import pickle
import queue
import threading
import time
from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest

from tests.processing_helpers import make_processor
from omnibci.application.events import (
    CommandFailureKind, CommandRequest, CommandResult, StreamBarrier, StreamDrainReceipt,
)
from omnibci.application.services.acquisition_service import AcquisitionAppService
from omnibci.application.services.command_result_service import CommandResultBroker
from omnibci.domain.ports.acquisition import SourceChunk
from omnibci.domain.ports.algorithm import Abstention, Decoder, EpochDetector, EpochBoundary, Prediction
from omnibci.domain.signal import SignalChunk
from omnibci.infrastructure.acquisition.acquisition import AcquisitionRuntime, AcquisitionCommand
from omnibci.infrastructure.ipc.data_manager import DataManager
from omnibci.infrastructure.ipc.event_bus import EventBus
from omnibci.infrastructure.signal_processing.signal_processor import SignalProcessorCommand
from omnibci.shared.events import Event, EventType


class _Bus:
    def __init__(self):
        self.events = []

    def put_event(self, event):
        self.events.append(event)


class _Source:
    trigger_mode = "events"
    resume_mode = "restart-only"
    is_connected = True
    is_streaming = True

    async def stop_stream(self):
        self.is_streaming = False

    async def disconnect(self):
        self.is_connected = False


class _Detector(EpochDetector):
    def __init__(self):
        pass

    def detect(self, chunk: SourceChunk):
        return tuple(EpochBoundary(offset=int(index), kind="start", event_id=1)
                     for index in np.flatnonzero(chunk.events == 1))


class _Decoder(Decoder):
    def setup(self):
        pass

    def begin_epoch(self):
        pass

    def teardown(self):
        pass

    def __init__(self, samples=4, delay=0, decline=False, fail=False, abstain=None):
        self.samples = samples
        self.delay = delay
        self.decline = decline
        self.fail = fail
        self.abstain = abstain
        self.calls = 0

    def should_decode(self, window):
        return window.shape[1] >= self.samples

    def decode(self, window, is_final: bool = False):
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            raise RuntimeError("decoder failed")
        if self.abstain is not None:
            return Abstention(detail=self.abstain)
        return None if self.decline else Prediction(1)


def _chunk(sequence, *, start=False, samples=2):
    events = np.zeros(samples, dtype=np.int64)
    if start:
        events[0] = 1
    return SignalChunk(0, sequence, SourceChunk(samples=np.ones((1, samples)), events=events))


def _processor(*, decoder=None, bus=None, data=None):
    return make_processor(
        _Detector(), decoder or _Decoder(), queue.Queue(), data or DataManager(queue.Queue()),
        bus or _Bus(), sample_rate=10, baseline_duration=0.2,
        generation="generation-1", processing_revision="processing-2", acquisition_revision="revision-1", engine_revision="engine",
    )


def _barrier(sequence=-1, **overrides):
    return replace(StreamBarrier("drain-1", "generation-1", "revision-1", sequence, engine_revision="engine"), **overrides)


@pytest.mark.asyncio
async def test_acquisition_joins_producer_before_in_band_marker_and_defers_success():
    data = DataManager(queue.Queue())
    bus = _Bus()
    acquisition = AcquisitionRuntime(
        _Source(), queue.Queue(), data, bus,
        source_id="test-source",
        generation="generation-1", acquisition_revision="revision-1", engine_revision="engine",
    )
    acquisition._connected = acquisition._streaming = True
    started = asyncio.Event()

    async def producer():
        data.put_data(_chunk(0))
        acquisition._last_sequence = 0
        acquisition._last_processing_sequence = 0
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            # Even a producer's final cleanup write must precede the barrier.
            data.put_data(_chunk(1))
            acquisition._last_sequence = 1
            acquisition._last_processing_sequence = 1

    acquisition.fetch_task = asyncio.create_task(producer())
    await started.wait()
    producer_task = acquisition.fetch_task

    await acquisition.execute((AcquisitionCommand.stop_and_drain, CommandRequest("drain-1")))

    assert producer_task.done()
    assert acquisition.fetch_task is None
    assert data.get_data(0).sequence_id == 0
    assert data.get_data(0).sequence_id == 1
    assert data.get_data(0) == _barrier(1)
    assert not [event for event in bus.events if event.type == EventType.CommandResult]


@pytest.mark.asyncio
async def test_stop_failure_joins_fetch_and_emits_failure_without_barrier():
    class Source(_Source):
        async def stop_stream(self):
            raise OSError("device stop failed")

    data = DataManager(queue.Queue())
    bus = _Bus()
    acquisition = AcquisitionRuntime(
        Source(), queue.Queue(), data, bus,
        source_id="test-source",
    )
    acquisition._connected = acquisition._streaming = True
    acquisition.fetch_task = asyncio.create_task(asyncio.Event().wait())
    task = acquisition.fetch_task

    await acquisition.execute((AcquisitionCommand.stop_and_drain, CommandRequest("drain-error")))

    assert task.done()
    assert data.get_data(0) is None
    result = bus.events[-1].data
    assert result.command == "StopAndDrain"
    assert not result.ok
    assert result.failure_kind is CommandFailureKind.EXECUTION_FAILED


@pytest.mark.asyncio
async def test_acquisition_shutdown_cancellation_emits_failure_not_success():
    entered = asyncio.Event()

    class Source(_Source):
        async def stop_stream(self):
            entered.set()
            await asyncio.Event().wait()

    data = DataManager(queue.Queue())
    bus = _Bus()
    acquisition = AcquisitionRuntime(
        Source(), queue.Queue(), data, bus,
        source_id="test-source",
    )
    acquisition._connected = acquisition._streaming = True
    task = asyncio.create_task(acquisition.execute((AcquisitionCommand.stop_and_drain, CommandRequest("cancelled"))))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert data.get_data(0) is None
    assert bus.events[-1].data.error_code == "ACQUISITION_CANCELLED"
    assert not bus.events[-1].data.ok


@pytest.mark.asyncio
async def test_barrier_finishes_first_chunk_when_ready_without_forcing_partial_data():
    decoder = _Decoder(samples=10)
    processor = _processor(decoder=decoder)
    processor.data_manager.put_data(_chunk(0, start=True))
    processor.data_manager.put_data(_barrier(0))

    await processor._current_state.run()
    assert decoder.calls == 0
    decoder.samples = 2
    await processor._current_state.run()

    assert decoder.calls == 1
    assert processor.completed_trials == 1
    events = processor.event_bus.events
    assert [event.type for event in events] == [
        EventType.TrialCompleted, EventType.EpochProcessed, EventType.CommandResult,
    ]
    assert events[0].data.classification.forced is False
    receipt = StreamDrainReceipt.from_value(events[-1].data.data)
    assert receipt.acquisition_revision == "revision-1"
    assert receipt.processing_revision == "processing-2"
    assert receipt.engine_revision == "engine"
    assert receipt.completed_trials == 1
    assert receipt.interrupted_epoch is False
    assert receipt.outputs_settled is False
    assert processor.current_epoch is None


@pytest.mark.asyncio
async def test_stream_restart_keeps_result_numbers_monotonic_without_lifecycle_commands():
    processor = _processor(decoder=_Decoder(samples=2))
    for sequence in range(2):
        processor.data_manager.put_data(_chunk(sequence, start=True))
        processor.data_manager.put_data(_barrier(sequence, command_id=f"drain-{sequence}"))
        await processor._current_state.run()
        await processor._current_state.run()
        receipt = StreamDrainReceipt.from_value(processor.event_bus.events[-1].data.data)
        assert receipt.completed_trials == sequence + 1
        assert processor.current_epoch is None

    outcomes = [event.data for event in processor.event_bus.events if event.type is EventType.TrialCompleted]
    assert [outcome.trial_number for outcome in outcomes] == [1, 2]
    assert {outcome.generation for outcome in outcomes} == {"generation-1"}


@pytest.mark.asyncio
async def test_trial_publication_failure_at_barrier_cannot_be_retried_as_success(monkeypatch):
    decoder = _Decoder(samples=10)
    processor = _processor(decoder=decoder)
    processor.data_manager.put_data(_chunk(0, start=True))
    await processor._current_state.run()
    decoder.samples = 2
    current_epoch = processor.current_epoch
    put_event = processor.event_bus.put_event
    publication_failed = True
    attempts = []

    def publish(event):
        if event.type is EventType.TrialCompleted:
            attempts.append(event)
            if publication_failed:
                raise OSError("publish failed")
        put_event(event)

    monkeypatch.setattr(processor.event_bus, "put_event", publish)
    for command_id in ("initial", "retry"):
        processor.data_manager.put_data(_barrier(0, command_id=command_id))
        await processor._current_state.run()

        result = processor.event_bus.events[-1].data
        assert not result.ok
        assert result.command_id == command_id
        assert result.failure_kind is CommandFailureKind.EXECUTION_FAILED
        assert result.error_code == "STREAM_DRAIN_FAILED"
        assert result.message == "publish failed"
        assert result.data is None
        assert processor.current_epoch is current_epoch
        assert processor._current_state is processor._assembling_state
        assert decoder.calls == 1
        assert len(attempts) == 1
        assert processor.completed_trials == 0
        publication_failed = False


@pytest.mark.asyncio
async def test_incomplete_epoch_and_pretrigger_are_discarded_with_diagnostic_receipt():
    decoder = _Decoder(samples=100)
    processor = _processor(decoder=decoder)
    processor.data_manager.put_data(_chunk(0, start=True))
    await processor._current_state.run()
    processor.pretrigger.push(np.ones((1, 2)))
    processor.data_manager.put_data(_barrier(0))

    await processor._current_state.run()

    assert decoder.calls == 0
    assert processor.completed_trials == 0
    assert processor.current_epoch is None
    assert processor._current_state is processor._awaiting_state
    assert processor.pretrigger.take_pre_trigger_data(np.empty((1, 0))).shape[1] == 0
    receipt = StreamDrainReceipt.from_value(processor.event_bus.events[-1].data.data)
    assert receipt.interrupted_epoch is True


@pytest.mark.asyncio
async def test_barrier_does_not_feed_an_incremental_decoder_the_same_latest_raw_segment_twice():
    decoder = _Decoder(samples=4, decline=True)
    processor = _processor(decoder=decoder)
    for item in (_chunk(0, start=True), _chunk(1), _barrier(1)):
        processor.data_manager.put_data(item)
        await processor._current_state.run()

    assert decoder.calls == 1
    assert StreamDrainReceipt.from_value(processor.event_bus.events[-1].data.data).interrupted_epoch


@pytest.mark.asyncio
async def test_barrier_abstention_records_decoder_abstained_and_not_interrupted():
    decoder = _Decoder(samples=10, abstain="signal below threshold")
    processor = _processor(decoder=decoder)
    processor.data_manager.put_data(_chunk(0, start=True))
    processor.data_manager.put_data(_barrier(0))

    await processor._current_state.run()
    assert decoder.calls == 0
    decoder.samples = 2
    await processor._current_state.run()

    assert decoder.calls == 1
    assert processor.completed_trials == 0
    assert processor.current_epoch is None
    events = processor.event_bus.events
    assert [event.type for event in events] == [EventType.EpochProcessed, EventType.CommandResult]
    record = events[0].data
    assert record.status == "no_result"
    assert record.reason == "decoder_abstained"
    assert record.detail == "signal below threshold"
    receipt = StreamDrainReceipt.from_value(events[-1].data.data)
    assert receipt.interrupted_epoch is False
    assert receipt.completed_trials == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides", [
    {"generation": "stale"}, {"engine_revision": "stale"},
    {"last_sequence": 9},
])
async def test_stale_or_inconsistent_barriers_fail_without_claiming_drained(overrides):
    processor = _processor()
    processor.data_manager.put_data(_barrier(**overrides))

    assert await processor.next_chunk() is None

    result = processor.event_bus.events[-1].data
    assert not result.ok
    assert result.error_code == "STREAM_DRAIN_FAILED"
    assert result.data is None


@pytest.mark.asyncio
async def test_new_source_revision_barrier_drains_old_pipeline_before_source_repreparation():
    processor = _processor()
    for item in (_chunk(0, start=True), _chunk(1),
                 _barrier(1, acquisition_revision="new-source")):
        processor.data_manager.put_data(item)
        await processor._current_state.run()
    result = processor.event_bus.events[-1].data
    assert result.ok
    receipt = StreamDrainReceipt.from_value(result.data)
    assert receipt.acquisition_revision == "new-source"
    assert receipt.last_sequence == 1
    assert processor.acquisition_revision == "revision-1"
    outcomes = [event.data for event in processor.event_bus.events if event.type is EventType.TrialCompleted]
    assert len(outcomes) == 1 and outcomes[0].acquisition_revision == "revision-1"


@pytest.mark.asyncio
async def test_decoder_error_at_barrier_returns_execution_failure():
    decoder = _Decoder(samples=10, fail=True)
    processor = _processor(decoder=decoder)
    processor.data_manager.put_data(_chunk(0, start=True))
    await processor._current_state.run()
    decoder.samples = 2
    processor.data_manager.put_data(_barrier(0))

    await processor._current_state.run()

    result = processor.event_bus.events[-1].data
    assert result.failure_kind is CommandFailureKind.EXECUTION_FAILED
    assert not result.ok
    assert processor.completed_trials == 0
    processor.data_manager.put_data(_barrier(0, command_id="retry"))
    await processor._current_state.run()
    assert not processor.event_bus.events[-1].data.ok
    assert processor.event_bus.events[-1].data.command_id == "retry"


@pytest.mark.asyncio
async def test_acquisition_sequence_remains_monotonic_across_stream_restarts():
    class Source(_Source):
        trigger_mode = 'events'
        resume_mode = "restart-only"
        pending = None

        async def read_chunk(self):
            result, self.pending = self.pending, None
            return result

    source = Source()
    data = DataManager(queue.Queue())
    acquisition = AcquisitionRuntime(
        source, queue.Queue(), data,
        source_id="test-source",
    )
    acquisition._connected = acquisition._streaming = True
    for _ in range(2):
        source.pending = SourceChunk(samples=np.zeros((1, 2)), events=np.zeros(2, dtype=np.int64))
        await acquisition.fetch()

    assert data.get_data(0).sequence_id == 0
    assert data.get_data(0).sequence_id == 1
    assert acquisition._last_sequence == 1


@pytest.mark.asyncio
async def test_shutdown_joins_pending_queue_read_and_rejects_consumed_barrier():
    entered = threading.Event()
    release = threading.Event()

    class PendingQueue:
        def get_data(self, timeout):
            entered.set()
            release.wait(2)
            return _barrier()

    processor = _processor(data=PendingQueue())
    task = asyncio.create_task(processor.next_chunk())
    await asyncio.to_thread(entered.wait, 2)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    result = processor.event_bus.events[-1].data
    assert result.error_code == "PROCESSOR_CANCELLED"
    assert not result.ok


@pytest.mark.asyncio
async def test_stop_waits_for_slow_backlog_and_publishes_trial_before_receipt():
    event_bus = EventBus(queue.Queue())
    data = DataManager(queue.Queue())
    processor = _processor(decoder=_Decoder(delay=0.4), bus=event_bus, data=data)
    acquisition = AcquisitionRuntime(
        _Source(), queue.Queue(), data, event_bus,
        source_id="test-source",
        generation="generation-1", acquisition_revision="revision-1", engine_revision="engine",
    )
    acquisition._connected = acquisition._streaming = True
    acquisition._last_sequence = 1
    acquisition._last_processing_sequence = 1
    data.put_data(_chunk(0, start=True))
    data.put_data(_chunk(1))
    broker = CommandResultBroker(SimpleNamespace(
        dispatch=event_bus.put_event, is_ready=True, is_engine_ready=True, is_command_ready=lambda _: True,
    ), timeout_s=3)
    service = AcquisitionAppService(broker)
    event_bus.register_event_listener(EventType.CommandResult, broker.on_result)
    outcomes = []
    event_bus.register_event_listener(EventType.TrialCompleted, lambda event: outcomes.append(event.data))

    async def stop(event):
        await acquisition.execute((AcquisitionCommand.stop_and_drain, event.data))

    event_bus.register_event_listener(EventType.StopAndDrain, stop)
    await event_bus.start()
    request = asyncio.create_task(service.handle_stop_and_drain())
    await asyncio.sleep(0.02)
    started = time.monotonic()
    processing_task = asyncio.create_task(processor.serve())
    try:
        receipt = await request
        assert time.monotonic() - started >= 0.4
        assert receipt.completed_trials == processor.completed_trials == len(outcomes) == 1
        assert outcomes[0].generation == "generation-1"
    finally:
        processor._should_stop = True
        await processing_task
        await event_bus.stop()


@pytest.mark.asyncio
async def test_acquisition_service_requires_structured_evidence_and_preserves_deadline():
    receipt = StreamDrainReceipt("g", "r", 3, 1, True)
    executor = MagicMock()
    executor.request = AsyncMock(return_value=CommandResult("id", "StopAndDrain", True, data=receipt.to_dict()))
    service = AcquisitionAppService(executor)

    assert await service.handle_stop_and_drain(timeout_s=42) == receipt
    executor.request.assert_awaited_once_with(EventType.StopAndDrain, timeout_s=42)
    executor.request.return_value = CommandResult("id", "StopAndDrain", True)
    with pytest.raises(RuntimeError, match="valid stream drain evidence"):
        await service.handle_stop_and_drain()


def test_drain_payloads_are_pickle_safe_and_result_mapping_preserves_receipt():
    barrier = _barrier()
    receipt = StreamDrainReceipt("g", "r", 1, 1, False)
    result = CommandResult("id", "StopAndDrain", True, data=receipt.to_dict())
    assert pickle.loads(pickle.dumps(barrier)) == barrier
    assert CommandResult.from_value(asdict(result)) == result
    assert CommandResult.from_value({**asdict(result), "data": []}) is None
    with pytest.raises(ValueError):
        StreamDrainReceipt.from_value({**receipt.to_dict(), "outputs_settled": True})


@pytest.mark.asyncio
async def test_shutdown_command_does_not_consume_more_data():
    processor = _processor()
    processor.command_queue.put((SignalProcessorCommand.should_stop, None))
    processor.data_manager.put_data(_chunk(0, start=True))

    await processor.serve()

    assert processor.data_manager.get_data(0).sequence_id == 0
    assert processor.current_epoch is None


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["stop_and_drain", "detach", "eof", "disconnect"])
async def test_terminal_barrier_retries_briefly_when_queue_saturated(trigger):
    gate = threading.Event()
    gate.set()
    data = DataManager(queue.Queue(maxsize=1), processing_active=gate)
    bus = _Bus()
    acquisition = AcquisitionRuntime(
        _Source(), queue.Queue(), data, bus,
        source_id="test-source",
        processing_active=gate,
        generation="generation-1", acquisition_revision="revision-1", engine_revision="engine",
    )
    acquisition._connected = acquisition._streaming = True
    data.put_data(_chunk(0))
    acquisition._last_sequence = acquisition._last_processing_sequence = 0
    popped = []

    async def consumer():
        await asyncio.sleep(0.04)
        popped.append(data.get_data(timeout=0.5))
        while True:
            item = data.get_data(timeout=0.05)
            if item is not None:
                popped.append(item)
                return
            await asyncio.sleep(0.01)

    consumer_task = asyncio.create_task(consumer())
    try:
        if trigger == "stop_and_drain":
            await acquisition.execute((AcquisitionCommand.stop_and_drain, CommandRequest("drain-retry")))
        elif trigger == "detach":
            identity = {"generation": "generation-1", "engine_revision": "engine", "expected_revision": "revision-1"}
            await acquisition.execute((AcquisitionCommand.detach_processing, CommandRequest("detach-retry", identity)))
        elif trigger == "eof":
            await acquisition._finish_stream()
        else:
            await acquisition._on_disconnect()
        await asyncio.wait_for(consumer_task, timeout=1.0)
    finally:
        if not consumer_task.done():
            consumer_task.cancel()

    assert popped[0].sequence_id == 0
    assert isinstance(popped[1], StreamBarrier)
    assert not [event for event in bus.events if event.type is EventType.ProcessingInputFault]
    assert not [event for event in bus.events if event.type is EventType.CommandResult and not event.data.ok]


@pytest.mark.asyncio
async def test_terminal_barrier_aborts_promptly_when_stop_event_is_set():
    gate = threading.Event()
    gate.set()
    stop_event = threading.Event()
    data = DataManager(queue.Queue(maxsize=1), processing_active=gate)
    bus = _Bus()
    acquisition = AcquisitionRuntime(
        _Source(), queue.Queue(), data, bus,
        source_id="test-source",
        processing_active=gate,
        stop_event=stop_event,
        generation="generation-1", acquisition_revision="revision-1", engine_revision="engine",
    )
    acquisition._connected = acquisition._streaming = True
    data.put_data(_chunk(0))
    acquisition._last_sequence = acquisition._last_processing_sequence = 0

    async def trigger_stop():
        await asyncio.sleep(0.03)
        stop_event.set()

    stopper = asyncio.create_task(trigger_stop())
    started = time.monotonic()
    await acquisition.execute((AcquisitionCommand.stop_and_drain, CommandRequest("abort-drain")))
    elapsed = time.monotonic() - started
    await stopper

    assert elapsed < 0.25
    assert not gate.is_set()
    result = next(event.data for event in bus.events if event.type is EventType.CommandResult)
    assert not result.ok
    assert result.command_id == "abort-drain"


@pytest.mark.asyncio
async def test_flush_processing_queue_emits_sentinel_barrier_on_saturated_queue():
    gate = threading.Event()
    gate.set()
    data = DataManager(queue.Queue(maxsize=1), processing_active=gate)
    bus = _Bus()
    acquisition = AcquisitionRuntime(
        _Source(), queue.Queue(), data, bus,
        source_id="test-source",
        processing_active=gate,
        generation="generation-1", acquisition_revision="revision-1", engine_revision="engine",
    )
    acquisition._connected = acquisition._streaming = True
    data.put_data(_chunk(0))
    popped = []

    async def consumer():
        await asyncio.sleep(0.03)
        while len(popped) < 2:
            item = data.get_data(timeout=0.05)
            if item is not None:
                popped.append(item)
            await asyncio.sleep(0.01)

    consumer_task = asyncio.create_task(consumer())
    await acquisition.execute((AcquisitionCommand.flush_processing_queue, "flush-123"))
    await asyncio.wait_for(consumer_task, timeout=1.0)

    assert not gate.is_set()
    assert popped[0].sequence_id == 0
    assert isinstance(popped[1], StreamBarrier)
    assert popped[1].command == "FlushProcessingQueue"
    assert popped[1].command_id == "flush-123"
    assert not [event for event in bus.events if event.type is EventType.ProcessingInputFault]


@pytest.mark.asyncio
async def test_disconnect_stop_module_drains_tail_epoch_before_stopping_worker():
    from omnibci.application.services.engine_service import NeuroEngineService

    event_bus = EventBus(queue.Queue())
    data = DataManager(queue.Queue())
    processor = _processor(decoder=_Decoder(delay=0.1), bus=event_bus, data=data)
    acquisition = AcquisitionRuntime(
        _Source(), queue.Queue(), data, event_bus,
        source_id="test-source",
        generation="generation-1", acquisition_revision="revision-1", engine_revision="engine",
    )
    acquisition._connected = acquisition._streaming = True
    acquisition._last_sequence = 1
    acquisition._last_processing_sequence = 1
    data.put_data(_chunk(0, start=True))
    data.put_data(_chunk(1))

    events_order = []
    outcomes = []

    graph = MagicMock()
    graph.dispatch.side_effect = event_bus.put_event
    graph.acquisition_worker.is_alive.return_value = True
    graph.signal_processing_worker.is_alive.return_value = True
    graph.is_module_running.side_effect = lambda m: (
        graph.acquisition_worker.is_alive() if m == "acquisition" else graph.signal_processing_worker.is_alive()
    )

    async def stop_worker(module):
        events_order.append(("stop_worker", module, len(outcomes)))
        graph.acquisition_worker.is_alive.return_value = False

    graph.stop_module = AsyncMock(side_effect=stop_worker)

    engine = NeuroEngineService(engine_factory=lambda _snapshot: graph)
    engine._engine = graph
    engine._running = engine._accepting_commands = True
    engine._engine_thread = MagicMock()
    engine._engine_thread.is_alive.return_value = True
    broker = CommandResultBroker(engine, timeout_s=3, admission=engine.admission)
    acq_service = AcquisitionAppService(broker, admission=engine.admission)
    engine._acquisition = acq_service

    event_bus.register_event_listener(EventType.CommandResult, broker.on_result)

    def on_trial(event):
        outcomes.append(event.data)
        events_order.append(("trial", len(outcomes)))

    event_bus.register_event_listener(EventType.TrialCompleted, on_trial)

    async def on_stop_and_drain(event):
        events_order.append(("stop_and_drain",))
        await acquisition.execute((AcquisitionCommand.stop_and_drain, event.data))

    event_bus.register_event_listener(EventType.StopAndDrain, on_stop_and_drain)
    await event_bus.start()
    processing_task = asyncio.create_task(processor.serve())
    try:
        await engine.stop_module("acquisition")
        assert len(outcomes) == 1
        assert events_order == [("stop_and_drain",), ("trial", 1), ("stop_worker", "acquisition", 1)]
        assert not engine.admission.requires_recovery("processing")
        assert not engine.admission.requires_recovery("acquisition")
    finally:
        processor._should_stop = True
        await processing_task
        await event_bus.stop()
