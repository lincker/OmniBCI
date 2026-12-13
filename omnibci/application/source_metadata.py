"""Host metadata projection; plugin signal layouts contain no connection identity."""
from copy import deepcopy
from typing import Literal, TypeIs

from omnibci.domain.ports.acquisition import SourceObservation
from omnibci.domain.signal_info import SignalInfo, fingerprint, integer, name, record

_AcquisitionProvenance = Literal["device-reported", "file-reported", "protocol-defined", "user-declared"]


def _is_provenance(value: object) -> TypeIs[_AcquisitionProvenance]:
    return value in ("device-reported", "file-reported", "protocol-defined", "user-declared")


def source_descriptor(observation: SourceObservation, *, source_id: str, connection_id: str) -> dict | None:
    info = observation.signal_info
    if info is None:
        return None
    signal_count = info.signal_channel_count
    return {**info.to_dict(), "source_id": source_id, "connection_id": connection_id,
            "native_event": observation.native_event, "provenance": observation.provenance,
            "trigger_row_index": signal_count, "signal_channel_count": signal_count,
            "output_row_count": signal_count + 1}


def descriptor_layout(value: dict) -> SignalInfo:
    data = record(value, "source descriptor", {
        "source_id", "connection_id", "native_event", "provenance", "sample_rate", "channels",
        "trigger_row_index", "signal_channel_count", "output_row_count",
    })
    name(data.get("source_id"), "source_id")
    name(data.get("connection_id"), "connection_id")
    info = SignalInfo.from_dict({key: data.get(key) for key in ("sample_rate", "channels")})
    native_event = name(data.get("native_event"), "native_event")
    provenance = data.get("provenance")
    if not _is_provenance(provenance):
        raise ValueError("Invalid acquisition provenance")
    SourceObservation(native_text="", signal_info=info,
                      native_event=native_event, provenance=provenance)
    expected = {
        "trigger_row_index": info.signal_channel_count,
        "signal_channel_count": info.signal_channel_count,
        "output_row_count": info.signal_channel_count + 1,
    }
    for field, count in expected.items():
        integer(data.get(field), field, 1)
        if data[field] != count:
            raise ValueError(f"{field} does not match acquisition channels")
    return info


def source_fingerprint(descriptor: dict) -> str:
    info = descriptor_layout(descriptor)
    signal_count = info.signal_channel_count
    canonical = {
        **info.to_dict(),
        "source_id": descriptor["source_id"],
        "native_event": descriptor["native_event"],
        "provenance": descriptor["provenance"],
        "trigger_row_index": signal_count,
        "signal_channel_count": signal_count,
        "output_row_count": signal_count + 1,
    }
    return fingerprint(canonical)


def metadata_receipt(value: dict) -> dict:
    """Validate and detach one source inspection result at the application boundary."""
    if (not isinstance(value, dict) or set(value) != {
            "source_id", "connection_id", "metadata", "descriptor", "descriptor_error"}
            or not isinstance(value["source_id"], str) or not value["source_id"]
            or not isinstance(value["connection_id"], str) or not value["connection_id"]
            or not isinstance(value["metadata"], str)
            or value["descriptor_error"] is not None and not isinstance(value["descriptor_error"], str)):
        raise ValueError("Source returned invalid acquisition metadata")
    if value["descriptor"] is not None:
        try:
            descriptor_layout(value["descriptor"])
        except (TypeError, ValueError) as exc:
            raise ValueError("Source returned invalid acquisition descriptor") from exc
        if any(value["descriptor"][key] != value[key] for key in ("source_id", "connection_id")):
            raise ValueError("Acquisition descriptor belongs to a different source connection")
    return deepcopy(value)
