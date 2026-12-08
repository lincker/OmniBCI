"""Unit tests for Acquisition command dispatch, streaming, and state projection."""
from __future__ import annotations

import asyncio

import numpy as np
import pytest

from omnibci.infrastructure.acquisition.acquisition import (
    AcquisitionRuntime,
    AcquisitionCommand,
    AcquisitionCommandRejected,
)
from omnibci.application.events import (
    CommandFailureKind,
    CommandRequest,
    CommandResult,
)
from omnibci.domain.ports.acquisition import SourceChunk
from omnibci.domain.signal import SignalChunk
from omnibci.shared.events import EventType


def _sc(samples, events=None) -> SourceChunk:
    arr = np.asarray(samples)
    evt = np.zeros(arr.shape[1], dtype=np.int64) if events is None else np.asarray(events, dtype=np.int64)
    return SourceChunk(samples=arr, events=evt)


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Fakes — stand in for a SignalSource plugin, the command queue and the
# shared DataManager. Private device flags instrument calls; the runtime owns
# the public lifecycle projection.
# ---------------------------------------------------------------------------

class _FakeDataSource:
    trigger_mode = 'events'
    resume_mode = "restart-only"
    def __init__(self, chunks=None, fail_after=None):
        self.calls = []
        self._is_connected = False
        self._is_streaming = False
        self._chunks = list(chunks) if chunks is not None else []
        self._read_idx = 0
        # number of successful read_chunk() calls after which to raise
        # CancelledError, so fetch()'s loop terminates deterministically.
        self._fail_after = fail_after
        self._reads = 0

    @property
    def is_connected(self) -> bool:
        return self._is_connected

    @property
    def is_streaming(self) -> bool:
        return self._is_streaming

    async def connect(self) -> None:
        self.calls.append("connect")
        self._is_connected = True
        return None

    async def disconnect(self) -> None:
        self.calls.append("disconnect")
        self._is_connected = False
        return None

    async def start_stream(self) -> None:
        self.calls.append("start_stream")
        self._is_streaming = True
        return None

    async def stop_stream(self) -> None:
        self.calls.append("stop_stream")
        self._is_streaming = False
        return None

    async def read_chunk(self):
        if self._fail_after is not None and self._reads >= self._fail_after:
            raise asyncio.CancelledError
        self._reads += 1
        if self._read_idx < len(self._chunks):
            chunk = self._chunks[self._read_idx]
            self._read_idx += 1
            return chunk
        return _sc(np.zeros((2, 3)))

    async def observe(self):
        from omnibci.domain.ports.acquisition import SourceObservation
        self.calls.append("observe")
        return SourceObservation(native_text="Fake source", signal_info=None, native_event="final-row",
                                 provenance="protocol-defined", layout_error="No test layout")


class _FakeQueue:
    """Minimal mp.Queue stand-in (only the surface main_loop touches)."""

    def __init__(self, items=None):
        self._items = list(items) if items else []

    def empty(self) -> bool:
        return not self._items

    def get(self):
        return self._items.pop(0)

    def put(self, item) -> None:
        self._items.append(item)


class _FakeDataManager:
    def __init__(self):
        self.pushed = []

    def put_data(self, chunk) -> None:
        self.pushed.append(chunk)


def _acq(data_source=None, queue=None, data_manager=None) -> AcquisitionRuntime:
    return AcquisitionRuntime(
        data_source=data_source or _FakeDataSource(),
        command_queue=queue or _FakeQueue(),
        data_manager=data_manager or _FakeDataManager(),
        source_id="test-source",
    )


# ---------------------------------------------------------------------------
# Command dispatch
# ---------------------------------------------------------------------------

