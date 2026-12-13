"""Declared Server, Engine and module settings and their field validation."""
from collections.abc import Iterable
from copy import deepcopy
from dataclasses import dataclass, field
import math
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import Any, Callable, Mapping, TypedDict, cast

from omnibci.application.configuration.errors import (
    ConfigKeyNotAllowedError, ConfigValidationError, PluginProfileValidationError,
)

_UNSET = object()

_CONFIG_IDENTITY_KEYS = frozenset({
    "CONFIG.generation",
    "CONFIG.engine_revision",
    "CONFIG.operation_id",
    "CONFIG.module_revisions",
    "PLUGINS.bindings",
    "PLUGINS.artifacts",
    "PLUGINS.expected_content_sha256",
})

_TRACKED_PRESENCE_KEYS = (
    "CONFIG.generation",
    "CONFIG.engine_revision",
    "CONFIG.operation_id",
    "CONFIG.module_revisions",
    "PLUGINS.bindings",
)

_NULLABLE_CONTAINER_KEYS = frozenset({
    "CONFIG.module_revisions",
    "PLUGINS.expected_content_sha256",
})


_EXACT_SCALAR_TYPES = frozenset({
    str, int, float, bool, bytes, type(None),
    PurePath, PurePosixPath, PureWindowsPath, Path, type(Path()),
})


def _is_exact_scalar(value: Any) -> bool:
    return type(value) in _EXACT_SCALAR_TYPES


def _freeze_value(value: Any) -> Any:
    """Recursively freeze JSON/path-compatible configuration values."""
    if _is_exact_scalar(value):
        return value
    if isinstance(value, Mapping):
        frozen: dict[str, Any] = {}
        for key, item in value.items():
            if type(key) is not str:
                raise TypeError(f"Configuration mapping keys must be exact str, got {type(key).__name__}")
            frozen[key] = _freeze_value(item)
        return MappingProxyType(frozen)
    if type(value) in (list, tuple):
        return tuple(_freeze_value(item) for item in value)
    raise TypeError(f"Unsupported runtime configuration value type: {type(value).__name__}")


def _thaw_value(value: Any) -> Any:
    """Export deeply frozen structures to detached plain JSON/pickle containers."""
    if _is_exact_scalar(value):
        return value
    if isinstance(value, Mapping):
        return {key: _thaw_value(item) for key, item in value.items()}
    if type(value) in (list, tuple):
        return [_thaw_value(item) for item in value]
    raise TypeError(f"Unsupported runtime configuration value type: {type(value).__name__}")


PluginSelectionSnapshot = TypedDict(
    "PluginSelectionSnapshot",
    {
        "package_id": str,
        "contribution_id": str,
        "version": str,
    },
    total=False,
)

PluginBindingSnapshot = TypedDict(
    "PluginBindingSnapshot",
    {
        "slot": str,
        "kind": str,
        "selection": PluginSelectionSnapshot,
        "parameters": dict[str, Any],
        "profile_id": str | None,
        "profile_revision": int | None,
        "configuration_version": int | None,
        "processing_input": dict[str, Any] | None,
        "target_mapping": dict[str, Any] | None,
    },
    total=False,
)

RuntimeSnapshot = TypedDict(
    "RuntimeSnapshot",
    {
        "CONFIG.generation": str | None,
        "CONFIG.engine_revision": str | None,
        "CONFIG.operation_id": str | None,
        "CONFIG.module_revisions": dict[str, str | None] | None,
        "CONFIG.node_role": str,
        "PLUGINS.bindings": list[PluginBindingSnapshot],
        "PLUGINS.artifacts": dict[str, dict[str, Any]],
        "PLUGINS.expected_content_sha256": dict[str, Any] | None,
        "NEUROENGINE.queue_size": int,
        "NEUROENGINE.startup_timeout_s": float,
        "debug": bool,
        "ALGORITHM.baseline_duration": float,
        "STIMULATION.server_ip": str,
        "STIMULATION.server_port": int,
        "STIMULATION.renderer": str,
        "STIMULATION.auto_spawn": bool,
        "ACTUATION.server_ip": str,
        "ACTUATION.server_port": int,
        "ACTUATION.watchdog_timeout_s": float,
        "ACTUATION.max_command_age_s": float,
        "ACTUATION.auto_spawn": bool,
    },
    total=False,
)
"""Wire dictionary shape for worker/process configuration snapshots (distinct from console RuntimeSnapshotResponse)."""

