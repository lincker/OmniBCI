"""Describe the adapter's normalized output independently of raw source fields."""
from omnibci.domain.signal_info import ChannelDescriptor, SignalInfo, positive_finite_float


def signal_info(
    *,
    sample_rate: int | float,
    signal_channel_count: int,
    channel_labels: list[str | None] | tuple[str | None, ...] | None = None,
    channel_types: list[str] | tuple[str, ...] | None = None,
    channel_units: list[str | None] | tuple[str | None, ...] | None = None,
    channel_ids: list[str] | tuple[str, ...] | None = None,
) -> SignalInfo:
    """Describe adapter signal channels with a positive finite sample rate."""
    normalized_rate = positive_finite_float(sample_rate, "sample_rate")
    if type(signal_channel_count) is not int or signal_channel_count < 1:
        raise ValueError("Source metadata requires a positive integer signal channel count")
    names = channel_labels or []
    if not isinstance(names, (list, tuple)):
        raise ValueError("Source channel labels must be a sequence")
    if names and len(names) != signal_channel_count:
        raise ValueError(f"Source channel labels must describe exactly {signal_channel_count} signal rows")
    types = channel_types or ["unknown"] * signal_channel_count
    units = channel_units or [None] * signal_channel_count
    if channel_ids is None:
        channel_ids = [f"channel-{index}" for index in range(signal_channel_count)]
    if any(not isinstance(values, (list, tuple)) or len(values) != signal_channel_count
           for values in (types, units, channel_ids)):
        raise ValueError("Source channel types, units and IDs must match the signal row count")
    if any(not isinstance(value, str) or not value.strip() for value in channel_ids):
        raise ValueError("Source channel IDs must be nonempty strings")
    channels = []
    for index in range(signal_channel_count):
        name = names[index] if names else None
        generated = name is None or isinstance(name, str) and not name.strip()
        channels.append(ChannelDescriptor(
            index=index, name=f"CH{index + 1}" if generated else name,
            channel_id=channel_ids[index],
            name_provenance="generated" if generated else None,
            signal_type=types[index], unit=units[index],
        ))
    return SignalInfo(
        sample_rate=normalized_rate, channels=tuple(channels),
    )