class TestAcquisitionCommandDispatch:
    def test_initial_source_is_disconnected_and_not_streaming(self):
        a = _acq()
        assert a.data_source.is_connected is False
        assert a.data_source.is_streaming is False
        assert a.fetch_task is None

    def test_connect_connects_source_without_starting_stream(self):
        a = _acq()
        _run(a.execute((AcquisitionCommand.connect, None)))
        assert a.data_source.calls == ["connect"]
        assert a.data_source.is_connected is True
        assert a.data_source.is_streaming is False
        assert a.fetch_task is None

    def test_disconnect_disconnects_source(self):
        a = _acq()
        _run(a.execute((AcquisitionCommand.connect, None)))
        _run(a.execute((AcquisitionCommand.disconnect, None)))
        assert a.data_source.calls == ["connect", "disconnect"]
        assert a.data_source.is_connected is False
        assert a.data_source.is_streaming is False
        assert a.fetch_task is None

    def test_disconnect_stops_stream_and_joins_fetch_task_before_success(self):
        async def scenario():
            source = _FakeDataSource(fail_after=0)
            a = _acq(data_source=source)
            await a.execute((AcquisitionCommand.connect, None))
            await a.execute((AcquisitionCommand.start_stream, None))
            task = a.fetch_task

            await a.execute((AcquisitionCommand.disconnect, None))

            assert source.calls == [
                "connect",
                "start_stream",
                "stop_stream",
                "disconnect",
            ]
            assert task.done()
            assert a.fetch_task is None
            assert source.is_connected is False
            assert source.is_streaming is False

        _run(scenario())

    def test_start_stream_when_connected_starts_source_and_creates_fetch_task(self):
        async def scenario():
            a = _acq(data_source=_FakeDataSource(fail_after=0))
            await a.execute((AcquisitionCommand.connect, None))
            await a.execute((AcquisitionCommand.start_stream, None))
            assert "start_stream" in a.data_source.calls
            assert a.data_source.is_streaming is True
            assert a.fetch_task is not None
            a.fetch_task.cancel()  # housekeeping so the loop tears down cleanly
        _run(scenario())

    def test_start_stream_while_disconnected_is_ignored(self):
        a = _acq()
        _run(a.execute((AcquisitionCommand.start_stream, None)))
        assert a.data_source.calls == []
        assert a.fetch_task is None
        assert a.data_source.is_connected is False
        assert a.data_source.is_streaming is False

    def test_confirmed_start_stream_rejects_when_not_connected(self):
        bus = _SpyBus()
        a = AcquisitionRuntime(
            data_source=_FakeDataSource(),
            command_queue=_FakeQueue(),
            data_manager=_FakeDataManager(),
            event_bus=bus,
            source_id="test-source",
        )

        _run(a.execute((
            AcquisitionCommand.start_stream,
            CommandRequest(command_id="cmd-1"),
        )))

        results = [e.data for e in bus.events if e.type == EventType.CommandResult]
        assert results == [CommandResult(
            command_id="cmd-1",
            command="StartStream",
            ok=False,
            message="Cannot start stream before the data source is connected",
            error_code="DATA_SOURCE_NOT_CONNECTED",
            failure_kind=CommandFailureKind.REJECTED,
        )]

    def test_confirmed_connect_emits_state_before_success(self):
        bus = _SpyBus()
        a = AcquisitionRuntime(
            data_source=_FakeDataSource(),
            command_queue=_FakeQueue(),
            data_manager=_FakeDataManager(),
            event_bus=bus,
            source_id="test-source",
        )

        _run(a.execute((
            AcquisitionCommand.connect,
            CommandRequest(command_id="cmd-2"),
        )))

        assert [e.type for e in bus.events] == [
            EventType.AcquisitionState,
            EventType.CommandResult,
        ]
        assert bus.events[0].data.connected is True
        assert bus.events[0].data.streaming is False
        assert bus.events[-1].data.ok is True

    def test_confirmed_internal_failure_is_not_reported_as_rejection(self):
        class _BrokenSource(_FakeDataSource):
            async def connect(self):
                raise OSError("device unavailable")

        bus = _SpyBus()
        a = AcquisitionRuntime(
            data_source=_BrokenSource(),
            command_queue=_FakeQueue(),
            data_manager=_FakeDataManager(),
            event_bus=bus,
            source_id="test-source",
        )

        _run(a.execute((
            AcquisitionCommand.connect,
            CommandRequest(command_id="cmd-failed"),
        )))

        result = next(e.data for e in bus.events if e.type == EventType.CommandResult)
        assert result.ok is False
        assert result.error_code == "OSError"
        assert result.failure_kind is CommandFailureKind.EXECUTION_FAILED

    def test_stop_stream_stops_source_and_cancels_fetch_task(self):
        async def scenario():
            a = _acq(data_source=_FakeDataSource(fail_after=0))
            await a.execute((AcquisitionCommand.connect, None))
            await a.execute((AcquisitionCommand.start_stream, None))
            task = a.fetch_task
            await a._on_stop_stream()
            await asyncio.sleep(0)  # let the cancellation propagate one loop turn
            assert "stop_stream" in a.data_source.calls
            assert a.data_source.is_connected is True
            assert a.data_source.is_streaming is False
            assert task.cancelled() or task.done()
            assert a.fetch_task is None
        _run(scenario())

    def test_stop_stream_joins_orphan_fetch_task_when_source_already_stopped(self):
        async def scenario():
            a = _acq()
            a.fetch_task = asyncio.create_task(asyncio.Event().wait())
            task = a.fetch_task

            await a._on_stop_stream()

            assert task.done()
            assert a.fetch_task is None

        _run(scenario())

    def test_stop_acquisition_sets_should_exit(self):
        a = _acq()
        assert a.should_exit is False
        _run(a.execute((AcquisitionCommand.stop_acquisition, None)))
        assert a.should_exit is True

    def test_get_metadata_queries_source(self):
        a = _acq()
        _run(a.execute((AcquisitionCommand.connect, None)))
        _run(a.execute((AcquisitionCommand.get_metadata, None)))
        assert a.data_source.calls == ["connect", "observe"]


