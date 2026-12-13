"""Manage Server settings, module configuration and independent plugin profiles."""
from collections.abc import Callable
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from threading import RLock
from typing import Any
from uuid import uuid4

from omnibci.application.configuration.definitions import (
    MODULES, OUTPUT_MODULES, MODULE_SETTING_DEFAULTS, SERVER_SETTINGS, server_startup_settings,
    validate_server_settings,
)
from omnibci.application.configuration.errors import PluginProfileNotFoundError, PluginProfileValidationError, ProfileRevisionConflict
from omnibci.application.configuration.ports import ConfigurationRepository, ProfileVersionCatalog
from omnibci.application.plugin_management.identity import PluginSelection
from omnibci.application.configuration.models import (
    ActivationSet, ModuleActivation, ModuleActivationRevision, EngineSettings, PluginProfile, ProfileBinding,
    ProfileVersionProposal,
    MODULE_KINDS, plugin_kind_for_slot,
)
from omnibci.application.plugin_management.packages import PackageReference, PluginPackageConflictError, PluginPackageError
from omnibci.application.plugin_management.schema import PluginSchemaError, validate_parameters
from omnibci.application.plugin_management.catalog import PluginConfiguration, PluginConfigurationCatalog
from omnibci.domain.channel_mapping import ProcessingInput
from omnibci.domain.signal_info import positive_finite_float
from omnibci.domain.target_mapping import TargetMapping


_UNSET = object()


def _checked_target_mapping(definition: PluginConfiguration, mapping: TargetMapping | None) -> TargetMapping | None:
    """Effector mappings may only name actions the selected contribution declares."""
    if mapping is not None:
        try:
            mapping.validate_actions(definition.actions)
        except ValueError as exc:
            raise PluginSchemaError(str(exc)) from exc
    return mapping


def _validate_source_parameters(binding: ProfileBinding) -> None:
    """Validate experiment expectations when the source profile declares them."""
    if binding.slot != "acquisition.source":
        return
    if "sample_rate" in binding.parameters:
        try:
            positive_finite_float(
                binding.parameters.get("sample_rate"),
                "acquisition.source.parameters.sample_rate",
            )
        except ValueError as exc:
            raise PluginSchemaError(str(exc)) from exc
    if "channel_count" in binding.parameters:
        value = binding.parameters.get("channel_count")
        if type(value) is not int or value <= 0:
            raise PluginSchemaError(
                "acquisition.source.parameters.channel_count must be a positive integer"
            )


