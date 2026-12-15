"""
WebSocket endpoint: /api/v1/ws/results

Data chain:
  SignalProcessor
    → TrialCompleted domain event
    → EventBus (EventType.TrialCompleted, payload=TrialOutcome)
    → ResultsBroadcaster.on_trial_completed()
    → JSON fan-out to WebSocket clients
"""

import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import logging
from typing import Set

from fastapi import WebSocket, WebSocketDisconnect

from omnibci.shared.events import Event, EventType
from omnibci.application.events import TrialOutcome
from omnibci.domain.classification import MAX_SAFE_TARGET_ID
from omnibci.presentation.schemas.ws import (
    ActuationFaultMessage,
    ActuationStateMessage,
    PingMessage,
    RuntimeStateChangedMessage,
    StimulationAckMessage,
    TrialCompletedMessage,
)

# The unified outbound mapping (event_to_wire) is the field source; the pydantic
# ws schemas remain the canonical contract and validate each message.
_WIRE_MODELS = {
    "TrialCompleted": TrialCompletedMessage,
    "StimulationAck": StimulationAckMessage,
    "ActuationFault": ActuationFaultMessage,
    "ActuationState": ActuationStateMessage,
}

logger = logging.getLogger(__name__)

# Application-level heartbeat period.  Chosen slightly below uvicorn's
# protocol-level ping interval (20 s) so idle dead connections are reaped at
# least as fast; clients tolerate 3 missed periods before forcing a reconnect.
HEARTBEAT_INTERVAL_S = 15.0


def event_to_wire(event: Event) -> dict | None:
    """
    Map an application result event to its WebSocket message.

    The top-level ``event`` key is the discriminator clients route on (matches
    ``presentation/schemas/ws.py``).  Returns None for events with no outbound
    representation.
    """
    etype = event.type
    data = event.data

    if etype == EventType.TrialCompleted:
        if not isinstance(data, TrialOutcome):
            logger.error("event_to_wire: TrialCompleted payload is %s, not TrialOutcome",
                         type(data).__name__)
            return None
        return {"event": "TrialCompleted", **data.to_dict()}

    if etype == EventType.StimulationAck:
        # Payload arrives from the stimulation process as a JSON dict over the
        # socket (see make_stimulation_ack); tolerate missing keys.
        d = data if isinstance(data, dict) else {}
        return {
            "event": "StimulationAck",
            "command": str(d.get("command", "")),
            "trial_params": deepcopy(d.get("trial_params")),
            "status": d.get("status", "ok"),
            "message": d.get("message"),
        }

    if etype == EventType.ActuationFault:
        if not isinstance(data, dict):
            return None
        target_id = data.get("target_id")
        return {
            "event": "ActuationFault",
            "code": str(data.get("code") or "UNKNOWN"),
            "source": data.get("source") if isinstance(data.get("source"), str) else None,
            "command_id": data.get("command_id") if isinstance(data.get("command_id"), str) else None,
            "target_id": target_id if type(target_id) is int and 0 <= target_id <= MAX_SAFE_TARGET_ID else None,
            "message": data.get("message") if isinstance(data.get("message"), str) else None,
            "quarantined": bool(data.get("quarantined", False)),
            "session": data.get("session") if isinstance(data.get("session"), str) else None,
            "received_at": data.get("received_at") or datetime.now(timezone.utc),
        }

    if etype == EventType.ActuationState:
        if not isinstance(data, dict):
            return None
        state = data.get("state") if isinstance(data.get("state"), dict) else {
            key: value for key, value in data.items() if key not in {"peer", "channel_id", "session", "received_at"}
        }
        return {
            "event": "ActuationState",
            "state": deepcopy(state),
            "session": data.get("session") if isinstance(data.get("session"), str) else None,
            "received_at": data.get("received_at") or datetime.now(timezone.utc),
        }

    return None


