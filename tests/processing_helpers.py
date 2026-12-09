"""Construct the real processing state machine with its input already attached."""

from omnibci.infrastructure.signal_processing.signal_processor import SignalProcessor
import numpy as np

from omnibci.domain.ports.acquisition import SourceChunk
from omnibci.domain.ports.algorithm import EpochBoundary
from omnibci.domain.signal import SignalChunk
from omnibci.domain.signal_info import ChannelDescriptor, SignalInfo


def make_chunk(samples, events=None, *, timestamp: int = 0, sequence_id: int = 0) -> SignalChunk:
    """Build a SignalChunk from 2D samples and optional 1D events (zeros when omitted)."""
    arr = np.asarray(samples)
    evt = np.zeros(arr.shape[1], dtype=np.int64) if events is None else np.asarray(events, dtype=np.int64)
    return SignalChunk(timestamp=timestamp, sequence_id=sequence_id, chunk=SourceChunk(samples=arr, events=evt))


def marker_boundaries(chunk: SourceChunk):
    """Test protocol: positive codes below 255 start; 255 ends."""
    events = chunk.events
    return tuple(EpochBoundary(offset=int(index), kind="end" if events[index] == 255 else "start",
                               event_id=None if events[index] == 255 else int(events[index]))
                 for index in np.flatnonzero((events > 0) & (events <= 255)))


def prepared_signal(sample_rate):
    return SignalInfo(sample_rate=sample_rate, channels=(
        ChannelDescriptor("C3", index=0, channel_id="c3", signal_type="eeg"),
        ChannelDescriptor("C4", index=1, channel_id="c4", signal_type="eeg"),
    ))


def make_processor(*args, **kwargs):
    processor = SignalProcessor(*args, **kwargs)
    processor._input_attached = True
    return processor
