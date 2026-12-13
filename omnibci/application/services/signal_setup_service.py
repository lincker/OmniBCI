"""Resolve decoder input against the selected or running Acquisition binding."""
from dataclasses import replace
from hashlib import sha256
import json
import logging
from uuid import uuid4

from omnibci.application.configuration.definitions import (
    module_runtime_settings,
    snapshot_engine_revision,
    snapshot_generation,
    snapshot_identity,
    snapshot_module_revision,
)
from omnibci.application.configuration.errors import (
    ConfigProfileValidationError, PluginProfileNotFoundError, ProfileRevisionConflict,
)
from omnibci.application.plugin_management.identity import PluginSelection
from omnibci.application.processing_source import (
    acquisition_binding_key, binding_for, processing_binding_key, processing_input,
    source_id_for, validate_source_binding,
)
from omnibci.application.queries.acquisition_queries import GetAcquisitionStatusQuery
from omnibci.application.runtime_admission import AsyncSyncRLock, admitted
from omnibci.application.services.acquisition_service import AcquisitionObservation
from omnibci.application.services.command_result_service import (
    CommandTimeoutError,
    call_service_async,
    request_command_async,
)
from omnibci.application.events import SignalPreparationReceipt, StreamDrainReceipt
from omnibci.application.source_expectations import validate_source_expectations
from omnibci.application.source_metadata import descriptor_layout, source_fingerprint
from omnibci.domain.channel_mapping import ProcessingInput, compile_processing_plan
from omnibci.shared.events import EventType


logger = logging.getLogger(__name__)


def _input_value(snapshot):
    value = processing_input(snapshot)
    return value.to_dict() if value is not None else None


