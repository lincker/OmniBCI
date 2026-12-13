"""Direct unit tests for MetadataInspector, ProcessingAttachmentController, and AcquisitionRuntime delegation."""
from __future__ import annotations

import asyncio
from queue import Full, Queue
from types import SimpleNamespace
from typing import Literal

import numpy as np
import pytest

from omnibci.application.events import (
    CommandFailureKind,
    CommandRequest,
    ProcessingInputStart,
    SignalPreparationReceipt,
    StreamBarrier,
)
from omnibci.application.source_metadata import source_fingerprint
from omnibci.domain.ports.acquisition import SignalSource, SourceChunk
from omnibci.domain.signal import SignalChunk
from omnibci.domain.signal_info import ChannelDescriptor, SignalInfo
from omnibci.infrastructure.acquisition.acquisition import (
    AcquisitionCommand,
    AcquisitionRuntime,
)
from omnibci.infrastructure.acquisition.metadata_inspector import (
    AcquisitionCommandRejected,
    MetadataInspector,
)
from omnibci.infrastructure.acquisition.processing_attachment import (
    ProcessingAttachmentController,
)
from omnibci.shared.events import Event, EventType


class _Flag:
    def __init__(self, initial: bool = False) -> None:
        self._set = initial

    def is_set(self) -> bool:
        return self._set

    def set(self) -> None:
        self._set = True

    def clear(self) -> None:
        self._set = False


class _StubSource(SignalSource):
    trigger_mode: Literal["events", "level"] = "events"
    resume_mode = "live-current"
    provenance = "device-reported"

    def __init__(self, info: SignalInfo | Exception, native: str | Exception = "raw-info") -> None:
        self._info = info
        self._native = native
        self.observe_calls = 0

    async def connect(self) -> None:
        pass

    async def disconnect(self) -> None:
        pass

    async def start_stream(self) -> None:
        pass

    async def stop_stream(self) -> None:
        pass

    async def read_chunk(self) -> SourceChunk | None:
        return None

    async def observe(self) -> SignalInfo:
        self.observe_calls += 1
        if isinstance(self._info, Exception):
            raise self._info
        return self._info

    def native_metadata(self) -> str:
        if isinstance(self._native, Exception):
            raise self._native
        return self._native


def _sample_info(sample_rate: float = 250.0) -> SignalInfo:
    return SignalInfo(
        sample_rate=sample_rate,
        channels=(
            ChannelDescriptor("O1", signal_type="eeg", unit="uV", index=0, channel_id="ch-0"),
        ),
    )


@pytest.mark.asyncio
async def test_metadata_inspector_caches_refreshes_and_invokes_refresh_hook() -> None:
    source = _StubSource(_sample_info(250.0), native="header-v1")
    connection_id: str | None = None
    inspector = MetadataInspector(
        lambda: source,
        source_id_provider=lambda: "test.source/default@1.0.0",
        provenance_provider=lambda: "device-reported",
        connection_id_provider=lambda: connection_id,
    )
    refresh_hooks = 0

    with pytest.raises(AcquisitionCommandRejected) as disconnected:
        await inspector.inspect(connected=False, streaming=False, fetch_active=False)
    assert disconnected.value.code == "DATA_SOURCE_NOT_CONNECTED"

    connection_id = "conn-1"
    first = await inspector.inspect(
        connected=True,
        streaming=False,
        fetch_active=False,
        on_refresh_complete=lambda: None,
    )
    assert source.observe_calls == 1
    assert first["metadata"] == "header-v1"
    assert first["descriptor"]["sample_rate"] == 250.0

    # Cached response stays available while streaming unless refresh=True.
    cached = await inspector.inspect(
        connected=True, streaming=True, fetch_active=True, refresh=False,
    )
    assert cached == first
    assert source.observe_calls == 1

    with pytest.raises(AcquisitionCommandRejected) as streaming_refresh:
        await inspector.inspect(
            connected=True, streaming=True, fetch_active=True, refresh=True,
        )
    assert streaming_refresh.value.code == "METADATA_REQUIRES_STOP"

    # Refresh replaces observation and calls on_refresh_complete even when observe fails.
    source._info = TimeoutError("slow device")

    def mark_hook() -> None:
        nonlocal refresh_hooks
        refresh_hooks += 1

    with pytest.raises(AcquisitionCommandRejected) as timed_out:
        await inspector.inspect(
            connected=True,
            streaming=False,
            fetch_active=False,
            refresh=True,
            on_refresh_complete=mark_hook,
        )
    assert timed_out.value.code == "SOURCE_METADATA_TIMEOUT"
    assert inspector.observation is None
    assert refresh_hooks == 1

    # Layout errors and failing diagnostic text still produce a bounded observation.
    source._info = ValueError("unsupported channel layout")
    source._native = RuntimeError("diagnostic unavailable")
    degraded = await inspector.inspect(
        connected=True, streaming=False, fetch_active=False,
    )
    assert degraded["descriptor"] is None
    assert degraded["descriptor_error"] == "unsupported channel layout"
    assert degraded["metadata"] == ""


