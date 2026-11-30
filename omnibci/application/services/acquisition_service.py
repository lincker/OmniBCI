"""
AcquisitionAppService — Application Service.

Translates acquisition commands/queries into confirmed engine commands.
Keeps acquisition routing and result-waiting logic out of the routers.
"""

import asyncio
import logging
from contextlib import nullcontext
from copy import deepcopy
from uuid import uuid4
from omnibci.application.acquisition_preview import PreviewSelection
from omnibci.application.configuration.errors import ProfileRevisionConflict
from omnibci.application.runtime_admission import AsyncSyncRLock, admitted
from omnibci.application.processing_source import acquisition_binding_key, binding_selection_id, source_id_for
from omnibci.application.source_expectations import compare_source_expectations

from omnibci.shared.events import EventType, Event
from omnibci.application.commands.acquisition_commands import (
    ConnectDataProviderCommand,
    DisconnectDataProviderCommand,
    StartStreamCommand,
    StopStreamCommand,
)
from omnibci.application.queries.acquisition_queries import (
    GetAcquisitionStatusQuery,
    AcquisitionStatusResult,
)
from omnibci.application.events import AcquisitionSnapshot, CommandFailureKind, CommandResult, StreamDrainReceipt
from omnibci.application.services.command_result_service import (
    CommandExecutor,
    CommandRejectedError,
    call_service_async,
    request_command_async,
)
from omnibci.application.source_metadata import descriptor_layout, metadata_receipt

logger = logging.getLogger(__name__)


