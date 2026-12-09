"""Executable plugin tutorial; the sign of an EEG mean is not a BCI classifier."""
from __future__ import annotations

from collections.abc import Mapping
import math
from pathlib import Path

import numpy as np
from numpy.typing import NDArray

from omnibci.sdk import Decoder, Prediction, SignalInfo


class OzPolarityDemo(Decoder):
    """Stateless whole-window demonstration of named, mapped channel input."""

    def __init__(
        self,
        *,
        input_signal: SignalInfo,
        parameters: Mapping[str, object],
        resource_root: Path = Path("."),
    ) -> None:
        super().__init__(input_signal=input_signal, parameters=parameters, resource_root=resource_root)
        # These names describe matrix rows after channel selection and ordering.
        names = [channel.name for channel in input_signal.channels]
        if "Oz" not in names:
            raise ValueError("Oz Polarity Demo requires an Oz input channel")
        self.oz_index = names.index("Oz")
        duration = parameters["window_duration"]
        if isinstance(duration, bool) or not isinstance(duration, (int, float)):
            raise ValueError("Oz Polarity Demo requires a numeric window_duration")
        self.sample_count = max(2, math.ceil(duration * input_signal.sample_rate))

    def should_decode(self, window: NDArray) -> bool:
        # The host checks the accumulated post-trigger window before epoch filters.
        return window.shape[1] >= self.sample_count

    def decode(self, window: NDArray, is_final: bool = False) -> Prediction | None:
        # window is filtered post-trigger data accumulated so far, not necessarily
        # a complete trial. A closing boundary sets is_final=True and bypasses
        # the readiness gate. Never modify the borrowed window in place.
        if not self.should_decode(window):
            return None
        mean = float(np.mean(window[self.oz_index, :self.sample_count]))
        if not math.isfinite(mean):
            return None
        # A Prediction ends collection of the current epoch.
        return Prediction(target_id=1 if mean >= 0 else 2)
