"""
ProcessingPipeline — Filter* → Decoder.
"""

from typing import List, Optional, Sequence

import numpy as np

from omnibci.domain.ports.algorithm import DecodeInfo, DecodeResult, Decoder, Filter, FilterInfo
from omnibci.infrastructure.signal_processing.arrays import matrix, readonly


class ProcessingPipeline:
    """Ordered filters followed by a terminal decoder."""

    def __init__(
        self,
        decoder: Decoder,
        filters: Optional[Sequence[Filter]] = None,
    ) -> None:
        self.decoder = decoder
        self.filters: List[Filter] = list(filters or [])

    def run(
        self,
        epoch_data: np.ndarray,
        *,
        pre_trigger_data: Optional[np.ndarray] = None,
        is_final: bool = False,
    ) -> DecodeResult:
        """Transform a whole window with FilterInfo and decode with DecodeInfo."""
        decode_info = DecodeInfo(is_final=is_final)
        data = matrix(epoch_data, "Epoch window")
        reference = (
            matrix(pre_trigger_data, "pre_trigger_data", channels=data.shape[0])
            if pre_trigger_data is not None
            else readonly(np.empty((data.shape[0], 0), dtype=data.dtype))
        )
        if data.shape[1] == 0:
            return None
        shape = data.shape
        filter_info = FilterInfo(pre_trigger_data=reference)
        for index, stage in enumerate(self.filters):
            label = f"Filter {index} ({type(stage).__module__}.{type(stage).__qualname__})"
            try:
                data = matrix(stage.apply(data, filter_info), label, shape=shape)
            except Exception as exc:
                exc.add_note(label)
                raise
        return self.decoder.decode(data, decode_info)