# ---------------------------------------------------------------------------
# fetch() loop
# ---------------------------------------------------------------------------

class TestAcquisitionFetch:
    def test_fetch_wraps_chunks_into_signalchunk_with_increasing_sequence(self):
        chunks = [_sc(np.ones((2, 3)) * i) for i in range(3)]
        dm = _FakeDataManager()
        a = _acq(
            data_source=_FakeDataSource(chunks=chunks, fail_after=3),
            data_manager=dm,
        )
        _run(a.fetch())
        assert len(dm.pushed) == 3
        assert all(isinstance(c, SignalChunk) for c in dm.pushed)
        assert [c.sequence_id for c in dm.pushed] == [0, 1, 2]
        assert all(c.timestamp > 0 for c in dm.pushed)

    def test_fetch_enforces_fixed_sample_dtype_per_stream_run(self):
        chunks = [
            _sc(np.ones((2, 3), dtype=np.float32)),
            _sc(np.ones((2, 3), dtype=np.float64)),
        ]
        dm = _FakeDataManager()
        a = _acq(data_source=_EOFDataSource(chunks=chunks), data_manager=dm)
        a._connected = a._streaming = True
        _run(a.fetch())
        assert len(dm.pushed) == 1
        assert dm.pushed[0].samples.dtype == np.float32
        assert a._fetch_failure and "sample dtype" in a._fetch_failure

        # Starting a fresh stream resets the expected sample dtype.
        fresh_source = _EOFDataSource(chunks=[_sc(np.ones((2, 3), dtype=np.int32))])
        fresh_dm = _FakeDataManager()
        fresh = _acq(data_source=fresh_source, data_manager=fresh_dm)
        async def run_two():
            await fresh._on_connect()
            await fresh._on_start_stream()
            await fresh.fetch_task
            fresh_source._chunks = [_sc(np.ones((2, 3), dtype=np.float64))]
            fresh_source._read_idx = 0
            await fresh._on_start_stream()
            await fresh.fetch_task
        _run(run_two())
        assert [c.samples.dtype for c in fresh_dm.pushed] == [np.dtype(np.int32), np.dtype(np.float64)]

    def test_fetch_preserves_fortran_strided_nan_and_float32_large_event(self):
        base = np.asfortranarray(np.arange(24, dtype=np.float32).reshape(2, 12))
        strided = base[:, ::3]  # shape (2, 4), Fortran & strided
        strided[0, 1] = np.nan
        events = np.array([0, 16_777_217, 0, 2**53 - 1], dtype=np.int64)
        dm = _FakeDataManager()
        a = _acq(data_source=_EOFDataSource(chunks=[SourceChunk(samples=strided, events=events)]), data_manager=dm)
        a._connected = a._streaming = True
        _run(a.fetch())
        assert a._fetch_failure is None
        assert len(dm.pushed) == 1
        delivered = dm.pushed[0]
        assert delivered.samples.dtype == np.float32
        assert np.isnan(delivered.samples[0, 1])
        assert delivered.events.tolist() == [0, 16_777_217, 0, 2**53 - 1]

    def test_fetch_stops_silently_on_cancel(self):
        dm = _FakeDataManager()
        a = _acq(data_source=_FakeDataSource(fail_after=0), data_manager=dm)
        _run(a.fetch())  # raises CancelledError on first read → swallowed
        assert dm.pushed == []