@pytest.mark.asyncio
async def test_processing_attachment_controller_lifecycle_barriers_and_faults() -> None:
    pushed: list[object] = []
    results: list[tuple[CommandRequest, str, dict]] = []
    bus_events: list[Event] = []
    flag = _Flag(False)
    full_on_put = False

    class _Sink:
        def put_data(self, item: object) -> bool:
            if full_on_put:
                raise Full
            pushed.append(item)
            return True

    sink = _Sink()
    bus = SimpleNamespace(put_event=bus_events.append)

    def emit_result(request: CommandRequest, command: str, **kwargs) -> None:
        results.append((request, command, kwargs))

    controller = ProcessingAttachmentController(
        data_manager_provider=lambda: sink,
        event_bus_provider=lambda: bus,
        processing_active_provider=lambda: flag,
        emit_result=emit_result,
        stop_requested=lambda: False,
        generation_provider=lambda: "gen-1",
        acquisition_revision_provider=lambda: "a" * 64,
        engine_revision_provider=lambda: "e" * 64,
        initial_sequence=3,
        barrier_timeout_s=lambda: 0.05,
        flush_timeout_s=lambda: 0.05,
        barrier_poll_s=lambda: 0.005,
    )

    source = _StubSource(_sample_info(250.0))
    inspector = MetadataInspector(
        lambda: source,
        source_id_provider=lambda: "test.source/default@1.0.0",
        provenance_provider=lambda: "device-reported",
        connection_id_provider=lambda: "conn-1",
    )
    meta = await inspector.inspect(connected=True, streaming=False, fetch_active=False)
    receipt = SignalPreparationReceipt(
        generation="gen-1",
        acquisition_revision="a" * 64,
        processing_revision="p" * 64,
        engine_revision="e" * 64,
        connection_id="conn-1",
        source_fingerprint=source_fingerprint(meta["descriptor"]),
        plan_fingerprint="f" * 64,
        input_id="input-1",
    )

    # Attach enqueues ProcessingInputStart synchronously and activates delivery gate.
    controller.attach(
        CommandRequest("attach-1", receipt.to_dict()),
        last_sequence=10,
        connection_id="conn-1",
        observation=inspector.observation,
        descriptor_provider=lambda: meta["descriptor"],
    )
    assert flag.is_set() is True
    assert controller.receipt == receipt
    assert controller.last_processing_sequence == 10
    assert isinstance(pushed[-1], ProcessingInputStart)
    assert pushed[-1].last_sequence == 10

    # Chunk delivery updates last_processing_sequence.
    chunk = SignalChunk(
        timestamp=1,
        sequence_id=11,
        chunk=SourceChunk(samples=np.zeros((1, 4), dtype=np.float32), events=np.zeros(4, dtype=np.int64)),
    )
    controller.deliver_chunk(chunk)
    assert controller.last_processing_sequence == 11
    assert pushed[-1] is chunk

    # Detach closes flag synchronously and enqueues StreamBarrier with last_processing_sequence.
    await controller.detach(
        CommandRequest("detach-1", {"generation": "gen-1", "engine_revision": "e" * 64, "expected_revision": "a" * 64}),
        last_sequence=11,
    )
    assert flag.is_set() is False
    assert controller.receipt is None
    assert isinstance(pushed[-1], StreamBarrier)
    assert pushed[-1].last_sequence == 11
    assert pushed[-1].input_id == "input-1"

    # Detached stop_and_drain emits immediate StreamDrainReceipt with current last_sequence.
    await controller.stop_and_drain(CommandRequest("drain-1"), last_sequence=15)
    assert results[-1][1] == EventType.StopAndDrain.name
    assert results[-1][2]["ok"] is True
    assert results[-1][2]["data"]["last_sequence"] == 15

    # Re-attach then trigger queue-full fault during chunk delivery.
    controller.attach(
        CommandRequest("attach-2", receipt.to_dict()),
        last_sequence=15,
        connection_id="conn-1",
        observation=inspector.observation,
        descriptor_provider=lambda: meta["descriptor"],
    )
    full_on_put = True
    controller.deliver_chunk(chunk)
    assert controller.failed is True
    assert controller.receipt is None
    assert flag.is_set() is False
    assert bus_events[-1].type is EventType.ProcessingInputFault
    assert bus_events[-1].data["input_id"] == "input-1"

    # After fault, stop_and_drain rejects instead of confirming drain.
    with pytest.raises(AcquisitionCommandRejected) as failed_drain:
        await controller.stop_and_drain(CommandRequest("drain-2"), last_sequence=15)
    assert failed_drain.value.code == "PROCESSING_INPUT_FAILED"

    # Re-attach rejected when queue stays full emits EXECUTION_FAILED + fault.
    controller.failed = False
    controller.attach(
        CommandRequest("attach-3", receipt.to_dict()),
        last_sequence=16,
        connection_id="conn-1",
        observation=inspector.observation,
        descriptor_provider=lambda: meta["descriptor"],
    )
    assert results[-1][2]["ok"] is False
    assert results[-1][2]["error_code"] == "PROCESSING_INPUT_QUEUE_FULL"
    assert results[-1][2]["failure_kind"] is CommandFailureKind.EXECUTION_FAILED


