"""Portable plugin profiles and pinned activation snapshots, without I/O."""
from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Set as AbstractSet
from datetime import datetime
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping
from uuid import UUID

from omnibci.application.plugin_management import identity as plugin_identity
from omnibci.application.configuration.definitions import (
    MODULES, validate_engine_settings, validate_module_settings,
)
from omnibci.application.configuration.errors import PluginProfileValidationError
from omnibci.domain.channel_mapping import ProcessingInput
from omnibci.domain.target_mapping import TargetBinding, TargetMapping


MODULE_KINDS = {
    "acquisition": frozenset({"acquisition"}),
    "processing": frozenset({"decoder", "epoch_detector", "filter"}),
    "stimulation": frozenset({"paradigm", "trigger"}),
    "actuation": frozenset({"effector"}),
}
_SLOTS = {
    "acquisition.source": "acquisition",
    "processing.decoder": "decoder",
    "processing.epoch_detector": "epoch_detector",
    "stimulation.paradigm": "paradigm",
    "stimulation.trigger": "trigger",
    "actuation.effector": "effector",
}


def validate_profile_id(value: str) -> None:
    try:
        valid = isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        valid = False
    if not valid:
        raise PluginProfileValidationError("profile_id must be a canonical UUID")


def plugin_kind_for_slot(slot: str) -> str:
    if not isinstance(slot, str):
        raise PluginProfileValidationError("slot must be a string")
    if slot.startswith("processing.filter."):
        validate_profile_id(slot.removeprefix("processing.filter."))
        return "filter"
    if slot not in _SLOTS:
        raise PluginProfileValidationError("Unsupported configuration slot")
    return _SLOTS[slot]


def _positive_integer(value: int, name: str, *, minimum: int = 1) -> None:
    if type(value) is not int or value < minimum:
        raise PluginProfileValidationError(f"{name} must be an integer >= {minimum}")


