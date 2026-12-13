"""Project authoritative runtime inputs and validate only a node's capabilities."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from omnibci.application.plugin_management.identity import is_valid_sha256, valid_engine_revision

from omnibci.application.configuration.definitions import (
    PreparedModuleConfig,
    RuntimeIdentity,
    SECTION_SETTING_KEYS,
    validate_module_settings,
)
from omnibci.application.configuration.errors import PluginProfileValidationError
from omnibci.application.configuration.models import ProfileBinding
from omnibci.application.plugin_management.schema import PluginSchemaError, validate_parameters
from omnibci.application.plugin_management.catalog import PluginConfigurationCatalog


_ROLE_KINDS = {
    "stimulation": frozenset({"paradigm", "trigger"}),
    "actuation": frozenset({"effector"}),
}
_ROLE_MODULES = {
    "stimulation": frozenset({"stimulation"}),
    "actuation": frozenset({"actuation"}),
}
_REQUIRED_SLOTS = {
    "stimulation": frozenset({"stimulation.paradigm"}),
    "actuation": frozenset({"actuation.effector"}),
}
_ROLE_SETTING_KEYS = {
    "stimulation": SECTION_SETTING_KEYS["stimulation"] | {"debug"},
    "actuation": SECTION_SETTING_KEYS["actuation"] | {"debug"},
}


def _canonical(value) -> str:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise PluginSchemaError("Node configuration must contain finite JSON values") from exc


def _validate_role(role: str) -> None:
    if not isinstance(role, str) or role not in _ROLE_KINDS:
        raise PluginSchemaError("Unsupported node role")


def _validate_settings(role: str, settings: dict) -> None:
    if not isinstance(settings, dict) or set(settings) - _ROLE_SETTING_KEYS[role]:
        raise PluginSchemaError("Node settings contain unsupported fields for this role")
    if "debug" in settings and type(settings["debug"]) is not bool:
        raise PluginSchemaError("debug has an invalid node setting value")
    module_settings = {key: value for key, value in settings.items() if key != "debug"}
    try:
        validate_module_settings(role, module_settings)
    except PluginProfileValidationError as exc:
        raise PluginSchemaError(f"{exc} (invalid node setting value)") from exc


@dataclass(frozen=True, slots=True, init=False)
class NodeConfiguration:
    """Role-owned module revisions, shared Engine identity and pinned runtime inputs."""

    role: str
    engine_revision: str | None
    _module_revisions_json: str = field(repr=False)
    generation: str | None
    operation_id: str | None
    _settings_json: str = field(repr=False)
    _bindings_json: str = field(repr=False)
    _expected_content_sha256_json: str | None = field(repr=False)
    format_version: int = 1

    def __init__(self, role: str, module_revisions: dict[str, str], engine_revision: str | None,
                 generation: str | None, settings: dict,
                 bindings: tuple[ProfileBinding, ...], format_version: int = 1,
                 *, operation_id: str | None = None,
                 expected_content_sha256: dict[str, str] | None = None):
        _validate_role(role)
        if type(format_version) is not int or format_version != 1:
            raise PluginSchemaError("Unsupported node configuration format_version")
        if not isinstance(module_revisions, dict) or set(module_revisions) != _ROLE_MODULES[role]:
            raise PluginSchemaError("Node configuration requires exactly its owned module revisions")
        if not all(is_valid_sha256(revision) for revision in module_revisions.values()) or not valid_engine_revision(role, engine_revision):
            raise PluginSchemaError("Node configuration requires valid module and engine revisions")
        if generation is not None and (
            not isinstance(generation, str) or not generation or generation != generation.strip()
        ):
            raise PluginSchemaError("Node generation must be non-empty text or null")
        if operation_id is not None and (
            not isinstance(operation_id, str) or not operation_id or operation_id != operation_id.strip()
        ):
            raise PluginSchemaError("Node operation_id must be non-empty text or null")
        if (generation is None) != (operation_id is None):
            raise PluginSchemaError("Running node configuration requires a preparation operation_id")
        _validate_settings(role, settings)
        if not isinstance(bindings, (tuple, list)) or any(
            not isinstance(binding, ProfileBinding) or binding.kind not in _ROLE_KINDS[role]
            for binding in bindings
        ):
            raise PluginSchemaError("Node bindings contain unsupported capabilities for this role")
        slots = {binding.slot for binding in bindings}
        if len(slots) != len(bindings):
            raise PluginSchemaError("Duplicate node configuration slot")
        missing = _REQUIRED_SLOTS[role] - slots
        if missing:
            raise PluginSchemaError("Missing required node selections: " + ", ".join(sorted(missing)))
        if generation is not None and expected_content_sha256 is None:
            raise PluginSchemaError(
                "Running node configuration requires expected_content_sha256 for every selected slot"
            )
        if generation is None and expected_content_sha256 is not None:
            raise PluginSchemaError(
                "Selected node configuration must not include expected_content_sha256"
            )
        if expected_content_sha256 is not None:
            if (not isinstance(expected_content_sha256, dict)
                    or set(expected_content_sha256) != slots
                    or any(not is_valid_sha256(digest) for digest in expected_content_sha256.values())):
                raise PluginSchemaError(
                    "Node expected_content_sha256 must map every selected slot to a valid SHA-256 digest"
                )
        object.__setattr__(self, "role", role)
        object.__setattr__(self, "_module_revisions_json", _canonical(module_revisions))
        object.__setattr__(self, "engine_revision", engine_revision)
        object.__setattr__(self, "generation", generation)
        object.__setattr__(self, "operation_id", operation_id)
        object.__setattr__(self, "format_version", format_version)
        object.__setattr__(self, "_settings_json", _canonical(settings))
        object.__setattr__(self, "_bindings_json", _canonical([binding.to_dict() for binding in bindings]))
        object.__setattr__(
            self,
            "_expected_content_sha256_json",
            _canonical(expected_content_sha256) if expected_content_sha256 is not None else None,
        )

    @property
    def expected_content_sha256(self) -> dict[str, str] | None:
        return json.loads(self._expected_content_sha256_json) if self._expected_content_sha256_json is not None else None

    @property
    def module_revisions(self) -> dict[str, str]:
        return json.loads(self._module_revisions_json)

    @property
    def settings(self) -> dict:
        return json.loads(self._settings_json)

    @property
    def bindings(self) -> tuple[ProfileBinding, ...]:
        return tuple(ProfileBinding.from_dict(item) for item in json.loads(self._bindings_json))

    def to_dict(self) -> dict:
        return {"format_version": self.format_version, "role": self.role,
                "module_revisions": self.module_revisions, "engine_revision": self.engine_revision,
                "generation": self.generation, "operation_id": self.operation_id, "settings": self.settings,
                "bindings": json.loads(self._bindings_json),
                "expected_content_sha256": self.expected_content_sha256}

    @classmethod
    def from_dict(cls, data: dict) -> NodeConfiguration:
        fields = {
            "format_version", "role", "module_revisions", "engine_revision",
            "generation", "operation_id", "settings", "bindings", "expected_content_sha256",
        }
        if not isinstance(data, dict) or set(data) != fields or not isinstance(data["bindings"], list):
            raise PluginSchemaError("Node configuration has missing or unknown fields")
        return cls(**{**data, "bindings": tuple(ProfileBinding.from_dict(item) for item in data["bindings"])})


def project_node_configuration(runtime_snapshot: PreparedModuleConfig | dict, role: str) -> NodeConfiguration:
    """Project a server-owned snapshot without looking up any installed packages."""
    _validate_role(role)
    if isinstance(runtime_snapshot, PreparedModuleConfig):
        runtime_snapshot = runtime_snapshot.to_dict()
    if not isinstance(runtime_snapshot, dict) or not isinstance(runtime_snapshot.get("PLUGINS.bindings"), list):
        raise PluginSchemaError("Node projection requires pinned runtime bindings")
    bindings = tuple(ProfileBinding.from_dict(item) for item in runtime_snapshot["PLUGINS.bindings"]
                     if item.get("kind") in _ROLE_KINDS[role])
    if len({binding.slot for binding in bindings}) != len(bindings):
        raise PluginSchemaError("Duplicate activation slot")
    raw_expected = runtime_snapshot.get("PLUGINS.expected_content_sha256")
    expected_content_sha256 = None
    if raw_expected is not None:
        if not isinstance(raw_expected, dict) or any(not isinstance(slot, str) for slot in raw_expected):
            raise PluginSchemaError("Node expected_content_sha256 must map slots to SHA-256 digests")
        role_expected = {
            slot: digest
            for slot, digest in raw_expected.items()
            if slot.split(".", 1)[0] == role
        }
        if role_expected:
            expected_content_sha256 = role_expected
    settings = {key: value for key, value in runtime_snapshot.items() if key in _ROLE_SETTING_KEYS[role]}
    try:
        identity = RuntimeIdentity.from_snapshot(runtime_snapshot)
    except TypeError as exc:
        raise PluginSchemaError(str(exc)) from exc
    module_revisions: dict[str, str] = {}
    for module in _ROLE_MODULES[role]:
        revision = identity.module_revision(module)
        if not isinstance(revision, str):
            raise PluginSchemaError("Node configuration requires valid module and engine revisions")
        module_revisions[module] = revision
    return NodeConfiguration(
        role=role, module_revisions=module_revisions,
        engine_revision=identity.engine_revision,
        generation=identity.generation, settings=settings,
        operation_id=identity.operation_id,
        bindings=bindings,
        expected_content_sha256=expected_content_sha256,
    )


def materialize_node_configuration(configuration: NodeConfiguration,
                                   catalog: PluginConfigurationCatalog) -> dict:
    """Validate exact local capabilities and derive runtime settings locally."""
    result = configuration.settings
    bindings = []
    for binding in configuration.bindings:
        definition = catalog.get(binding.kind, binding.selection)
        if definition.kind != binding.kind or definition.selection != binding.selection:
            raise PluginSchemaError(f"{binding.slot}: the exact selected plugin is unavailable")
        if not definition.available:
            raise PluginSchemaError(
                f"{binding.slot}: {definition.availability_error or 'unavailable on this platform'}"
            )
        if definition.schema is None:
            raise PluginSchemaError(f"{binding.slot}: plugin has no configuration schema")
        if definition.configuration_version != binding.configuration_version:
            raise PluginSchemaError(f"{binding.slot}: the profile requires a configuration schema migration")
        parameters = validate_parameters(definition.schema, binding.parameters)
        if _canonical(parameters) != _canonical(binding.parameters):
            raise PluginSchemaError(f"{binding.slot}: snapshot must include resolved defaults")
        bindings.append(binding.to_dict())
    result["PLUGINS.bindings"] = bindings
    if configuration.expected_content_sha256 is not None:
        result["PLUGINS.expected_content_sha256"] = configuration.expected_content_sha256
    result["CONFIG.module_revisions"] = configuration.module_revisions
    result["CONFIG.engine_revision"] = configuration.engine_revision
    if configuration.generation is not None:
        result["CONFIG.generation"] = configuration.generation
    if configuration.operation_id is not None:
        result["CONFIG.operation_id"] = configuration.operation_id
    result["CONFIG.node_role"] = configuration.role
    return result