SnapshotIdentity = TypedDict(
    "SnapshotIdentity",
    {
        "generation": str | None,
        "engine_revision": str | None,
        "expected_revision": str | None,
    },
    total=False,
)


MODULES = ("acquisition", "processing", "stimulation", "actuation")
ENGINE_MODULES = ("acquisition", "processing")
OUTPUT_MODULES = ("stimulation", "actuation")
SECTIONS = (*MODULES, "engine")

ENGINE_SETTING_DEFAULTS = {
    "NEUROENGINE.queue_size": 100,
    "NEUROENGINE.startup_timeout_s": 5.0,
    "debug": False,
}

MODULE_SETTING_DEFAULTS: dict[str, dict[str, Any]] = {
    "acquisition": {},
    "processing": {"ALGORITHM.baseline_duration": 0.0},
    "stimulation": {
        "STIMULATION.server_ip": "127.0.0.1", "STIMULATION.server_port": 8765,
        "STIMULATION.renderer": "moderngl", "STIMULATION.auto_spawn": True,
    },
    "actuation": {
        "ACTUATION.server_ip": "127.0.0.1", "ACTUATION.server_port": 8001,
        "ACTUATION.watchdog_timeout_s": 1.0, "ACTUATION.max_command_age_s": 0.0,
        "ACTUATION.auto_spawn": True,
    },
}

SECTION_SETTING_KEYS = {
    **{module: frozenset(settings) for module, settings in MODULE_SETTING_DEFAULTS.items()},
    "engine": frozenset(ENGINE_SETTING_DEFAULTS),
}


def _finite_number(value, *, positive=False):
    try:
        return (type(value) in (int, float) and math.isfinite(value)
                and (value > 0 if positive else value >= 0))
    except OverflowError:
        return False


@dataclass(frozen=True)
class ServerSetting:
    default: Any
    type: str
    description: str
    validate: Callable[[Any], bool]
    expectation: str


SERVER_SETTINGS = {
    "LOGGING.level": ServerSetting(
        "INFO", "string", "Server logging level",
        lambda value: isinstance(value, str) and value in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"},
        "DEBUG, INFO, WARNING, ERROR, or CRITICAL",
    ),
    "LOGGING.file_path": ServerSetting(
        "omnibci.log", "string", "Log path; relative paths use the user log directory",
        lambda value: isinstance(value, str) and bool(value.strip()), "non-empty text",
    ),
    "NEUROENGINE.command_timeout_s": ServerSetting(
        10.0, "float", "Seconds to wait for a module command result",
        lambda value: _finite_number(value, positive=True), "finite positive number",
    ),
    "PLUGINS.user_dir": ServerSetting(
        "", "string", "Plugin directory default; OMNIBCI_PLUGIN_DIR overrides it at server startup",
        lambda value: isinstance(value, str), "text (empty selects the platform default)",
    ),
}
SERVER_STARTUP_DEFAULTS = {key: definition.default for key, definition in SERVER_SETTINGS.items()}


def validate_server_settings(values: dict, *, allow_empty: bool = False) -> dict:
    """Validate a partial Server update without consulting files or running services."""
    if not isinstance(values, dict) or not values and not allow_empty:
        raise ConfigValidationError({"<body>": "updates must be a non-empty object"})
    unknown = sorted(key for key in values if key not in SERVER_SETTINGS)
    if unknown:
        raise ConfigKeyNotAllowedError(unknown)
    bad = {key: f"expected {SERVER_SETTINGS[key].expectation}" for key, value in values.items()
           if not SERVER_SETTINGS[key].validate(value)}
    if bad:
        raise ConfigValidationError(bad)
    return {key: float(value) if SERVER_SETTINGS[key].type == "float" else value
            for key, value in values.items()}