@pytest.mark.asyncio
async def test_runtime_identity_mutation_rejects_stale_receipt_and_tags_barriers_and_faults() -> None:
    pushed: list[object] = []
    bus_events: list[Event] = []

    class _Sink:
        def put_data(self, item: object) -> None:
            pushed.append(item)

    runtime = AcquisitionRuntime(
        data_source=_StubSource(_sample_info(250.0)),
        command_queue=Queue(),
        data_manager=_Sink(),
        event_bus=SimpleNamespace(put_event=bus_events.append),
        source_id="test.source/default@1.0.0",
        generation="gen-1",
        acquisition_revision="a" * 64,
        engine_revision="e" * 64,
        processing_active=_Flag(False),
    )
    await runtime.execute((AcquisitionCommand.connect, CommandRequest("c-conn")))
    await runtime.execute((AcquisitionCommand.get_metadata, CommandRequest("c-meta")))
    assert runtime.connection_id is not None
    fp = source_fingerprint(runtime._metadata_response()["descriptor"])

    stale_receipt = SignalPreparationReceipt(
        generation="gen-1",
        acquisition_revision="a" * 64,
        processing_revision="p" * 64,
        engine_revision="e" * 64,
        connection_id=runtime.connection_id,
        source_fingerprint=fp,
        plan_fingerprint="f" * 64,
        input_id="stale-input",
    )

    # Mutate live runtime identity after construction.
    runtime.generation = "gen-2"
    runtime.acquisition_revision = "b" * 64
    runtime.engine_revision = "d" * 64

    await runtime.execute((AcquisitionCommand.attach_processing, CommandRequest("a-stale", stale_receipt.to_dict())))
    assert bus_events[-1].data.ok is False
    assert bus_events[-1].data.error_code == "PROCESSING_INPUT_REJECTED"
    assert runtime.processing_active.is_set() is False

    current_receipt = SignalPreparationReceipt(
        generation="gen-2",
        acquisition_revision="b" * 64,
        processing_revision="p" * 64,
        engine_revision="d" * 64,
        connection_id=runtime.connection_id,
        source_fingerprint=fp,
        plan_fingerprint="f" * 64,
        input_id="live-input",
    )
    await runtime.execute((AcquisitionCommand.attach_processing, CommandRequest("a-live", current_receipt.to_dict())))
    assert runtime.processing_active.is_set() is True

    await runtime.execute((
        AcquisitionCommand.detach_processing,
        CommandRequest("d-live", {"generation": "gen-2", "engine_revision": "d" * 64, "expected_revision": "b" * 64}),
    ))
    barrier = pushed[-1]
    assert isinstance(barrier, StreamBarrier)
    assert barrier.generation == "gen-2"
    assert barrier.acquisition_revision == "b" * 64
    assert barrier.engine_revision == "d" * 64

    runtime._fail_processing_input("forced fault", receipt=current_receipt)
    fault = bus_events[-1]
    assert fault.type is EventType.ProcessingInputFault
    assert fault.data["generation"] == "gen-2"
    assert fault.data["acquisition_revision"] == "b" * 64
    assert fault.data["engine_revision"] == "d" * 64


