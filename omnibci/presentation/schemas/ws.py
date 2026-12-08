"""
WebSocket message schemas.

These Pydantic models define the JSON structure pushed to connected clients.
Every message has a top-level `event` discriminator so clients can route
messages without inspecting payload shape.
"""

from datetime import datetime
from typing import Literal, Optional, Union

from omnibci.domain.classification import MAX_SAFE_TARGET_ID
from omnibci.presentation.schemas.runtime_config import RuntimeSnapshotResponse
from pydantic import BaseModel, Field, JsonValue, StrictInt


class TrialCompletedMessage(BaseModel):
    """
    Sent when a BCI trial finishes and a Classification is available.

    Maps 1-to-1 to the domain TrialCompleted event; heavy signal data
    (the Epoch) is intentionally excluded — clients receive the result,
    not the raw EEG.
    """
    event: Literal["TrialCompleted"] = "TrialCompleted"
    generation: str
    trial_number: int
    processing_revision: Optional[str] = None
    acquisition_revision: Optional[str] = None
    target_id: StrictInt = Field(..., ge=0, le=MAX_SAFE_TARGET_ID, description="Index of the recognised stimulus target")
    event_id: StrictInt = Field(..., ge=1, le=MAX_SAFE_TARGET_ID, description="Trigger event that opened the epoch")
    confidence: Optional[float] = Field(
        None, ge=0.0, le=1.0,
        description="Decoder confidence in [0, 1]; None if unavailable"
    )
    forced: bool = Field(
        False,
        description="True when recognition was triggered by an end/reset event"
    )
    produced_at: datetime = Field(..., description="UTC timestamp of classification")


class StimulationAckMessage(BaseModel):
    """
    Acknowledgement of a stimulation command, originated by the stimulation
    process and relayed to clients: tells the operator whether a start/stop/trial
    command was actually carried out by the OpenGL renderer.
    """
    event: Literal["StimulationAck"] = "StimulationAck"
    command: str = Field(..., description="The acknowledged command, e.g. 'StartStimTrial'")
    trial_params: dict[str, JsonValue] | None = Field(None, description="Parameters of the acknowledged trial")
    status: Literal["ok", "error"] = Field(..., description="Outcome on the stimulation side")
    message: Optional[str] = Field(None, description="Human-readable detail (e.g. error reason)")


class PingMessage(BaseModel):
    """
    Server heartbeat (every ~15 s; see websockets/results.py).

    Carries no payload — its only job is liveness: the browser cannot observe
    protocol-level ping/pong, so clients use *any* message (including this one)
    to reset their staleness timer and force a reconnect when the feed goes
    silent.  Sending it also lets the server reap dead connections during idle
    periods instead of waiting for the next real broadcast.
    """
    event: Literal["Ping"] = "Ping"


class ActuationFaultMessage(BaseModel):
    """Session-scoped fault reported by the Actuation subsystem or link watchdog."""
    event: Literal["ActuationFault"] = "ActuationFault"
    code: str
    source: Optional[str] = None
    command_id: Optional[str] = None
    target_id: Optional[StrictInt] = Field(None, ge=0, le=MAX_SAFE_TARGET_ID)
    message: Optional[str] = None
    quarantined: bool = False
    session: Optional[str] = None
    received_at: datetime


class ActuationStateMessage(BaseModel):
    """Latest non-duplicate device state published by the Actuation subsystem."""
    event: Literal["ActuationState"] = "ActuationState"
    state: dict[str, JsonValue]
    session: Optional[str] = None
    received_at: datetime


class RuntimeStateChangedMessage(BaseModel):
    """Event-driven runtime state projection push ordered by (instance_id, revision)."""
    event: Literal["RuntimeStateChanged"] = "RuntimeStateChanged"
    data: RuntimeSnapshotResponse


# Union type for documentation / client code generation
WsMessage = Union[
    RuntimeStateChangedMessage,
    TrialCompletedMessage,
    StimulationAckMessage,
    ActuationFaultMessage,
    ActuationStateMessage,
    PingMessage,
]