def validate_module_settings(module: str, settings: dict) -> None:
    """Apply the owning module's field rules at every configuration boundary."""
    if module not in MODULES:
        raise PluginProfileValidationError("Unsupported configuration module")
    if settings.keys() - SECTION_SETTING_KEYS[module]:
        raise PluginProfileValidationError("Settings must belong to the configuration module")
    for key, value in settings.items():
        if key.endswith("auto_spawn"):
            valid = type(value) is bool
        elif key == "STIMULATION.renderer":
            valid = isinstance(value, str) and value in ("pyopengl", "moderngl")
        elif key.endswith(".server_ip"):
            valid = isinstance(value, str) and bool(value.strip())
        elif key.endswith(".server_port"):
            valid = type(value) is int and 1 <= value <= 65535
        else:
            valid = _finite_number(value, positive=key == "ACTUATION.watchdog_timeout_s")
        if not valid:
            raise PluginProfileValidationError(f"Invalid module setting: {key}")


def validate_engine_settings(settings: dict) -> None:
    """Validate only the shared Engine foundation's settings."""
    if settings.keys() - SECTION_SETTING_KEYS["engine"]:
        raise PluginProfileValidationError("Settings must belong to the engine section")
    for key, value in settings.items():
        if key == "debug":
            valid = type(value) is bool
        elif key == "NEUROENGINE.queue_size":
            valid = type(value) is int and value > 0
        else:
            valid = _finite_number(value, positive=True)
        if not valid:
            raise PluginProfileValidationError(f"Invalid Engine setting: {key}")


def server_startup_settings(settings: dict) -> dict:
    """Resolve declared server defaults for comparison with the loaded process."""
    return {key: deepcopy(settings.get(key, default)) for key, default in SERVER_STARTUP_DEFAULTS.items()}


@dataclass(frozen=True, slots=True)
class RuntimeIdentity:
    """Immutable runtime identity shared across application services and receipts."""

    generation: str | None = None
    engine_revision: str | None = None
    operation_id: str | None = None
    module_revisions: Mapping[str, str | None] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        for attr in ("generation", "engine_revision", "operation_id"):
            value = getattr(self, attr)
            if value is not None and type(value) is not str:
                raise TypeError(f"RuntimeIdentity.{attr} must be a string or None")
        if not isinstance(self.module_revisions, Mapping):
            raise TypeError("RuntimeIdentity.module_revisions must be a mapping")
        revisions: dict[str, str | None] = {}
        for key, value in self.module_revisions.items():
            if type(key) is not str or (value is not None and type(value) is not str):
                raise TypeError("RuntimeIdentity.module_revisions must map strings to string or None")
            revisions[key] = value
        object.__setattr__(self, "module_revisions", MappingProxyType(revisions))

    def __copy__(self) -> "RuntimeIdentity":
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> "RuntimeIdentity":
        return self

    def module_revision(self, module: str) -> str | None:
        return self.module_revisions.get(module)

    def revisions_dict(self) -> dict[str, str | None]:
        return dict(self.module_revisions)

    def wire_identity(self, module: str | None = None) -> SnapshotIdentity:
        identity: SnapshotIdentity = {
            "generation": self.generation,
            "engine_revision": self.engine_revision,
        }
        if module is not None:
            identity["expected_revision"] = self.module_revision(module)
        return identity

    def matches_receipt(
        self,
        data: Any,
        *flags: str,
        module: str | None = None,
        revision_key: str = "module_revision",
    ) -> bool:
        if not isinstance(data, Mapping):
            return False
        if (
            data.get("generation") != self.generation
            or data.get("engine_revision") != self.engine_revision
        ):
            return False
        if module is not None and data.get(revision_key) != self.module_revision(module):
            return False
        return all(data.get(flag) is True for flag in flags)

    def with_updates(
        self,
        *,
        generation: Any = _UNSET,
        engine_revision: Any = _UNSET,
        operation_id: Any = _UNSET,
        module_revisions: Mapping[str, str | None] | None = None,
    ) -> "RuntimeIdentity":
        if module_revisions is not None:
            if not isinstance(module_revisions, Mapping):
                raise TypeError("RuntimeIdentity.module_revisions must be a mapping")
            next_revisions = dict(module_revisions)
        else:
            next_revisions = dict(self.module_revisions)
        return RuntimeIdentity(
            generation=self.generation if generation is _UNSET else generation,
            engine_revision=self.engine_revision if engine_revision is _UNSET else engine_revision,
            operation_id=self.operation_id if operation_id is _UNSET else operation_id,
            module_revisions=next_revisions,
        )

    @classmethod
    def from_snapshot(
        cls,
        snapshot: "PreparedModuleConfig | RuntimeIdentity | Mapping[str, Any] | None",
    ) -> "RuntimeIdentity":
        if isinstance(snapshot, RuntimeIdentity):
            return snapshot
        if isinstance(snapshot, PreparedModuleConfig):
            return snapshot.identity
        if snapshot is None:
            return cls()
        revisions = snapshot.get("CONFIG.module_revisions")
        if revisions is not None and not isinstance(revisions, Mapping):
            raise TypeError("CONFIG.module_revisions must be a mapping or None")
        return cls(
            generation=snapshot.get("CONFIG.generation"),
            engine_revision=snapshot.get("CONFIG.engine_revision"),
            operation_id=snapshot.get("CONFIG.operation_id"),
            module_revisions=dict(revisions) if revisions is not None else {},
        )


