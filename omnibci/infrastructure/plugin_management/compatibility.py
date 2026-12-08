"""Read-only host compatibility checks shared by discovery and installation."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from importlib import metadata
import re

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version


BASELINE_DISTRIBUTIONS = ("numpy", "scipy")
RESERVED_DISTRIBUTIONS = frozenset({
    "omnibci", "fastapi", "uvicorn", "starlette",
    "pydantic", "websockets", "tomlkit", "platformdirs",
})
_DISTRIBUTION_NAME_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")
_COMPARATOR_CLAUSE_RE = re.compile(r"\s*(>=|<=|==|>|<)\s*([0-9]+(?:\.[0-9]+)*)\s*")


def normalize_dependency(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def is_valid_distribution_name(name: object) -> bool:
    return isinstance(name, str) and bool(name) and bool(_DISTRIBUTION_NAME_RE.fullmatch(name))


def installed_distribution_version(name: str) -> str | None:
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return None


def installed_host_libraries(names: Iterable[str] = ()) -> dict[str, str]:
    versions: dict[str, str] = {}
    for name in (*BASELINE_DISTRIBUTIONS, *names):
        normalized = normalize_dependency(name)
        if normalized in versions:
            continue
        version = installed_distribution_version(normalized)
        if version is not None:
            versions[normalized] = version
    return versions


def validate_specifier(spec: object, *, label: str) -> SpecifierSet:
    """Validate comma-separated numeric comparisons (>=, >, <=, <, ==); reject bare versions."""
    if not isinstance(spec, str) or not spec or spec != spec.strip():
        raise ValueError(f"Invalid {label} requirement")
    normalized_clauses: list[str] = []
    for clause in spec.split(","):
        match = _COMPARATOR_CLAUSE_RE.fullmatch(clause)
        if match is None:
            raise ValueError(
                f"Unsupported {label} requirement {spec!r}; use comma-separated "
                ">=, >, <=, < or == numeric comparisons (write ==1.0.0 for an exact pin)"
            )
        operator, raw_version = match.groups()
        normalized_clauses.append(f"{operator}{raw_version}")
    try:
        return SpecifierSet(",".join(normalized_clauses), prereleases=True)
    except InvalidSpecifier as exc:
        raise ValueError(f"Invalid {label} requirement: {spec!r}") from exc


def _matches_specifier(actual_version: str, spec: str, *, label: str) -> bool:
    specifier = validate_specifier(spec, label=label)
    try:
        parsed = Version(actual_version)
    except (InvalidVersion, TypeError) as exc:
        raise ValueError(f"Invalid installed {label} version: {actual_version!r}") from exc
    return parsed in specifier


def validate_dependency_declarations(requirements: object) -> tuple[tuple[str, str], ...]:
    """Statically validate [package.requires] names, reserved list, duplicates, and specifier syntax."""
    if not isinstance(requirements, Mapping):
        raise ValueError("package.requires must map distribution names to version requirements")
    seen: set[str] = set()
    validated: list[tuple[str, str]] = []
    for name, spec in requirements.items():
        if not isinstance(name, str) or not name or not _DISTRIBUTION_NAME_RE.fullmatch(name):
            raise ValueError(f"Invalid host dependency name: {name!r}")
        normalized = normalize_dependency(name)
        if normalized in RESERVED_DISTRIBUTIONS:
            raise ValueError(f"Reserved host distribution cannot be declared in package.requires: {name}")
        if normalized in seen:
            raise ValueError(f"Duplicate host dependency requirement: {name}")
        validate_specifier(spec, label="host dependency")
        seen.add(normalized)
        validated.append((name, spec))
    return tuple(sorted(validated))


def check_dependencies(requirements: object, available: Mapping[str, str] | None = None) -> None:
    """Validate [package.requires] declarations and check them against installed metadata."""
    entries = validate_dependency_declarations(requirements)
    lookup = (
        {normalize_dependency(name): version for name, version in available.items()}
        if available is not None
        else None
    )
    for name, spec in entries:
        normalized = normalize_dependency(name)
        installed = (
            lookup.get(normalized)
            if lookup is not None
            else installed_distribution_version(normalized)
        )
        if installed is None:
            raise ValueError(f"Unavailable or incompatible host dependency: {name} ({spec})")
        if not _matches_specifier(installed, spec, label="host dependency"):
            raise ValueError(
                f"Unavailable or incompatible host dependency: {name} {spec} (installed {installed})"
            )


def installed_host_version() -> str | None:
    return installed_distribution_version("omnibci")


def validate_engines(package: Mapping) -> dict[str, str]:
    """Statically validate [package.engines] without comparing against the local host version."""
    if "host_version" in package:
        raise ValueError("package.host_version is unsupported; declare constraints in [package.engines].omnibci")
    if "engines" not in package:
        return {}
    engines = package["engines"]
    if not isinstance(engines, Mapping) or set(engines) != {"omnibci"} or not isinstance(engines["omnibci"], str):
        raise ValueError("package.engines must contain only an omnibci version requirement")
    validate_specifier(engines["omnibci"], label="engines")
    return {"omnibci": engines["omnibci"]}


def check_host_compatibility(package: Mapping, host_version: str | None) -> None:
    engines = validate_engines(package)
    if not engines:
        return
    if host_version is None:
        raise ValueError("Host version is unavailable for package.engines.omnibci check")
    if not _matches_specifier(host_version, engines["omnibci"], label="engines"):
        raise ValueError(
            f"Package engines requirement {engines['omnibci']!r} does not match OmniBCI {host_version}"
        )


def check_engines(engines: Mapping[str, str], host_version: str | None) -> None:
    """Enforce declared [package.engines] constraints against *host_version* at execution time."""
    if not engines:
        return
    check_host_compatibility({"engines": dict(engines)}, host_version)