# ---------------------------------------------------------------------------
# shutdown()
# ---------------------------------------------------------------------------

class TestAcquisitionShutdown:
    def test_shutdown_disconnects_when_connected(self):
        a = _acq()
        _run(a.execute((AcquisitionCommand.connect, None)))
        _run(a.shutdown())
        assert a.data_source.calls == ["connect", "disconnect"]

    def test_shutdown_cleans_up_even_when_connection_was_not_confirmed(self):
        a = _acq()
        _run(a.shutdown())
        assert a.data_source.calls == ["disconnect"]


# ---------------------------------------------------------------------------
# Scheme A: state projection — the worker emits an AcquisitionSnapshot on
# every state transition.
# ---------------------------------------------------------------------------

class _SpyBus:
    def __init__(self):
        self.events = []

    def put_event(self, event) -> None:
        self.events.append(event)


class _EOFDataSource(_FakeDataSource):
    trigger_mode = 'events'
    resume_mode = "restart-only"
    """Plays out its chunks, then signals a clean end of stream (None)."""

    async def read_chunk(self):
        if self._read_idx < len(self._chunks):
            chunk = self._chunks[self._read_idx]
            self._read_idx += 1
            return chunk
        return None


class TestStateProjectionEmission:
    def _make(self, source):
        from omnibci.infrastructure.acquisition.acquisition import AcquisitionRuntime
        bus = _SpyBus()
        acq = AcquisitionRuntime(
            data_source=source,
            command_queue=_FakeQueue(),
            data_manager=_FakeDataManager(),
            event_bus=bus,
            source_id="test-source",
        )
        return acq, bus

    def _snaps(self, bus):
        from omnibci.shared.events import EventType
        return [(e.data.connected, e.data.streaming)
                for e in bus.events if e.type == EventType.AcquisitionState]

    def test_connect_and_stream_emit_snapshots(self):
        source = _FakeDataSource()
        acq, bus = self._make(source)
        _run(acq._on_connect())
        assert self._snaps(bus)[-1] == (True, False)
        _run(acq._on_stop_stream())
        assert self._snaps(bus)[-1] == (True, False)

    def test_snapshots_identify_reconnections_even_when_both_are_connected(self):
        acq, bus = self._make(_FakeDataSource())
        _run(acq._on_connect())
        first = bus.events[-1].data
        assert first.connection_id == acq.connection_id
        assert first.connection_id
        _run(acq._on_connect())
        assert bus.events[-1].data.connection_id == first.connection_id
        _run(acq._on_disconnect())
        assert bus.events[-1].data.connection_id is None
        _run(acq._on_connect())
        second = bus.events[-1].data
        assert first.connected and second.connected
        assert second.connection_id == acq.connection_id
        assert first.connection_id != second.connection_id

    def test_source_flags_do_not_establish_a_host_connection(self):
        source = _FakeDataSource()
        source._is_connected = True
        acq, bus = self._make(source)
        assert acq.connection_id is None

        _run(acq._on_connect())

        assert source.calls == ["connect"]
        assert self._snaps(bus) == [(True, False)]
        assert acq.connection_id
        assert bus.events[-1].data.connection_id == acq.connection_id

    def test_eof_closes_stream_and_emits_truth(self):
        """EOF stops the source and projects streaming=False to clients."""
        source = _EOFDataSource(chunks=[_sc(np.ones((2, 3)))])
        acq, bus = self._make(source)
        _run(acq._on_connect())

        async def start_and_drain():
            await acq._on_start_stream()
            await acq.fetch_task

        _run(start_and_drain())
        assert "stop_stream" in source.calls          # EOF closes the stream cleanly
        assert source.is_streaming is False
        assert self._snaps(bus)[-1] == (True, False)  # projection reflects source truth

    def test_start_stream_when_not_connected_reports_truth(self):
        source = _FakeDataSource()
        acq, bus = self._make(source)          # never connected
        with pytest.raises(AcquisitionCommandRejected):
            _run(acq._on_start_stream())
        assert "start_stream" not in source.calls
        assert self._snaps(bus)[-1] == (False, False)

    def test_no_bus_is_silent_noop(self):
        from omnibci.infrastructure.acquisition.acquisition import AcquisitionRuntime
        acq = AcquisitionRuntime(
            data_source=_FakeDataSource(),
            command_queue=_FakeQueue(),
            data_manager=_FakeDataManager(),
            source_id="test-source",
        )
        _run(acq._on_connect())   # must not raise despite event_bus=None


