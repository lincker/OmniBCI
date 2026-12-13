"""Processing input attachment, FIFO barrier delivery, and fault controller."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
from queue import Full
import time
from typing import Any

from omnibci.application.events import (
    CommandFailureKind,
    CommandRequest,
    ProcessingInputStart,
    SignalPreparationReceipt,
    StreamBarrier,
    StreamDrainReceipt,
)
from omnibci.application.source_metadata import source_fingerprint
from omnibci.domain.ports.acquisition import SourceObservation
from omnibci.domain.signal import SignalChunk
from omnibci.infrastructure.acquisition.metadata_inspector import AcquisitionCommandRejected
from omnibci.shared.events import Event, EventType

logger = logging.getLogger(__name__)


class ProcessingAttachmentController:
    """Owns Acquisition -> Processing attachment receipts, FIFO barriers, chunk delivery, and faults."""

    def __init__(
        self,
        *,
        data_manager_provider: Callable[[], Any],
        event_bus_provider: Callable[[], Any],
        processing_active_provider: Callable[[], Any],
        emit_result: Callable[..., None],
        stop_requested: Callable[[], bool],
        generation_provider: Callable[[], str | None],
        acquisition_revision_provider: Callable[[], str | None],
        engine_revision_provider: Callable[[], str | None],
        initial_sequence: int = -1,
        barrier_timeout_s: Callable[[], float],
        flush_timeout_s: Callable[[], float],
        barrier_poll_s: Callable[[], float],
    ) -> None:
        self._data_manager = data_manager_provider
        self._event_bus = event_bus_provider
        self._processing_active = processing_active_provider
        self._emit_result = emit_result
        self._stop_requested = stop_requested
        self._generation = generation_provider
        self._acquisition_revision = acquisition_revision_provider
        self._engine_revision = engine_revision_provider
        self._barrier_timeout_s = barrier_timeout_s
        self._flush_timeout_s = flush_timeout_s
        self._barrier_poll_s = barrier_poll_s
        self.receipt: SignalPreparationReceipt | None = None
        self.failed = False
        self.last_processing_sequence = initial_sequence

    def validate_signal_receipt(
        self,
        value: Any,
        *,
        connection_id: str | None,
        observation: SourceObservation | None,
        descriptor_provider: Callable[[], dict | None],
    ) -> SignalPreparationReceipt:
        receipt = SignalPreparationReceipt.from_value(value)
        descriptor = (
            descriptor_provider()
            if observation is not None and observation.signal_info is not None
            else None
        )
        expected = {
            "generation": self._generation(),
            "acquisition_revision": self._acquisition_revision(),
            "engine_revision": self._engine_revision(),
            "connection_id": connection_id,
            "source_fingerprint": (
                source_fingerprint(descriptor)
                if descriptor is not None
                else None
            ),
        }
        if (observation is None or observation.signal_info is None
                or any(getattr(receipt, key) != expected_value for key, expected_value in expected.items())):
            raise AcquisitionCommandRejected(
                "SIGNAL_NOT_PREPARED",
                "Prepare the signal mapping for this source connection before attaching processing",
            )
        return receipt

    def verify_observation(self, descriptor_provider: Callable[[], dict | None]) -> None:
        """Invalidate active attachment if source observation changed or failed."""
        if self.receipt is None:
            return
        descriptor = descriptor_provider()
        if descriptor is None or source_fingerprint(descriptor) != self.receipt.source_fingerprint:
            self.fail("Source observation changed or failed; prepare processing again")

    def deliver_chunk(self, chunk: SignalChunk) -> None:
        if self.failed:
            return
        try:
            if self._data_manager().put_data(chunk) is not False:
                self.last_processing_sequence = chunk.sequence_id
        except Full:
            self.fail("Processing input queue is full")

    def attach(
        self,
        request: CommandRequest | None,
        *,
        last_sequence: int,
        connection_id: str | None,
        observation: SourceObservation | None,
        descriptor_provider: Callable[[], dict | None],
    ) -> None:
        if request is None:
            return
        receipt = None
        try:
            processing_active = self._processing_active()
            if processing_active is None:
                raise ValueError("Processing input control is unavailable")
            receipt = self.validate_signal_receipt(
                request.payload,
                connection_id=connection_id,
                observation=observation,
                descriptor_provider=descriptor_provider,
            )
            if processing_active.is_set():
                raise ValueError("Detach the previous processing input before replacing it")
            # This command and fetch() run on the same event loop. No await
            # separates the FIFO marker, local identity, and delivery gate.
            self._data_manager().put_data(ProcessingInputStart(request.command_id, receipt, last_sequence))
            self.last_processing_sequence = last_sequence
            self.receipt = receipt
            self.failed = False
            processing_active.set()
        except Full:
            self.fail("Processing input queue is full", receipt=receipt)
            self._emit_result(
                request,
                EventType.AttachProcessingInput.name,
                ok=False,
                message="Processing input queue is full; its boundary was not confirmed",
                error_code="PROCESSING_INPUT_QUEUE_FULL",
                failure_kind=CommandFailureKind.EXECUTION_FAILED,
            )
        except Exception as exc:
            self._emit_result(
                request,
                EventType.AttachProcessingInput.name,
                ok=False,
                message=str(exc),
                error_code="PROCESSING_INPUT_REJECTED",
                failure_kind=CommandFailureKind.REJECTED,
            )

    async def detach(self, request: CommandRequest | None, *, last_sequence: int) -> None:
        if request is None:
            return
        receipt = None
        try:
            processing_active = self._processing_active()
            if processing_active is None:
                raise ValueError("Processing input control is unavailable")
            payload = request.payload
            generation = self._generation()
            engine_revision = self._engine_revision()
            acquisition_revision = self._acquisition_revision()
            expected = {
                "generation": generation,
                "engine_revision": engine_revision,
                "expected_revision": acquisition_revision,
            }
            if not isinstance(payload, dict) or any(payload.get(key) != value for key, value in expected.items()):
                raise ValueError("Processing input belongs to another acquisition runtime")
            if self.failed and payload.get("drain", True):
                raise ValueError("Processing input failed; drain was not confirmed")
            # Close producer admission synchronously before any await so fetch()
            # cannot enqueue further chunks ahead of the detach barrier.
            attached = processing_active.is_set()
            receipt = self.receipt
            processing_active.clear()
            self.receipt = None
            if (attached or receipt is not None) and payload.get("drain", True):
                await self.put_terminal_barrier(StreamBarrier(
                    request.command_id,
                    generation,
                    acquisition_revision,
                    self.last_processing_sequence,
                    engine_revision=engine_revision,
                    command=EventType.DetachProcessingInput.name,
                    input_id=receipt.input_id if receipt else None,
                ))
            else:
                data = StreamDrainReceipt(
                    generation,
                    acquisition_revision,
                    last_sequence,
                    0,
                    False,
                    engine_revision=engine_revision,
                ).to_dict()
                self._emit_result(request, EventType.DetachProcessingInput.name, ok=True, data=data)
        except Full:
            self.fail("Processing input queue is full", receipt=receipt)
            self._emit_result(
                request,
                EventType.DetachProcessingInput.name,
                ok=False,
                message="Processing input queue is full; its boundary was not confirmed",
                error_code="PROCESSING_INPUT_QUEUE_FULL",
                failure_kind=CommandFailureKind.EXECUTION_FAILED,
            )
        except Exception as exc:
            self._emit_result(
                request,
                EventType.DetachProcessingInput.name,
                ok=False,
                message=str(exc),
                error_code="PROCESSING_INPUT_REJECTED",
                failure_kind=CommandFailureKind.REJECTED,
            )

    async def stop_and_drain(self, request: CommandRequest, *, last_sequence: int) -> None:
        if self.failed:
            raise AcquisitionCommandRejected(
                "PROCESSING_INPUT_FAILED", "Processing input failed; drain was not confirmed",
            )
        generation = self._generation()
        acquisition_revision = self._acquisition_revision()
        engine_revision = self._engine_revision()
        processing_active = self._processing_active()
        if processing_active is not None and not processing_active.is_set():
            data = StreamDrainReceipt(
                generation=generation,
                acquisition_revision=acquisition_revision,
                engine_revision=engine_revision,
                last_sequence=last_sequence,
                completed_trials=0,
                interrupted_epoch=False,
            ).to_dict()
            self._emit_result(request, EventType.StopAndDrain.name, ok=True, data=data)
            return
        try:
            await self.put_terminal_barrier(StreamBarrier(
                request.command_id,
                generation,
                acquisition_revision,
                self.last_processing_sequence,
                engine_revision=engine_revision,
                input_id=self.receipt.input_id if self.receipt else None,
            ))
        except Full:
            self.fail("Processing input queue is full; drain was not confirmed")
            raise

    async def flush_queue(self, token: Any) -> None:
        """Emit a FIFO cleanup sentinel after closing producer admission on this loop."""
        processing_active = self._processing_active()
        if processing_active is not None:
            processing_active.clear()
        self.receipt = None
        try:
            await self.put_terminal_barrier(
                StreamBarrier(
                    token,
                    self._generation(),
                    self._acquisition_revision(),
                    self.last_processing_sequence,
                    engine_revision=self._engine_revision(),
                    command="FlushProcessingQueue",
                ),
                timeout_s=self._flush_timeout_s(),
            )
        except Full:
            logger.warning("Timed out enqueuing processing queue flush sentinel")

    async def publish_source_boundary(self, *, detach: bool = False) -> None:
        """End the old stream in FIFO order without waiting for its consumer."""
        processing_active = self._processing_active()
        if processing_active is not None and processing_active.is_set():
            if detach:
                processing_active.clear()
            try:
                await self.put_terminal_barrier(StreamBarrier(
                    None,
                    self._generation(),
                    self._acquisition_revision(),
                    self.last_processing_sequence,
                    engine_revision=self._engine_revision(),
                    command=EventType.DetachProcessingInput.name if detach else EventType.StopAndDrain.name,
                    input_id=self.receipt.input_id if self.receipt else None,
                ))
            except Full:
                self.fail("Processing input queue is full; stream boundary was not confirmed")

    async def put_terminal_barrier(
        self,
        barrier: StreamBarrier,
        *,
        timeout_s: float | None = None,
    ) -> None:
        """Give a terminal FIFO barrier a bounded async wait after production stops."""
        budget = self._barrier_timeout_s() if timeout_s is None else timeout_s
        deadline = time.monotonic() + budget
        while True:
            try:
                self._data_manager().put_data(barrier)
                return
            except Full:
                if self._stop_requested() or time.monotonic() >= deadline:
                    raise
                await asyncio.sleep(min(self._barrier_poll_s(), max(0.0, deadline - time.monotonic())))

    def fail(self, reason: str, *, receipt: SignalPreparationReceipt | None = None) -> None:
        active_receipt = self.receipt if receipt is None else receipt
        processing_active = self._processing_active()
        if processing_active is not None:
            processing_active.clear()
        self.failed = True
        self.receipt = None
        logger.error("Processing input disabled: %s", reason)
        event_bus = self._event_bus()
        if event_bus is not None:
            event_bus.put_event(Event(EventType.ProcessingInputFault, {
                "generation": self._generation(),
                "engine_revision": self._engine_revision(),
                "acquisition_revision": self._acquisition_revision(),
                "input_id": active_receipt.input_id if active_receipt else None,
                "reason": reason,
            }))
