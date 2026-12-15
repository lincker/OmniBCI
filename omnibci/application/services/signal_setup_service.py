"""Resolve decoder input against the selected or running Acquisition binding."""
import asyncio
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
import json
import logging
from threading import RLock
from uuid import uuid4

from omnibci.application.configuration.definitions import PreparedModuleConfig
from omnibci.application.configuration.errors import (
    ConfigProfileValidationError, PluginProfileNotFoundError, ProfileRevisionConflict,
)
from omnibci.application.plugin_management.identity import PluginSelection
from omnibci.application.processing_source import (
    acquisition_binding_key, processing_binding_key, processing_input,
    source_id_for, validate_source_binding,
)
from omnibci.application.queries.acquisition_queries import GetAcquisitionStatusQuery
from omnibci.application.runtime_admission import admitted
from omnibci.application.services.acquisition_service import (
    AcquisitionObservation,
    observe_acquisition_status,
)
from omnibci.application.services.command_result_service import (
    CommandDeliveryError,
    CommandExecutionError,
    CommandTimeoutError,
)
from omnibci.application.events import (
    ProcessingAttachmentReceipt,
    SignalPreparationReceipt,
    StreamDrainReceipt,
)
from omnibci.application.source_expectations import validate_source_expectations
from omnibci.application.source_metadata import descriptor_layout, source_fingerprint
from omnibci.domain.channel_mapping import ProcessingInput, compile_processing_plan
from omnibci.shared.events import EventType


logger = logging.getLogger(__name__)


def _input_value(snapshot):
    value = processing_input(snapshot)
    return value.to_dict() if value is not None else None


