"""Portable, confined paths for managed package versions."""
from pathlib import Path
import re

from omnibci.application.plugin_management.identity import is_valid_package_id, is_valid_version
from omnibci.application.plugin_management.packages import PluginPackageError, PluginPackageStorageError

_LEGACY_PACKAGE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\.[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_LEGACY_VERSION_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._+-]*[A-Za-z0-9])?")


def is_legacy_package_identity(package_id: object, version: object) -> bool:
    """Return True for safe pre-v1 package identities that no longer meet v1 rules."""
    if not isinstance(package_id, str) or not isinstance(version, str):
        return False
    if is_valid_package_id(package_id) and is_valid_version(version):
        return False
    return (
        len(package_id) <= 255
        and bool(_LEGACY_PACKAGE_ID_RE.fullmatch(package_id))
        and len(version) <= 128
        and ".." not in version
        and bool(_LEGACY_VERSION_RE.fullmatch(version))
    )


def managed_package_path(root: Path, package_id: str, version: str, *, allow_legacy: bool = False) -> Path:
    valid = is_valid_package_id(package_id) and is_valid_version(version)
    if not valid and not (allow_legacy and is_legacy_package_identity(package_id, version)):
        raise PluginPackageError("Invalid exact package identity or version")
    path = root / package_id / version
    for item in (root, path.parent, path):
        if item.is_symlink():
            raise PluginPackageStorageError("Managed package paths must not contain symlinks")
    # Windows and common macOS volumes resolve differently cased names to the
    # same file. Keep lifecycle identities exact before checking registry/refs.
    try:
        for parent, name in ((root, package_id), (path.parent, version)):
            if parent.is_dir() and any(
                child.name.casefold() == name.casefold() and child.name != name
                for child in parent.iterdir()
            ):
                raise PluginPackageError("Package identity must use its exact installed spelling")
    except OSError as exc:
        raise PluginPackageStorageError(f"Cannot validate managed package path: {exc}") from exc
    return path