class AcquisitionAppService:
    """
    Application service for the Acquisition bounded context.

    Depends on the narrower CommandExecutor port; every write returns only
    after a terminal worker result. It never reaches into engine internals.
    """

    def __init__(
        self,
        command_executor: CommandExecutor,
        settings=None,
        admission=None,
        *,
        preview_provider=None,
        generation_provider=None,
    ) -> None:
        self._admission = admission
        # Use injected settings only for optional device status metadata.
        self._settings = settings
        self._command_executor = command_executor
        # Projection of worker-reported device state (AcquisitionState events);
        # command handlers no longer guess — see on_acquisition_state().
        self._connected = False
        self._streaming = False
        self._connection_id = None
        self.lifecycle_lock = AsyncSyncRLock()
        self._prepare_signal = None
        self._prepare_signal_async = None
        self._metadata_binding = None
        self._preview_provider = preview_provider
        self._generation_provider = generation_provider
        self._state_listeners = []
        self._clear_metadata()

    def add_state_listener(self, callback) -> None:
        """Register a non-blocking callback invoked when acquisition state or metadata changes."""
        if callback not in self._state_listeners:
            self._state_listeners.append(callback)

    def _notify_state_changed(self) -> None:
        for listener in tuple(self._state_listeners):
            try:
                listener()
            except Exception:
                logger.exception("Acquisition state listener failed")

    def set_signal_preparer(self, callback, *, async_callback=None) -> None:
        """Install the signal preparation application service after composition."""
        self._prepare_signal = callback
        self._prepare_signal_async = async_callback

    def set_metadata_binding(self, binding_provider) -> None:
        """Scope connection metadata to the binding that owns the running source."""
        self._metadata_binding = binding_provider

    @property
    def cached_descriptor(self) -> dict | None:
        """Return the last confirmed metadata; disconnect invalidates this view."""
        return deepcopy(self._raw_metadata["descriptor"]) if self._descriptor is not None else None

    @property
    def is_streaming(self) -> bool:
        """Return the most recent worker-reported streaming state."""
        return self._streaming

    def cached_descriptor_for(self, binding: dict | None) -> dict | None:
        """Return an observation only for the acquisition selection that owns it."""
        with self.lifecycle_lock:
            if acquisition_binding_key(binding) != self._descriptor_owner:
                return None
            return self.cached_descriptor

    # ------------------------------------------------------------------
    # Command handlers
    # ------------------------------------------------------------------

    def handle_connect(self, cmd: ConnectDataProviderCommand, *, prepare_processing=True) -> None:
        with self._admission.command("acquisition") if self._admission is not None else nullcontext():
            with self.lifecycle_lock:
                self._command_executor.request(EventType.ConnectDataProvider, None)
        self._capture_descriptor()
        if prepare_processing:
            self.prepare_processing()
        logger.info("ConnectDataProvider event dispatched")

    async def handle_connect_async(self, cmd: ConnectDataProviderCommand, *, prepare_processing=True) -> None:
        with self._admission.command("acquisition") if self._admission is not None else nullcontext():
            async with self.lifecycle_lock:
                await request_command_async(self._command_executor, EventType.ConnectDataProvider, None)
        await self._capture_descriptor_async()
        if prepare_processing:
            await self.prepare_processing_async()
        logger.info("ConnectDataProvider event dispatched")

    def handle_disconnect(self, cmd: DisconnectDataProviderCommand) -> None:
        with self._admission.stop_transition_sync("acquisition") if self._admission is not None else nullcontext():
            with self.lifecycle_lock:
                self._clear_metadata()
                self._command_executor.request(EventType.DisconnectDataProvider, None)
        logger.info("DisconnectDataProvider event dispatched")

    async def handle_disconnect_async(self, cmd: DisconnectDataProviderCommand) -> None:
        if self._admission is not None:
            async with self._admission.stop_transition("acquisition"):
                async with self.lifecycle_lock:
                    self._clear_metadata()
                    await request_command_async(self._command_executor, EventType.DisconnectDataProvider, None)
        else:
            async with self.lifecycle_lock:
                self._clear_metadata()
                await request_command_async(self._command_executor, EventType.DisconnectDataProvider, None)
        logger.info("DisconnectDataProvider event dispatched")

    def handle_start_stream(self, cmd: StartStreamCommand, *, prepare_processing=True) -> None:
        self._capture_descriptor()
        with self._admission.command("acquisition") if self._admission is not None else nullcontext():
            with self.lifecycle_lock:
                self._command_executor.request(EventType.StartStream, None)
        if prepare_processing:
            self.prepare_processing()
        logger.info("StartStream event dispatched")

    async def handle_start_stream_async(self, cmd: StartStreamCommand, *, prepare_processing=True) -> None:
        await self._capture_descriptor_async()
        with self._admission.command("acquisition") if self._admission is not None else nullcontext():
            async with self.lifecycle_lock:
                await request_command_async(self._command_executor, EventType.StartStream, None)
        if prepare_processing:
            await self.prepare_processing_async()
        logger.info("StartStream event dispatched")

    def _capture_descriptor(self):
        if self._descriptor is None:
            try:
                self.get_descriptor(refresh=True)
            except Exception as exc:
                logger.warning("Source metadata is unavailable: %s", exc)

    async def _capture_descriptor_async(self):
        if self._descriptor is None:
            try:
                await self.get_descriptor_async(refresh=True)
            except Exception as exc:
                logger.warning("Source metadata is unavailable: %s", exc)

    def prepare_processing(self):
        if self._prepare_signal is not None:
            try:
                self._prepare_signal()
            except Exception as exc:
                logger.warning("Processing input remains unavailable: %s", exc)

    async def prepare_processing_async(self):
        if self._prepare_signal_async is not None:
            try:
                await self._prepare_signal_async()
            except Exception as exc:
                logger.warning("Processing input remains unavailable: %s", exc)
        elif self._prepare_signal is not None:
            try:
                await asyncio.to_thread(self._prepare_signal)
            except Exception as exc:
                logger.warning("Processing input remains unavailable: %s", exc)

    def handle_stop_stream(self, cmd: StopStreamCommand) -> None:
        # Hold both acquisition and processing scopes so a concurrent
        # stop_module("processing") waits for the in-flight StopAndDrain
        # barrier to settle before stopping the consumer.
        with (self._admission.stop_transition_sync(("acquisition", "processing"))
              if self._admission is not None else nullcontext()):
            self.handle_stop_and_drain()
        logger.info("Stream stopped and processing drained")

    async def handle_stop_stream_async(self, cmd: StopStreamCommand) -> None:
        if self._admission is not None:
            async with self._admission.stop_transition(("acquisition", "processing")):
                await call_service_async(self, "handle_stop_and_drain_async", "handle_stop_and_drain")
        else:
            await call_service_async(self, "handle_stop_and_drain_async", "handle_stop_and_drain")
        logger.info("Stream stopped and processing drained")

    @admitted(scopes="acquisition", recovery=True)
    def handle_stop_and_drain(
        self, *, timeout_s: float | None = None,
    ) -> StreamDrainReceipt:
        """Wait for processing evidence after acquisition joins its producer."""
        with self.lifecycle_lock:
            result = self._command_executor.request(
                EventType.StopAndDrain, timeout_s=timeout_s,
            )
        try:
            receipt = StreamDrainReceipt.from_value(result.data)
        except ValueError as exc:
            raise RuntimeError("Worker did not provide valid stream drain evidence") from exc
        return receipt

    @admitted(scopes="acquisition", recovery=True)
    async def handle_stop_and_drain_async(
        self, *, timeout_s: float | None = None,
    ) -> StreamDrainReceipt:
        """Async variant waiting for processing evidence without blocking a worker thread."""
        async with self.lifecycle_lock:
            result = await request_command_async(
                self._command_executor, EventType.StopAndDrain, timeout_s=timeout_s,
            )
        try:
            receipt = StreamDrainReceipt.from_value(result.data)
        except ValueError as exc:
            raise RuntimeError("Worker did not provide valid stream drain evidence") from exc
        return receipt

    def reset(self) -> None:
        """Clear the state projection.

        The projection is fed by AcquisitionState events from the acquisition
        worker.  When the engine stops, that worker is killed and emits no
        final event, so without this the status would stay 'connected/
        streaming' (stale) while the engine panel correctly shows the
        acquisition process gone.
        """
        self._connected = False
        self._streaming = False
        self._connection_id = None
        self._clear_metadata()
        self._notify_state_changed()

    # ------------------------------------------------------------------
    # EventBus listeners (registered in bootstrap.register_engine_listeners)
    # ------------------------------------------------------------------

    def on_acquisition_state(self, event: Event) -> None:
        """Receive EventType.AcquisitionState and update the projection with
        the worker-reported authoritative device state."""
        snap = event.data
        if not isinstance(snap, AcquisitionSnapshot):
            logger.error("AcquisitionState payload is %s, not AcquisitionSnapshot",
                         type(snap).__name__)
            return
        self._connected = snap.connected
        self._streaming = snap.streaming
        if not snap.connected or snap.connection_id != self._connection_id:
            self._clear_metadata()
        self._connection_id = snap.connection_id if snap.connected else None
        self._notify_state_changed()

    # ------------------------------------------------------------------
    # Query handlers
    # ------------------------------------------------------------------

    @admitted(scopes=())
    def get_metadata(self, *, refresh: bool = False) -> dict:
        """Read plugin metadata for the current connection without saving a profile."""
        with self.lifecycle_lock:
            self._read_metadata(refresh=refresh)
            data = deepcopy(self._raw_metadata)
        self._notify_state_changed()
        return data

    @admitted(scopes=())
    async def get_metadata_async(self, *, refresh: bool = False) -> dict:
        """Async variant reading plugin metadata without blocking a worker thread."""
        async with self.lifecycle_lock:
            await self._read_metadata_async(refresh=refresh)
            data = deepcopy(self._raw_metadata)
        self._notify_state_changed()
        return data

    @admitted(scopes=())
    def get_descriptor(self, *, refresh: bool = False) -> dict:
        """Return the internal signal description required to prepare processing."""
        with self.lifecycle_lock:
            result = self._read_metadata(refresh=refresh)
            if self._descriptor is None:
                raise CommandRejectedError(CommandResult(
                    result.command_id, result.command, False,
                    message=result.data["descriptor_error"] or "Source does not provide a valid acquisition descriptor",
                    error_code="INVALID_ACQUISITION_DESCRIPTOR", failure_kind=CommandFailureKind.REJECTED,
                ))
            return self.cached_descriptor

    @admitted(scopes=())
    async def get_descriptor_async(self, *, refresh: bool = False) -> dict:
        """Async variant returning the internal signal description."""
        async with self.lifecycle_lock:
            result = await self._read_metadata_async(refresh=refresh)
            if self._descriptor is None:
                raise CommandRejectedError(CommandResult(
                    result.command_id, result.command, False,
                    message=result.data["descriptor_error"] or "Source does not provide a valid acquisition descriptor",
                    error_code="INVALID_ACQUISITION_DESCRIPTOR", failure_kind=CommandFailureKind.REJECTED,
                ))
            return self.cached_descriptor

    def _apply_metadata_result(self, binding, result):
        try:
            value = metadata_receipt(result.data)
        except (TypeError, ValueError) as exc:
            raise RuntimeError(str(exc)) from exc
        metadata = descriptor_layout(value["descriptor"]) if value["descriptor"] is not None else None
        self._descriptor = metadata
        self._raw_metadata = deepcopy({key: value[key] for key in ("source_id", "connection_id", "metadata", "descriptor")})
        self._raw_metadata["comparison"] = (
            compare_source_expectations(binding, value["descriptor"]) if metadata is not None else None
        )
        self._notify_state_changed()
        self._descriptor_owner = acquisition_binding_key(binding)
        self._connection_id = value["connection_id"]
        return result

    def _read_metadata(self, *, refresh: bool):
        binding = self._metadata_binding() if self._metadata_binding is not None else None
        self._clear_metadata()
        result = self._command_executor.request(
            EventType.GetSourceMetadata, {"refresh": refresh}, timeout_s=5.0,
        )
        return self._apply_metadata_result(binding, result)

    async def _read_metadata_async(self, *, refresh: bool):
        binding = self._metadata_binding() if self._metadata_binding is not None else None
        self._clear_metadata()
        result = await request_command_async(
            self._command_executor, EventType.GetSourceMetadata, {"refresh": refresh}, timeout_s=5.0,
        )
        return self._apply_metadata_result(binding, result)

    def handle_get_status(self, query: GetAcquisitionStatusQuery) -> AcquisitionStatusResult:
        source, sample_rate, channel_count = self._device_metadata()
        provenance = self._raw_metadata["descriptor"]["provenance"] if self._descriptor is not None else None
        return AcquisitionStatusResult(
            connected=self._connected,
            streaming=self._streaming,
            source=source,
            sample_rate=sample_rate,
            channel_count=channel_count,
            metadata_available=self._raw_metadata is not None,
            metadata_provenance=provenance,
            connection_id=self._connection_id,
        )

    def _device_metadata(self):
        """Show source dimensions only after the connected plugin reports them."""
        if self._raw_metadata is None:
            binding = self._metadata_binding() if self._metadata_binding is not None else None
            source = binding_selection_id(binding)
            if source is None and self._settings is not None:
                source = source_id_for(self._settings)
            return source, None, None
        source = self._raw_metadata["source_id"]
        if self._descriptor is None or self._raw_metadata["descriptor"]["provenance"] == "user-declared":
            return source, None, None
        return source, self._descriptor.sample_rate, self._descriptor.signal_channel_count

    @admitted(scopes="acquisition")
    def start_preview(self, *, generation: str, expected_revision: str,
                      connection_id: str, selection: dict | None = None,
                      continuous: bool = False) -> dict:
        selected = PreviewSelection.from_value({} if selection is None else selection)
        if type(continuous) is not bool:
            raise ValueError("continuous must be a boolean")
        if not isinstance(expected_revision, str) or len(expected_revision) != 64:
            raise ValueError("A pinned configuration revision is required")
        if not isinstance(connection_id, str) or not connection_id:
            raise ValueError("A source connection ID is required")
        with self.lifecycle_lock:
            result = self._preview_request(EventType.StartAcquisitionPreview, {
                "generation": generation, "expected_revision": expected_revision,
                "connection_id": connection_id, "capture_id": uuid4().hex,
                "selection": selected.to_dict(), "continuous": continuous,
            })
            return {**result, **self._read_preview_cache(generation, result["capture_id"])}

    def get_preview(self, *, generation: str, capture_id: str | None = None) -> dict:
        if capture_id is not None:
            self._require_capture_id(capture_id)
        with self.lifecycle_lock:
            payload = {"generation": generation}
            if capture_id is not None:
                payload["capture_id"] = capture_id
            result = self._preview_request(EventType.GetAcquisitionPreview, payload)
            # These channels progress independently; preserve both counters.
            return {**result, **self._read_preview_cache(generation, result["capture_id"])}

    def get_preview_chunk(self, sequence_id: int, *, generation: str, capture_id: str) -> dict:
        self._require_capture_id(capture_id)
        if type(sequence_id) is not int or sequence_id < 0:
            raise ValueError("sequence_id must be a non-negative integer")
        with self.lifecycle_lock:
            result = self._preview_request(EventType.GetAcquisitionPreview,
                                           {"generation": generation, "capture_id": capture_id})
            cached = self._read_preview_cache(generation, capture_id, sequence_id)
            chunk = cached.get("chunk")
            if chunk is None:
                raise LookupError("The preview chunk is not retained")
            if any(chunk.get(key) != result.get(key) for key in (
                    "capture_id", "generation", "acquisition_revision", "engine_revision", "source_id", "connection_id")):
                raise ProfileRevisionConflict("Preview chunk belongs to a different capture")
            if chunk.get("sequence_id") != sequence_id:
                raise RuntimeError("Preview cache returned a different sequence")
            return chunk

    @staticmethod
    def _require_capture_id(capture_id) -> None:
        if not isinstance(capture_id, str) or not capture_id or len(capture_id) > 128:
            raise ValueError("A valid capture_id is required")

    def _require_preview_generation(self, generation) -> None:
        if not isinstance(generation, str) or not generation:
            raise ValueError("A runtime generation is required")
        if self._generation_provider is None or self._preview_provider is None:
            raise RuntimeError("Acquisition preview is unavailable")
        current = self._generation_provider()
        if current is None:
            raise RuntimeError("Engine is not ready")
        if current != generation:
            raise ProfileRevisionConflict("Preview belongs to a different runtime generation")

    @admitted(scopes="acquisition")
    async def start_preview_async(self, *, generation: str, expected_revision: str,
                                  connection_id: str, selection: dict | None = None,
                                  continuous: bool = False) -> dict:
        selected = PreviewSelection.from_value({} if selection is None else selection)
        if type(continuous) is not bool:
            raise ValueError("continuous must be a boolean")
        if not isinstance(expected_revision, str) or len(expected_revision) != 64:
            raise ValueError("A pinned configuration revision is required")
        if not isinstance(connection_id, str) or not connection_id:
            raise ValueError("A source connection ID is required")
        async with self.lifecycle_lock:
            result = await self._preview_request_async(EventType.StartAcquisitionPreview, {
                "generation": generation, "expected_revision": expected_revision,
                "connection_id": connection_id, "capture_id": uuid4().hex,
                "selection": selected.to_dict(), "continuous": continuous,
            })
            return {**result, **self._read_preview_cache(generation, result["capture_id"])}

    async def get_preview_async(self, *, generation: str, capture_id: str | None = None) -> dict:
        if capture_id is not None:
            self._require_capture_id(capture_id)
        async with self.lifecycle_lock:
            payload = {"generation": generation}
            if capture_id is not None:
                payload["capture_id"] = capture_id
            result = await self._preview_request_async(EventType.GetAcquisitionPreview, payload)
            return {**result, **self._read_preview_cache(generation, result["capture_id"])}

    async def get_preview_chunk_async(self, sequence_id: int, *, generation: str, capture_id: str) -> dict:
        self._require_capture_id(capture_id)
        if type(sequence_id) is not int or sequence_id < 0:
            raise ValueError("sequence_id must be a non-negative integer")
        async with self.lifecycle_lock:
            result = await self._preview_request_async(EventType.GetAcquisitionPreview,
                                                       {"generation": generation, "capture_id": capture_id})
            cached = self._read_preview_cache(generation, capture_id, sequence_id)
            chunk = cached.get("chunk")
            if chunk is None:
                raise LookupError("The preview chunk is not retained")
            if any(chunk.get(key) != result.get(key) for key in (
                    "capture_id", "generation", "acquisition_revision", "engine_revision", "source_id", "connection_id")):
                raise ProfileRevisionConflict("Preview chunk belongs to a different capture")
            if chunk.get("sequence_id") != sequence_id:
                raise RuntimeError("Preview cache returned a different sequence")
            return chunk

    def _validate_preview_result(self, payload, result) -> dict:
        generation = payload["generation"]
        self._require_preview_generation(generation)
        if not isinstance(result, dict) or "capture_id" not in result:
            raise RuntimeError("Worker returned invalid acquisition preview status")
        if (result.get("generation") != generation or payload.get("capture_id") is not None
                and result["capture_id"] != payload["capture_id"]):
            raise ProfileRevisionConflict("Preview belongs to a different capture or runtime generation")
        return deepcopy(result)

    def _preview_request(self, event_type, payload) -> dict:
        generation = payload["generation"]
        self._require_preview_generation(generation)
        result = self._command_executor.request(event_type, payload).data
        return self._validate_preview_result(payload, result)

    async def _preview_request_async(self, event_type, payload) -> dict:
        generation = payload["generation"]
        self._require_preview_generation(generation)
        result = (await request_command_async(self._command_executor, event_type, payload)).data
        return self._validate_preview_result(payload, result)

    def _read_preview_cache(self, generation, capture_id, sequence_id=None) -> dict:
        cached = (self._preview_provider(capture_id) if sequence_id is None
                  else self._preview_provider(capture_id, sequence_id))
        self._require_preview_generation(generation)
        return deepcopy(cached)

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _clear_metadata(self) -> None:
        self._descriptor = None
        self._raw_metadata = None
        self._descriptor_owner = None
