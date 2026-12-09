"""Exact plugin identity and validation rules shared across layers, without I/O."""
from __future__ import annotations

from dataclasses import dataclass
import re


PLUGIN_KINDS = frozenset({
    "acquisition", "decoder", "epoch_detector", "filter", "paradigm", "trigger", "effector",
})
SUPPORTED_PLATFORMS = frozenset({"darwin", "linux", "win32"})

_IDENTIFIER_PATTERN = r"[a-z0-9][a-z0-9_-]{0,63}"
IDENTIFIER_PATTERN = rf"^{_IDENTIFIER_PATTERN}$"
PACKAGE_ID_PATTERN = rf"^{_IDENTIFIER_PATTERN}\.{_IDENTIFIER_PATTERN}$"
VERSION_PATTERN = r"^[0-9]+(?:\.[0-9]+)*$"
_IDENTIFIER_RE = re.compile(_IDENTIFIER_PATTERN)
_PACKAGE_ID_RE = re.compile(rf"{_IDENTIFIER_PATTERN}\.{_IDENTIFIER_PATTERN}")
_VERSION_RE = re.compile(r"[0-9]+(?:\.[0-9]+)*")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def is_valid_identifier(value: object) -> bool:
    return isinstance(value, str) and bool(_IDENTIFIER_RE.fullmatch(value))


def is_valid_package_id(value: object) -> bool:
    return isinstance(value, str) and len(value) <= 255 and bool(_PACKAGE_ID_RE.fullmatch(value))


def is_valid_version(value: object) -> bool:
    return isinstance(value, str) and len(value) <= 128 and bool(_VERSION_RE.fullmatch(value))


def is_valid_sha256(value: object, *, ignore_case: bool = False) -> bool:
    if not isinstance(value, str) or len(value) != 64:
        return False
    candidate = value.lower() if ignore_case else value
    return bool(_SHA256_RE.fullmatch(candidate))


def valid_engine_revision(module: str, value: object) -> bool:
    return (module in {"stimulation", "actuation"} and value is None) or is_valid_sha256(value)


@dataclass(frozen=True, slots=True)
class PluginSelection:
    """Exact package, contribution and installed version identity."""

    package_id: str
    contribution_id: str
    version: str

    def __post_init__(self) -> None:
        if not is_valid_package_id(self.package_id):
            raise ValueError("package_id must be a valid publisher-qualified package ID")
        if not is_valid_identifier(self.contribution_id):
            raise ValueError("contribution_id must be a valid plugin identifier")
        if not is_valid_version(self.version):
            raise ValueError("version must be an exact package version")

    @property
    def canonical_id(self) -> str:
        return f"{self.package_id}/{self.contribution_id}@{self.version}"

    def to_dict(self) -> dict:
        return {"package_id": self.package_id, "contribution_id": self.contribution_id, "version": self.version}

    @classmethod
    def from_dict(cls, data: dict) -> PluginSelection:
        if not isinstance(data, dict) or set(data) != {"package_id", "contribution_id", "version"}:
            raise ValueError("Document has missing or unknown fields")
        return cls(data["package_id"], data["contribution_id"], data["version"])
