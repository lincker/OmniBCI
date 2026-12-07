"""Explicit inspection and archival of incompatible pre-v1 plugin and profile state."""
from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
import shutil
from uuid import uuid4
import tomlkit

from omnibci.application.plugin_management.identity import PluginSelection
from omnibci.application.plugin_management.packages import PluginPackageStorageError
from omnibci.infrastructure.config_paths import config_root
from omnibci.infrastructure.plugin_management.catalog import user_plugins_dir
from omnibci.infrastructure.plugin_management.paths import (
    is_legacy_package_identity,
    managed_package_path,
)
from omnibci.infrastructure.plugin_management.registry import InstalledPackageRegistry


def _selection_error(selection: object) -> str | None:
    if not isinstance(selection, dict):
        return "Invalid selection table"
    try:
        PluginSelection.from_dict(selection)
    except ValueError as exc:
        return str(exc)
    return None


def _scan_profiles(config_dir: Path) -> list[dict]:
    profiles_dir = config_dir / "plugin-profiles"
    if not profiles_dir.exists():
        return []
    if profiles_dir.is_symlink():
        raise PluginPackageStorageError("Configuration plugin-profiles directory must not be a symlink")
    found: list[dict] = []
    for current in sorted(profiles_dir.glob("*/current.toml")):
        if current.is_symlink() or current.parent.is_symlink():
            raise PluginPackageStorageError(f"Profile path must not be a symlink: {current}")
        try:
            document = tomlkit.parse(current.read_text(encoding="utf-8")).unwrap()
        except (OSError, ValueError, TypeError) as exc:
            found.append({
                "profile_id": current.parent.name, "kind": None, "name": None,
                "selection": None, "reason": f"Unreadable profile: {exc}",
            })
            continue
        reason = _selection_error(document.get("selection"))
        if reason is not None:
            found.append({
                "profile_id": current.parent.name,
                "kind": document.get("kind"),
                "name": document.get("name"),
                "selection": document.get("selection"),
                "reason": reason,
            })
    return found


def _scan_modules(config_dir: Path) -> list[dict]:
    modules_dir = config_dir / "modules"
    if not modules_dir.exists():
        return []
    if modules_dir.is_symlink():
        raise PluginPackageStorageError("Configuration modules directory must not be a symlink")
    found: list[dict] = []
    for path in sorted(modules_dir.glob("*.toml")):
        if path.is_symlink():
            raise PluginPackageStorageError(f"Module activation file must not be a symlink: {path}")
        try:
            document = tomlkit.parse(path.read_text(encoding="utf-8")).unwrap()
        except (OSError, ValueError, TypeError) as exc:
            found.append({"module": path.stem, "selections": [], "reason": f"Unreadable module: {exc}"})
            continue
        bad: list[dict] = []
        for binding in document.get("bindings", ()):
            if not isinstance(binding, dict):
                bad.append({"slot": None, "selection": None, "reason": "Invalid binding entry"})
                continue
            reason = _selection_error(binding.get("selection"))
            if reason is not None:
                bad.append({"slot": binding.get("slot"), "selection": binding.get("selection"), "reason": reason})
        if bad:
            found.append({"module": path.stem, "selections": bad, "reason": bad[0]["reason"]})
    return found


def _scan_packages(plugin_dir: Path) -> tuple[list[dict], list[dict]]:
    registry = InstalledPackageRegistry(plugin_dir)
    enabled = registry.read() if registry.path.exists() else set()
    legacy_enabled = [
        {"package_id": pkg_id, "version": version}
        for pkg_id, version in sorted(enabled)
        if is_legacy_package_identity(pkg_id, version)
    ]
    packages_dir = plugin_dir / "packages"
    legacy_packages: list[dict] = []
    if packages_dir.exists():
        if packages_dir.is_symlink():
            raise PluginPackageStorageError("Managed packages directory must not be a symlink")
        for family in sorted(packages_dir.iterdir()):
            if family.name.startswith("__") or not family.is_dir():
                continue
            if family.is_symlink():
                raise PluginPackageStorageError("Managed package directory must not be a symlink")
            for version_dir in sorted(family.iterdir()):
                if not version_dir.is_dir():
                    continue
                if version_dir.is_symlink():
                    raise PluginPackageStorageError("Managed package version must not be a symlink")
                if is_legacy_package_identity(family.name, version_dir.name):
                    legacy_packages.append({
                        "package_id": family.name,
                        "version": version_dir.name,
                        "enabled": (family.name, version_dir.name) in enabled,
                    })
    return legacy_enabled, legacy_packages


def clean_legacy_state(
    *,
    plugin_dir: Path | None = None,
    config_dir: Path | None = None,
    apply: bool = False,
) -> dict:
    """Report and optionally archive incompatible pre-v1 plugins, enablements, and profiles.

    Never lowercases, rewrites, or silently rebinds stored identities.
    """
    resolved_plugin = Path(plugin_dir).resolve() if plugin_dir is not None else user_plugins_dir()
    resolved_config = Path(config_dir).resolve() if config_dir is not None else config_root()

    legacy_enabled, legacy_packages = (
        _scan_packages(resolved_plugin) if resolved_plugin is not None and resolved_plugin.exists() else ([], [])
    )
    legacy_profiles = _scan_profiles(resolved_config) if resolved_config.exists() else []
    legacy_modules = _scan_modules(resolved_config) if resolved_config.exists() else []

    timestamp = f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{uuid4().hex[:8]}"
    plugin_backup: str | None = None
    config_backup: str | None = None

    if apply and resolved_plugin is not None and (legacy_enabled or legacy_packages):
        registry = InstalledPackageRegistry(resolved_plugin)
        with registry.access():
            current = registry.read()
            updated = {
                pair for pair in current if not is_legacy_package_identity(pair[0], pair[1])
            }
            if updated != current:
                registry.write(updated)
        if legacy_packages:
            backup_root = resolved_plugin / "legacy-backup" / timestamp / "packages"
            backup_root.mkdir(parents=True, exist_ok=True)
            plugin_backup = str(backup_root.parent)
            for item in legacy_packages:
                source = managed_package_path(
                    resolved_plugin / "packages", item["package_id"], item["version"], allow_legacy=True,
                )
                target = backup_root / item["package_id"] / item["version"]
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(source), str(target))
                if source.parent.is_dir() and not any(source.parent.iterdir()):
                    source.parent.rmdir()

    if apply and (legacy_profiles or legacy_modules):
        backup_root = resolved_config / "legacy-backup" / timestamp
        config_backup = str(backup_root)
        if legacy_profiles:
            dest_profiles = backup_root / "plugin-profiles"
            dest_profiles.mkdir(parents=True, exist_ok=True)
            for item in legacy_profiles:
                source = resolved_config / "plugin-profiles" / item["profile_id"]
                if source.is_dir():
                    shutil.move(str(source), str(dest_profiles / item["profile_id"]))
        if legacy_modules:
            dest_modules = backup_root / "modules"
            dest_modules.mkdir(parents=True, exist_ok=True)
            for item in legacy_modules:
                source = resolved_config / "modules" / f"{item['module']}.toml"
                if source.is_file():
                    shutil.move(str(source), str(dest_modules / source.name))

    return {
        "applied": apply,
        "plugin_dir": str(resolved_plugin) if resolved_plugin is not None else None,
        "config_dir": str(resolved_config),
        "plugin_backup_dir": plugin_backup,
        "config_backup_dir": config_backup,
        "legacy_enabled": legacy_enabled,
        "legacy_packages": legacy_packages,
        "legacy_profiles": legacy_profiles,
        "legacy_modules": legacy_modules,
    }