@pytest.mark.asyncio
async def test_metadata_refresh_tracks_replaced_runtime_source_and_faults_stale_processing() -> None:
    pushed: list[object] = []
    bus_events: list[Event] = []

    class _Sink:
        def put_data(self, item: object) -> None:
            pushed.append(item)

    runtime = AcquisitionRuntime(
        data_source=_StubSource(_sample_info(250.0), native="src-250"),
        command_queue=Queue(),
        data_manager=_Sink(),
        event_bus=SimpleNamespace(put_event=bus_events.append),
        source_id="test.source/default@1.0.0",
        generation="gen-1",
        acquisition_revision="a" * 64,
        engine_revision="e" * 64,
        processing_active=_Flag(False),
    )
    await runtime.execute((AcquisitionCommand.connect, CommandRequest("c-conn")))
    await runtime.execute((AcquisitionCommand.get_metadata, CommandRequest("c-meta-1")))
    assert runtime.connection_id is not None
    receipt = SignalPreparationReceipt(
        generation="gen-1",
        acquisition_revision="a" * 64,
        processing_revision="p" * 64,
        engine_revision="e" * 64,
        connection_id=runtime.connection_id,
        source_fingerprint=source_fingerprint(runtime._metadata_response()["descriptor"]),
        plan_fingerprint="f" * 64,
        input_id="input-250",
    )
    await runtime.execute((AcquisitionCommand.attach_processing, CommandRequest("a-250", receipt.to_dict())))
    assert runtime.processing_active.is_set() is True

    # Replace runtime.data_source and runtime.source_id with a 500 Hz source.
    runtime.data_source = _StubSource(_sample_info(500.0), native="src-500")
    runtime.source_id = "test.source/replaced@2.0.0"

    await runtime.execute((AcquisitionCommand.get_metadata, CommandRequest("c-meta-2", {"refresh": True})))
    result_event = bus_events[-1]
    assert result_event.type is EventType.CommandResult
    assert result_event.data.ok is True
    assert result_event.data.data["source_id"] == "test.source/replaced@2.0.0"
    assert result_event.data.data["descriptor"]["sample_rate"] == 500.0
    assert runtime.processing_active.is_set() is False
    assert runtime._processing_failed is True
    assert any(event.type is EventType.ProcessingInputFault for event in bus_events)


@pytest.mark.asyncio
async def test_terminal_barrier_retries_deliver_to_replaced_data_manager() -> None:
    bus_events: list[Event] = []

    class _FullSink:
        def put_data(self, _item: object) -> None:
            raise Full

    class _ReadySink:
        def __init__(self) -> None:
            self.items: list[object] = []

        def put_data(self, item: object) -> None:
            self.items.append(item)

    runtime = AcquisitionRuntime(
        data_source=_StubSource(_sample_info(250.0)),
        command_queue=Queue(),
        data_manager=_FullSink(),
        event_bus=SimpleNamespace(put_event=bus_events.append),
        source_id="test.source/default@1.0.0",
        generation="gen-1",
        acquisition_revision="a" * 64,
        engine_revision="e" * 64,
        processing_active=_Flag(True),
    )
    runtime.BARRIER_ENQUEUE_TIMEOUT_S = 0.2
    runtime.FLUSH_ENQUEUE_TIMEOUT_S = 0.2
    runtime._BARRIER_POLL_S = 0.005

    async def swap_sink_soon() -> _ReadySink:
        ready = _ReadySink()
        await asyncio.sleep(0.015)
        runtime.data_manager = ready
        return ready

    # 1. stop_and_drain barrier
    runtime.data_manager = _FullSink()
    swap = asyncio.create_task(swap_sink_soon())
    await runtime.execute((AcquisitionCommand.stop_and_drain, CommandRequest("drain-swap")))
    ready_drain = await swap
    assert any(isinstance(item, StreamBarrier) and item.command_id == "drain-swap" for item in ready_drain.items)

    # 2. detach_processing barrier
    runtime.processing_active.set()
    runtime.data_manager = _FullSink()
    swap = asyncio.create_task(swap_sink_soon())
    await runtime.execute((
        AcquisitionCommand.detach_processing,
        CommandRequest("detach-swap", {"generation": "gen-1", "engine_revision": "e" * 64, "expected_revision": "a" * 64}),
    ))
    ready_detach = await swap
    assert any(isinstance(item, StreamBarrier) and item.command_id == "detach-swap" for item in ready_detach.items)

    # 3. publish_source_boundary barrier
    runtime.processing_active.set()
    runtime.data_manager = _FullSink()
    swap = asyncio.create_task(swap_sink_soon())
    await runtime._publish_source_boundary(detach=True)
    ready_boundary = await swap
    assert any(isinstance(item, StreamBarrier) and item.command == EventType.DetachProcessingInput.name for item in ready_boundary.items)

    # 4. flush_processing_queue sentinel
    runtime.data_manager = _FullSink()
    swap = asyncio.create_task(swap_sink_soon())
    await runtime.execute((AcquisitionCommand.flush_processing_queue, "flush-tok"))
    ready_flush = await swap
    assert any(isinstance(item, StreamBarrier) and item.command == "FlushProcessingQueue" for item in ready_flush.items)


