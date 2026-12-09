"""Acquisition runtime and worker command contracts."""
import asyncio
from collections.abc import Mapping
from dataclasses import asdict
import errno
import inspect
import numpy as np
import logging
import time
from uuid import uuid4
from enum import Enum
from queue import Empty, Full
from typing import Optional, Protocol

from omnibci.application.command_contracts import command_contract
from omnibci.application.events import (
    AcquisitionSnapshot,
    CommandFailureKind,
    CommandRequest,
    CommandResult,
    ProcessingInputStart,
    SignalPreparationReceipt,
    StreamBarrier,
    StreamDrainReceipt,
)
from omnibci.application.source_metadata import source_descriptor, source_fingerprint
from omnibci.domain.ports.acquisition import SignalSource, SourceCheckpoint, SourceChunk, SourceObservation
from omnibci.domain.signal import SignalChunk
from omnibci.domain.signal_info import SignalInfo
from omnibci.application.acquisition_preview import PreviewSelection
from omnibci.infrastructure.acquisition.preprocessing import ChunkPreprocessor, TriggerEdgePreprocessor
from omnibci.infrastructure.acquisition.preview_capture import PreviewCapture
from omnibci.shared.events import Event, EventType

logger = logging.getLogger(__name__)


class CommandQueue(Protocol):
    """Minimal command queue contract consumed by the acquisition worker."""

    def empty(self) -> bool: ...

    def get(self) -> "AcquisitionCommand": ...


class DataSink(Protocol):
    """Minimal downstream sink contract for acquired signal chunks."""

    def put_data(self, chunk: SignalChunk | StreamBarrier) -> None: ...


class AcquisitionCommand(Enum):
    stop_acquisition  = 'stop acquisition'
    get_metadata      = 'get metadata'
    connect           = 'connect'
    start_stream      = 'start stream'
    stop_and_drain    = 'stop and drain'
    disconnect        = 'disconnect'
    get_checkpoint    = 'get checkpoint'
    restore_checkpoint = 'restore checkpoint'
    start_preview     = 'start preview'
    get_preview       = 'get preview'
    attach_processing = 'attach processing input'
    detach_processing = 'detach processing input'
    flush_processing_queue = 'flush processing queue'


