"""Canonical public contracts for OmniBCI Plugin API v1.

Exposes the seven contribution role base classes and the six core domain value
types shared across plugin boundaries; host protocols and services stay private.
"""
from omnibci.domain.ports.acquisition import SignalSource, SourceChunk, TriggerEmitter
from omnibci.domain.ports.algorithm import (
    Abstention,
    Decoder,
    EpochBoundary,
    EpochDetector,
    Filter,
    Prediction,
)
from omnibci.domain.ports.effector import Effector
from omnibci.domain.ports.paradigm import Paradigm
from omnibci.domain.signal_info import ChannelDescriptor, SignalInfo

__all__ = [
    "Abstention",
    "ChannelDescriptor",
    "Decoder",
    "Effector",
    "EpochBoundary",
    "EpochDetector",
    "Filter",
    "Paradigm",
    "Prediction",
    "SignalInfo",
    "SignalSource",
    "SourceChunk",
    "TriggerEmitter",
]
