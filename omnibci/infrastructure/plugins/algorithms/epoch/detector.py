#!/usr/bin/env python
# -*- coding: utf-8 -*-
# @Author   : lincker <haolin.d.wu@gmail.com>
# @Date     : 2026-01-15 13:59
import numpy as np

from omnibci.sdk import EpochBoundary, EpochDetector, ProcessingContext, SourceChunk


class DefaultEpochDetector(EpochDetector):
    def __init__(self, context: ProcessingContext) -> None:
        super().__init__(context)

    def detect(self, chunk: SourceChunk) -> tuple[EpochBoundary, ...]:
        events = chunk.events
        positions = np.nonzero(events)[0]
        if not positions.size:
            return ()
        return tuple(EpochBoundary(offset=int(index), kind="start", event_id=int(events[index]))
                     for index in positions)
