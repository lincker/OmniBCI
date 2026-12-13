"""Declared Server, Engine and module settings and their field validation."""
from copy import deepcopy
from dataclasses import dataclass
import math
from typing import Any, Callable, Mapping, TypedDict, cast

from omnibci.application.configuration.errors import (
    ConfigKeyNotAllowedError, ConfigValidationError, PluginProfileValidationError,
)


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
        "CONFIG.module_revisions": dict[str, str | None],
        "CONFIG.node_role": str,
        "PLUGINS.bindings": list[PluginBindingSnapshot],
        "PLUGINS.artifacts": dict[str, dict[str, Any]],
        "PLUGINS.expected_content_sha256": dict[str, Any],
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


def snapshot_generation(snapshot: Mapping[str, Any] | None) -> str | None:
    """Return the runtime generation recorded on a configuration snapshot."""
    return snapshot.get("CONFIG.generation") if snapshot is not None else None


def snapshot_engine_revision(snapshot: Mapping[str, Any] | None) -> str | None:
    """Return the pinned Engine revision recorded on a configuration snapshot."""
    return snapshot.get("CONFIG.engine_revision") if snapshot is not None else None


def snapshot_operation_id(snapshot: Mapping[str, Any] | None) -> str | None:
    """Return the pinned operation identifier recorded on a configuration snapshot."""
    return snapshot.get("CONFIG.operation_id") if snapshot is not None else None


def snapshot_module_revisions(snapshot: Mapping[str, Any] | None) -> dict[str, str | None]:
    """Return a shallow copy of the module revision mapping in a snapshot."""
    if snapshot is None:
        return {}
    revisions = snapshot.get("CONFIG.module_revisions")
    return dict(revisions) if isinstance(revisions, Mapping) else {}


def snapshot_module_revision(snapshot: Mapping[str, Any] | None, module: str) -> str | None:
    """Return one module's pinned revision from a configuration snapshot."""
    return snapshot_module_revisions(snapshot).get(module)


def snapshot_bindings(snapshot: Mapping[str, Any] | None) -> tuple[PluginBindingSnapshot, ...]:
    """Return plugin bindings recorded on a configuration snapshot."""
    if snapshot is None:
        return ()
    return tuple(snapshot.get("PLUGINS.bindings", ()))


def snapshot_is_auto_spawn(snapshot: Mapping[str, Any] | None, module: str) -> bool:
    """Return whether an output module snapshot is server-managed."""
    if snapshot is None:
        return True
    return bool(snapshot.get(f"{module.upper()}.auto_spawn", True))


def snapshot_identity(snapshot: Mapping[str, Any] | None, module: str | None = None) -> SnapshotIdentity:
    """Build the wire identity payload matching a pinned runtime snapshot."""
    identity: SnapshotIdentity = {
        "generation": snapshot_generation(snapshot),
        "engine_revision": snapshot_engine_revision(snapshot),
    }
    if module is not None:
        identity["expected_revision"] = snapshot_module_revision(snapshot, module)
    return identity


def snapshot_matches_receipt(
    data: Any,
    snapshot: Mapping[str, Any] | None,
    *flags: str,
    module: str | None = None,
    revision_key: str = "module_revision",
) -> bool:
    """Verify a worker receipt dict against a snapshot's pinned identity and required flags."""
    if not isinstance(data, Mapping) or snapshot is None:
        return False
    if (
        data.get("generation") != snapshot_generation(snapshot)
        or data.get("engine_revision") != snapshot_engine_revision(snapshot)
    ):
        return False
    if module is not None and data.get(revision_key) != snapshot_module_revision(snapshot, module):
        return False
    return all(data.get(flag) is True for flag in flags)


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