def _counter_runtime(chunks, sink=None):
    from queue import Queue
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    source = SimpleNamespace(
        trigger_mode="events", resume_mode="restart-only",
        read_chunk=AsyncMock(side_effect=[*chunks, None]),
        stop_stream=AsyncMock(),
    )
    acquisition = AcquisitionRuntime(source, Queue(), sink or SimpleNamespace(put_data=lambda _: None),
                                     source_id="test")
    acquisition._connected = acquisition._streaming = True
    return acquisition


@pytest.mark.asyncio
async def test_stream_counts_reset_but_chunk_sequence_continues():
    from unittest.mock import AsyncMock

    acq = _counter_runtime([_sc(np.zeros((2, 4))), _sc(np.zeros((2, 1)))])
    await acq.fetch()
    assert (acq.stream_chunk_count, acq.stream_sample_count, acq._last_sequence) == (2, 5, 1)
    acq.data_source.read_chunk = AsyncMock(side_effect=[_sc(np.zeros((2, 2))), None])
    await acq.fetch()
    assert (acq.stream_chunk_count, acq.stream_sample_count, acq._last_sequence) == (1, 2, 2)
    fresh = _counter_runtime([])
    assert (fresh.stream_chunk_count, fresh.stream_sample_count, fresh._last_sequence) == (0, 0, -1)


@pytest.mark.asyncio
async def test_rejected_main_delivery_does_not_increment_counts():
    from types import SimpleNamespace

    def reject(_):
        raise RuntimeError("main queue rejected the chunk")

    acq = _counter_runtime([_sc(np.zeros((2, 7)))], SimpleNamespace(put_data=reject))
    await acq.fetch()
    assert (acq.stream_chunk_count, acq.stream_sample_count, acq._last_sequence) == (0, 0, -1)
    assert "main queue rejected" in acq._fetch_failure