def _copy_data(value: Any, path: str, depth: int = 0) -> Any:
    if depth > 64:
        raise PluginProfileValidationError(f"{path}: data nesting exceeds depth 64")
    if type(value) in (str, bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    if isinstance(value, list):
        return [_copy_data(item, f"{path}[{index}]", depth + 1)
                for index, item in enumerate(value)]
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return {key: _copy_data(item, f"{path}.{key}", depth + 1) for key, item in value.items()}
    raise PluginProfileValidationError(f"{path}: use finite JSON values without null for TOML storage")


def _object_data(value: dict, name: str) -> dict:
    if not isinstance(value, dict):
        raise PluginProfileValidationError(f"{name} must be an object")
    return _copy_data(value, name)


def _fields(data: dict, required: AbstractSet[str], optional: AbstractSet[str] = frozenset()) -> None:
    if not isinstance(data, dict) or set(data) - required - optional or required - set(data):
        raise PluginProfileValidationError("Document has missing or unknown fields")


def _processing_input(value, kind: str) -> ProcessingInput | None:
    if value is not None and (kind != "decoder" or not isinstance(value, ProcessingInput)):
        raise PluginProfileValidationError("processing_input requires a decoder profile and ProcessingInput")
    return value


def _target_mapping(value, kind: str) -> TargetMapping | None:
    if value is not None and (kind != "effector" or not isinstance(value, TargetMapping)):
        raise PluginProfileValidationError("target_mapping requires an effector profile and TargetMapping")
    return value


def module_for_slot(slot: str) -> str:
    plugin_kind_for_slot(slot)
    return slot.split(".", 1)[0]


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _parse_profile_fields(data: dict) -> dict:
    result = dict(data)
    try:
        result["selection"] = plugin_identity.PluginSelection.from_dict(result["selection"])
    except (ValueError, TypeError) as exc:
        raise PluginProfileValidationError(f"Invalid selection: {exc}") from exc
    if "processing_input" in result:
        try:
            result["processing_input"] = ProcessingInput.from_dict(result["processing_input"])
        except (ValueError, TypeError) as exc:
            raise PluginProfileValidationError(f"Invalid processing_input: {exc}") from exc
    if "target_mapping" in result:
        try:
            result["target_mapping"] = TargetMapping.from_dict(result["target_mapping"])
        except (ValueError, TypeError) as exc:
            raise PluginProfileValidationError(f"Invalid target_mapping: {exc}") from exc
    return result


@dataclass(frozen=True, slots=True)
class PluginProfile:
    profile_id: str
    name: str
    kind: str
    selection: plugin_identity.PluginSelection
    parameters: dict
    configuration_version: int = 1
    revision: int = 0
    format_version: int = 2
    processing_input: ProcessingInput | None = None
    target_mapping: TargetMapping | None = None

    def __post_init__(self) -> None:
        validate_profile_id(self.profile_id)
        if (not isinstance(self.name, str) or not 1 <= len(self.name.strip()) <= 64
                or any(ord(character) < 32 for character in self.name)):
            raise PluginProfileValidationError("name must be single-line text of 1 to 64 characters")
        if not isinstance(self.kind, str) or self.kind not in plugin_identity.PLUGIN_KINDS:
            raise PluginProfileValidationError("Unsupported plugin kind")
        if not isinstance(self.selection, plugin_identity.PluginSelection):
            raise PluginProfileValidationError("selection must be PluginSelection")
        if type(self.format_version) is not int or self.format_version != 2:
            raise PluginProfileValidationError("Unsupported profile format_version")
        _positive_integer(self.configuration_version, "configuration_version")
        _positive_integer(self.revision, "revision", minimum=0)
        object.__setattr__(self, "name", self.name.strip())
        object.__setattr__(self, "parameters", _object_data(self.parameters, "parameters"))
        object.__setattr__(self, "processing_input", _processing_input(self.processing_input, self.kind))
        object.__setattr__(self, "target_mapping", _target_mapping(self.target_mapping, self.kind))

    def to_dict(self) -> dict:
        data = {
            "format_version": self.format_version, "profile_id": self.profile_id,
            "name": self.name, "kind": self.kind, "selection": self.selection.to_dict(),
            "parameters": _object_data(self.parameters, "parameters"),
            "configuration_version": self.configuration_version, "revision": self.revision,
        }
        if self.processing_input is not None:
            data["processing_input"] = self.processing_input.to_dict()
        if self.target_mapping is not None:
            data["target_mapping"] = self.target_mapping.to_dict()
        return data

    @classmethod
    def from_dict(cls, data: dict) -> PluginProfile:
        _fields(data, {"format_version", "profile_id", "name", "kind", "selection",
                       "parameters", "configuration_version", "revision"},
                {"processing_input", "target_mapping"})
        return cls(**_parse_profile_fields(data))


@dataclass(frozen=True, slots=True)
class ProfileVersionProposal:
    source_profile_id: str
    source_revision: int
    name: str
    kind: str
    selection: plugin_identity.PluginSelection
    parameters: dict
    configuration_version: int
    target_enabled: bool
    processing_input: ProcessingInput | None = None
    target_mapping: TargetMapping | None = None


@dataclass(frozen=True, slots=True)
class ProfileBinding:
    """A slot pins parameter values independently of later profile edits."""

    slot: str
    kind: str
    profile_id: str | None
    selection: plugin_identity.PluginSelection
    parameters: dict
    configuration_version: int = 1
    profile_revision: int = 0
    processing_input: ProcessingInput | None = None
    target_mapping: TargetMapping | None = None

    def __post_init__(self) -> None:
        if self.kind != plugin_kind_for_slot(self.slot):
            raise PluginProfileValidationError("slot and plugin kind must match")
        if self.profile_id is not None:
            validate_profile_id(self.profile_id)
        if not isinstance(self.selection, plugin_identity.PluginSelection):
            raise PluginProfileValidationError("selection must be PluginSelection")
        _positive_integer(self.configuration_version, "configuration_version")
        _positive_integer(self.profile_revision, "profile_revision",
                          minimum=0 if self.profile_id is None else 1)
        object.__setattr__(self, "parameters", _object_data(self.parameters, "parameters"))
        object.__setattr__(self, "processing_input", _processing_input(self.processing_input, self.kind))
        object.__setattr__(self, "target_mapping", _target_mapping(self.target_mapping, self.kind))

    def to_dict(self) -> dict:
        data = {
            "slot": self.slot, "kind": self.kind, "selection": self.selection.to_dict(),
            "parameters": _object_data(self.parameters, "parameters"),
            "configuration_version": self.configuration_version,
            "profile_revision": self.profile_revision,
        }
        if self.profile_id is not None:
            data["profile_id"] = self.profile_id
        if self.processing_input is not None:
            data["processing_input"] = self.processing_input.to_dict()
        if self.target_mapping is not None:
            data["target_mapping"] = self.target_mapping.to_dict()
        return data

    @classmethod
    def from_dict(cls, data: dict) -> ProfileBinding:
        _fields(data, {"slot", "kind", "selection", "parameters", "configuration_version",
                       "profile_revision"}, {"profile_id", "processing_input", "target_mapping"})
        return cls(**{**_parse_profile_fields(data), "profile_id": data.get("profile_id")})


def _activation_revision(module: str, settings: dict, values: list[dict]) -> str:
    semantic = [{key: value for key, value in item.items() if key not in {"profile_id", "profile_revision"}}
                for item in values]
    content = _canonical({"module": module, "settings": settings, "bindings": semantic})
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _legacy_unsorted_values(parsed: tuple[ProfileBinding, ...], raw_bindings: list) -> list[dict]:
    values = [item.to_dict() for item in parsed]
    for item, raw in zip(values, raw_bindings, strict=True):
        if "target_mapping" in item and isinstance(raw, Mapping) and isinstance(raw.get("target_mapping"), Mapping):
            raw_entries = raw["target_mapping"].get("bindings", ())
            item["target_mapping"]["bindings"] = [TargetBinding.from_dict(entry).to_dict() for entry in raw_entries]
    return values


@dataclass(frozen=True, slots=True, init=False)
class ModuleActivation:
    """Immutable module content; getters return independent collection copies."""

    module: str
    _settings_json: str = field(repr=False)
    _bindings_json: str = field(repr=False)
    revision: str

    def __init__(self, module: str, settings: dict, bindings: tuple[ProfileBinding, ...]) -> None:
        if not isinstance(module, str) or module not in MODULES:
            raise PluginProfileValidationError("Unsupported configuration module")
        if not isinstance(bindings, (tuple, list)) or any(not isinstance(item, ProfileBinding) for item in bindings):
            raise PluginProfileValidationError("bindings must be an ordered list of ProfileBinding")
        if len({item.slot for item in bindings}) != len(bindings):
            raise PluginProfileValidationError("Duplicate activation slot")
        if any(module_for_slot(item.slot) != module or item.kind not in MODULE_KINDS[module] for item in bindings):
            raise PluginProfileValidationError("Bindings must belong to the configuration module")
        settings = _object_data(settings, "settings")
        validate_module_settings(module, settings)
        values = [item.to_dict() for item in bindings]
        object.__setattr__(self, "module", module)
        object.__setattr__(self, "_settings_json", _canonical(settings))
        object.__setattr__(self, "_bindings_json", _canonical(values))
        object.__setattr__(self, "revision", _activation_revision(module, settings, values))

    @property
    def settings(self) -> dict:
        return json.loads(self._settings_json)

    @property
    def bindings(self) -> tuple[ProfileBinding, ...]:
        return tuple(ProfileBinding.from_dict(item) for item in json.loads(self._bindings_json))

    def to_dict(self) -> dict:
        return {"module": self.module, "revision": self.revision, "settings": self.settings,
                "bindings": json.loads(self._bindings_json)}

    @classmethod
    def from_dict(cls, data: dict) -> ModuleActivation:
        _fields(data, {"module", "revision", "settings", "bindings"})
        if not isinstance(data["bindings"], list):
            raise PluginProfileValidationError("bindings must be a list")
        parsed = tuple(ProfileBinding.from_dict(item) for item in data["bindings"])
        result = cls(data["module"], data["settings"], parsed)
        if data["revision"] != result.revision:
            # Verify previously persisted snapshots whose target_mapping bindings were unsorted.
            legacy_values = _legacy_unsorted_values(parsed, data["bindings"])
            legacy_revision = _activation_revision(result.module, result.settings, legacy_values)
            if data["revision"] != legacy_revision:
                raise PluginProfileValidationError("Activation revision does not match its content")
            object.__setattr__(result, "_bindings_json", _canonical(legacy_values))
            object.__setattr__(result, "revision", legacy_revision)
        return result


@dataclass(frozen=True, slots=True, init=False)
class EngineSettings:
    _settings_json: str = field(repr=False)
    revision: str

    def __init__(self, settings: dict) -> None:
        settings = _object_data(settings, "settings")
        validate_engine_settings(settings)
        object.__setattr__(self, "_settings_json", _canonical(settings))
        content = _canonical({"engine": settings})
        object.__setattr__(self, "revision", hashlib.sha256(content.encode("utf-8")).hexdigest())

    @property
    def settings(self) -> dict:
        return json.loads(self._settings_json)

    def to_dict(self) -> dict:
        return {"revision": self.revision, "settings": self.settings}

    @classmethod
    def from_dict(cls, data: dict) -> EngineSettings:
        _fields(data, {"revision", "settings"})
        result = cls(data["settings"])
        if data["revision"] != result.revision:
            raise PluginProfileValidationError("Engine revision does not match its content")
        return result


@dataclass(frozen=True, slots=True)
class ActivationSet:
    modules: Mapping[str, ModuleActivation | None]
    engine: EngineSettings | None

    def __post_init__(self):
        if not isinstance(self.modules, Mapping) or self.modules.keys() - set(MODULES):
            raise PluginProfileValidationError("Unsupported activation sections")
        values = {module: self.modules.get(module) for module in MODULES}
        if any(item is not None and (not isinstance(item, ModuleActivation) or item.module != module)
               for module, item in values.items()):
            raise PluginProfileValidationError("Activation module does not match its section")
        if self.engine is not None and not isinstance(self.engine, EngineSettings):
            raise PluginProfileValidationError("engine must be EngineSettings or None")
        object.__setattr__(self, "modules", MappingProxyType(values))

    def revisions(self) -> dict[str, str | None]:
        return {**{module: item.revision if item else None for module, item in self.modules.items()},
                "engine": self.engine.revision if self.engine else None}

    def bindings(self) -> tuple[ProfileBinding, ...]:
        return tuple(binding for item in self.modules.values() if item for binding in item.bindings)

    def settings(self) -> dict:
        values = {key: value for item in self.modules.values() if item for key, value in item.settings.items()}
        if self.engine is not None:
            values.update(self.engine.settings)
        return values


def _saved_at(value: str) -> None:
    try:
        valid = isinstance(value, str) and datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        valid = False
    if not valid:
        raise PluginProfileValidationError("saved_at must be an ISO-8601 timestamp with a timezone")


@dataclass(frozen=True, slots=True, init=False)
class ProfileRevision:
    profile_id: str
    revision: int
    saved_at: str
    _profile_json: str = field(repr=False)

    def __init__(self, profile_id: str, revision: int, saved_at: str, profile: PluginProfile):
        if not isinstance(profile, PluginProfile) or profile.profile_id != profile_id or profile.revision != revision:
            raise PluginProfileValidationError("History must match the saved profile identity and revision")
        _positive_integer(revision, "revision")
        _saved_at(saved_at)
        object.__setattr__(self, "profile_id", profile_id)
        object.__setattr__(self, "revision", revision)
        object.__setattr__(self, "saved_at", saved_at)
        object.__setattr__(self, "_profile_json", _canonical(profile.to_dict()))

    @property
    def profile(self) -> PluginProfile:
        return PluginProfile.from_dict(json.loads(self._profile_json))

    def to_dict(self) -> dict:
        return {"profile_id": self.profile_id, "revision": self.revision, "saved_at": self.saved_at,
                "profile": json.loads(self._profile_json)}

    @classmethod
    def from_dict(cls, data: dict) -> ProfileRevision:
        _fields(data, {"profile_id", "revision", "saved_at", "profile"})
        return cls(data["profile_id"], data["revision"], data["saved_at"], PluginProfile.from_dict(data["profile"]))


@dataclass(frozen=True, slots=True)
class ModuleActivationRevision:
    module: str
    entry_id: str
    saved_at: str
    activation: ModuleActivation
    restored_from: str | None = None

    def __post_init__(self):
        validate_profile_id(self.entry_id)
        if self.restored_from is not None:
            validate_profile_id(self.restored_from)
        _saved_at(self.saved_at)
        if not isinstance(self.activation, ModuleActivation) or self.activation.module != self.module:
            raise PluginProfileValidationError("History must match its module")

    @property
    def revision(self) -> str:
        return self.activation.revision

    def to_dict(self) -> dict:
        data = {"module": self.module, "entry_id": self.entry_id, "saved_at": self.saved_at,
                "activation": self.activation.to_dict()}
        if self.restored_from is not None:
            data["restored_from"] = self.restored_from
        return data

    @classmethod
    def from_dict(cls, data: dict) -> ModuleActivationRevision:
        _fields(data, {"module", "entry_id", "saved_at", "activation"}, {"restored_from"})
        return cls(data["module"], data["entry_id"], data["saved_at"],
                   ModuleActivation.from_dict(data["activation"]), data.get("restored_from"))
