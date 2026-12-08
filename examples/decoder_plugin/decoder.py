"""Executable plugin tutorial; the sign of an EEG mean is not a BCI classifier."""
from __future__ import annotations

import math

import numpy as np
from numpy.typing import NDArray

from omnibci.sdk import DecodeInfo, DecodeResult, Decoder, Prediction, ProcessingContext, SignalInfo


class OzPolarityDemo(Decoder):
    """Stateless whole-window demonstration of named, mapped channel input."""

    def __init__(self, context: ProcessingContext) -> None:
        parameters = context.parameters
        input_signal = context.input_signal
        if not isinstance(input_signal, SignalInfo):
            raise ValueError("Oz Polarity Demo requires prepared input metadata")
        # These names describe matrix rows after channel selection and ordering.
        names = [channel.name for channel in input_signal.channels]
        if "Oz" not in names:
            raise ValueError("Oz Polarity Demo requires an Oz input channel")
        self.oz_index = names.index("Oz")
        duration = parameters["window_duration"]
        if isinstance(duration, bool) or not isinstance(duration, (int, float)):
            raise ValueError("Oz Polarity Demo requires a numeric window_duration")
        self.sample_count = max(2, math.ceil(duration * input_signal.sample_rate))

    def setup(self) -> None:
        pass

    def begin_epoch(self) -> None:
        pass

    def teardown(self) -> None:
        pass

    def should_decode(self, window: NDArray) -> bool:
        # The host checks the accumulated post-trigger window before epoch filters.
        return window.shape[1] >= self.sample_count

    def decode(self, window: NDArray, info: DecodeInfo) -> DecodeResult:
        # window is filtered post-trigger data accumulated so far, not necessarily
        # a complete trial. A closing boundary sets info.is_final=True and bypasses
        # the readiness gate. Never modify the borrowed window in place.
        if not self.should_decode(window):
            return None
        mean = float(np.mean(window[self.oz_index, :self.sample_count]))
        if not math.isfinite(mean):
            return None
        # A Prediction ends collection of the current epoch.
        return Prediction(target_id=1 if mean >= 0 else 2)