@pytest.mark.asyncio
@pytest.mark.parametrize("reconnect", [False, True])
async def test_eof_boundary_separates_reads_without_waiting_for_processing(reconnect, monkeypatch):
    from pathlib import Path
    from queue import Queue
    from threading import Event as ThreadEvent
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from omnibci.application.events import ProcessingInputStart, SignalPreparationReceipt
    from omnibci.infrastructure.ipc.data_manager import DataManager
    from omnibci.infrastructure.plugins.acquisition.file.reader import FileReader
    from tests.infrastructure.test_stream_drain import _Decoder, _processor

    from omnibci.sdk import PluginContext
    samples = np.array([[10, 11, 12, 13]], dtype=np.float64)
    markers = np.array([1, 0, 0, 0], dtype=np.int64)
    source = FileReader(PluginContext(parameters={"data_file_path": "test.cnt", "file_reader_chunk_size": 2}, resource_root=Path(__file__).parent))

    async def read_chunk(*, start, end):
        return SourceChunk(samples=samples[:, start:end], events=markers[start:end]) if start < samples.shape[1] else None

    async def connect():
        source.reader_adapter = SimpleNamespace(read_chunk=read_chunk, close=AsyncMock())

    monkeypatch.setattr(source, "connect", connect)
    gate = ThreadEvent()
    gate.set()
    data = DataManager(Queue(), gate)
    events = []
    bus = SimpleNamespace(put_event=events.append)
    acquisition = AcquisitionRuntime(source, Queue(), data, bus, source_id="file_reader",
                                     generation="generation-1",
                                     acquisition_revision="revision-1", engine_revision="engine",
                                     processing_active=gate)
    decoder = _Decoder(samples=10)
    processor = _processor(decoder=decoder, bus=bus, data=data)
    processor._signal_receipt = acquisition._processing_receipt = SignalPreparationReceipt(
        "generation-1", "revision-1", "revision-1", "engine", "connection", "a" * 64, "b" * 64, "input-one",
    )
    try:
        await acquisition._on_connect()
        await acquisition._on_start_stream()
        await acquisition.fetch_task
        await processor._current_state.run()
        assert processor.current_epoch is not None
        assert not data.empty()
        if reconnect:
            await acquisition._on_disconnect()
            await acquisition._on_connect()
            data.put_data(ProcessingInputStart("reattach", processor._signal_receipt, acquisition._last_sequence))
            gate.set()
        await acquisition._on_start_stream()
        await acquisition.fetch_task
        while not data.empty():
            await processor._current_state.run()
        assert decoder.calls == 0
        assert processor.completed_trials == 0
        assert processor.current_epoch is None
        records = [event.data for event in events if event.type is EventType.EpochProcessed]
        assert len(records) == 2
        assert all(record.status == "interrupted" and record.reason == "stream_stop" for record in records)
    finally:
        await acquisition.shutdown()


@pytest.mark.asyncio
async def test_main_loop_wakes_immediately_on_blocking_command_queue(monkeypatch):
    from queue import Queue
    import time

    cmd_queue = Queue()
    acq = AcquisitionRuntime(
        data_source=_FakeDataSource(),
        command_queue=cmd_queue,
        data_manager=_FakeDataManager(),
        source_id="test",
    )
    monkeypatch.setattr(acq, "_COMMAND_WAIT_S", 2.0)

    loop_task = asyncio.create_task(acq.main_loop())
    try:
        await asyncio.sleep(0.02)
        t0 = time.perf_counter()
        cmd_queue.put((AcquisitionCommand.connect, None))
        cmd_queue.put((AcquisitionCommand.stop_acquisition, None))
        await asyncio.wait_for(loop_task, timeout=0.5)
        assert time.perf_counter() - t0 < 0.5
        assert "connect" in acq.data_source.calls
    finally:
        acq.should_exit = True
        if not loop_task.done():
            await asyncio.wait_for(loop_task, timeout=2.5)