@pytest.mark.asyncio
async def test_descriptor_projection_error_during_attach_returns_rejected_command_result(monkeypatch) -> None:
    bus_events: list[Event] = []

    class _Sink:
        def put_data(self, _item: object) -> None:
            return None

    runtime = AcquisitionRuntime(
        data_source=_StubSource(_sample_info(250.0)),
        command_queue=Queue(),
        data_manager=_Sink(),
        event_bus=SimpleNamespace(put_event=bus_events.append),
        source_id="test.source/default@1.0.0",
        generation="gen-1",
        acquisition_revision="a" * 64,
        engine_revision="e" * 64,
        processing_active=_Flag(False),
    )
    await runtime.execute((AcquisitionCommand.connect, CommandRequest("c-conn")))
    await runtime.execute((AcquisitionCommand.get_metadata, CommandRequest("c-meta")))
    assert runtime.connection_id is not None
    receipt = SignalPreparationReceipt(
        generation="gen-1",
        acquisition_revision="a" * 64,
        processing_revision="p" * 64,
        engine_revision="e" * 64,
        connection_id=runtime.connection_id,
        source_fingerprint="0" * 64,
        plan_fingerprint="f" * 64,
        input_id="input-err",
    )

    def broken_to_dict(self: SignalInfo) -> dict:
        raise RuntimeError("corrupted signal info")

    monkeypatch.setattr(SignalInfo, "to_dict", broken_to_dict)
    await runtime.execute((AcquisitionCommand.attach_processing, CommandRequest("a-err", receipt.to_dict())))
    result = bus_events[-1].data
    assert result.command_id == "a-err"
    assert result.ok is False
    assert result.error_code == "PROCESSING_INPUT_REJECTED"
    assert result.failure_kind is CommandFailureKind.REJECTED
    assert "corrupted signal info" in (result.message or "")
    assert runtime.processing_active.is_set() is False