class ConfigurationService:
    def __init__(self, repository: ConfigurationRepository, catalog: PluginConfigurationCatalog | None = None, *,
                 active_server_settings: dict | None = None, change_guard=None,
                 profile_versions: ProfileVersionCatalog | None = None):
        self.repository = repository
        self.catalog = catalog
        self._profile_versions = profile_versions
        self.change_guard = change_guard or nullcontext
        self._active_server = (server_startup_settings(active_server_settings)
                               if active_server_settings is not None else None)
        self._server_lock = RLock()
        self._change_listeners: list[Callable[[], Any]] = []

    def add_change_listener(self, callback) -> None:
        """Register a non-blocking callback invoked after configuration mutations."""
        with self._server_lock:
            if callback not in self._change_listeners:
                self._change_listeners.append(callback)

    def _notify_changed(self) -> None:
        with self._server_lock:
            listeners = tuple(self._change_listeners)
        for listener in listeners:
            try:
                listener()
            except Exception:
                pass

    def _require_catalog(self) -> PluginConfigurationCatalog:
        if self.catalog is None:
            raise RuntimeError("Plugin configuration catalog is not configured")
        return self.catalog

    def list_plugin_configurations(self, kind: str) -> list[PluginConfiguration]:
        return self._require_catalog().list(kind)

    def get_plugin_configuration(self, kind: str, selection: PluginSelection) -> PluginConfiguration:
        return self._require_catalog().get(kind, selection)

    def selected_configuration(self, modules=MODULES) -> ActivationSet:
        """Read selected modules and the Engine settings needed by graph-owned modules."""
        modules = tuple(modules)
        if set(modules) - set(MODULES):
            raise PluginSchemaError("Unsupported configuration module")
        output_only = bool(modules) and set(modules).issubset(OUTPUT_MODULES)
        return ActivationSet({module: self.repository.get_module(module) for module in modules},
                             None if output_only else self.repository.get_engine())

    def list_profiles(self, kind: str | None = None) -> list[PluginProfile]:
        return self.repository.list_profiles(kind)

    def get_profile(self, profile_id: str) -> PluginProfile:
        return self.repository.get_profile(profile_id)

    def get_module(self, module: str) -> ModuleActivation | None:
        return self.repository.get_module(module)

    def get_engine(self) -> EngineSettings | None:
        return self.repository.get_engine()

    def module_history(self, module: str) -> list[ModuleActivationRevision]:
        return self.repository.list_module_history(module)

    def module_history_entry(self, module: str, entry_id: str) -> ModuleActivationRevision | None:
        return self.repository.get_module_history_entry(module, entry_id)

    def package_references(self) -> tuple[PackageReference, ...]:
        """Project saved and accepted identities without reading unrelated Engine settings."""
        references = [PackageReference("profile", item.profile_id, item.selection)
                      for item in self.repository.list_profiles()]
        for module in MODULES:
            accepted = self.repository.get_module(module)
            if accepted is not None:
                references.extend(PackageReference("accepted", item.slot, item.selection)
                                  for item in accepted.bindings)
        return tuple(references)

    def read_server(self) -> tuple[list[dict], str]:
        with self._server_lock:
            saved, revision = self.repository.read_server()
            values = server_startup_settings(saved)
            if self._active_server is None:
                self._active_server = server_startup_settings(values)
            return [{
                "key": key, "value": values[key], "type": definition.type,
                "requires": "server-restart", "description": definition.description,
                "active_value": self._active_server[key],
                "restart_required": values[key] != self._active_server[key],
            } for key, definition in SERVER_SETTINGS.items()], revision

    def save_server(self, updates: dict, *, expected_revision: str) -> tuple[list[str], bool, str]:
        clean = validate_server_settings(updates)
        with self._server_lock:
            if self._active_server is None:
                self.read_server()
            revision = self.repository.save_server(clean, expected_revision=expected_revision)
            entries, _ = self.read_server()
        self._notify_changed()
        return sorted(clean), any(entry["restart_required"] for entry in entries), revision

    def _parameters(self, kind, selection, parameters, configuration_version=None):
        definition = self._require_catalog().get(kind, selection)
        if definition.schema is None:
            raise PluginSchemaError("This plugin has no editable configuration schema")
        if (configuration_version is not None
                and configuration_version != definition.configuration_version):
            raise PluginSchemaError("The profile requires a configuration schema migration")
        return definition, validate_parameters(definition.schema, parameters)

    def create(self, kind: str, selection: PluginSelection, name: str, parameters: dict, *,
               processing_input=_UNSET, target_mapping=_UNSET):
        """Save an independent named profile with explicit decoder channel input."""
        with self.change_guard():
            definition, values = self._parameters(kind, selection, parameters)
            if processing_input is _UNSET or processing_input is None and kind == "decoder":
                processing_input = ProcessingInput() if kind == "decoder" else None
            if target_mapping is _UNSET or target_mapping is None and kind == "effector":
                target_mapping = TargetMapping() if kind == "effector" else None
            profile = PluginProfile(
                profile_id=str(uuid4()), name=name, kind=kind, selection=selection,
                parameters=values, configuration_version=definition.configuration_version,
                processing_input=processing_input,
                target_mapping=_checked_target_mapping(definition, target_mapping),
            )
            saved = self.repository.save_profile(profile, expected_revision=None)
        self._notify_changed()
        return saved

    def update(self, profile_id: str, *, name: str, parameters: dict, expected_revision: int,
               processing_input=_UNSET, target_mapping=_UNSET):
        with self.change_guard():
            previous = self.repository.get_profile(profile_id)
            definition, values = self._parameters(previous.kind, previous.selection, parameters,
                                                  previous.configuration_version)
            channel_input = previous.processing_input if processing_input is _UNSET else processing_input
            if previous.kind == "decoder" and processing_input is None:
                channel_input = ProcessingInput()
            mapping = previous.target_mapping if target_mapping is _UNSET else target_mapping
            if previous.kind == "effector" and mapping is None:
                mapping = TargetMapping()
            saved = self.repository.save_profile(
                replace(previous, name=name, parameters=values, processing_input=channel_input,
                        target_mapping=_checked_target_mapping(definition, mapping)),
                expected_revision=expected_revision,
            )
        self._notify_changed()
        return saved

    def propose_profile(self, source_profile_id: str, target_version: str, *,
                        name: str | None = None, parameters: dict | None = None) -> ProfileVersionProposal:
        """Validate a copy against the target schema; preserve all old values by default."""
        if self._profile_versions is None:
            raise PluginPackageError("Version profile metadata is unavailable")
        source = self.repository.get_profile(source_profile_id)
        try:
            selection = replace(source.selection, version=target_version)
        except (ValueError, TypeError) as exc:
            raise PluginProfileValidationError(f"Invalid target version: {exc}") from exc
        if selection == source.selection:
            raise PluginPackageError("Choose a different exact package version")
        package = self._profile_versions.get_package(selection.package_id, target_version)
        if package.error:
            raise PluginPackageError(package.error)
        definition = self._profile_versions.configuration(source.kind, selection)
        if definition.schema is None or definition.configuration_version is None:
            raise PluginSchemaError("Target contribution requires an available configuration schema")
        values = validate_parameters(definition.schema, source.parameters if parameters is None else parameters)
        # Reuse profile validation for names and portable JSON values without saving anything.
        source_mapping = (
            TargetMapping()
            if source.kind == "effector" and source.target_mapping is None
            else source.target_mapping
        )
        draft = PluginProfile(source.profile_id, source.name if name is None else name, source.kind, selection,
                              values, definition.configuration_version,
                              processing_input=source.processing_input,
                              target_mapping=_checked_target_mapping(definition, source_mapping))
        return ProfileVersionProposal(source.profile_id, source.revision, draft.name, draft.kind,
                                      selection, draft.parameters, draft.configuration_version, package.enabled,
                                      draft.processing_input, draft.target_mapping)

    def create_version_profile(self, source_profile_id: str, target_version: str, *,
                               expected_source_revision: int, name: str | None = None,
                               parameters: dict | None = None) -> PluginProfile:
        """Save a new profile after explicit review; accepted/running bindings stay pinned."""
        with self.change_guard():
            proposal = self.propose_profile(source_profile_id, target_version, name=name, parameters=parameters)
            if proposal.source_revision != expected_source_revision:
                raise ProfileRevisionConflict("Source profile changed; preview the version change again")
            if not proposal.target_enabled:
                raise PluginPackageConflictError("Enable the target package before creating its profile")
            return self.create(proposal.kind, proposal.selection, proposal.name, proposal.parameters,
                               processing_input=proposal.processing_input,
                               target_mapping=proposal.target_mapping)

    def delete(self, profile_id: str, *, expected_revision: int):
        with self.change_guard():
            self.repository.delete_profile(profile_id, expected_revision=expected_revision)
        self._notify_changed()

    def profile_history(self, profile_id: str):
        return self.repository.list_profile_history(profile_id)

    def revert_profile(self, profile_id: str, revision: int, *, expected_revision: int):
        """Restore stored values as a new named-profile revision without applying them."""
        with self.change_guard():
            entry = self.repository.get_profile_revision(profile_id, revision)
            if entry is None:
                raise PluginProfileNotFoundError(f"{profile_id} revision {revision}")
            saved = self.repository.save_profile(entry.profile, expected_revision=expected_revision)
        self._notify_changed()
        return saved

    def default_module_settings(self, module: str) -> dict:
        """Initialize an absent module from its declared defaults without storage I/O."""
        return deepcopy(MODULE_SETTING_DEFAULTS[module])

    def propose(self, module: str, bindings: list[dict], *, settings: dict,
                refresh_slots: list[str] | None = None) -> ModuleActivation:
        """Replace one module's selections while retaining explicitly pinned profile values."""
        if not isinstance(module, str) or module not in MODULES:
            raise PluginSchemaError("Unsupported configuration module")
        if not isinstance(bindings, list) or any(
            not isinstance(item, dict) or not isinstance(item.get("slot"), str)
            or not item["slot"].startswith(f"{module}.") for item in bindings
        ):
            raise PluginSchemaError("Selections must belong to the requested module")
        current = self.repository.get_module(module)
        if refresh_slots is not None and (
            not isinstance(refresh_slots, list) or any(not isinstance(slot, str) for slot in refresh_slots)
            or len(set(refresh_slots)) != len(refresh_slots)
            or any(slot not in {item["slot"] for item in bindings} for slot in refresh_slots)
        ):
            raise PluginSchemaError("refresh_slots must name unique selected slots")
        previous = {binding.slot: binding for binding in current.bindings} if current else {}
        selected = []
        for item in bindings:
            if ({"slot", "selection", "parameters"} <= set(item)
                    and not set(item) - {"slot", "selection", "parameters", "configuration_version",
                                         "processing_input", "target_mapping"}):
                kind = plugin_kind_for_slot(item["slot"])
                try:
                    selection = PluginSelection.from_dict(item["selection"])
                except (ValueError, TypeError) as exc:
                    raise PluginProfileValidationError(f"Invalid selection: {exc}") from exc
                definition, parameters = self._parameters(
                    kind, selection, item["parameters"], item.get("configuration_version"),
                )
                channel_input = item.get("processing_input")
                if channel_input is not None and kind != "decoder":
                    raise PluginSchemaError("processing_input requires a decoder binding")
                if kind == "decoder":
                    if channel_input is None:
                        raise PluginSchemaError("processing.decoder requires explicit processing_input")
                    try:
                        channel_input = ProcessingInput.from_dict(channel_input)
                    except (ValueError, TypeError) as exc:
                        raise PluginProfileValidationError(f"Invalid processing_input: {exc}") from exc
                mapping = item.get("target_mapping")
                if mapping is not None and kind != "effector":
                    raise PluginSchemaError("target_mapping requires an effector binding")
                if kind == "effector":
                    try:
                        mapping = TargetMapping() if mapping is None else TargetMapping.from_dict(mapping)
                    except (ValueError, TypeError) as exc:
                        raise PluginProfileValidationError(f"Invalid target_mapping: {exc}") from exc
                selected.append(ProfileBinding(
                    slot=item["slot"], kind=kind, profile_id=None, selection=selection, parameters=parameters,
                    configuration_version=definition.configuration_version, processing_input=channel_input,
                    target_mapping=_checked_target_mapping(definition, mapping),
                ))
                continue
            if set(item) != {"slot", "profile_id"}:
                raise PluginSchemaError("Each binding requires a saved profile or current plugin values")
            retained = previous.get(item["slot"])
            if (refresh_slots is not None and item["slot"] not in refresh_slots
                    and retained is not None and retained.profile_id == item["profile_id"]):
                if retained.kind == "effector" and retained.target_mapping is None:
                    retained = replace(retained, target_mapping=TargetMapping())
                selected.append(retained)
                continue
            profile = self.repository.get_profile(item["profile_id"])
            definition, parameters = self._parameters(profile.kind, profile.selection, profile.parameters,
                                                      profile.configuration_version)
            mapping = profile.target_mapping
            if profile.kind == "effector" and mapping is None:
                mapping = TargetMapping()
            selected.append(ProfileBinding(
                slot=item["slot"], kind=profile.kind, profile_id=profile.profile_id,
                selection=profile.selection, parameters=parameters,
                configuration_version=profile.configuration_version, profile_revision=profile.revision,
                processing_input=profile.processing_input,
                target_mapping=_checked_target_mapping(definition, mapping),
            ))
        normalized = (
            {
                key: float(value)
                if key in {"ALGORITHM.baseline_duration", "ACTUATION.watchdog_timeout_s",
                           "ACTUATION.max_command_age_s"} and type(value) is int
                else value
                for key, value in settings.items()
            }
            if isinstance(settings, dict)
            else settings
        )
        return ModuleActivation(module, normalized, tuple(selected))

    def propose_engine(self, settings: dict) -> EngineSettings:
        """Validate submitted Engine settings without consulting server startup values."""
        normalized = (
            {**settings, "NEUROENGINE.startup_timeout_s": float(settings["NEUROENGINE.startup_timeout_s"])}
            if isinstance(settings, dict) and type(settings.get("NEUROENGINE.startup_timeout_s")) is int
            else settings
        )
        return EngineSettings(normalized)

    def validate_module(self, candidate: ModuleActivation, *, active_kinds: set[str] | None = None) -> None:
        """Validate pinned plugin values; completeness belongs to module startup."""
        available = MODULE_KINDS["acquisition"] | MODULE_KINDS["processing"] if active_kinds is None else active_kinds
        for binding in candidate.bindings:
            if binding.kind == "decoder" and binding.processing_input is None:
                raise PluginSchemaError("Configure the decoder channel mapping in Signal Processing")
            if binding.kind == "effector" and binding.target_mapping is None:
                raise PluginSchemaError("Configure the effector target mapping in Actuation")
            _validate_source_parameters(binding)
            definition, parameters = self._parameters(
                binding.kind, binding.selection, binding.parameters, binding.configuration_version,
            )
            if parameters != binding.parameters:
                raise PluginSchemaError(f"{binding.slot}: snapshot must include resolved defaults")
            _checked_target_mapping(definition, binding.target_mapping)
            if binding.kind in available and not definition.available:
                raise PluginSchemaError(
                    f"{binding.slot}: {definition.availability_error or 'unavailable on this platform'}"
                )

    def materialize(self, activation_set: ActivationSet, generation: str | None = None) -> dict:
        """Publish pinned sections; only Acquisition supplies shared source facts."""
        result = activation_set.settings()
        bindings = []
        for binding in activation_set.bindings():
            bindings.append(binding.to_dict())
            if binding.kind == "acquisition":
                result.update({f"ACQUISITION.{key}": value for key, value in binding.parameters.items()})
        result["CONFIG.module_revisions"] = {
            module: activation.revision if (activation := activation_set.modules[module]) is not None else None
            for module in MODULES
        }
        result["CONFIG.engine_revision"] = activation_set.engine.revision if activation_set.engine is not None else None
        if generation is not None:
            result["CONFIG.generation"] = generation
        result["PLUGINS.bindings"] = bindings
        return result
