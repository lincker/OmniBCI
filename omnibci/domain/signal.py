#!/usr/bin/env python
# -*- coding: utf-8 -*-
# @Author   : lincker <haolin.d.wu@gmail.com>
# @Date     : 2025-04-18 10:41
"""
SignalChunk — domain value object.

A host-stamped slice of acquired signal carrying a validated ``SourceChunk``
(``samples`` of shape ``(C, N)`` and ``events`` of shape ``(N,)``).

Unlike Epoch, the payload arrays are NOT copied: chunks flow on the acquisition
hot path (one per read), so a per-chunk copy would tax throughput for no
benefit. ``frozen=True`` protects the field bindings only; the producer hands
over ownership of ``chunk`` and must not mutate its arrays after construction.
"""
from dataclasses import dataclass

from numpy import typing as npt

from omnibci.domain.ports.acquisition import SourceChunk
from omnibci.domain.signal_info import integer


@dataclass(frozen=True, slots=True)
class SignalChunk:
    """One host-stamped acquired chunk wrapping a validated SourceChunk.

    Attributes:
        timestamp:   Producer-side acquisition timestamp in integer Unix
                     nanoseconds (the built-in worker stamps ``time.time_ns()``).
        sequence_id: Monotonic chunk counter within one acquisition run.
        chunk:       Validated SourceChunk carrying signal samples and events.
    """
    timestamp: int
    sequence_id: int
    chunk: SourceChunk

    def __post_init__(self) -> None:
        integer(self.timestamp, "timestamp")
        integer(self.sequence_id, "sequence_id")
        if not isinstance(self.chunk, SourceChunk):
            raise TypeError("SignalChunk.chunk must be a SourceChunk")

    @property
    def samples(self) -> npt.NDArray:
        """Signal matrix with shape (channels, samples)."""
        return self.chunk.samples

    @property
    def events(self) -> npt.NDArray:
        """Event vector with shape (samples,)."""
        return self.chunk.events

    @property
    def data(self) -> npt.NDArray:
        """Alias for signal rows without events."""
        return self.chunk.samples

    @property
    def triggers(self) -> npt.NDArray:
        """Alias for the event vector."""
        return self.chunk.events