@pytest.mark.asyncio
async def test_metadata_refresh_resolves_live_source_and_connection_across_await() -> None:
    bus_events: list[Event] = []
    entered = asyncio.Event()
    release = asyncio.Event()

    class _SuspendingSource(_StubSource):
        async def observe(self) -> SignalInfo:
            self.observe_calls += 1
            if self.observe_calls > 1:
                entered.set()
                await release.wait()
            return _sample_info(250.0)

    class _LevelSource(_StubSource):
        trigger_mode = "level"

    class _Sink:
        def put_data(self, _item: object) -> None:
            return None

    runtime = AcquisitionRuntime(
        data_source=_SuspendingSource(_sample_info(250.0), native="events-native"),
        command_queue=Queue(),
        data_manager=_Sink(),
        event_bus=SimpleNamespace(put_event=bus_events.append),
        source_id="test.source/default@1.0.0",
        generation="gen-1",
        acquisition_revision="a" * 64,
        engine_revision="e" * 64,
        processing_active=_Flag(False),
    )
    await runtime.execute((AcquisitionCommand.connect, CommandRequest("c-conn")))
    await runtime.execute((AcquisitionCommand.get_metadata, CommandRequest("c-meta-1")))
    assert runtime.connection_id is not None
    receipt = SignalPreparationReceipt(
        generation="gen-1",
        acquisition_revision="a" * 64,
        processing_revision="p" * 64,
        engine_revision="e" * 64,
        connection_id=runtime.connection_id,
        source_fingerprint=source_fingerprint(runtime._metadata_response()["descriptor"]),
        plan_fingerprint="f" * 64,
        input_id="input-events",
    )
    await runtime.execute((AcquisitionCommand.attach_processing, CommandRequest("a-events", receipt.to_dict())))
    assert runtime.processing_active.is_set() is True

    # Suspend inside observe(), swap source from events -> level and connection from A -> B, then resume.
    refresh_task = asyncio.create_task(
        runtime.execute((AcquisitionCommand.get_metadata, CommandRequest("c-meta-2", {"refresh": True})))
    )
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    runtime.data_source = _LevelSource(_sample_info(250.0), native="level-native")
    runtime.connection_id = "conn-B"
    release.set()
    await asyncio.wait_for(refresh_task, timeout=2.0)

    result = bus_events[-1].data
    assert result.ok is True
    assert result.data["connection_id"] == "conn-B"
    assert result.data["metadata"] == "level-native"
    assert result.data["descriptor"]["connection_id"] == "conn-B"
    assert result.data["descriptor"]["native_event"] == "level"
    assert runtime.processing_active.is_set() is False
    assert runtime._processing_failed is True
    assert any(event.type is EventType.ProcessingInputFault for event in bus_events)


@pytest.mark.asyncio
@pytest.mark.parametrize("transition", ["shutdown", "clear_connection"])
async def test_metadata_refresh_in_flight_connection_invalidation_matches_failure_contract(
    transition: str,
) -> None:
    bus_events: list[Event] = []
    entered = asyncio.Event()
    release = asyncio.Event()

    class _WaitingSource(_StubSource):
        async def observe(self) -> SignalInfo:
            if self.observe_calls:
                entered.set()
                await release.wait()
            return await super().observe()

    class _Sink:
        def put_data(self, _item: object) -> None:
            return None

    runtime = AcquisitionRuntime(
        data_source=_WaitingSource(_sample_info(250.0)),
        command_queue=Queue(),
        data_manager=_Sink(),
        event_bus=SimpleNamespace(put_event=bus_events.append),
        source_id="test.source/default@1.0.0",
        generation="gen-1",
        acquisition_revision="a" * 64,
        engine_revision="e" * 64,
        processing_active=_Flag(False),
    )
    await runtime.execute((AcquisitionCommand.connect, CommandRequest("c-conn")))
    await runtime.execute((AcquisitionCommand.get_metadata, CommandRequest("c-meta-1")))
    assert runtime.connection_id is not None
    receipt = SignalPreparationReceipt(
        generation="gen-1",
        acquisition_revision="a" * 64,
        processing_revision="p" * 64,
        engine_revision="e" * 64,
        connection_id=runtime.connection_id,
        source_fingerprint=source_fingerprint(runtime._metadata_response()["descriptor"]),
        plan_fingerprint="f" * 64,
        input_id="input-live",
    )
    await runtime.execute((AcquisitionCommand.attach_processing, CommandRequest("a-live", receipt.to_dict())))
    assert runtime.processing_active.is_set() is True

    refresh_task = asyncio.create_task(
        runtime.execute((AcquisitionCommand.get_metadata, CommandRequest("c-refresh", {"refresh": True})))
    )
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    if transition == "shutdown":
        await runtime.shutdown()
    else:
        runtime.connection_id = None
    release.set()
    await asyncio.wait_for(refresh_task, timeout=2.0)

    command_results = [event.data for event in bus_events if event.type is EventType.CommandResult]
    faults = [event.data for event in bus_events if event.type is EventType.ProcessingInputFault]
    assert command_results[-1].command_id == "c-refresh"
    assert command_results[-1].ok is False
    assert command_results[-1].failure_kind is CommandFailureKind.EXECUTION_FAILED
    assert command_results[-1].error_code == "ValueError"
    assert faults == []
