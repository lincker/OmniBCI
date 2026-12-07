"""Plugin-owned requirements for the final ordered decoder input channels."""
from collections.abc import Sequence
from dataclasses import dataclass
import math

from omnibci.domain.signal_info import ChannelDescriptor, record


def _names(value: object, field: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{field} must be an array of channel names")
    if any(not isinstance(name, str) or not name.strip() for name in value):
        raise ValueError(f"{field} must contain nonempty channel names")
    names = tuple(name.strip() for name in value)
    if len(set(names)) != len(names):
        raise ValueError(f"{field} must contain unique channel names")
    return names


@dataclass(frozen=True)
class DecoderChannelRequirements:
    description: str | None = None
    signal_type: str | None = None
    min_count: int = 1
    required_names: tuple[str, ...] = ()
    default_names: tuple[str, ...] = ()
    min_sample_rate: float | None = None

    def __post_init__(self) -> None:
        for field in ("description", "signal_type"):
            value = getattr(self, field)
            if value is not None:
                if not isinstance(value, str) or not value.strip():
                    raise ValueError(f"{field} must be a nonempty string when provided")
                object.__setattr__(self, field, value.strip())
        if type(self.min_count) is not int or self.min_count < 1:
            raise ValueError("min_count must be a positive integer")
        if self.min_sample_rate is not None:
            if isinstance(self.min_sample_rate, bool) or not isinstance(self.min_sample_rate, (int, float)):
                raise ValueError("min_sample_rate must be a positive finite number")
            try:
                rate = float(self.min_sample_rate)
            except OverflowError as exc:
                raise ValueError("min_sample_rate must be a positive finite number") from exc
            if not math.isfinite(rate) or rate <= 0:
                raise ValueError("min_sample_rate must be a positive finite number")
            object.__setattr__(self, "min_sample_rate", rate)
        for field in ("required_names", "default_names"):
            object.__setattr__(self, field, _names(getattr(self, field), field))
        if self.default_names:
            if len(self.default_names) < self.min_count:
                raise ValueError("default_names must satisfy min_count")
            if not set(self.required_names).issubset(self.default_names):
                raise ValueError("default_names must include every required_names channel")

    @classmethod
    def from_dict(cls, value: dict) -> "DecoderChannelRequirements":
        return cls(**record(value, "channel_requirements", set(cls.__dataclass_fields__)))

    def validate_channels(self, channels: Sequence[ChannelDescriptor]) -> None:
        """Validate mapped outputs; the acquisition trigger row is not an output."""
        if len(channels) < self.min_count:
            raise ValueError(
                f"Decoder requires at least {self.min_count} input channels; got {len(channels)}"
            )
        if self.signal_type is not None:
            mismatched = [channel.name for channel in channels if channel.signal_type != self.signal_type]
            if mismatched:
                raise ValueError(
                    f"Decoder requires {self.signal_type} input channels; incompatible channels: "
                    + ", ".join(mismatched)
                )
        names = {channel.name for channel in channels}
        missing = [name for name in self.required_names if name not in names]
        if missing:
            raise ValueError("Decoder input is missing required channels: " + ", ".join(missing))

    def validate_sample_rate(self, sample_rate: int | float) -> None:
        """Validate the mapped source sample rate against min_sample_rate when declared."""
        if self.min_sample_rate is None:
            return
        if isinstance(sample_rate, bool) or not isinstance(sample_rate, (int, float)):
            raise ValueError("sample_rate must be a positive finite number")
        try:
            rate = float(sample_rate)
        except OverflowError as exc:
            raise ValueError("sample_rate must be a positive finite number") from exc
        if not math.isfinite(rate) or rate <= 0:
            raise ValueError("sample_rate must be a positive finite number")
        if rate < self.min_sample_rate:
            raise ValueError(
                f"Decoder requires a sample rate of at least {self.min_sample_rate:g} Hz; got {rate:g} Hz"
            )
