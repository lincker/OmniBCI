"""Canonical public contracts for OmniBCI Plugin API v1.

Every role is constructed with a single positional context argument: processing
roles receive a ``ProcessingContext`` and all other roles receive a
``PluginContext``. Runtime capabilities arrive through role lifecycle methods;
host identities and services stay private.
"""
from typing import Final

from omnibci.domain.ports.acquisition import (
    SignalSource,
    SourceCheckpoint,
    SourceChunk,
    SourceObservation,
    TriggerEmitter,
    TriggerOutput,
)
from omnibci.domain.ports.algorithm import (
    Abstention,
    DecodeInfo,
    DecodeResult,
    Decoder,
    EpochBoundary,
    EpochDetector,
    Filter,
    FilterInfo,
    Prediction,
)
from omnibci.domain.ports.context import PluginContext, ProcessingContext
from omnibci.domain.ports.effector import ActionCommand, Effector
from omnibci.domain.ports.paradigm import FrameInfo, Paradigm, ParadigmCapabilities
from omnibci.domain.ports.renderer import Color, Rect, RenderSurface, TextureHandle
from omnibci.domain.signal_info import ChannelDescriptor, SignalInfo

API_VERSION: Final[str] = "1"

__all__ = [
    "API_VERSION",
    "Abstention",
    "ActionCommand",
    "ChannelDescriptor",
    "Color",
    "DecodeInfo",
    "DecodeResult",
    "Decoder",
    "Effector",
    "EpochBoundary",
    "EpochDetector",
    "Filter",
    "FilterInfo",
    "FrameInfo",
    "Paradigm",
    "ParadigmCapabilities",
    "PluginContext",
    "Prediction",
    "ProcessingContext",
    "Rect",
    "RenderSurface",
    "SignalInfo",
    "SignalSource",
    "SourceCheckpoint",
    "SourceChunk",
    "SourceObservation",
    "TextureHandle",
    "TriggerEmitter",
    "TriggerOutput",
]