class AcquisitionCommandRejected(RuntimeError):
    """A control command was valid but could not be applied in current state."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


_COMMAND_RESULT_NAMES = {
    AcquisitionCommand.connect: EventType.ConnectDataProvider.name,
    AcquisitionCommand.disconnect: EventType.DisconnectDataProvider.name,
    AcquisitionCommand.start_stream: EventType.StartStream.name,
    AcquisitionCommand.stop_and_drain: EventType.StopAndDrain.name,
    AcquisitionCommand.get_checkpoint: EventType.GetSourceCheckpoint.name,
    AcquisitionCommand.restore_checkpoint: EventType.RestoreSourceCheckpoint.name,
    AcquisitionCommand.get_metadata: EventType.GetSourceMetadata.name,
    AcquisitionCommand.start_preview: EventType.StartAcquisitionPreview.name,
    AcquisitionCommand.get_preview: EventType.GetAcquisitionPreview.name,
    AcquisitionCommand.attach_processing: EventType.AttachProcessingInput.name,
    AcquisitionCommand.detach_processing: EventType.DetachProcessingInput.name,
}


class AcquisitionRuntime:
    """
    Runtime: drives a SignalSource to read EEG data and pushes
    SignalChunk objects into the shared DataManager buffer.
    """

    FETCH_FINISH_TIMEOUT_S = 5.0
    BARRIER_ENQUEUE_TIMEOUT_S = 0.5
    FLUSH_ENQUEUE_TIMEOUT_S = 2.0
    _BARRIER_POLL_S = 0.01
    _COMMAND_WAIT_S = 0.2

    def __init__(
        self,
        data_source: SignalSource,
        command_queue: CommandQueue,
        data_manager: DataSink,
        event_bus=None,
        *,
        source_id: str,
        generation: str | None = None,
        acquisition_revision: str | None = None,
        engine_revision: str | None = None,
        preview_queue=None,
        processing_active=None,
        runtime_counters=None,
        stop_event=None,
    ) -> None:
        self.data_source = data_source
        trigger_mode, resume_mode = data_source.trigger_mode, data_source.resume_mode
        provenance = getattr(data_source, "provenance", "user-declared")
        if trigger_mode not in ("events", "level"):
            raise ValueError("Invalid source trigger_mode")
        if resume_mode not in ("restart-only", "live-current", "checkpoint"):
            raise ValueError("Invalid source resume_mode")
        if provenance not in ("device-reported", "file-reported", "protocol-defined", "user-declared"):
            raise ValueError("Invalid acquisition provenance")
        self._resume_mode = resume_mode
        self._provenance = provenance
        self._preprocessors: tuple[ChunkPreprocessor, ...] = (
            (TriggerEdgePreprocessor(),) if trigger_mode == "level" else ()
        )
        self._connected = False
        self._streaming = False
        self._finishing_stream = False
        self._cleanup_pending = False
        self.command_queue = command_queue
        self.fetch_task: Optional[asyncio.Task] = None
        self.data_manager = data_manager
        self.event_bus = event_bus  # Optional for projection-free unit tests.
        self.should_exit = False
        self._stop_event = stop_event
        self.source_id = source_id
        self.processing_active = processing_active
        self._processing_receipt = None
        self._processing_failed = False
        self.generation = generation
        self.acquisition_revision = acquisition_revision
        self.engine_revision = engine_revision
        self._runtime_counters = runtime_counters
        self._last_sequence = runtime_counters[2] if runtime_counters is not None else -1
        self._last_processing_sequence = self._last_sequence
        self.stream_chunk_count = 0
        self.stream_sample_count = 0
        self._stream_sample_dtype: np.dtype | None = None
        self._fetch_failure: str | None = None
        self.preview = PreviewCapture(preview_queue)
        self._clear_metadata()
        self.connection_id = None

    def run(self) -> None:
        asyncio.run(self.serve())

    async def serve(self) -> None:
        try:
            logger.info('Acquisition started')
            await self.main_loop()
        finally:
            await self.shutdown()

    async def shutdown(self) -> None:
        logger.info('Acquisition shutting down')
        self.preview.finish("engine_stopped")
        await self._on_disconnect()

    def _stop_requested(self) -> bool:
        return self.should_exit or (self._stop_event is not None and self._stop_event.is_set())

    async def _put_terminal_barrier(self, barrier: StreamBarrier, *, timeout_s: float | None = None) -> None:
        """Give a terminal FIFO barrier a bounded async wait after production stops."""
        budget = self.BARRIER_ENQUEUE_TIMEOUT_S if timeout_s is None else timeout_s
        deadline = time.monotonic() + budget
        while True:
            try:
                self.data_manager.put_data(barrier)
                return
            except Full:
                if self._stop_requested() or time.monotonic() >= deadline:
                    raise
                await asyncio.sleep(min(self._BARRIER_POLL_S, max(0.0, deadline - time.monotonic())))

    def _supports_blocking_get(self) -> bool:
        try:
            params = inspect.signature(self.command_queue.get).parameters
        except (TypeError, ValueError):
            return False
        return "timeout" in params or any(
            param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
        )

    def _get_command_blocking(self, timeout_s: float):
        try:
            return self.command_queue.get(timeout=timeout_s)
        except Empty:
            return None

    async def main_loop(self) -> None:
        loop = asyncio.get_running_loop()
        blocking_get = self._supports_blocking_get()
        while not self._stop_requested():
            self.preview.expire()
            if blocking_get:
                wait_s = self._COMMAND_WAIT_S
                deadline = getattr(self.preview, "_deadline", None)
                if deadline is not None:
                    wait_s = min(wait_s, max(0.0, deadline - self.preview._clock()))
                if wait_s <= 0:
                    try:
                        item = self.command_queue.get_nowait()
                    except Empty:
                        item = None
                else:
                    item = await loop.run_in_executor(None, self._get_command_blocking, wait_s)
                if item is not None:
                    if not self._stop_requested() or item[0] is AcquisitionCommand.stop_acquisition:
                        await self.execute(item)
                elif wait_s <= 0:
                    await asyncio.sleep(0)
            else:
                if not self.command_queue.empty():
                    await self.execute(self.command_queue.get())
                else:
                    await asyncio.sleep(0.01)

    async def execute(self, item) -> None:
        """Execute a command and emit one result for each correlated request."""
        command, raw_request = item
        if command is AcquisitionCommand.flush_processing_queue:
            await self._flush_processing_queue(raw_request)
            return
        request = CommandRequest.from_value(raw_request)
        logger.debug('Acquisition command: %s', command)
        if request is not None and command in _COMMAND_RESULT_NAMES:
            try:
                event_type = EventType[_COMMAND_RESULT_NAMES[command]]
                request = CommandRequest(request.command_id, command_contract(event_type).parse_payload(request.payload))
            except (TypeError, ValueError) as exc:
                self._emit_command_result(request, command, ok=False, message=str(exc),
                                          error_code="INVALID_COMMAND_PAYLOAD", failure_kind=CommandFailureKind.REJECTED)
                return
        if command is AcquisitionCommand.attach_processing:
            self._attach_processing_command(request)
            return
        if command is AcquisitionCommand.detach_processing:
            await self._detach_processing_command(request)
            return
        if command in (AcquisitionCommand.get_checkpoint, AcquisitionCommand.restore_checkpoint):
            self._configuration_command(command, request)
            return
        handler = {
            AcquisitionCommand.connect:          self._on_connect,
            AcquisitionCommand.disconnect:       self._on_disconnect,
            AcquisitionCommand.start_stream:     self._on_start_stream,
            AcquisitionCommand.stop_and_drain:   self._on_stop_stream,
            AcquisitionCommand.stop_acquisition: self._on_stop_acquisition,
            AcquisitionCommand.get_metadata:     self._on_get_metadata,
            AcquisitionCommand.start_preview:    self._preview_command,
            AcquisitionCommand.get_preview:      self._preview_command,
        }.get(command)
        if handler is None:
            logger.warning('Unknown acquisition command: %s', command)
            if request is not None:
                self._emit_command_result(
                    request,
                    command,
                    ok=False,
                    message=f"Unknown acquisition command: {command!r}",
                    error_code="UNKNOWN_COMMAND",
                    failure_kind=CommandFailureKind.REJECTED,
                )
            return
        try:
            if command is AcquisitionCommand.stop_and_drain and request is None:
                raise AcquisitionCommandRejected("CORRELATION_REQUIRED", "StopAndDrain requires a command ID")
            data = None
            if command is AcquisitionCommand.get_metadata:
                data = await self._on_get_metadata(request)
            elif command is AcquisitionCommand.start_stream:
                await self._on_start_stream()
            elif command in (AcquisitionCommand.start_preview, AcquisitionCommand.get_preview):
                data = self._preview_command(command, request)
            else:
                await handler()
            if command is AcquisitionCommand.stop_and_drain:
                self._require_healthy_stream()
                if self._processing_failed:
                    raise AcquisitionCommandRejected(
                        "PROCESSING_INPUT_FAILED", "Processing input failed; drain was not confirmed",
                    )
                if self.processing_active is not None and not self.processing_active.is_set():
                    data = StreamDrainReceipt(
                        generation=self.generation, acquisition_revision=self.acquisition_revision,
                        engine_revision=self.engine_revision, last_sequence=self._last_sequence,
                        completed_trials=0, interrupted_epoch=False,
                    ).to_dict()
                    self._emit_command_result(request, command, ok=True, data=data)
                    return
                try:
                    await self._put_terminal_barrier(StreamBarrier(
                        request.command_id, self.generation, self.acquisition_revision,
                        self._last_processing_sequence, engine_revision=self.engine_revision,
                        input_id=self._processing_receipt.input_id if self._processing_receipt else None,
                    ))
                except Full:
                    self._fail_processing_input("Processing input queue is full; drain was not confirmed")
                    raise
                # The processor alone can confirm consumption of prior data.
                return
        except asyncio.CancelledError:
            self._emit_state()
            if request is not None:
                self._emit_command_result(
                    request, command, ok=False, message="Command interrupted by acquisition shutdown",
                    error_code="ACQUISITION_CANCELLED", failure_kind=CommandFailureKind.EXECUTION_FAILED,
                )
            raise
        except AcquisitionCommandRejected as exc:
            self._emit_state()
            if request is None:
                return
            logger.warning("Acquisition command %s rejected: %s", command, exc)
            self._emit_command_result(
                request,
                command,
                ok=False,
                message=str(exc),
                error_code=exc.code,
                failure_kind=CommandFailureKind.REJECTED,
            )
            return
        except Exception as exc:
            if self._mark_transport_loss(exc):
                try:
                    await self._on_disconnect()
                except Exception as cleanup:
                    exc.add_note(f"Source cleanup failed: {cleanup}")
            self._emit_state()
            if request is None:
                raise
            logger.exception("Acquisition command %s execution failed", command)
            self._emit_command_result(
                request,
                command,
                ok=False,
                message=str(exc),
                error_code=type(exc).__name__,
                failure_kind=CommandFailureKind.EXECUTION_FAILED,
            )
            return
        if request is not None:
            self._emit_command_result(request, command, ok=True, data=data)

    def _preview_identity(self) -> dict:
        return {"generation": self.generation, "acquisition_revision": self.acquisition_revision,
                "engine_revision": self.engine_revision,
                "source_id": self.source_id, "connection_id": self.connection_id}

    def _preview_command(self, command, request) -> dict:
        payload = request.payload if request is not None else None
        if not isinstance(payload, dict) or payload.get("generation") != self.generation:
            raise AcquisitionCommandRejected("PREVIEW_IDENTITY_MISMATCH", "Preview requires the current runtime generation")
        try:
            if command is AcquisitionCommand.start_preview:
                if (payload.get("expected_revision") != self.acquisition_revision
                        or payload.get("connection_id") != self.connection_id):
                    raise ValueError("Preview belongs to a different source connection or revision")
                if not self._connected or not self._streaming:
                    raise ValueError("Start the signal stream before capturing a preview")
                self.preview.start(payload.get("capture_id"),
                                   PreviewSelection.from_value(payload.get("selection", {})), self._preview_identity(),
                                   continuous=payload.get("continuous", False))
            elif (payload.get("capture_id") is not None
                  and payload["capture_id"] != self.preview.snapshot()["capture_id"]):
                raise ValueError("Preview capture does not match the requested capture_id")
        except ValueError as exc:
            raise AcquisitionCommandRejected("PREVIEW_REJECTED", str(exc)) from exc
        result = self.preview.snapshot()
        if result["status"] == "idle":
            result.update(self._preview_identity())
        return {**result, "stream_chunk_count": self.stream_chunk_count,
                "stream_sample_count": self.stream_sample_count, "last_sequence": self._last_sequence}

    def _configuration_command(self, command, request) -> None:
        if request is None:
            return
        try:
            payload = request.payload
            if (not isinstance(payload, dict) or payload.get("generation") != self.generation
                    or payload.get("expected_revision") != self.acquisition_revision
                    or payload.get("engine_revision") != self.engine_revision):
                raise ValueError("Acquisition command belongs to a different runtime generation or revision")
            self._require_healthy_stream()
            if not self._connected or self._streaming or self.fetch_task is not None:
                raise ValueError("Connect, stop and join acquisition before accessing a source checkpoint")
            if command is AcquisitionCommand.get_checkpoint:
                raw_checkpoint = self.data_source.checkpoint()
                if self._resume_mode == "checkpoint":
                    if isinstance(raw_checkpoint, Mapping) and set(raw_checkpoint) == {
                        "resource_id", "resource_revision", "state",
                    }:
                        checkpoint = SourceCheckpoint(
                            resource_id=raw_checkpoint["resource_id"],
                            resource_revision=raw_checkpoint["resource_revision"],
                            state=raw_checkpoint["state"],
                        )
                    else:
                        raise ValueError(
                            "Checkpoint source must return {'resource_id', 'resource_revision', 'state'}"
                        )
                elif raw_checkpoint is not None:
                    raise ValueError("Non-checkpoint source must return None")
                else:
                    checkpoint = None
                data = {"resume_mode": self._resume_mode,
                        "checkpoint": asdict(checkpoint) if checkpoint is not None else None}
            else:
                if self._resume_mode != "checkpoint":
                    raise ValueError("The source does not support replay checkpoints")
                validated = SourceCheckpoint(**payload["checkpoint"])
                self.data_source.restore_checkpoint(asdict(validated))
                data = {"restored": True}
            data.update(generation=self.generation, acquisition_revision=self.acquisition_revision,
                        engine_revision=self.engine_revision)
            self._emit_command_result(request, command, ok=True, data=data)
        except Exception as exc:
            self._emit_command_result(request, command, ok=False, message=str(exc),
                                      error_code="ACQUISITION_CONFIGURATION_FAILED",
                                      failure_kind=CommandFailureKind.EXECUTION_FAILED)

    async def _on_connect(self) -> None:
        # Join teardown before allowing a replacement to use the transport.
        if not self._connected or not self._streaming or self.fetch_task is not None and self.fetch_task.cancelling():
            await self._join_finished_source()
        self._require_cleanup_complete()
        if self._connected:
            self._emit_state()
            return
        try:
            await self.data_source.connect()
        except BaseException as exc:
            try:
                await self.data_source.disconnect()
            except BaseException as cleanup:
                self._cleanup_pending = True
                exc.add_note(f"Partial source connection cleanup failed: {cleanup}")
            raise
        self._connected = True
        self.connection_id = uuid4().hex
        self._reset_preprocessors("connect")
        self._clear_metadata()
        self._emit_state()

    async def _on_disconnect(self) -> None:
        self.preview.finish("disconnected")
        await self._cancel_fetch_task()
        self._cleanup_pending = True
        try:
            if self._streaming:
                await self._on_stop_stream()
        finally:
            # A joined reader permits cleanup even if the device stop command failed.
            self.connection_id = None
            self._clear_metadata()
            await self._publish_source_boundary(detach=True)
            if self.processing_active is not None:
                self.processing_active.clear()
            await self.data_source.disconnect()
            self._connected = self._streaming = False
            self._cleanup_pending = False
            self._emit_state()

    async def _on_start_stream(self) -> None:
        self._require_healthy_stream()
        if not self._connected:
            self._emit_state()
            raise AcquisitionCommandRejected(
                "DATA_SOURCE_NOT_CONNECTED", "Cannot start stream before the data source is connected",
            )
        if self._finishing_stream or self.fetch_task is not None and self.fetch_task.cancelling():
            await self._join_finished_source()
            self._require_healthy_stream()
        if self._streaming:
            self._emit_state()
            return
        await self._join_finished_source()
        try:
            await self.data_source.start_stream()
        except BaseException as exc:
            self._fetch_failure = f"{type(exc).__name__}: {exc}"
            raise
        self._streaming = True
        self._stream_sample_dtype = None
        self._reset_preprocessors("stream_start")
        try:
            if self.preview.queue is not None:
                self.preview.start(uuid4().hex, None, self._preview_identity(), continuous=True)
        except Exception:
            logger.exception("Automatic acquisition preview failed; the signal stream is unaffected")
        self.fetch_task = asyncio.create_task(self.fetch())
        logger.info('Fetch task started')
        self._emit_state()

    def _reset_preprocessors(self, reason: str) -> None:
        for preprocessor in self._preprocessors:
            preprocessor.reset()
        logger.info(
            "Acquisition preprocessing: reason=%s source_id=%s generation=%s "
            "connection_id=%s steps=%s",
            reason, self.source_id, self.generation, self.connection_id,
            ",".join(type(step).__name__ for step in self._preprocessors) or "passthrough",
        )

    async def _on_stop_stream(self) -> None:
        self.preview.finish("source_stopped")
        await self._cancel_fetch_task()
        if self._streaming:
            try:
                await self.data_source.stop_stream()
            except BaseException as exc:
                self._fetch_failure = self._fetch_failure or f"{type(exc).__name__}: {exc}"
                raise
            self._streaming = False
        logger.info('Fetch task stopped')
        self._emit_state()

    async def _join_finished_source(self) -> None:
        """Wait for old-source teardown without cancelling its failure evidence."""
        task = self.fetch_task
        if task is None:
            return
        done, _ = await asyncio.wait({task}, timeout=self.FETCH_FINISH_TIMEOUT_S)
        if not done:
            raise AcquisitionCommandRejected(
                "ACQUISITION_STOP_PENDING",
                "The previous source is still stopping. Stop and restart the engine before reconnecting.",
            )
        try:
            task.result()
        except asyncio.CancelledError:
            pass  # An already cancelled task has no teardown left to run.
        finally:
            if self.fetch_task is task:
                self.fetch_task = None

    async def _cancel_fetch_task(self) -> None:
        """Cancel once and retain the task until its read and teardown have settled."""
        task = self.fetch_task
        if task is not None and not task.done() and not task.cancelling() and not self._finishing_stream:
            task.cancel()
        try:
            await self._join_finished_source()
        except AcquisitionCommandRejected:
            self._cleanup_pending = True
            raise

    async def _on_stop_acquisition(self) -> None:
        self.should_exit = True

    async def _on_get_metadata(self, request=None):
        if not self._connected or self.connection_id is None:
            raise AcquisitionCommandRejected("DATA_SOURCE_NOT_CONNECTED", "Connect the source before reading metadata")
        payload = request.payload if request else None
        refresh = isinstance(payload, dict) and payload.get("refresh") is True
        if self.fetch_task is not None and self.fetch_task.done():
            await self._join_finished_source()
        if self._streaming or self.fetch_task is not None:
            if self._observation is not None and not refresh:
                return self._metadata_response()
            raise AcquisitionCommandRejected("METADATA_REQUIRES_STOP", "Stop the stream before reading source metadata")
        if self._observation is None or refresh:
            self._clear_metadata()
            try:
                signal_info = None
                layout_error = None
                try:
                    observed = await asyncio.wait_for(self.data_source.observe(), timeout=3.0)
                except TimeoutError as exc:
                    raise AcquisitionCommandRejected("SOURCE_METADATA_TIMEOUT", "Source metadata request timed out") from exc
                except (ValueError, NotImplementedError) as exc:
                    layout_error = str(exc).strip()[:4096] or "Invalid source layout"
                else:
                    if not isinstance(observed, SignalInfo):
                        raise ValueError("Source observe() must return a SignalInfo")
                    signal_info = observed
                try:
                    native_text = self.data_source.native_metadata()
                except Exception:
                    logger.warning(
                        "Failed to read optional diagnostic text from source %s",
                        self.source_id,
                        exc_info=True,
                    )
                    native_text = ""
                self._observation = SourceObservation(
                    native_text=native_text,
                    signal_info=signal_info,
                    native_event=self.data_source.trigger_mode,
                    provenance=self._provenance,
                    layout_error=layout_error,
                )
            finally:
                if self._processing_receipt is not None:
                    descriptor = self._metadata_response()["descriptor"] if self._observation is not None else None
                    if descriptor is None or source_fingerprint(descriptor) != self._processing_receipt.source_fingerprint:
                        self._fail_processing_input("Source observation changed or failed; prepare processing again")
        return self._metadata_response()

    def _clear_metadata(self) -> None:
        self._observation = None

    def _metadata_response(self):
        observation = self._observation
        return {
            "source_id": self.source_id,
            "connection_id": self.connection_id,
            "metadata": observation.native_text,
            "descriptor": source_descriptor(observation, source_id=self.source_id, connection_id=self.connection_id),
            "descriptor_error": observation.layout_error,
        }

    def _validate_signal_receipt(self, value) -> SignalPreparationReceipt:
        receipt = SignalPreparationReceipt.from_value(value)
        expected = {
            "generation": self.generation, "acquisition_revision": self.acquisition_revision,
            "engine_revision": self.engine_revision, "connection_id": self.connection_id,
            "source_fingerprint": source_fingerprint(self._metadata_response()["descriptor"])
                if self._observation and self._observation.signal_info else None,
        }
        if (self._observation is None or self._observation.signal_info is None
                or any(getattr(receipt, key) != value for key, value in expected.items())):
            raise AcquisitionCommandRejected("SIGNAL_NOT_PREPARED", "Prepare the signal mapping for this source connection before attaching processing")
        return receipt

    def _attach_processing_command(self, request):
        if request is None:
            return
        receipt = None
        try:
            if self.processing_active is None:
                raise ValueError("Processing input control is unavailable")
            receipt = self._validate_signal_receipt(request.payload)
            if self.processing_active.is_set():
                raise ValueError("Detach the previous processing input before replacing it")
            # This command and fetch() run on the same event loop. No await
            # separates the FIFO marker, local identity and delivery gate.
            self.data_manager.put_data(ProcessingInputStart(request.command_id, receipt, self._last_sequence))
            self._last_processing_sequence = self._last_sequence
            self._processing_receipt = receipt
            self._processing_failed = False
            self.processing_active.set()
        except Full:
            self._fail_processing_input("Processing input queue is full", receipt=receipt)
            self._emit_command_result(request, AcquisitionCommand.attach_processing, ok=False,
                                      message="Processing input queue is full; its boundary was not confirmed",
                                      error_code="PROCESSING_INPUT_QUEUE_FULL",
                                      failure_kind=CommandFailureKind.EXECUTION_FAILED)
        except Exception as exc:
            self._emit_command_result(request, AcquisitionCommand.attach_processing, ok=False, message=str(exc),
                                      error_code="PROCESSING_INPUT_REJECTED",
                                      failure_kind=CommandFailureKind.REJECTED)

    async def _detach_processing_command(self, request):
        if request is None:
            return
        try:
            if self.processing_active is None:
                raise ValueError("Processing input control is unavailable")
            payload = request.payload
            expected = {"generation": self.generation, "engine_revision": self.engine_revision,
                        "expected_revision": self.acquisition_revision}
            if not isinstance(payload, dict) or any(payload.get(key) != value for key, value in expected.items()):
                raise ValueError("Processing input belongs to another acquisition runtime")
            if self._processing_failed and payload.get("drain", True):
                raise ValueError("Processing input failed; drain was not confirmed")
            # Close producer admission synchronously before any await so fetch()
            # cannot enqueue further chunks ahead of the detach barrier.
            attached = self.processing_active.is_set()
            receipt = self._processing_receipt
            self.processing_active.clear()
            self._processing_receipt = None
            if (attached or receipt is not None) and payload.get("drain", True):
                await self._put_terminal_barrier(StreamBarrier(
                    request.command_id, self.generation, self.acquisition_revision,
                    self._last_processing_sequence, engine_revision=self.engine_revision,
                    command=EventType.DetachProcessingInput.name,
                    input_id=receipt.input_id if receipt else None,
                ))
            else:
                data = StreamDrainReceipt(self.generation, self.acquisition_revision,
                                          self._last_sequence, 0, False,
                                          engine_revision=self.engine_revision).to_dict()
                self._emit_command_result(request, AcquisitionCommand.detach_processing, ok=True, data=data)
        except Full:
            self._fail_processing_input("Processing input queue is full", receipt=receipt)
            self._emit_command_result(request, AcquisitionCommand.detach_processing, ok=False,
                                      message="Processing input queue is full; its boundary was not confirmed",
                                      error_code="PROCESSING_INPUT_QUEUE_FULL",
                                      failure_kind=CommandFailureKind.EXECUTION_FAILED)
        except Exception as exc:
            self._emit_command_result(request, AcquisitionCommand.detach_processing, ok=False, message=str(exc),
                                      error_code="PROCESSING_INPUT_REJECTED",
                                      failure_kind=CommandFailureKind.REJECTED)

    async def _flush_processing_queue(self, token) -> None:
        """Emit a FIFO cleanup sentinel after closing producer admission on this loop."""
        if self.processing_active is not None:
            self.processing_active.clear()
        self._processing_receipt = None
        try:
            await self._put_terminal_barrier(StreamBarrier(
                token, self.generation, self.acquisition_revision,
                self._last_processing_sequence, engine_revision=self.engine_revision,
                command="FlushProcessingQueue",
            ), timeout_s=self.FLUSH_ENQUEUE_TIMEOUT_S)
        except Full:
            logger.warning("Timed out enqueuing processing queue flush sentinel")

    async def fetch(self) -> None:
        self.stream_chunk_count = 0
        self.stream_sample_count = 0
        try:
            while True:
                read_identity = self._preview_identity()
                source_chunk = await self.data_source.read_chunk()
                if source_chunk is None:
                    # EOF is a clean stream transition and must update the projection.
                    logger.info('Data source end of stream after %d chunks; fetch task finished',
                                self.stream_chunk_count)
                    await self._finish_stream()
                    break
                if not isinstance(source_chunk, SourceChunk):
                    raise TypeError("Source read_chunk must return a SourceChunk or None at EOF")
                # Re-validate at the host boundary in case arrays were mutated or subclassed.
                source_chunk = SourceChunk(samples=source_chunk.samples, events=source_chunk.events)
                if self._stream_sample_dtype is None:
                    self._stream_sample_dtype = source_chunk.samples.dtype
                elif source_chunk.samples.dtype != self._stream_sample_dtype:
                    raise ValueError(
                        f"Source sample dtype changed mid-stream from {self._stream_sample_dtype} "
                        f"to {source_chunk.samples.dtype}"
                    )
                info = self._observation.signal_info if self._observation is not None else None
                if info is not None and source_chunk.samples.shape[0] != info.signal_channel_count:
                    raise ValueError("Source rows do not match the observed signal layout")
                chunk = SignalChunk(
                    timestamp=time.time_ns(),
                    sequence_id=self._last_sequence + 1,
                    chunk=source_chunk,
                )
                for preprocessor in self._preprocessors:
                    chunk = preprocessor.process(chunk)
                if self._runtime_counters is not None:
                    self._runtime_counters[2] = chunk.sequence_id
                if not self._processing_failed:
                    try:
                        if self.data_manager.put_data(chunk) is not False:
                            self._last_processing_sequence = chunk.sequence_id
                    except Full:
                        self._fail_processing_input("Processing input queue is full")
                self._last_sequence = chunk.sequence_id
                self.stream_chunk_count += 1
                self.stream_sample_count += source_chunk.samples.shape[1]
                try:
                    if self.preview.active and read_identity == self._preview_identity():
                        self.preview.offer(chunk, read_identity, descriptor=(
                            self._metadata_response()["descriptor"] if self._observation is not None else None))
                except Exception:
                    self.preview.finish("preview_error")
                    logger.exception("Acquisition preview failed; the signal stream is unaffected")
        except asyncio.CancelledError:
            logger.info('Fetch task cancelled')
        except Exception as exc:
            self._fetch_failure = f"{type(exc).__name__}: {exc}"
            self._mark_transport_loss(exc)
            logger.error('Error in fetch task: %s', exc)
            await self._finish_stream()

    def _require_cleanup_complete(self) -> None:
        if self._cleanup_pending:
            raise AcquisitionCommandRejected(
                "ACQUISITION_CLEANUP_PENDING", "Source cleanup is incomplete; disconnect before using it again",
            )

    def _require_healthy_stream(self) -> None:
        self._require_cleanup_complete()
        if self._fetch_failure is not None:
            raise AcquisitionCommandRejected(
                "ACQUISITION_STREAM_CONTINUITY_LOST",
                "Acquisition lost stream continuity. Use Stop engine and Start engine "
                "to restart the engine, then select Connect before Start reading. "
                f"The current stream cannot be resumed or checkpointed ({self._fetch_failure})",
            )

    def _mark_transport_loss(self, exc) -> bool:
        if (isinstance(exc, (ConnectionError, asyncio.IncompleteReadError))
                or isinstance(exc, OSError) and exc.errno in (errno.EBADF, errno.ENOTCONN)):
            self._fetch_failure = self._fetch_failure or f"{type(exc).__name__}: {exc}"
            self._connected = self._streaming = False
            self.connection_id = None
            self._clear_metadata()
            return True
        return False

    async def _finish_stream(self) -> None:
        """The read has returned; finish EOF or failed delivery before replacement."""
        self._finishing_stream = True
        self.preview.finish("source_error" if self._fetch_failure is not None else "source_eof")
        try:
            await self.data_source.stop_stream()
            self._streaming = False
        except Exception as exc:
            self._fetch_failure = self._fetch_failure or f"{type(exc).__name__}: {exc}"
            self._mark_transport_loss(exc)
            logger.error('stop_stream during fetch teardown failed: %s', exc)
        finally:
            try:
                if not self._connected:
                    await self.data_source.disconnect()
                    self._streaming = False
                    self._cleanup_pending = False
            except Exception as exc:
                self._cleanup_pending = True
                logger.error('disconnect during fetch teardown failed: %s', exc)
            finally:
                self._finishing_stream = False
                await self._publish_source_boundary()
                self._emit_state()

    async def _publish_source_boundary(self, *, detach=False):
        """End the old stream in FIFO order without waiting for its consumer."""
        if self.processing_active is not None and self.processing_active.is_set():
            if detach:
                self.processing_active.clear()
            try:
                await self._put_terminal_barrier(StreamBarrier(
                    None, self.generation, self.acquisition_revision, self._last_processing_sequence,
                    engine_revision=self.engine_revision,
                    command=EventType.DetachProcessingInput.name if detach else EventType.StopAndDrain.name,
                    input_id=self._processing_receipt.input_id if self._processing_receipt else None,
                ))
            except Full:
                self._fail_processing_input("Processing input queue is full; stream boundary was not confirmed")

    def _fail_processing_input(self, reason, *, receipt=None):
        receipt = self._processing_receipt if receipt is None else receipt
        if self.processing_active is not None:
            self.processing_active.clear()
        self._processing_failed = True
        self._processing_receipt = None
        logger.error("Processing input disabled: %s", reason)
        if self.event_bus is not None:
            self.event_bus.put_event(Event(EventType.ProcessingInputFault, {
                "generation": self.generation, "engine_revision": self.engine_revision,
                "acquisition_revision": self.acquisition_revision,
                "input_id": receipt.input_id if receipt else None, "reason": reason,
            }))

    def _emit_state(self) -> None:
        """Publish lifecycle results owned by this runtime."""
        if self.event_bus is None:
            return
        self.event_bus.put_event(Event(
            EventType.AcquisitionState,
            AcquisitionSnapshot(
                connected=self._connected,
                streaming=self._streaming,
                connection_id=self.connection_id,
            ),
        ))

    def _emit_command_result(
        self,
        request: CommandRequest,
        command,
        *,
        ok: bool,
        message: str | None = None,
        error_code: str | None = None,
        failure_kind: CommandFailureKind | None = None,
        data=None,
    ) -> None:
        if self.event_bus is None:
            return
        command_name = _COMMAND_RESULT_NAMES.get(
            command,
            command.name if isinstance(command, Enum) else str(command),
        )
        self.event_bus.put_event(Event(
            EventType.CommandResult,
            CommandResult(
                command_id=request.command_id,
                command=command_name,
                ok=ok,
                message=message,
                error_code=error_code,
                failure_kind=failure_kind,
                data=data,
            ),
        ))
