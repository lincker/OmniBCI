"""
AcquisitionAppService — Application Service.

Translates acquisition commands/queries into confirmed engine commands.
Keeps acquisition routing and result-waiting logic out of the routers.
"""

import asyncio
from collections.abc import Mapping
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass, replace
import logging
from threading import RLock
from types import MappingProxyType
from uuid import uuid4
from omnibci.application.acquisition_preview import PreviewSelection
from omnibci.application.configuration.errors import ProfileRevisionConflict
from omnibci.application.runtime_admission import AsyncSyncRLock, admitted
from omnibci.application.processing_source import acquisition_binding_key, binding_selection_id, source_id_for
from omnibci.application.source_expectations import compare_source_expectations
from omnibci.domain.signal_info import SignalInfo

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


def _freeze_value(value):
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze_value(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(item) for item in value)
    return deepcopy(value)


def _thaw_value(value):
    if isinstance(value, Mapping):
        return {key: _thaw_value(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw_value(item) for item in value]
    return deepcopy(value)


@dataclass(frozen=True)
class AcquisitionObservation:
    """Immutable snapshot of worker connection state and confirmed source metadata."""

    connected: bool = False
    streaming: bool = False
    connection_id: str | None = None
    source_id: str | None = None
    descriptor: SignalInfo | None = None
    raw_metadata: Mapping | None = None
    descriptor_owner: object = None
    invalidation_epoch: int = 0

    def __post_init__(self) -> None:
        if self.raw_metadata is not None and not isinstance(self.raw_metadata, MappingProxyType):
            object.__setattr__(self, "raw_metadata", _freeze_value(self.raw_metadata))
        if self.descriptor_owner is not None:
            object.__setattr__(self, "descriptor_owner", _freeze_value(self.descriptor_owner))

    def descriptor_copy(self) -> dict | None:
        if self.descriptor is None or self.raw_metadata is None:
            return None
        return _thaw_value(self.raw_metadata["descriptor"])

    def metadata_copy(self) -> dict | None:
        if self.raw_metadata is None:
            return None
        return _thaw_value(self.raw_metadata)

    def descriptor_for(self, binding: dict | None) -> dict | None:
        if _freeze_value(acquisition_binding_key(binding)) != self.descriptor_owner:
            return None
        return self.descriptor_copy()


@dataclass(frozen=True)
class _MetadataReadContext:
    binding: dict | None
    owner_key: object
    generation: str | None
    start_epoch: int
    start_connection_id: str | None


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
        # Atomic projection of worker-reported device state (AcquisitionState)
        # and confirmed source metadata; read without acquiring lifecycle_lock.
        self._state_lock = RLock()
        self._observation = AcquisitionObservation()
        self.lifecycle_lock = AsyncSyncRLock()
        self._prepare_signal = None
        self._prepare_signal_async = None
        self._metadata_binding = None
        self._owner_guard = None
        self._preview_provider = preview_provider
        self._generation_provider = generation_provider
        self._state_listeners = []

    def add_state_listener(self, callback) -> None:
        """Register a non-blocking callback invoked when acquisition state or metadata changes."""
        with self._state_lock:
            if callback not in self._state_listeners:
                self._state_listeners.append(callback)

    def _notify_state_changed(self) -> None:
        with self._state_lock:
            listeners = tuple(self._state_listeners)
        for listener in listeners:
            try:
                listener()
            except Exception:
                logger.exception("Acquisition state listener failed")

    def set_signal_preparer(self, callback, *, async_callback=None) -> None:
        """Install the signal preparation application service after composition."""
        self._prepare_signal = callback
        self._prepare_signal_async = async_callback

    def set_metadata_binding(self, binding_provider, *, owner_guard=None) -> None:
        """Scope connection metadata to the binding that owns the running source."""
        self._metadata_binding = binding_provider
        self._owner_guard = owner_guard

    @contextmanager
    def _owner_context(self):
        """Capture (binding, generation) outside _state_lock; hold engine guard when wired."""
        if self._owner_guard is not None:
            with self._owner_guard() as owner_state:
                yield owner_state
            return
        binding = deepcopy(self._metadata_binding()) if self._metadata_binding is not None else None
        generation = self._generation_provider() if self._generation_provider is not None else None
        yield binding, generation

    def observe(self) -> AcquisitionObservation:
        """Capture one coherent immutable acquisition observation without blocking on workers."""
        with self._state_lock:
            return self._observation

    @property
    def cached_descriptor(self) -> dict | None:
        """Return the last confirmed metadata; disconnect invalidates this view."""
        return self.observe().descriptor_copy()

    @property
    def is_streaming(self) -> bool:
        """Return the most recent worker-reported streaming state."""
        return self.observe().streaming

    def cached_descriptor_for(self, binding: dict | None) -> dict | None:
        """Return an observation only for the acquisition selection that owns it."""
        return self.observe().descriptor_for(binding)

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
        cleared = False
        try:
            with self._admission.stop_transition_sync("acquisition") if self._admission is not None else nullcontext():
                with self.lifecycle_lock:
                    cleared = self._clear_metadata(invalidate=True)
                    self._command_executor.request(EventType.DisconnectDataProvider, None)
        finally:
            if cleared:
                self._notify_state_changed()
        logger.info("DisconnectDataProvider event dispatched")

    async def handle_disconnect_async(self, cmd: DisconnectDataProviderCommand) -> None:
        cleared = False
        try:
            if self._admission is not None:
                async with self._admission.stop_transition("acquisition"):
                    async with self.lifecycle_lock:
                        cleared = self._clear_metadata(invalidate=True)
                        await request_command_async(self._command_executor, EventType.DisconnectDataProvider, None)
            else:
                async with self.lifecycle_lock:
                    cleared = self._clear_metadata(invalidate=True)
                    await request_command_async(self._command_executor, EventType.DisconnectDataProvider, None)
        finally:
            if cleared:
                self._notify_state_changed()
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
        if self.observe().descriptor is None:
            try:
                self.get_descriptor(refresh=True)
            except Exception as exc:
                logger.warning("Source metadata is unavailable: %s", exc)

    async def _capture_descriptor_async(self):
        if self.observe().descriptor is None:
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
        with self._state_lock:
            self._observation = AcquisitionObservation(
                invalidation_epoch=self._observation.invalidation_epoch + 1,
            )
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
        owner_ctx = self._owner_context() if snap.connected else nullcontext((None, None))
        with owner_ctx as (binding, _):
            connected_source = (
                self._configured_source_id(binding) if snap.connected else None
            )
            with self._state_lock:
                current = self._observation
                next_connection = snap.connection_id if snap.connected else None
                replaced = (
                    not snap.connected
                    or (current.connection_id is not None and snap.connection_id != current.connection_id)
                )
                keep_metadata = bool(snap.connected and snap.connection_id == current.connection_id)
                self._observation = AcquisitionObservation(
                    connected=snap.connected,
                    streaming=snap.streaming,
                    connection_id=next_connection,
                    source_id=(
                        current.source_id
                        if keep_metadata and current.source_id is not None
                        else connected_source
                    ),
                    descriptor=current.descriptor if keep_metadata else None,
                    raw_metadata=current.raw_metadata if keep_metadata else None,
                    descriptor_owner=current.descriptor_owner if keep_metadata else None,
                    invalidation_epoch=current.invalidation_epoch + (1 if replaced else 0),
                )
        self._notify_state_changed()

    # ------------------------------------------------------------------
    # Query handlers
    # ------------------------------------------------------------------

    @admitted(scopes=())
    def get_metadata(self, *, refresh: bool = False) -> dict:
        """Read plugin metadata for the current connection without saving a profile."""
        changed = False
        try:
            with self.lifecycle_lock:
                context, cleared = self._begin_metadata_read()
                changed = cleared
                result = self._command_executor.request(
                    EventType.GetSourceMetadata, {"refresh": refresh}, timeout_s=5.0,
                )
                _, observation = self._apply_metadata_result(context, result)
                changed = True
                data = observation.metadata_copy()
        finally:
            if changed:
                self._notify_state_changed()
        assert data is not None
        return data

    @admitted(scopes=())
    async def get_metadata_async(self, *, refresh: bool = False) -> dict:
        """Async variant reading plugin metadata without blocking a worker thread."""
        changed = False
        try:
            async with self.lifecycle_lock:
                context, cleared = self._begin_metadata_read()
                changed = cleared
                result = await request_command_async(
                    self._command_executor, EventType.GetSourceMetadata, {"refresh": refresh}, timeout_s=5.0,
                )
                _, observation = self._apply_metadata_result(context, result)
                changed = True
                data = observation.metadata_copy()
        finally:
            if changed:
                self._notify_state_changed()
        assert data is not None
        return data

    @admitted(scopes=())
    def get_descriptor(self, *, refresh: bool = False) -> dict:
        """Return the internal signal description required to prepare processing."""
        changed = False
        try:
            with self.lifecycle_lock:
                context, cleared = self._begin_metadata_read()
                changed = cleared
                result = self._command_executor.request(
                    EventType.GetSourceMetadata, {"refresh": refresh}, timeout_s=5.0,
                )
                result, observation = self._apply_metadata_result(context, result)
                changed = True
                descriptor = observation.descriptor_copy()
                if descriptor is None:
                    raise CommandRejectedError(CommandResult(
                        result.command_id, result.command, False,
                        message=result.data["descriptor_error"] or "Source does not provide a valid acquisition descriptor",
                        error_code="INVALID_ACQUISITION_DESCRIPTOR", failure_kind=CommandFailureKind.REJECTED,
                    ))
        finally:
            if changed:
                self._notify_state_changed()
        return descriptor

    @admitted(scopes=())
    async def get_descriptor_async(self, *, refresh: bool = False) -> dict:
        """Async variant returning the internal signal description."""
        changed = False
        try:
            async with self.lifecycle_lock:
                context, cleared = self._begin_metadata_read()
                changed = cleared
                result = await request_command_async(
                    self._command_executor, EventType.GetSourceMetadata, {"refresh": refresh}, timeout_s=5.0,
                )
                result, observation = self._apply_metadata_result(context, result)
                changed = True
                descriptor = observation.descriptor_copy()
                if descriptor is None:
                    raise CommandRejectedError(CommandResult(
                        result.command_id, result.command, False,
                        message=result.data["descriptor_error"] or "Source does not provide a valid acquisition descriptor",
                        error_code="INVALID_ACQUISITION_DESCRIPTOR", failure_kind=CommandFailureKind.REJECTED,
                    ))
        finally:
            if changed:
                self._notify_state_changed()
        return descriptor

    def _begin_metadata_read(self) -> tuple[_MetadataReadContext, bool]:
        with self._owner_context() as (binding, generation):
            owner_key = _freeze_value(acquisition_binding_key(binding))
            with self._state_lock:
                current = self._observation
                had_metadata = (
                    current.descriptor is not None
                    or current.raw_metadata is not None
                    or current.descriptor_owner is not None
                )
                if had_metadata:
                    self._observation = replace(
                        current,
                        descriptor=None,
                        raw_metadata=None,
                        descriptor_owner=None,
                    )
                context = _MetadataReadContext(
                    binding=binding,
                    owner_key=owner_key,
                    generation=generation,
                    start_epoch=current.invalidation_epoch,
                    start_connection_id=current.connection_id,
                )
                return context, had_metadata

    def _apply_metadata_result(self, context: _MetadataReadContext, result):
        try:
            value = metadata_receipt(result.data)
        except (TypeError, ValueError) as exc:
            raise RuntimeError(str(exc)) from exc
        metadata = descriptor_layout(value["descriptor"]) if value["descriptor"] is not None else None
        raw_metadata = {
            key: deepcopy(value[key]) for key in ("source_id", "connection_id", "metadata", "descriptor")
        }
        raw_metadata["comparison"] = (
            compare_source_expectations(context.binding, value["descriptor"]) if metadata is not None else None
        )
        frozen_raw = _freeze_value(raw_metadata)
        reply_connection = value["connection_id"]
        with self._owner_context() as (current_binding, current_generation):
            current_owner = _freeze_value(acquisition_binding_key(current_binding))
            with self._state_lock:
                current = self._observation
                if (
                    current.invalidation_epoch != context.start_epoch
                    or (context.start_connection_id is not None and reply_connection != context.start_connection_id)
                    or (current.connection_id is not None and current.connection_id != reply_connection)
                    or current_owner != context.owner_key
                    or current_generation != context.generation
                ):
                    raise ProfileRevisionConflict("Source connection changed while reading metadata")
                published = AcquisitionObservation(
                    connected=current.connected,
                    streaming=current.streaming,
                    connection_id=reply_connection,
                    source_id=value["source_id"],
                    descriptor=metadata,
                    raw_metadata=frozen_raw,
                    descriptor_owner=context.owner_key,
                    invalidation_epoch=current.invalidation_epoch,
                )
                self._observation = published
        return result, published

    def status_from_observation(self, observation: AcquisitionObservation) -> AcquisitionStatusResult:
        """Build AcquisitionStatusResult from one captured immutable observation."""
        source, sample_rate, channel_count = self._device_metadata(observation)
        provenance = (
            observation.raw_metadata["descriptor"]["provenance"]
            if observation.descriptor is not None and observation.raw_metadata is not None
            else None
        )
        return AcquisitionStatusResult(
            connected=observation.connected,
            streaming=observation.streaming,
            source=source,
            sample_rate=sample_rate,
            channel_count=channel_count,
            metadata_available=observation.raw_metadata is not None,
            metadata_provenance=provenance,
            connection_id=observation.connection_id,
        )

    def handle_get_status(self, query: GetAcquisitionStatusQuery) -> AcquisitionStatusResult:
        return self.status_from_observation(self.observe())

    def _configured_source_id(self, binding: dict | None) -> str | None:
        source = binding_selection_id(binding)
        if source is None and self._settings is not None:
            source = source_id_for(self._settings)
        return source

    def _device_metadata(self, observation: AcquisitionObservation | None = None):
        """Show source dimensions only after the connected plugin reports them."""
        if observation is None:
            observation = self.observe()
        if observation.raw_metadata is None:
            if observation.connected:
                return observation.source_id, None, None
            binding = self._metadata_binding() if self._metadata_binding is not None else None
            return self._configured_source_id(binding), None, None
        source = observation.raw_metadata["source_id"]
        if (
            observation.descriptor is None
            or observation.raw_metadata["descriptor"]["provenance"] == "user-declared"
        ):
            return source, None, None
        return source, observation.descriptor.sample_rate, observation.descriptor.signal_channel_count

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

    def _clear_metadata(self, *, invalidate: bool = False) -> bool:
        with self._state_lock:
            current = self._observation
            had_metadata = (
                current.descriptor is not None
                or current.raw_metadata is not None
                or current.descriptor_owner is not None
            )
            if had_metadata or invalidate:
                self._observation = replace(
                    current,
                    descriptor=None,
                    raw_metadata=None,
                    descriptor_owner=None,
                    invalidation_epoch=current.invalidation_epoch + (1 if invalidate else 0),
                )
            return had_metadata