def _requires_processing_quarantine(exc: Exception) -> bool:
    if isinstance(exc, CommandTimeoutError):
        return True
    if isinstance(exc, CommandDeliveryError) and exc.execution_unknown:
        return True
    if isinstance(exc, CommandExecutionError) and exc.result.error_code == "PROCESSING_CLEANUP_FAILED":
        return True
    return False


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
        self._fault_epoch: int | None = None
        self._reset_epoch = 0
        self._state_lock = RLock()
        self._input_lock = asyncio.Lock()
        self._state_listeners = []

    def add_state_listener(self, callback) -> None:
        """Register a non-blocking callback invoked when signal preparation state changes."""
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
                logger.exception("Signal setup state listener failed")

    def _reset_state(self, *, expected_epoch: int | None = None) -> None:
        with self._state_lock:
            if expected_epoch is not None and self._reset_epoch != expected_epoch:
                return
            self._receipt = None
            self._pending_receipt = None
            self._bound_key = None
            self._source_fingerprint = None
            self._preparation_error = None
            self._fault_epoch = None
            self._reset_epoch += 1
        self._notify_state_changed()

    def reset(self):
        """Discard preparation receipts when the processing worker is stopped."""
        self._reset_state()

    def on_input_fault(self, event):
        """Project the current input failure without blocking the event consumer."""
        fault = event.data
        if not isinstance(fault, dict):
            return
        epoch = self._admission.quarantine_epoch("processing") if self._admission is not None else None
        with self._state_lock:
            if not any(
                receipt is not None and all(fault.get(key) == getattr(receipt, key) for key in (
                    "generation", "engine_revision", "acquisition_revision", "input_id"))
                for receipt in (self._receipt, self._pending_receipt)
            ):
                return
            reason = str(fault.get("reason") or "Processing input is unavailable")
            self._preparation_error = reason
            self._fault_epoch = epoch
            self._reset_epoch += 1
        if self._admission is not None:
            self._admission.quarantine(reason, "processing", expected_epoch=epoch)
        self._notify_state_changed()

    def _active_config(self) -> PreparedModuleConfig | None:
        config = getattr(self.engine, "applied_config", None)
        if isinstance(config, PreparedModuleConfig):
            return config
        snapshot = self.engine.applied_snapshot
        return PreparedModuleConfig.from_snapshot(snapshot) if snapshot is not None else None

    def read(self, *, acquisition_observation=None):
        with self._state_lock:
            receipt = self._receipt
            bound_key = deepcopy(self._bound_key)
            source_error = self._preparation_error
        accepted = self.profiles.selected_configuration(("acquisition", "processing"))
        try:
            accepted_settings = self.profiles.materialize(accepted) if accepted else {}
        except ValueError as exc:
            source_error = str(exc)
            accepted_settings = {"PLUGINS.bindings": [binding.to_dict() for binding in accepted.bindings()]}
        accepted_config = PreparedModuleConfig.from_snapshot(accepted_settings) if accepted_settings else None
        active = self._active_config() if self.engine.is_engine_ready else None
        selected = accepted_config or active or PreparedModuleConfig()
        inputs = []
        for config in (accepted_config or PreparedModuleConfig(), active or PreparedModuleConfig()):
            try:
                inputs.append(_input_value(config))
            except (ValueError, TypeError) as exc:
                inputs.append(None)
                source_error = source_error or str(exc)
        accepted_input, active_input = inputs
        selected_input = accepted_input if accepted_config is not None else active_input
        decoder = selected.binding_for("processing.decoder") or {}
        source_binding = selected.binding_for("acquisition.source")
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
            metadata = observation.descriptor_for(source_binding) if active is not None else None
        else:
            metadata = self.acquisition.cached_descriptor_for(source_binding) if active is not None else None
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
        active_identity = active.identity if active is not None else None
        # A processing-only update preserves the prepared source contract.
        if (not source_error and active is not None and active_identity is not None and receipt
                and receipt.generation == active_identity.generation
                and receipt.engine_revision == active_identity.engine_revision
                and receipt.acquisition_revision == active_identity.module_revision("acquisition")
                and bound_key == processing_binding_key(active)):
            proc_rev = active_identity.module_revision("processing")
            if proc_rev is not None:
                receipt = replace(receipt, processing_revision=proc_rev)
        ready = bool(self.engine.is_module_running("processing")
                     and self.engine.is_module_running("acquisition")
                     and acq_connected
                     and (self._admission is None or not self._admission.requires_recovery("processing"))
                     and not source_error and active is not None and active_identity is not None and metadata and receipt
                     and isinstance(receipt.connection_id, str) and bool(receipt.connection_id)
                     and (not has_connection_id or receipt.connection_id == acq_connection_id)
                     and bound_key == processing_binding_key(selected)
                     and bound_key == processing_binding_key(active)
                     and receipt.generation == active_identity.generation
                     and receipt.engine_revision == active_identity.engine_revision
                     and receipt.acquisition_revision == active_identity.module_revision("acquisition")
                     and receipt.processing_revision == active_identity.module_revision("processing")
                     and receipt.source_fingerprint == source_fingerprint(metadata)
                     and receipt.connection_id == metadata.get("connection_id"))
        source_id = source_id_for(selected)
        profile = self._profile(source_binding)
        source_context = None
        if source_id is not None:
            same_source = bool(active is not None and source_id == source_id_for(active)
                               and acquisition_binding_key(source_binding) == acquisition_binding_key(
                                   active.binding_for("acquisition.source")))
            source_context = {"source_id": source_id,
                              "profile_id": source_binding.get("profile_id") if source_binding else None,
                              "profile_name": profile.name if profile else None,
                              "profile_revision": source_binding.get("profile_revision") if source_binding else None,
                              "state": "active" if same_source else "selected",
                              "metadata_origin": "connected" if metadata else "unavailable"}
        source_revision = sha256(json.dumps({
            "source_id": source_id, "binding": acquisition_binding_key(source_binding),
            "metadata": metadata, "generation": active_identity.generation if active_identity and metadata else None,
        }, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return {"processing_input": selected_input,
                "selected_source_id": source_id, "selected_decoder_profile_id": decoder.get("profile_id"),
                "selected_decoder_selection": decoder.get("selection"),
                "source_binding": source_context, "source_revision": source_revision,
                "acquisition_descriptor": metadata, "source_error": source_error,
                "accepted_input": accepted_input,
                "active_input": active_input,
                "readiness": {"ready": ready, "receipt": receipt.to_dict() if ready and receipt is not None else None}}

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

    async def try_prepare(self):
        """Keep source reading available when Processing cannot accept its input."""
        try:
            return await self.prepare()
        except Exception as exc:
            logger.warning("Processing input is unavailable: %s", exc)
            return None

    @admitted(scopes="processing", recovery=True)
    async def detach(self):
        """End only the processing input; the source keeps reading."""
        async with self._input_lock:
            return await self._detach_and_reset_locked()

    async def _detach_and_reset_locked(self, *, expected_epoch: int | None = None):
        receipt = await self._detach_input(expected_epoch=expected_epoch)
        self._reset_state(expected_epoch=expected_epoch)
        return receipt

    @staticmethod
    def _validate_detach_receipt(data, config: PreparedModuleConfig) -> StreamDrainReceipt:
        receipt = StreamDrainReceipt.from_value(data)
        if (receipt.generation != config.generation
                or receipt.engine_revision != config.engine_revision
                or receipt.acquisition_revision != config.module_revision("acquisition")):
            raise RuntimeError("Processing input boundary belongs to a different source")
        return receipt

    async def _detach_input(
        self, *, force_reset: bool = False, expected_epoch: int | None = None,
    ):
        async def detach_locked():
            with self._state_lock:
                if expected_epoch is not None and self._reset_epoch != expected_epoch:
                    return None
                has_input = self._receipt is not None or self._pending_receipt is not None
            config = self._active_config() or PreparedModuleConfig()
            if not self.engine.is_module_running("acquisition"):
                if (has_input or force_reset) and self.engine.is_module_running("processing"):
                    await self.commands.request(
                        EventType.ResetProcessingInput, config.identity.wire_identity("processing"),
                    )
                return None
            result = await self.commands.request(EventType.DetachProcessingInput, {
                **config.identity.wire_identity("acquisition"),
                "drain": self.engine.is_module_running("processing"),
            })
            return self._validate_detach_receipt(result.data, config)

        return await self.acquisition.run_serialized(detach_locked)

    def _acquisition_unavailable_for_attach(
        self, *, expected_connection_id: str | None = None,
    ) -> bool:
        if (
            not self.engine.is_module_running("acquisition")
            or (
                self._admission is not None
                and self._admission.has_foreign_stop_or_transition("acquisition")
            )
        ):
            return True
        if expected_connection_id is not None:
            observe = getattr(self.acquisition, "observe", None)
            if callable(observe):
                observation = observe()
                if isinstance(observation, AcquisitionObservation):
                    return (
                        not observation.connected
                        or observation.connection_id != expected_connection_id
                    )
        return False

    async def _reset_prepared_processing_input(
        self, config: PreparedModuleConfig, quarantine_epoch: int | None,
    ) -> None:
        if not self.engine.is_module_running("processing"):
            return
        try:
            await self.commands.request(
                EventType.ResetProcessingInput,
                config.identity.wire_identity("processing"),
            )
        except Exception as cleanup_exc:
            if self._admission is not None:
                self._admission.quarantine(
                    str(cleanup_exc), "processing", expected_epoch=quarantine_epoch,
                )
            raise

    async def _compensate_detach(
        self, quarantine_epoch: int | None, *, force_reset: bool = False,
    ) -> None:
        try:
            await self._detach_input(force_reset=force_reset)
        except Exception as recovery:
            if self._admission is not None:
                self._admission.quarantine(
                    str(recovery), "processing", expected_epoch=quarantine_epoch,
                )

    @admitted(scopes="processing")
    async def prepare(self):
        async with self._input_lock:
            q_epoch = (
                self._admission.quarantine_epoch("processing")
                if self._admission is not None else None
            )
            with self._state_lock:
                attempt_epoch = self._reset_epoch
                fault_pending = q_epoch is not None and self._fault_epoch == q_epoch
            if fault_pending or (
                self._admission is not None and self._admission.requires_recovery("processing")
            ):
                raise ProfileRevisionConflict(
                    "Runtime module requires recovery; stop it before resuming commands"
                )
            try:
                return await self._prepare(attempt_epoch, q_epoch)
            except Exception as exc:
                # Keep the previous source fingerprint for explicit drift
                # validation, but never keep feeding its invalidated plan.
                with self._state_lock:
                    should_detach = self._receipt is not None and self._reset_epoch == attempt_epoch
                if should_detach:
                    await self._compensate_detach(q_epoch)
                if _requires_processing_quarantine(exc) and self._admission is not None:
                    self._admission.quarantine(str(exc), "processing", expected_epoch=q_epoch)
                updated_error = False
                with self._state_lock:
                    if self._reset_epoch == attempt_epoch:
                        self._preparation_error = str(exc)
                        updated_error = True
                if updated_error:
                    self._notify_state_changed()
                raise

    def _compile_preparation(self, config: PreparedModuleConfig, metadata, value):
        acquisition_revision = config.module_revision("acquisition")
        try:
            validate_source_binding(config, metadata)
            validate_source_expectations(config, metadata)
            if acquisition_revision is None:
                raise ValueError("Invalid acquisition_revision")
            plan = compile_processing_plan(
                descriptor_layout(metadata), value, acquisition_revision,
            )
            decoder = config.binding_for("processing.decoder")
            self._validate_decoder_channels(decoder["selection"] if decoder else None, plan)
        except (ValueError, TypeError) as exc:
            raise ConfigProfileValidationError(str(exc)) from exc
        generation = config.generation
        processing_revision = config.module_revision("processing")
        engine_revision = config.engine_revision
        if generation is None or processing_revision is None or engine_revision is None:
            raise ValueError("Invalid signal preparation identity")
        receipt = SignalPreparationReceipt(
            generation=generation,
            acquisition_revision=acquisition_revision,
            processing_revision=processing_revision,
            engine_revision=engine_revision,
            connection_id=metadata["connection_id"],
            source_fingerprint=source_fingerprint(metadata),
            plan_fingerprint=plan.fingerprint, input_id=uuid4().hex,
        )
        return plan, receipt

    async def _prepare(self, attempt_epoch: int, q_epoch: int | None):
        if not self.engine.is_module_running("processing"):
            self._reset_state(expected_epoch=attempt_epoch)
            return None
        if not self.engine.is_module_running("acquisition"):
            await self._detach_and_reset_locked(expected_epoch=attempt_epoch)
            return None
        config = self._active_config() or PreparedModuleConfig()
        try:
            value = processing_input(config)
        except (ValueError, TypeError) as exc:
            raise ConfigProfileValidationError(str(exc)) from exc
        if value is None:
            return None
        if not self.engine.is_engine_ready:
            raise RuntimeError("Start the engine before preparing signal processing")
        status = observe_acquisition_status(self.acquisition)
        if not status.connected:
            with self._state_lock:
                if self._reset_epoch != attempt_epoch:
                    return None
                has_receipt = self._receipt is not None
            if has_receipt:
                await self._detach_and_reset_locked(expected_epoch=attempt_epoch)
            return None
        if self._acquisition_unavailable_for_attach():
            return None
        metadata = await self.acquisition.get_descriptor(refresh=not status.streaming)
        source_key = processing_binding_key(config)
        source_fp = source_fingerprint(metadata)
        with self._state_lock:
            if self._reset_epoch != attempt_epoch:
                return None
            if (self._bound_key == source_key and self._receipt
                    and self._receipt.generation == config.generation
                    and self._source_fingerprint != source_fp):
                raise ConfigProfileValidationError(
                    "Source metadata changed since preparation; inspect and explicitly update the acquisition or decoder input")
            if (self._receipt and self._preparation_error is None and self._bound_key == source_key
                    and self._receipt.generation == config.generation
                    and self._receipt.engine_revision == config.engine_revision
                    and self._receipt.connection_id == metadata["connection_id"]
                    and self._receipt.acquisition_revision == config.module_revision("acquisition")):
                proc_rev = config.module_revision("processing")
                if proc_rev is None:
                    raise ValueError("Invalid signal preparation processing_revision")
                self._receipt = replace(self._receipt, processing_revision=proc_rev)
                self._preparation_error = None
                return self._receipt.to_dict()
            had_old_receipt = self._receipt is not None
        if had_old_receipt:
            if self._acquisition_unavailable_for_attach():
                return None
            await self._detach_input(expected_epoch=attempt_epoch)
            with self._state_lock:
                if self._reset_epoch != attempt_epoch:
                    return None
                self._receipt = None
                self._bound_key = None
                self._source_fingerprint = None
                self._preparation_error = None
            self._notify_state_changed()
        plan, receipt = await asyncio.to_thread(self._compile_preparation, config, metadata, value)
        with self._state_lock:
            if self._reset_epoch != attempt_epoch:
                return None
        if self._acquisition_unavailable_for_attach(expected_connection_id=receipt.connection_id):
            return None
        result = await self.commands.request(
            EventType.PrepareSignalProcessing,
            {"plan": plan.to_dict(), "receipt": receipt.to_dict(),
             "settings_snapshot": config.for_module("processing").to_dict()},
        )
        if result.data != receipt.to_dict():
            raise RuntimeError("Signal Processing did not acknowledge the current signal plan")
        with self._state_lock:
            if self._reset_epoch != attempt_epoch:
                invalidated = True
            else:
                invalidated = False
                self._preparation_error = None
                self._pending_receipt = receipt
        if invalidated:
            if self._acquisition_unavailable_for_attach(expected_connection_id=receipt.connection_id):
                try:
                    await self._reset_prepared_processing_input(config, q_epoch)
                except Exception:
                    pass
            else:
                await self._compensate_detach(q_epoch, force_reset=True)
            return None
        attach_dispatched = False
        attach_aborted_reason: str | None = None
        needs_detach = False
        fault_error = None
        try:
            async def attach_locked():
                nonlocal attach_dispatched, attach_aborted_reason, fault_error
                with self._state_lock:
                    if self._reset_epoch != attempt_epoch:
                        attach_aborted_reason = "invalidated"
                        fault_error = self._preparation_error
                        return None
                if self._acquisition_unavailable_for_attach(expected_connection_id=receipt.connection_id):
                    attach_aborted_reason = "fenced"
                    return None
                attach_dispatched = True
                return (await self.commands.request(
                    EventType.AttachProcessingInput, receipt.to_dict(),
                )).data

            attached = await self.acquisition.run_serialized(attach_locked)
            if attach_aborted_reason is None:
                try:
                    attachment = ProcessingAttachmentReceipt.from_value(attached)
                except ValueError as exc:
                    raise RuntimeError("Signal Processing did not acknowledge the input boundary") from exc
                if not attachment.matches_preparation(receipt):
                    raise RuntimeError("Signal Processing did not acknowledge the input boundary")
                bound_key_copy = deepcopy(source_key)
                with self._state_lock:
                    if self._reset_epoch != attempt_epoch:
                        needs_detach = True
                        fault_error = self._preparation_error
                    else:
                        self._receipt = receipt
                        self._bound_key = bound_key_copy
                        self._source_fingerprint = source_fp
                        return receipt.to_dict()
        except Exception:
            if attach_dispatched:
                await self._compensate_detach(q_epoch)
            raise
        finally:
            with self._state_lock:
                if self._pending_receipt == receipt:
                    self._pending_receipt = None
            self._notify_state_changed()
        if attach_aborted_reason == "fenced":
            await self._reset_prepared_processing_input(config, q_epoch)
            return None
        if attach_aborted_reason == "invalidated":
            if self._acquisition_unavailable_for_attach(expected_connection_id=receipt.connection_id):
                try:
                    await self._reset_prepared_processing_input(config, q_epoch)
                except Exception:
                    pass
            else:
                await self._compensate_detach(q_epoch, force_reset=True)
            if fault_error is not None:
                raise RuntimeError(fault_error)
            return None
        if needs_detach:
            await self._compensate_detach(q_epoch, force_reset=True)
            if fault_error is not None:
                raise RuntimeError(fault_error)
            return None