class ResultsBroadcaster:
    """
    Bridges the synchronous EventBus (NeuroEngine thread) and async
    WebSocket clients (uvicorn asyncio loop).
    """

    def __init__(self) -> None:
        self._clients: Set[WebSocket] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._hb_task: asyncio.Task | None = None

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    # ------------------------------------------------------------------
    # Heartbeat
    # ------------------------------------------------------------------

    def start_heartbeat(self, interval_s: float = HEARTBEAT_INTERVAL_S) -> None:
        """Start the periodic Ping task (call from the running loop)."""
        if self._loop is None:
            raise RuntimeError("set_loop() must be called before start_heartbeat()")
        if self._hb_task is None or self._hb_task.done():
            self._hb_task = self._loop.create_task(self._heartbeat_loop(interval_s))
            logger.info("WS heartbeat started (every %.0fs)", interval_s)

    def stop_heartbeat(self) -> None:
        if self._hb_task is not None:
            self._hb_task.cancel()
            self._hb_task = None

    async def _heartbeat_loop(self, interval_s: float) -> None:
        ping = PingMessage().model_dump_json()
        while True:
            await asyncio.sleep(interval_s)
            if self._clients:
                # _broadcast reaps connections whose send fails — so during
                # idle periods dead sockets live at most one interval.
                await self._broadcast(ping)

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self._clients.add(ws)
        logger.info("WS client connected (%d total)", len(self._clients))

    def disconnect(self, ws: WebSocket) -> None:
        self._clients.discard(ws)
        logger.info("WS client disconnected (%d remaining)", len(self._clients))

    # ------------------------------------------------------------------
    # EventBus callbacks (called from NeuroEngine thread, sync)
    # ------------------------------------------------------------------

    def _broadcast_event(self, event: Event) -> None:
        """Map an Event to its outbound ws message via the unified contract."""
        if not self._clients or self._loop is None:
            return
        wire = event_to_wire(event)
        if wire is None:
            return
        event_name = wire.get("event")
        model_cls = _WIRE_MODELS.get(event_name) if isinstance(event_name, str) else None
        if model_cls is None:
            logger.warning("No ws model for outbound event %r", wire.get("event"))
            return
        self._schedule(model_cls(**wire).model_dump_json())

    # Named handlers registered on the EventBus during presentation lifespan.
    def on_trial_completed(self, event: Event) -> None:
        self._broadcast_event(event)

    async def publish_runtime_state(self, projection) -> None:
        """Push ``RuntimeStateChanged`` messages whenever projected runtime state changes."""
        async def push(snapshot: dict) -> None:
            await self._broadcast(RuntimeStateChangedMessage.model_validate({"data": snapshot}).model_dump_json())

        await projection.publish_loop(push, has_subscribers=lambda: bool(self._clients))

    def on_stimulation_ack(self, event: Event) -> None:
        self._broadcast_event(event)

    def on_actuation_fault(self, event: Event) -> None:
        self._broadcast_event(event)

    def on_actuation_state(self, event: Event) -> None:
        self._broadcast_event(event)

    def on_actuation_telemetry(self, event: Event) -> None:
        self._broadcast_event(event)

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _schedule(self, json_str: str) -> None:
        if self._loop is None:
            return
        asyncio.run_coroutine_threadsafe(self._broadcast(json_str), self._loop)

    async def _broadcast(self, message: str) -> None:
        dead: Set[WebSocket] = set()
        for ws in list(self._clients):
            try:
                await ws.send_text(message)
            except Exception:
                dead.add(ws)
        for ws in dead:
            self.disconnect(ws)


async def results_ws_endpoint(
    websocket: WebSocket,
    broadcaster: ResultsBroadcaster | None = None,
) -> None:
    """FastAPI WebSocket handler — mounted at /api/v1/ws/results."""
    target = broadcaster or websocket.app.state.results_broadcaster
    await target.connect(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        target.disconnect(websocket)