class SignalSetupService:
    def __init__(self, profiles, engine, acquisition, commands):
        self.profiles = profiles
        self.engine = engine
        self.acquisition = acquisition
        self.commands = commands
        self._admission = engine.admission
        self._receipt = None
        self._pending_receipt = None
        self._bound_key = None
        self._source_fingerprint = None
        self._preparation_error = None
        self._input_lock = AsyncSyncRLock()
        self._state_listeners = []

    def add_state_listener(self, callback) -> None:
        """Register a non-blocking callback invoked when signal preparation state changes."""
        if callback not in self._state_listeners:
            self._state_listeners.append(callback)

    def _notify_state_changed(self) -> None:
        for listener in tuple(self._state_listeners):
            try:
                listener()
            except Exception:
                logger.exception("Signal setup state listener failed")

    def reset(self):
        """Discard preparation receipts when the processing worker is stopped."""
        self._receipt = None
        self._pending_receipt = None
        self._bound_key = None
        self._source_fingerprint = None
        self._preparation_error = None
        self._notify_state_changed()

    def on_input_fault(self, event):
        """Project the current input failure without blocking the event consumer."""
        fault = event.data
        if (not isinstance(fault, dict) or not any(
                receipt is not None and all(fault.get(key) == getattr(receipt, key) for key in (
                    "generation", "engine_revision", "acquisition_revision", "input_id"))
                for receipt in (self._receipt, self._pending_receipt))):
            return
        self._preparation_error = str(fault.get("reason") or "Processing input is unavailable")
        if self._admission is not None:
            self._admission.quarantine(self._preparation_error, "processing")
        self._notify_state_changed()

    def read(self, *, acquisition_observation=None):
        accepted = self.profiles.selected_configuration(("acquisition", "processing"))
        source_error = self._preparation_error
        try:
            accepted_settings = self.profiles.materialize(accepted) if accepted else {}
        except ValueError as exc:
            source_error = str(exc)
            accepted_settings = {"PLUGINS.bindings": [binding.to_dict() for binding in accepted.bindings()]}
        active = self.engine.applied_snapshot if self.engine.is_engine_ready else None
        selected = accepted_settings or active or {}
        inputs = []
        for snapshot in (accepted_settings, active or {}):
            try:
                inputs.append(_input_value(snapshot))
            except (ValueError, TypeError) as exc:
                inputs.append(None)
                source_error = source_error or str(exc)
        accepted_input, active_input = inputs
        selected_input = accepted_input if accepted_settings else active_input
        decoder = binding_for(selected, "processing.decoder") or {}
        source_binding = binding_for(selected, "acquisition.source")
        observation = acquisition_observation
        if observation is None:
            observe = getattr(self.acquisition, "observe", None)
            if callable(observe):
                candidate = observe()
                if isinstance(candidate, AcquisitionObservation):
                    observation = candidate
        if observation is not None:
            acq_connected = bool(observation.connected)
            acq_connection_id = observation.connection_id
            has_connection_id = True
            metadata = observation.descriptor_for(source_binding) if active else None
        else:
            metadata = self.acquisition.cached_descriptor_for(source_binding) if active else None
            get_status = getattr(self.acquisition, "handle_get_status", None)
            if callable(get_status):
                status = get_status(GetAcquisitionStatusQuery())
                acq_connected = bool(getattr(status, "connected", True))
                has_connection_id = hasattr(status, "connection_id")
                acq_connection_id = getattr(status, "connection_id", None) if has_connection_id else None
            else:
                acq_connected = True
                has_connection_id = False
                acq_connection_id = None
        if metadata is not None:
            if not acq_connected or (
                has_connection_id
                and (not isinstance(acq_connection_id, str) or not acq_connection_id
                     or metadata.get("connection_id") != acq_connection_id)
            ):
                metadata = None
        if metadata is not None:
            try:
                validate_source_binding(selected, metadata)
            except ValueError:
                metadata = None
        receipt = self._receipt
        # A processing-only update preserves the prepared source contract.
        if (not source_error and active and receipt
                and receipt.generation == active.get("CONFIG.generation")
                and receipt.engine_revision == active.get("CONFIG.engine_revision")
                and receipt.acquisition_revision == active.get("CONFIG.module_revisions", {}).get("acquisition")
                and self._bound_key == processing_binding_key(active)):
            receipt = replace(receipt, processing_revision=active["CONFIG.module_revisions"]["processing"])
        ready = bool(self.engine.is_module_running("processing")
                     and self.engine.is_module_running("acquisition")
                     and acq_connected
                     and (self._admission is None or not self._admission.requires_recovery("processing"))
                     and not source_error and active and metadata and receipt
                     and isinstance(receipt.connection_id, str) and bool(receipt.connection_id)
                     and (not has_connection_id or receipt.connection_id == acq_connection_id)
                     and self._bound_key == processing_binding_key(selected)
                     and self._bound_key == processing_binding_key(active)
                     and receipt.generation == active.get("CONFIG.generation")
                     and receipt.engine_revision == active.get("CONFIG.engine_revision")
                     and receipt.acquisition_revision == active.get("CONFIG.module_revisions", {}).get("acquisition")
                     and receipt.processing_revision == active.get("CONFIG.module_revisions", {}).get("processing")
                     and receipt.source_fingerprint == source_fingerprint(metadata)
                     and receipt.connection_id == metadata.get("connection_id"))
        source_id = source_id_for(selected)
        profile = self._profile(source_binding)
        source_context = None
        if source_id is not None:
            same_source = bool(active and source_id == source_id_for(active)
                               and acquisition_binding_key(source_binding) == acquisition_binding_key(
                                   binding_for(active, "acquisition.source")))
            source_context = {"source_id": source_id,
                              "profile_id": source_binding.get("profile_id") if source_binding else None,
                              "profile_name": profile.name if profile else None,
                              "profile_revision": source_binding.get("profile_revision") if source_binding else None,
                              "state": "active" if same_source else "selected",
                              "metadata_origin": "connected" if metadata else "unavailable"}
        source_revision = sha256(json.dumps({
            "source_id": source_id, "binding": acquisition_binding_key(source_binding),
            "metadata": metadata, "generation": active.get("CONFIG.generation") if active and metadata else None,
        }, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return {"processing_input": selected_input,
                "selected_source_id": source_id, "selected_decoder_profile_id": decoder.get("profile_id"),
                "selected_decoder_selection": decoder.get("selection"),
                "source_binding": source_context, "source_revision": source_revision,
                "acquisition_descriptor": metadata, "source_error": source_error,
                "accepted_input": accepted_input,
                "active_input": active_input,
                "readiness": {"ready": ready, "receipt": receipt.to_dict() if ready else None}}

    def _profile(self, binding):
        if binding and binding.get("profile_id"):
            try:
                return self.profiles.get_profile(binding["profile_id"])
            except PluginProfileNotFoundError:
                pass
        return None

    def _validate_decoder_channels(self, selection, plan):
        if selection is None:
            return
        definition = self.profiles.get_plugin_configuration("decoder", PluginSelection.from_dict(selection))
        if definition.channel_requirements is not None:
            definition.channel_requirements.validate_channels(plan.output_channels)
            definition.channel_requirements.validate_sample_rate(plan.source.sample_rate)

    def preview_input(self, value, *, expected_source_revision=None, decoder_selection=None):
        """Preview a decoder draft using only Acquisition-owned source facts."""
        try:
            draft = ProcessingInput.from_dict(value)
            context = self.read()
            if expected_source_revision is not None and expected_source_revision != context["source_revision"]:
                raise ProfileRevisionConflict("Acquisition source changed; refresh its information and preview again")
            if context["acquisition_descriptor"] is None:
                raise ValueError(context["source_error"] or
                                 "Connect the acquisition source and get metadata before previewing processing input")
            source = descriptor_layout(context["acquisition_descriptor"])
            plan = compile_processing_plan(source, draft)
            self._validate_decoder_channels(decoder_selection or context["selected_decoder_selection"], plan)
            # A source switch while resolving a draft must not publish an obsolete preview.
            current = self.read()
            if context["source_revision"] != current["source_revision"]:
                raise ProfileRevisionConflict("Acquisition source changed; refresh its information and preview again")
            if decoder_selection is None and context["selected_decoder_selection"] != current["selected_decoder_selection"]:
                raise ProfileRevisionConflict("Selected decoder changed; review its requirements and preview again")
            return {"plan": {**plan.to_dict(), "source": context["acquisition_descriptor"]}, "warnings": [],
                    "source_revision": context["source_revision"]}
        except (ValueError, TypeError) as exc:
            raise ConfigProfileValidationError(str(exc)) from exc

    def try_prepare(self):
        """Keep source reading available when Processing cannot accept its input."""
        try:
            return self.prepare()
        except Exception as exc:
            self._preparation_error = str(exc)
            if isinstance(exc, CommandTimeoutError) and self._admission is not None:
                self._admission.quarantine(str(exc), "processing")
            logger.warning("Processing input is unavailable: %s", exc)
            return None

    async def try_prepare_async(self):
        """Async variant keeping source reading available when Processing cannot accept its input."""
        try:
            return await self.prepare_async()
        except Exception as exc:
            self._preparation_error = str(exc)
            if isinstance(exc, CommandTimeoutError) and self._admission is not None:
                self._admission.quarantine(str(exc), "processing")
            logger.warning("Processing input is unavailable: %s", exc)
            return None

    @admitted(scopes="processing", recovery=True)
    def detach(self):
        """End only the processing input; the source keeps reading."""
        with self._input_lock:
            receipt = self._detach_input()
            self.reset()
            return receipt

    @admitted(scopes="processing", recovery=True)
    async def detach_async(self):
        """Async variant ending only the processing input without blocking a worker thread."""
        async with self._input_lock:
            receipt = await self._detach_input_async()
            self.reset()
            return receipt

    @staticmethod
    def _validate_detach_receipt(data, snapshot) -> StreamDrainReceipt:
        receipt = StreamDrainReceipt.from_value(data)
        if (receipt.generation != snapshot_generation(snapshot)
                or receipt.engine_revision != snapshot_engine_revision(snapshot)
                or receipt.acquisition_revision != snapshot_module_revision(snapshot, "acquisition")):
            raise RuntimeError("Processing input boundary belongs to a different source")
        return receipt

    def _detach_input(self):
        with self.acquisition.lifecycle_lock:
            if not self.engine.is_module_running("acquisition"):
                if self._receipt is not None and self.engine.is_module_running("processing"):
                    snapshot = self.engine.applied_snapshot
                    self.commands.request(EventType.ResetProcessingInput, snapshot_identity(snapshot, "processing"))
                return None
            snapshot = self.engine.applied_snapshot or {}
            result = self.commands.request(EventType.DetachProcessingInput, {
                **snapshot_identity(snapshot, "acquisition"),
                "drain": self.engine.is_module_running("processing"),
            })
            return self._validate_detach_receipt(result.data, snapshot)

    async def _detach_input_async(self):
        async with self.acquisition.lifecycle_lock:
            if not self.engine.is_module_running("acquisition"):
                if self._receipt is not None and self.engine.is_module_running("processing"):
                    snapshot = self.engine.applied_snapshot
                    await request_command_async(
                        self.commands, EventType.ResetProcessingInput, snapshot_identity(snapshot, "processing"),
                    )
                return None
            snapshot = self.engine.applied_snapshot or {}
            result = await request_command_async(self.commands, EventType.DetachProcessingInput, {
                **snapshot_identity(snapshot, "acquisition"),
                "drain": self.engine.is_module_running("processing"),
            })
            return self._validate_detach_receipt(result.data, snapshot)

    @admitted(scopes="processing")
    def prepare(self):
        with self._input_lock:
            try:
                return self._prepare()
            except Exception as exc:
                # Keep the previous source fingerprint for explicit drift
                # validation, but never keep feeding its invalidated plan.
                if self._receipt is not None:
                    try:
                        self._detach_input()
                    except Exception as recovery:
                        if self._admission is not None:
                            self._admission.quarantine(str(recovery), "processing")
                self._preparation_error = str(exc)
                self._notify_state_changed()
                raise

    @admitted(scopes="processing")
    async def prepare_async(self):
        async with self._input_lock:
            try:
                return await self._prepare_async()
            except Exception as exc:
                if self._receipt is not None:
                    try:
                        await self._detach_input_async()
                    except Exception as recovery:
                        if self._admission is not None:
                            self._admission.quarantine(str(recovery), "processing")
                self._preparation_error = str(exc)
                self._notify_state_changed()
                raise

    def _compile_preparation(self, snapshot, metadata, value):
        try:
            validate_source_binding(snapshot, metadata)
            validate_source_expectations(snapshot, metadata)
            plan = compile_processing_plan(
                descriptor_layout(metadata), value, snapshot_module_revision(snapshot, "acquisition"),
            )
            decoder = binding_for(snapshot, "processing.decoder")
            self._validate_decoder_channels(decoder["selection"] if decoder else None, plan)
        except (ValueError, TypeError) as exc:
            raise ConfigProfileValidationError(str(exc)) from exc
        receipt = SignalPreparationReceipt(
            generation=snapshot_generation(snapshot),
            acquisition_revision=snapshot_module_revision(snapshot, "acquisition"),
            processing_revision=snapshot_module_revision(snapshot, "processing"),
            engine_revision=snapshot_engine_revision(snapshot),
            connection_id=metadata["connection_id"],
            source_fingerprint=source_fingerprint(metadata),
            plan_fingerprint=plan.fingerprint, input_id=uuid4().hex,
        )
        return plan, receipt

    def _prepare(self):
        if not self.engine.is_module_running("processing"):
            self.reset()
            return None
        if not self.engine.is_module_running("acquisition"):
            self.detach()
            return None
        snapshot = self.engine.applied_snapshot
        try:
            value = processing_input(snapshot or {})
        except (ValueError, TypeError) as exc:
            raise ConfigProfileValidationError(str(exc)) from exc
        if value is None:
            return None
        if not self.engine.is_engine_ready:
            raise RuntimeError("Start the engine before preparing signal processing")
        status = self.acquisition.handle_get_status(GetAcquisitionStatusQuery())
        if not status.connected:
            if self._receipt is not None:
                self.detach()
            return None
        metadata = self.acquisition.get_descriptor(refresh=not status.streaming)
        source_key = processing_binding_key(snapshot)
        if (self._bound_key == source_key and self._receipt
                and self._receipt.generation == snapshot_generation(snapshot)
                and self._source_fingerprint != source_fingerprint(metadata)):
            raise ConfigProfileValidationError(
                "Source metadata changed since preparation; inspect and explicitly update the acquisition or decoder input")
        if (self._receipt and self._preparation_error is None and self._bound_key == source_key
                and self._receipt.generation == snapshot_generation(snapshot)
                and self._receipt.engine_revision == snapshot_engine_revision(snapshot)
                and self._receipt.connection_id == metadata["connection_id"]
                and self._receipt.acquisition_revision == snapshot_module_revision(snapshot, "acquisition")):
            self._receipt = replace(self._receipt, processing_revision=snapshot_module_revision(snapshot, "processing"))
            self._preparation_error = None
            return self._receipt.to_dict()
        if self._receipt is not None:
            self.detach()
        plan, receipt = self._compile_preparation(snapshot, metadata, value)
        result = self.commands.request(EventType.PrepareSignalProcessing,
                                       {"plan": plan.to_dict(), "receipt": receipt.to_dict(),
                                        "settings_snapshot": module_runtime_settings(snapshot, "processing")})
        if result.data != receipt.to_dict():
            raise RuntimeError("Signal Processing did not acknowledge the current signal plan")
        self._preparation_error = None
        self._pending_receipt = receipt
        try:
            attached = self.commands.request(EventType.AttachProcessingInput, receipt.to_dict()).data
            if (not isinstance(attached, dict) or attached.get("attached") is not True
                    or any(attached.get(key) != value for key, value in receipt.to_dict().items())):
                raise RuntimeError("Signal Processing did not acknowledge the input boundary")
            if self._preparation_error is not None:
                raise RuntimeError(self._preparation_error)
            self._receipt = receipt
            self._bound_key, self._source_fingerprint = source_key, source_fingerprint(metadata)
            return receipt.to_dict()
        except Exception:
            try:
                self._detach_input()
            except Exception as recovery:
                if self._admission is not None:
                    self._admission.quarantine(str(recovery), "processing")
            raise
        finally:
            self._pending_receipt = None
            self._notify_state_changed()

    async def _prepare_async(self):
        if not self.engine.is_module_running("processing"):
            self.reset()
            return None
        if not self.engine.is_module_running("acquisition"):
            await self.detach_async()
            return None
        snapshot = self.engine.applied_snapshot
        try:
            value = processing_input(snapshot or {})
        except (ValueError, TypeError) as exc:
            raise ConfigProfileValidationError(str(exc)) from exc
        if value is None:
            return None
        if not self.engine.is_engine_ready:
            raise RuntimeError("Start the engine before preparing signal processing")
        status = self.acquisition.handle_get_status(GetAcquisitionStatusQuery())
        if not status.connected:
            if self._receipt is not None:
                await self.detach_async()
            return None
        metadata = await call_service_async(
            self.acquisition, "get_descriptor_async", "get_descriptor", refresh=not status.streaming,
        )
        source_key = processing_binding_key(snapshot)
        if (self._bound_key == source_key and self._receipt
                and self._receipt.generation == snapshot_generation(snapshot)
                and self._source_fingerprint != source_fingerprint(metadata)):
            raise ConfigProfileValidationError(
                "Source metadata changed since preparation; inspect and explicitly update the acquisition or decoder input")
        if (self._receipt and self._preparation_error is None and self._bound_key == source_key
                and self._receipt.generation == snapshot_generation(snapshot)
                and self._receipt.engine_revision == snapshot_engine_revision(snapshot)
                and self._receipt.connection_id == metadata["connection_id"]
                and self._receipt.acquisition_revision == snapshot_module_revision(snapshot, "acquisition")):
            self._receipt = replace(self._receipt, processing_revision=snapshot_module_revision(snapshot, "processing"))
            self._preparation_error = None
            return self._receipt.to_dict()
        if self._receipt is not None:
            await self.detach_async()
        plan, receipt = self._compile_preparation(snapshot, metadata, value)
        result = await request_command_async(
            self.commands, EventType.PrepareSignalProcessing,
            {"plan": plan.to_dict(), "receipt": receipt.to_dict(),
             "settings_snapshot": module_runtime_settings(snapshot, "processing")},
        )
        if result.data != receipt.to_dict():
            raise RuntimeError("Signal Processing did not acknowledge the current signal plan")
        self._preparation_error = None
        self._pending_receipt = receipt
        try:
            attached = (await request_command_async(
                self.commands, EventType.AttachProcessingInput, receipt.to_dict(),
            )).data
            if (not isinstance(attached, dict) or attached.get("attached") is not True
                    or any(attached.get(key) != value for key, value in receipt.to_dict().items())):
                raise RuntimeError("Signal Processing did not acknowledge the input boundary")
            if self._preparation_error is not None:
                raise RuntimeError(self._preparation_error)
            self._receipt = receipt
            self._bound_key, self._source_fingerprint = source_key, source_fingerprint(metadata)
            return receipt.to_dict()
        except Exception:
            try:
                await self._detach_input_async()
            except Exception as recovery:
                if self._admission is not None:
                    self._admission.quarantine(str(recovery), "processing")
            raise
        finally:
            self._pending_receipt = None
            self._notify_state_changed()
