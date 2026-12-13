"""Immutable information about normalized signals, including their channels."""
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
import hashlib
import json
from math import isfinite
from numbers import Real


MAX_SAFE_INT = 2**53 - 1


def fingerprint(value: dict) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def integer(value: object, name: str, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


def safe_integer(value: object, name: str, minimum: int = 0) -> int:
    parsed = integer(value, name, minimum)
    if parsed > MAX_SAFE_INT:
        raise ValueError(f"{name} must be <= {MAX_SAFE_INT}")
    return parsed


def positive_finite_float(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"{name} must be a positive finite number")
    try:
        numeric = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} must be a positive finite number") from exc
    if not isfinite(numeric) or numeric <= 0:
        raise ValueError(f"{name} must be a positive finite number")
    return numeric


def name(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a nonempty string")
    return value


def record(value: object, field: str, allowed: set[str]) -> dict:
    if not isinstance(value, Mapping):
        raise ValueError(f"{field} must be an object")
    unknown = set(value) - allowed
    if unknown:
        raise ValueError(f"Unknown {field} fields: {', '.join(sorted(map(str, unknown)))}")
    return dict(value)


def sequence(value: object, field: str) -> tuple:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{field} must be an array")
    return tuple(value)


@dataclass(frozen=True, slots=True)
class ChannelDescriptor:
    name: str
    signal_type: str = "eeg"
    unit: str | None = "uV"
    index: int | None = field(default=None, kw_only=True)
    channel_id: str | None = field(default=None, kw_only=True)
    name_provenance: str | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if self.index is not None:
            integer(self.index, "channel index")
        name(self.name, "channel name")
        name(self.signal_type, "signal_type")
        object.__setattr__(self, "signal_type", self.signal_type.strip().lower())
        if self.channel_id is not None:
            name(self.channel_id, "channel_id")
        if self.unit is not None:
            name(self.unit, "unit")
            if self.unit in ("\u00b5V", "\u03bcV"):
                object.__setattr__(self, "unit", "uV")
        if self.name_provenance not in (None, "generated"):
            raise ValueError("name_provenance must be generated or absent")

    def to_dict(self) -> dict:
        if self.index is None or self.channel_id is None:
            raise ValueError("ChannelDescriptor must belong to a SignalInfo before serialization")
        result = {"channel_id": self.channel_id, "index": self.index,
                  "name": self.name, "signal_type": self.signal_type}
        for field_name in ("unit", "name_provenance"):
            value = getattr(self, field_name)
            if value is not None:
                result[field_name] = value
        return result

    @classmethod
    def from_dict(cls, value: dict) -> "ChannelDescriptor":
        data = record(value, "channel", set(cls.__dataclass_fields__))
        if not {"index", "name", "channel_id"} <= data.keys():
            raise ValueError("channel requires index, name, and channel_id")
        integer(data["index"], "channel index")
        name(data["channel_id"], "channel_id")
        data.setdefault("signal_type", "unknown")
        data.setdefault("unit", None)
        return cls(**data)


@dataclass(frozen=True, slots=True)
class SignalInfo:
    sample_rate: float
    channels: tuple[ChannelDescriptor, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "sample_rate", positive_finite_float(self.sample_rate, "sample_rate"))
        raw_channels = sequence(self.channels, "channels")
        if not raw_channels or any(not isinstance(c, ChannelDescriptor) for c in raw_channels):
            raise ValueError("channels must contain at least one ChannelDescriptor")
        name_counts = Counter(c.name for c in raw_channels)
        channels = tuple(
            replace(
                c,
                index=idx if c.index is None else c.index,
                channel_id=(
                    c.channel_id
                    if c.channel_id is not None
                    else (
                        c.name
                        if c.name_provenance != "generated" and name_counts[c.name] == 1
                        else f"channel-{idx}"
                    )
                ),
            )
            if c.index is None or c.channel_id is None
            else c
            for idx, c in enumerate(raw_channels)
        )
        if [c.index for c in channels] != list(range(len(channels))):
            raise ValueError("Acquisition channel indices must be ordered and contiguous from zero")
        if len({c.channel_id for c in channels}) != len(channels):
            raise ValueError("Acquisition channel IDs must be unique")
        object.__setattr__(self, "channels", channels)

    @property
    def signal_channel_count(self) -> int:
        return len(self.channels)

    def to_dict(self) -> dict:
        return {"sample_rate": self.sample_rate,
                "channels": [channel.to_dict() for channel in self.channels]}

    @classmethod
    def from_dict(cls, value: dict) -> "SignalInfo":
        data = record(value, "signal info", {"sample_rate", "channels"})
        if set(data) != {"sample_rate", "channels"}:
            raise ValueError("signal info requires sample_rate and channels")
        return cls(sample_rate=data["sample_rate"], channels=tuple(
            ChannelDescriptor.from_dict(c) for c in sequence(data["channels"], "channels")))


def has_stable_channel_id(
    channel: ChannelDescriptor,
    channels: tuple[ChannelDescriptor, ...],
) -> bool:
    """Return True when channel_id identifies an electrode rather than a row placeholder."""
    if channel.channel_id != f"channel-{channel.index}":
        return True
    return (
        channel.name_provenance != "generated"
        and sum(item.name == channel.name for item in channels) == 1
    )
