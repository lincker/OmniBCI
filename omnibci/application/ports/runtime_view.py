"""Read-only runtime state view removing read-side circularity across services."""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from copy import deepcopy
from typing import Any, Protocol, cast

from omnibci.application.configuration.definitions import (
    PreparedModuleConfig,
    RuntimeSnapshot,
)
from omnibci.application.processing_source import binding_for


class RuntimeStateView(Protocol):
    """Read-only projection of Engine lifecycle and pinned runtime configuration."""

    @property
    def is_engine_ready(self) -> bool: ...

    @property
    def applied_config(self) -> PreparedModuleConfig | None: ...

    @property
    def applied_snapshot(self) -> RuntimeSnapshot | None: ...

    @property
    def generation(self) -> str | None: ...

    @property
    def admission(self) -> Any: ...

    def is_module_running(self, module: str) -> bool: ...

    def acquisition_binding(self) -> dict[str, Any] | None: ...

    def acquisition_owner_guard(
        self,
    ) -> AbstractContextManager[tuple[dict[str, Any] | None, str | None]]: ...


class EngineRuntimeView:
    """Narrow read-only adapter over NeuroEngineService (or compatible doubles)."""

    __slots__ = ("_engine",)

    def __init__(self, engine: Any) -> None:
        self._engine = engine

    @property
    def is_engine_ready(self) -> bool:
        return bool(getattr(self._engine, "is_engine_ready", False))

    @property
    def applied_config(self) -> PreparedModuleConfig | None:
        config = getattr(self._engine, "applied_config", None)
        if isinstance(config, PreparedModuleConfig):
            return config
        snapshot = getattr(self._engine, "applied_snapshot", None)
        if isinstance(snapshot, Mapping):
            return PreparedModuleConfig.from_snapshot(snapshot)
        return None

    @property
    def applied_snapshot(self) -> RuntimeSnapshot | None:
        config = getattr(self._engine, "applied_config", None)
        if isinstance(config, PreparedModuleConfig):
            return config.to_runtime_snapshot()
        snapshot = getattr(self._engine, "applied_snapshot", None)
        if isinstance(snapshot, Mapping):
            return cast(RuntimeSnapshot, deepcopy(dict(snapshot)))
        return None

    @property
    def generation(self) -> str | None:
        value = getattr(self._engine, "generation", None)
        return value if isinstance(value, str) else None

    @property
    def admission(self) -> Any:
        return getattr(self._engine, "admission", None)

    def is_module_running(self, module: str) -> bool:
        check = getattr(self._engine, "is_module_running", None)
        return bool(check(module)) if callable(check) else False

    def acquisition_binding(self) -> dict[str, Any] | None:
        """Resolve the running source binding, never a saved selection awaiting Apply."""
        config = getattr(self._engine, "applied_config", None)
        if isinstance(config, PreparedModuleConfig):
            return config.binding_for("acquisition.source")
        binding = binding_for(self.applied_snapshot, "acquisition.source")
        return deepcopy(binding) if binding is not None else None

    def acquisition_owner_guard(
        self,
    ) -> AbstractContextManager[tuple[dict[str, Any] | None, str | None]]:
        guard = getattr(self._engine, "acquisition_owner_guard", None)
        if callable(guard):
            return guard()
        return self._fallback_owner_guard()

    @contextmanager
    def _fallback_owner_guard(self) -> Iterator[tuple[dict[str, Any] | None, str | None]]:
        yield self.acquisition_binding(), self.generation
