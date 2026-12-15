from datetime import datetime
from typing import Optional
from pydantic import BaseModel, Field, JsonValue, StrictInt, computed_field

from omnibci.domain.classification import MAX_SAFE_TARGET_ID


class ActuationFaultResponse(BaseModel):
    """Latest session-scoped fault reported by or for the Actuation subsystem."""
    code: str
    source: Optional[str] = None
    command_id: Optional[str] = None
    target_id: Optional[StrictInt] = Field(None, ge=0, le=MAX_SAFE_TARGET_ID)
    message: Optional[str] = None
    quarantined: bool = False
    session: Optional[str] = None
    received_at: datetime


class ActuationStatusResponse(BaseModel):
    """Live status of the Actuation subsystem."""
    active: bool
    process_alive: bool
    connected: bool
    engine_linked: bool
    effector: Optional[str] = None
    last_fault: Optional[ActuationFaultResponse] = None
    last_state: Optional[dict[str, JsonValue]] = None

    @computed_field(json_schema_extra={"deprecated": True})  # type: ignore[prop-decorator]
    @property
    def engine_connected(self) -> bool:
        """Legacy name for the controller's IPC connection."""
        return self.connected
