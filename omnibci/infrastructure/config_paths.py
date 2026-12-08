"""Portable path resolution for file paths stored in configuration."""
from collections.abc import Mapping
import os
from os import PathLike
from pathlib import Path, PurePosixPath
from typing import Any

from platformdirs import user_config_path

from omnibci.application.configuration.errors import ConfigProfileValidationError


def config_root() -> Path:
    """Resolve the common user configuration directory without creating it."""
    override = os.environ.get("OMNIBCI_CONFIG_DIR")
    if override:
        path = Path(override).expanduser()
        if not path.is_absolute():
            raise ConfigProfileValidationError("OMNIBCI_CONFIG_DIR must be an absolute path")
        return path.resolve()
    return user_config_path("OmniBCI", appauthor=False, roaming=False)


def path_resolution_base_dir() -> Path:
    """Resolve the executing node's base directory for relative plugin path parameters.

    ``develop`` sets ``OMNIBCI_PATH_BASE_DIR`` to the directory containing ``DEV.json``;
    normal execution resolves against this node's active configuration directory.
    """
    override = os.environ.get("OMNIBCI_PATH_BASE_DIR")
    if override:
        path = Path(override).expanduser()
        if not path.is_absolute():
            raise ConfigProfileValidationError("OMNIBCI_PATH_BASE_DIR must be an absolute path")
        return path.resolve()
    return config_root()


def resolve_config_path(
    value: str | PathLike[str], *, base_dir: str | PathLike[str] | None = None
) -> Path:
    """Resolve a platform-neutral config path against a stable base directory."""
    expanded = Path(value).expanduser()
    if expanded.is_absolute():
        return expanded.resolve()

    base = Path(base_dir).expanduser() if base_dir is not None else config_root()
    native_relative = Path(*PurePosixPath(str(value)).parts)
    return (base / native_relative).resolve()


def _resolve_node(schema: Mapping[str, Any] | None, value: Any, base_dir: Path | None) -> Any:
    if not isinstance(schema, Mapping):
        return value
    kind = schema.get("type")
    if kind == "string":
        if schema.get("format") == "path" and isinstance(value, str):
            if value == "":
                return ""
            if not value.strip():
                raise ValueError("Path parameter must not be whitespace-only")
            effective_base = base_dir if base_dir is not None else path_resolution_base_dir()
            return str(resolve_config_path(value, base_dir=effective_base))
        return value
    if kind == "object" and isinstance(value, Mapping):
        properties = schema.get("properties")
        prop_map = properties if isinstance(properties, Mapping) else {}
        return {key: _resolve_node(prop_map.get(key), item, base_dir) for key, item in value.items()}
    if kind == "array" and isinstance(value, list):
        item_schema = schema.get("items")
        return [_resolve_node(item_schema, item, base_dir) for item in value]
    return value


def resolve_schema_paths(
    schema: Mapping[str, Any] | None,
    parameters: Mapping[str, Any],
    *,
    base_dir: str | PathLike[str] | None = None,
) -> dict[str, Any]:
    """Recursively resolve every nonempty string marked ``format: 'path'`` in *parameters*."""
    resolved_base = Path(base_dir).expanduser().resolve() if base_dir is not None else None
    result = _resolve_node(schema, parameters, resolved_base)
    return dict(result) if isinstance(result, Mapping) else dict(parameters)
