"""Source metadata observation, caching, and descriptor formatting for Acquisition."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
from typing import Any, Literal, Protocol, cast

from omnibci.application.source_metadata import source_descriptor
from omnibci.domain.ports.acquisition import SourceObservation
from omnibci.domain.signal_info import SignalInfo

logger = logging.getLogger(__name__)

AcquisitionProvenance = Literal[
    "device-reported",
    "file-reported",
    "protocol-defined",
    "user-declared",
]


class ObservableSource(Protocol):
    """Minimal source contract required to inspect metadata and layout."""

    @property
    def trigger_mode(self) -> str: ...

    async def observe(self) -> Any: ...

    def native_metadata(self) -> str: ...


class AcquisitionCommandRejected(RuntimeError):
    """A control command was valid but could not be applied in current state."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


class MetadataInspector:
    """Owns source observation lookup, caching, error capture, and descriptor formatting."""

    OBSERVE_TIMEOUT_S = 3.0

    def __init__(
        self,
        data_source_provider: Callable[[], ObservableSource],
        *,
        source_id_provider: Callable[[], str],
        provenance_provider: Callable[[], AcquisitionProvenance],
        connection_id_provider: Callable[[], str | None],
    ) -> None:
        self._data_source = data_source_provider
        self._source_id = source_id_provider
        self._provenance = provenance_provider
        self._connection_id = connection_id_provider
        self.observation: SourceObservation | None = None

    def clear(self) -> None:
        self.observation = None

    def signal_info(self) -> SignalInfo | None:
        return self.observation.signal_info if self.observation is not None else None

    def response(self) -> dict:
        observation = self.observation
        if observation is None:
            raise RuntimeError("No source observation is available")
        source_id = self._source_id()
        connection_id = self._connection_id()
        descriptor = source_descriptor(
            observation, source_id=source_id, connection_id=cast(str, connection_id),
        )
        return {
            "source_id": source_id,
            "connection_id": connection_id,
            "metadata": observation.native_text,
            "descriptor": descriptor,
            "descriptor_error": observation.layout_error,
        }

    def descriptor(self) -> dict | None:
        if self.observation is None:
            return None
        return self.response()["descriptor"]

    async def inspect(
        self,
        *,
        connected: bool,
        streaming: bool,
        fetch_active: bool,
        refresh: bool = False,
        on_refresh_complete: Callable[[], None] | None = None,
    ) -> dict:
        if not connected or self._connection_id() is None:
            raise AcquisitionCommandRejected(
                "DATA_SOURCE_NOT_CONNECTED", "Connect the source before reading metadata",
            )
        if streaming or fetch_active:
            if self.observation is not None and not refresh:
                return self.response()
            raise AcquisitionCommandRejected(
                "METADATA_REQUIRES_STOP", "Stop the stream before reading source metadata",
            )
        if self.observation is None or refresh:
            self.clear()
            try:
                signal_info = None
                layout_error = None
                try:
                    observed = await asyncio.wait_for(
                        self._data_source().observe(), timeout=self.OBSERVE_TIMEOUT_S,
                    )
                except TimeoutError as exc:
                    raise AcquisitionCommandRejected(
                        "SOURCE_METADATA_TIMEOUT", "Source metadata request timed out",
                    ) from exc
                except (ValueError, NotImplementedError) as exc:
                    layout_error = str(exc).strip()[:4096] or "Invalid source layout"
                else:
                    if not isinstance(observed, SignalInfo):
                        raise ValueError("Source observe() must return a SignalInfo")
                    signal_info = observed
                try:
                    native_text = self._data_source().native_metadata()
                except Exception:
                    logger.warning(
                        "Failed to read optional diagnostic text from source %s",
                        self._source_id(),
                        exc_info=True,
                    )
                    native_text = ""
                self.observation = SourceObservation(
                    native_text=native_text,
                    signal_info=signal_info,
                    native_event=self._data_source().trigger_mode,
                    provenance=self._provenance(),
                    layout_error=layout_error,
                )
            finally:
                if on_refresh_complete is not None:
                    on_refresh_complete()
        return self.response()
