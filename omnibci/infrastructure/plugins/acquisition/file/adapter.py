#!/usr/bin/env python
# -*- coding: utf-8 -*-
# @Author   : lincker
# @Date     : 2025-04-13 02:04
import logging
from math import isfinite

import mne
import numpy as np

from omnibci.sdk import ChannelDescriptor, SignalInfo

logger = logging.getLogger(__name__)


class CNTReaderAdapter:
    """CNT file reader."""

    def __init__(self, file_path):
        self.file_path = file_path
        self.file = mne.io.read_raw_cnt(input_fname=self.file_path, data_format='auto', preload=True, date_format='mm/dd/yy')
        self._metadata = (f"{self.file.info}\n\nChannel labels: {', '.join(self.file.ch_names)}"
                          f"\n\n{self.file.annotations}")
        # Match the existing raw['data'] selection, including its bad-row exclusion.
        self.file.pick("data", exclude="bads")
        self._set_event()

    def _set_event(self):
        self.data = self.file['data'][0]
        events, _ = mne.events_from_annotations(self.file)
        event_channel_length = self.data.shape[1]
        event_channel = np.zeros(event_channel_length)
        for position, _, value in events:
            event_channel[position] = value
            logger.debug("CNTReaderAdapter: set event position=%s value=%s", position, value)
        self.data = np.vstack((self.data, event_channel))

    def get_metadata(self) -> str:
        """Return file information captured before selecting output channels."""
        return self._metadata

    def describe_output(self) -> SignalInfo:
        sample_rate = self.file.info["sfreq"]
        if (
            isinstance(sample_rate, bool)
            or not isinstance(sample_rate, (int, float))
            or not isfinite(sample_rate)
            or sample_rate <= 0
            or int(sample_rate) != sample_rate
        ):
            raise ValueError("Source metadata requires a positive integer sample rate")
        labels = self.file.ch_names
        types = self.file.get_channel_types()
        chs = self.file.info["chs"]
        if not labels:
            raise ValueError("Source metadata requires a positive integer signal channel count")
        channels = tuple(
            ChannelDescriptor(
                index=idx,
                name=f"CH{idx + 1}" if not isinstance(label, str) or not label.strip() else label,
                channel_id=f"channel-{idx}",
                name_provenance="generated" if not isinstance(label, str) or not label.strip() else None,
                signal_type=ch_type,
                unit="V" if ch_info["unit"] == 107 else None,
            )
            for idx, (label, ch_type, ch_info) in enumerate(zip(labels, types, chs, strict=True))
        )
        return SignalInfo(sample_rate=int(sample_rate), channels=channels)

    async def read_chunk(self, start: int, end: int):
        # FileReader recognizes None as EOF; NumPy would return an empty slice.
        if start >= self.data.shape[1]:
            return None
        chunk = self.data[:, start:end]
        if chunk.shape[1] == 0:
            return None
        return chunk

    async def close(self):
        self.file.close()