@dataclass(frozen=True, slots=True)
class PreparedModuleConfig:
    """Deep-frozen worker configuration owned inside application services.

    Distinct from console projection snapshots (RuntimeSnapshotResponse).
    Converted to/from plain dict only at mp.Process / REST / JSON boundaries.
    """

    identity: RuntimeIdentity = field(default_factory=RuntimeIdentity)
    bindings: tuple[Mapping[str, Any], ...] = ()
    settings: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    artifacts: Mapping[str, Mapping[str, Any]] | None = None
    expected_content_sha256: Mapping[str, Any] | None = None
    _present_keys: frozenset[str] = field(default=frozenset(), repr=False)
    _null_keys: frozenset[str] = field(default=frozenset(), repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.identity, RuntimeIdentity):
            raise TypeError("PreparedModuleConfig.identity must be a RuntimeIdentity")
        if not isinstance(self.bindings, (list, tuple)) or any(
            not isinstance(item, Mapping) for item in self.bindings
        ):
            raise TypeError("PreparedModuleConfig.bindings must be a sequence of mappings")
        if not isinstance(self.settings, Mapping):
            raise TypeError("PreparedModuleConfig.settings must be a mapping")
        if any(key in _CONFIG_IDENTITY_KEYS for key in self.settings):
            raise ValueError("PreparedModuleConfig.settings must not contain identity or plugin keys")
        if self.artifacts is not None:
            if not isinstance(self.artifacts, Mapping) or any(
                not isinstance(record, Mapping) for record in self.artifacts.values()
            ):
                raise TypeError("PreparedModuleConfig.artifacts must map slots to mappings")
        if self.expected_content_sha256 is not None and not isinstance(self.expected_content_sha256, Mapping):
            raise TypeError("PreparedModuleConfig.expected_content_sha256 must be a mapping or None")
        if not isinstance(self._null_keys, (set, frozenset)) or not set(self._null_keys) <= _NULLABLE_CONTAINER_KEYS:
            raise ValueError("Invalid PreparedModuleConfig null key marker")
        frozen_bindings = tuple(_freeze_value(item) for item in self.bindings)
        frozen_settings = _freeze_value(self.settings)
        frozen_artifacts = _freeze_value(self.artifacts) if self.artifacts is not None else None
        frozen_expected = (
            _freeze_value(self.expected_content_sha256)
            if self.expected_content_sha256 is not None
            else None
        )
        null_keys = set(self._null_keys)
        if self.identity.module_revisions:
            null_keys.discard("CONFIG.module_revisions")
        if frozen_expected is not None:
            null_keys.discard("PLUGINS.expected_content_sha256")
        present = set(self._present_keys)
        if self.identity.generation is not None:
            present.add("CONFIG.generation")
        if self.identity.engine_revision is not None:
            present.add("CONFIG.engine_revision")
        if self.identity.operation_id is not None:
            present.add("CONFIG.operation_id")
        if self.identity.module_revisions or "CONFIG.module_revisions" in null_keys:
            present.add("CONFIG.module_revisions")
        if frozen_bindings:
            present.add("PLUGINS.bindings")
        object.__setattr__(self, "bindings", frozen_bindings)
        object.__setattr__(self, "settings", frozen_settings)
        object.__setattr__(self, "artifacts", frozen_artifacts)
        object.__setattr__(self, "expected_content_sha256", frozen_expected)
        object.__setattr__(self, "_present_keys", frozenset(present))
        object.__setattr__(self, "_null_keys", frozenset(null_keys))

    def __copy__(self) -> "PreparedModuleConfig":
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> "PreparedModuleConfig":
        return self

    @property
    def generation(self) -> str | None:
        return self.identity.generation

    @property
    def engine_revision(self) -> str | None:
        return self.identity.engine_revision

    @property
    def operation_id(self) -> str | None:
        return self.identity.operation_id

    @property
    def module_revisions(self) -> Mapping[str, str | None]:
        return self.identity.module_revisions

    def module_revision(self, module: str) -> str | None:
        return self.identity.module_revision(module)

    def is_auto_spawn(self, module: str) -> bool:
        return bool(self.settings.get(f"{module.upper()}.auto_spawn", True))

    def binding_for(self, slot: str) -> dict[str, Any] | None:
        for item in self.bindings:
            if item.get("slot") == slot:
                return cast(dict[str, Any], _thaw_value(item))
        return None

    def with_identity(
        self,
        *,
        generation: Any = _UNSET,
        engine_revision: Any = _UNSET,
        operation_id: Any = _UNSET,
        module_revisions: Mapping[str, str | None] | None = None,
    ) -> "PreparedModuleConfig":
        present = set(self._present_keys)
        null_keys = set(self._null_keys)
        if generation is not _UNSET:
            present.add("CONFIG.generation")
        if engine_revision is not _UNSET:
            present.add("CONFIG.engine_revision")
        if operation_id is not _UNSET:
            present.add("CONFIG.operation_id")
        if module_revisions is not None:
            present.add("CONFIG.module_revisions")
            null_keys.discard("CONFIG.module_revisions")
        return PreparedModuleConfig(
            identity=self.identity.with_updates(
                generation=generation,
                engine_revision=engine_revision,
                operation_id=operation_id,
                module_revisions=module_revisions,
            ),
            bindings=self.bindings,
            settings=self.settings,
            artifacts=self.artifacts,
            expected_content_sha256=self.expected_content_sha256,
            _present_keys=frozenset(present),
            _null_keys=frozenset(null_keys),
        )

    def merge_modules(
        self,
        selected: "PreparedModuleConfig | Mapping[str, Any]",
        modules: Iterable[str],
    ) -> "PreparedModuleConfig":
        """Replace owned module settings, bindings, artifacts, and revisions directly."""
        other = PreparedModuleConfig.from_snapshot(selected)
        target_modules = tuple(modules)
        settings: dict[str, Any] = dict(self.settings)
        bindings = list(self.bindings)
        artifacts: dict[str, Any] | None = (
            dict(self.artifacts or {})
            if self.artifacts is not None or (target_modules and other.artifacts is not None)
            else None
        )
        revisions = self.identity.revisions_dict()
        present = set(self._present_keys) | {"PLUGINS.bindings"}
        null_keys = set(self._null_keys)

        for module in target_modules:
            keys = SECTION_SETTING_KEYS[module]

            def belongs(key: str) -> bool:
                return key in keys or (module == "acquisition" and key.startswith("ACQUISITION."))

            settings = {key: value for key, value in settings.items() if not belongs(key)}
            settings.update({key: value for key, value in other.settings.items() if belongs(key)})
            prefix = f"{module}."
            bindings = [
                binding for binding in bindings
                if not str(binding.get("slot", "")).startswith(prefix)
            ]
            bindings.extend(
                binding for binding in other.bindings
                if str(binding.get("slot", "")).startswith(prefix)
            )
            if artifacts is not None:
                artifacts = {
                    slot: record for slot, record in artifacts.items()
                    if not slot.startswith(prefix)
                }
                if other.artifacts is not None:
                    artifacts.update(
                        {slot: record for slot, record in other.artifacts.items() if slot.startswith(prefix)}
                    )
            revisions[module] = other.module_revision(module)
            present.add("CONFIG.module_revisions")
            null_keys.discard("CONFIG.module_revisions")

        bindings.sort(key=lambda binding: MODULES.index(str(binding["slot"]).split(".", 1)[0]))
        return PreparedModuleConfig(
            identity=self.identity.with_updates(module_revisions=revisions),
            bindings=tuple(bindings),
            settings=settings,
            artifacts=artifacts,
            expected_content_sha256=self.expected_content_sha256,
            _present_keys=frozenset(present),
            _null_keys=frozenset(null_keys),
        )

    def for_module(self, module: str) -> "PreparedModuleConfig":
        """Slice one host's configuration and shared context without dict round-tripping."""
        if module not in MODULES:
            raise ValueError("Unsupported runtime module")
        modules = ("acquisition", "processing") if module == "processing" else (module,)
        prefixes = tuple("ALGORITHM." if name == "processing" else name.upper() + "." for name in modules)
        settings = {
            key: value for key, value in self.settings.items()
            if key == "debug" or key.startswith(prefixes)
        }
        shared_identity_keys = self._present_keys & {
            "CONFIG.generation", "CONFIG.engine_revision", "CONFIG.operation_id",
        }
        identity = RuntimeIdentity(
            generation=self.generation if "CONFIG.generation" in shared_identity_keys else None,
            engine_revision=self.engine_revision if "CONFIG.engine_revision" in shared_identity_keys else None,
            operation_id=self.operation_id if "CONFIG.operation_id" in shared_identity_keys else None,
            module_revisions={name: self.module_revision(name) for name in modules},
        )
        bindings = tuple(
            binding for binding in self.bindings
            if isinstance(binding.get("slot"), str) and binding["slot"].split(".", 1)[0] in modules
        )
        prefix = f"{module}."
        artifacts = (
            {slot: record for slot, record in self.artifacts.items() if slot.startswith(prefix)}
            if self.artifacts is not None
            else None
        )
        expected = (
            {slot: digest for slot, digest in self.expected_content_sha256.items() if slot.startswith(prefix)}
            if self.expected_content_sha256 is not None
            else None
        )
        return PreparedModuleConfig(
            identity=identity,
            bindings=bindings,
            settings=settings,
            artifacts=artifacts,
            expected_content_sha256=expected,
            _present_keys=frozenset(shared_identity_keys | {"CONFIG.module_revisions", "PLUGINS.bindings"}),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a fresh detached plain dict for mp.Process / REST / JSON boundaries."""
        result: dict[str, Any] = cast(dict[str, Any], _thaw_value(self.settings))
        if "CONFIG.generation" in self._present_keys:
            result["CONFIG.generation"] = self.identity.generation
        if "CONFIG.engine_revision" in self._present_keys:
            result["CONFIG.engine_revision"] = self.identity.engine_revision
        if "CONFIG.operation_id" in self._present_keys:
            result["CONFIG.operation_id"] = self.identity.operation_id
        if "CONFIG.module_revisions" in self._null_keys:
            result["CONFIG.module_revisions"] = None
        elif "CONFIG.module_revisions" in self._present_keys:
            result["CONFIG.module_revisions"] = self.identity.revisions_dict()
        if "PLUGINS.bindings" in self._present_keys:
            result["PLUGINS.bindings"] = [_thaw_value(item) for item in self.bindings]
        if self.artifacts is not None:
            result["PLUGINS.artifacts"] = _thaw_value(self.artifacts)
        if "PLUGINS.expected_content_sha256" in self._null_keys:
            result["PLUGINS.expected_content_sha256"] = None
        elif self.expected_content_sha256 is not None:
            result["PLUGINS.expected_content_sha256"] = _thaw_value(self.expected_content_sha256)
        return result

    def to_runtime_snapshot(self) -> RuntimeSnapshot:
        return cast(RuntimeSnapshot, self.to_dict())

    @classmethod
    def from_snapshot(
        cls,
        snapshot: "PreparedModuleConfig | Mapping[str, Any]",
    ) -> "PreparedModuleConfig":
        if isinstance(snapshot, PreparedModuleConfig):
            return snapshot
        if not isinstance(snapshot, Mapping):
            raise TypeError("Runtime configuration snapshot must be a mapping or PreparedModuleConfig")
        null_keys: set[str] = set()
        if "CONFIG.module_revisions" in snapshot and snapshot["CONFIG.module_revisions"] is None:
            null_keys.add("CONFIG.module_revisions")
        if "PLUGINS.bindings" in snapshot:
            raw_bindings = snapshot["PLUGINS.bindings"]
            if type(raw_bindings) is not list or any(
                not isinstance(item, Mapping) for item in raw_bindings
            ):
                raise TypeError("PLUGINS.bindings must be a list of mappings")
            bindings = tuple(raw_bindings)
        else:
            bindings = ()
        if "PLUGINS.artifacts" in snapshot:
            raw_artifacts = snapshot["PLUGINS.artifacts"]
            if not isinstance(raw_artifacts, Mapping) or any(
                not isinstance(record, Mapping) for record in raw_artifacts.values()
            ):
                raise TypeError("PLUGINS.artifacts must map slots to mappings")
            artifacts: Mapping[str, Any] | None = raw_artifacts
        else:
            artifacts = None
        if "PLUGINS.expected_content_sha256" in snapshot:
            raw_expected = snapshot["PLUGINS.expected_content_sha256"]
            if raw_expected is None:
                expected: Mapping[str, Any] | None = None
                null_keys.add("PLUGINS.expected_content_sha256")
            elif isinstance(raw_expected, Mapping):
                expected = raw_expected
            else:
                raise TypeError("PLUGINS.expected_content_sha256 must be a mapping or None")
        else:
            expected = None
        settings = {key: value for key, value in snapshot.items() if key not in _CONFIG_IDENTITY_KEYS}
        present = frozenset(key for key in _TRACKED_PRESENCE_KEYS if key in snapshot)
        return cls(
            identity=RuntimeIdentity.from_snapshot(snapshot),
            bindings=bindings,
            settings=settings,
            artifacts=artifacts,
            expected_content_sha256=expected,
            _present_keys=present,
            _null_keys=frozenset(null_keys),
        )


def snapshot_generation(snapshot: PreparedModuleConfig | RuntimeIdentity | Mapping[str, Any] | None) -> str | None:
    """Return the runtime generation recorded on a configuration snapshot."""
    return RuntimeIdentity.from_snapshot(snapshot).generation


def snapshot_engine_revision(snapshot: PreparedModuleConfig | RuntimeIdentity | Mapping[str, Any] | None) -> str | None:
    """Return the pinned Engine revision recorded on a configuration snapshot."""
    return RuntimeIdentity.from_snapshot(snapshot).engine_revision


def snapshot_operation_id(snapshot: PreparedModuleConfig | RuntimeIdentity | Mapping[str, Any] | None) -> str | None:
    """Return the pinned operation identifier recorded on a configuration snapshot."""
    return RuntimeIdentity.from_snapshot(snapshot).operation_id


def snapshot_module_revisions(snapshot: PreparedModuleConfig | RuntimeIdentity | Mapping[str, Any] | None) -> dict[str, str | None]:
    """Return a shallow copy of the module revision mapping in a snapshot."""
    return RuntimeIdentity.from_snapshot(snapshot).revisions_dict()


def snapshot_module_revision(
    snapshot: PreparedModuleConfig | RuntimeIdentity | Mapping[str, Any] | None,
    module: str,
) -> str | None:
    """Return one module's pinned revision from a configuration snapshot."""
    return RuntimeIdentity.from_snapshot(snapshot).module_revision(module)


def snapshot_bindings(snapshot: PreparedModuleConfig | Mapping[str, Any] | None) -> tuple[PluginBindingSnapshot, ...]:
    """Return plugin bindings recorded on a configuration snapshot."""
    if snapshot is None:
        return ()
    if isinstance(snapshot, PreparedModuleConfig):
        return tuple(cast(PluginBindingSnapshot, _thaw_value(item)) for item in snapshot.bindings)
    return tuple(snapshot.get("PLUGINS.bindings", ()))


def snapshot_is_auto_spawn(snapshot: PreparedModuleConfig | Mapping[str, Any] | None, module: str) -> bool:
    """Return whether an output module snapshot is server-managed."""
    if snapshot is None:
        return True
    if isinstance(snapshot, PreparedModuleConfig):
        return snapshot.is_auto_spawn(module)
    return bool(snapshot.get(f"{module.upper()}.auto_spawn", True))


def snapshot_identity(
    snapshot: PreparedModuleConfig | RuntimeIdentity | Mapping[str, Any] | None,
    module: str | None = None,
) -> SnapshotIdentity:
    """Build the wire identity payload matching a pinned runtime snapshot."""
    return RuntimeIdentity.from_snapshot(snapshot).wire_identity(module)


def snapshot_matches_receipt(
    data: Any,
    snapshot: PreparedModuleConfig | RuntimeIdentity | Mapping[str, Any] | None,
    *flags: str,
    module: str | None = None,
    revision_key: str = "module_revision",
) -> bool:
    """Verify a worker receipt dict against a snapshot's pinned identity and required flags."""
    if snapshot is None:
        return False
    return RuntimeIdentity.from_snapshot(snapshot).matches_receipt(
        data, *flags, module=module, revision_key=revision_key,
    )


def merge_module_settings(current: RuntimeSnapshot, selected: RuntimeSnapshot, modules) -> RuntimeSnapshot:
    """Replace owned module values without overwriting concurrent module updates."""
    result: dict[str, Any] = dict(deepcopy(current))
    for module in modules:
        keys = SECTION_SETTING_KEYS[module]

        def belongs(key):
            return key in keys or (module == "acquisition" and key.startswith("ACQUISITION."))

        result = {key: value for key, value in result.items() if not belongs(key)}
        result.update({key: deepcopy(value) for key, value in selected.items() if belongs(key)})
        result["PLUGINS.bindings"] = [binding for binding in result.get("PLUGINS.bindings", ())
                                     if not binding.get("slot", "").startswith(f"{module}.")]
        result["PLUGINS.bindings"].extend(deepcopy(binding) for binding in selected.get("PLUGINS.bindings", ())
                                         if binding.get("slot", "").startswith(f"{module}."))
        if 'PLUGINS.artifacts' in result or 'PLUGINS.artifacts' in selected:
            artifacts = {slot: record for slot, record in result.get('PLUGINS.artifacts', {}).items()
                         if not slot.startswith(f'{module}.')}
            artifacts.update({slot: deepcopy(record) for slot, record in selected.get('PLUGINS.artifacts', {}).items()
                              if slot.startswith(f'{module}.')})
            result['PLUGINS.artifacts'] = artifacts
        result.setdefault("CONFIG.module_revisions", {})[module] = snapshot_module_revision(selected, module)
    result["PLUGINS.bindings"] = sorted(result.get("PLUGINS.bindings", ()),
                                       key=lambda binding: MODULES.index(binding["slot"].split(".", 1)[0]))
    return cast(RuntimeSnapshot, result)


def module_runtime_settings(snapshot: RuntimeSnapshot, module: str) -> RuntimeSnapshot:
    """Copy a host's configuration and only the shared context it consumes."""
    if module not in MODULES:
        raise ValueError("Unsupported runtime module")
    modules = ("acquisition", "processing") if module == "processing" else (module,)
    prefixes = tuple("ALGORITHM." if name == "processing" else name.upper() + "." for name in modules)
    shared = {"CONFIG.generation", "CONFIG.engine_revision", "CONFIG.operation_id", "debug"}
    result: dict[str, Any] = {key: deepcopy(value) for key, value in snapshot.items()
                              if key in shared or key.startswith(prefixes)}
    result["CONFIG.module_revisions"] = {
        name: snapshot_module_revision(snapshot, name) for name in modules
    }
    result["PLUGINS.bindings"] = [deepcopy(binding) for binding in snapshot.get("PLUGINS.bindings", ())
                                 if binding.get("slot", "").split(".", 1)[0] in modules]
    if "PLUGINS.artifacts" in snapshot:
        result["PLUGINS.artifacts"] = {slot: deepcopy(record) for slot, record in snapshot["PLUGINS.artifacts"].items()
                                      if slot.startswith(module + ".")}
    if "PLUGINS.expected_content_sha256" in snapshot:
        raw_expected = snapshot["PLUGINS.expected_content_sha256"]
        if isinstance(raw_expected, Mapping):
            result["PLUGINS.expected_content_sha256"] = {
                slot: deepcopy(digest) for slot, digest in raw_expected.items()
                if isinstance(slot, str) and slot.startswith(module + ".")
            }
    return cast(RuntimeSnapshot, result)
