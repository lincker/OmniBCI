"""Event-driven, instance-scoped monotonic runtime state projection."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import asdict
import logging
from threading import Lock
from typing import Any, Callable

from omnibci.application.queries.acquisition_queries import GetAcquisitionStatusQuery
from omnibci.application.queries.engine_queries import GetEngineStatusQuery

logger = logging.getLogger(__name__)


class RuntimeStateProjection:
    """Compute and monotonically version the unified runtime state snapshot.

    Every snapshot is scoped to ``instance_id`` and assigned a strictly
    increasing ``revision`` (>= 1) that increments only when the projected
    state payload changes.  Any thread may call ``request_refresh()`` without
    blocking; rapid state-change bursts coalesce onto the bound asyncio loop
    without dropping trailing edges.
    """

    def __init__(
        self,
        *,
        instance_id: str,
        engine,
        acquisition,
        stimulation,
        actuation,
        runtime_configuration=None,
        signal_setup=None,
    ) -> None:
        self._instance_id = instance_id
        self._engine = engine
        self._acquisition = acquisition
        self._stimulation = stimulation
        self._actuation = actuation
        self._runtime_configuration = runtime_configuration
        self._signal_setup = signal_setup

        self._refresh_lock = Lock()
        self._signal_lock = Lock()
        self._revision = 0
        self._last_state: dict[str, Any] | None = None
        self._last_snapshot: dict[str, Any] | None = None

        self._loop: asyncio.AbstractEventLoop | None = None
        self._dirty_event: asyncio.Event | None = None
        self._pending_refresh = False

    @property
    def instance_id(self) -> str:
        return self._instance_id

    @property
    def revision(self) -> int:
        with self._refresh_lock:
            return self._revision

    def _collect_state(self) -> dict[str, Any]:
        engine_status = asdict(self._engine.handle_get_status(GetEngineStatusQuery()))
        engine_ready = bool(self._engine.is_engine_ready)
        acquisition_status = asdict(self._acquisition.handle_get_status(GetAcquisitionStatusQuery()))
        stimulation_status = self._stimulation.status(engine_ready)
        actuation_status = self._actuation.status(engine_ready)
        runtime_status = (
            self._runtime_configuration.status()
            if self._runtime_configuration is not None
            else None
        )
        signal_status = None
        if self._signal_setup is not None:
            try:
                signal_status = self._signal_setup.read()
            except Exception:
                logger.debug("Signal setup read failed during runtime projection", exc_info=True)
        return {
            "engine": engine_status,
            "acquisition": acquisition_status,
            "stimulation": stimulation_status,
            "actuation": actuation_status,
            "runtime": runtime_status,
            "signal": signal_status,
        }

    def refresh(self) -> tuple[dict[str, Any], bool]:
        """Recompute state and advance ``revision`` only if projected fields changed."""
        with self._refresh_lock:
            state = self._collect_state()
            if self._last_state is not None and state == self._last_state:
                assert self._last_snapshot is not None
                return deepcopy(self._last_snapshot), False
            self._revision += 1
            self._last_state = deepcopy(state)
            self._last_snapshot = {
                "instance_id": self._instance_id,
                "revision": self._revision,
                **deepcopy(state),
            }
            return deepcopy(self._last_snapshot), True

    def snapshot(self) -> dict[str, Any]:
        """Return the latest authoritative snapshot, refreshing synchronously."""
        snap, _ = self.refresh()
        return snap

    def bind_sources(self, *, admission=None, ipc_runtime=None, configuration=None) -> None:
        """Subscribe this projection to every participating service's state notifications."""
        for source in (
            self._engine,
            self._acquisition,
            self._stimulation,
            self._actuation,
            self._runtime_configuration,
            self._signal_setup,
            admission,
            ipc_runtime,
        ):
            add_listener = getattr(source, "add_state_listener", None)
            if callable(add_listener):
                add_listener(self.request_refresh)
        add_change = getattr(configuration, "add_change_listener", None)
        if callable(add_change):
            add_change(self.request_refresh)

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        with self._signal_lock:
            self._loop = loop
            self._dirty_event = asyncio.Event()
            if self._pending_refresh:
                self._dirty_event.set()

    def request_refresh(self, *_args, **_kwargs) -> None:
        """Signal the publisher loop from any thread without blocking."""
        with self._signal_lock:
            self._pending_refresh = True
            loop = self._loop
            event = self._dirty_event
        if loop is not None and event is not None:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass

    async def publish_loop(
        self,
        publish: Callable[[dict[str, Any]], Any],
        *,
        has_subscribers: Callable[[], bool] | None = None,
    ) -> None:
        """Event-driven publisher loop pushing snapshots whenever projected state changes."""
        loop = asyncio.get_running_loop()
        self.bind_loop(loop)
        last_published_revision = 0
        try:
            initial = await asyncio.to_thread(self.snapshot)
            last_published_revision = initial["revision"]
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Initial runtime state projection failed; waiting for updates")

        while True:
            with self._signal_lock:
                event = self._dirty_event
                assert event is not None
                if self._pending_refresh:
                    self._pending_refresh = False
                    event.set()
                else:
                    event.clear()
            await event.wait()
            with self._signal_lock:
                self._pending_refresh = False
                event.clear()
            try:
                current, changed = await asyncio.to_thread(self.refresh)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Runtime state projection refresh failed; retrying on next transition")
                continue
            if not changed and current["revision"] <= last_published_revision:
                continue
            if has_subscribers is not None and not has_subscribers():
                continue
            last_published_revision = current["revision"]
            result = publish(current)
            if asyncio.iscoroutine(result):
                await result
