"""
Tests for /api/v1/ws/results WebSocket endpoint and ResultsBroadcaster.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from threading import get_ident
from unittest.mock import AsyncMock, MagicMock

import pytest

from omnibci.presentation.websockets.results import ResultsBroadcaster
from omnibci.presentation.schemas.ws import (
    PingMessage,
    TrialCompletedMessage,
    WsMessage,
)
from omnibci.shared.events import EventType, Event
from omnibci.domain.classification import Classification


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _clf(**kwargs) -> Classification:
    defaults = dict(
        target_id=3, event_id=101, confidence=0.85, forced=False,
        produced_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    defaults.update(kwargs)
    return Classification(**defaults)

def _event(event_type, data) -> Event:
    return Event(event_type=event_type, data=data)


# ---------------------------------------------------------------------------
# ResultsBroadcaster unit tests
# ---------------------------------------------------------------------------

class TestResultsBroadcasterInit:
    def test_no_clients_on_init(self):
        assert len(ResultsBroadcaster()._clients) == 0

    def test_disconnect_unknown_client_is_safe(self):
        ResultsBroadcaster().disconnect(MagicMock())


class TestOnTrialCompleted:
    def test_does_nothing_without_loop(self):
        b = ResultsBroadcaster()
        b._clients.add(MagicMock())
        b.on_trial_completed(_event(EventType.TrialCompleted, _clf()))

    def test_does_nothing_without_clients(self):
        b = ResultsBroadcaster()
        b.set_loop(asyncio.new_event_loop())
        b.on_trial_completed(_event(EventType.TrialCompleted, _clf()))

    def test_bad_payload_type_is_dropped_not_broadcast(self, caplog):
        # A non-TrialOutcome/Classification payload yields no wire message and
        # must not raise; the unified mapping (event_to_wire) logs + returns None.
        import logging
        sent = []
        b = ResultsBroadcaster()
        b.set_loop(asyncio.new_event_loop())
        ws = MagicMock()
        ws.send_text = AsyncMock(side_effect=sent.append)
        b._clients.add(ws)
        with caplog.at_level(logging.ERROR):
            b.on_trial_completed(_event(EventType.TrialCompleted, data=42))
        assert sent == []
        assert "TrialOutcome" in caplog.text or "Classification" in caplog.text

    def test_trial_outcome_broadcast_carries_engine_generation(self):
        from omnibci.application.events import TrialOutcome
        b = ResultsBroadcaster()
        b.set_loop(asyncio.new_event_loop())
        b._clients.add(MagicMock())
        captured = []
        b._schedule = captured.append  # capture the JSON instead of scheduling
        outcome = TrialOutcome(generation="engine-7", trial_number=4, classification=_clf(target_id=2))
        b.on_trial_completed(_event(EventType.TrialCompleted, outcome))
        assert len(captured) == 1
        payload = json.loads(captured[0])
        assert payload["generation"] == "engine-7"
        assert payload["trial_number"] == 4
        assert payload["target_id"] == 2

    @pytest.mark.asyncio
    async def test_serialises_all_classification_fields(self):
        b = ResultsBroadcaster()
        sent = []
        ws = MagicMock()
        ws.send_text = AsyncMock(side_effect=sent.append)
        b._clients.add(ws)

        clf = _clf(target_id=7, event_id=202, confidence=0.91, forced=True)
        await b._broadcast(TrialCompletedMessage(
            generation="s1", trial_number=3,
            target_id=clf.target_id, event_id=clf.event_id,
            confidence=clf.confidence, forced=clf.forced,
            produced_at=clf.produced_at,
        ).model_dump_json())

        payload = json.loads(sent[0])
        assert payload["event"] == "TrialCompleted"
        assert payload["target_id"] == 7
        assert payload["event_id"] == 202
        assert abs(payload["confidence"] - 0.91) < 1e-6
        assert payload["forced"] is True

    @pytest.mark.asyncio
    async def test_removes_dead_client(self):
        b = ResultsBroadcaster()
        dead = MagicMock()
        dead.send_text = AsyncMock(side_effect=Exception("closed"))
        b._clients.add(dead)
        await b._broadcast('{"event":"TrialCompleted"}')
        assert dead not in b._clients

    @pytest.mark.asyncio
    async def test_runtime_state_publisher_reads_off_the_websocket_loop_and_pushes_on_transition(self):
        from dataclasses import dataclass
        from omnibci.application.services.runtime_state_projection import RuntimeStateProjection

        @dataclass
        class _EngineStatus:
            running: bool = False
            acquisition_alive: bool = False
            processor_alive: bool = False
            stimulation_connected: bool = False
            actuation_connected: bool = False

        @dataclass
        class _AcqStatus:
            connected: bool = False
            streaming: bool = False
            source: str | None = None
            sample_rate: float | None = None
            channel_count: int | None = None
            metadata_available: bool = False
            metadata_provenance: str | None = None
            connection_id: str | None = None

        broadcaster = ResultsBroadcaster()
        received = asyncio.Queue()
        ws = MagicMock()
        ws.send_text = AsyncMock(side_effect=received.put_nowait)
        broadcaster._clients.add(ws)
        threads = []
        stim_state = {"active": False, "connected": False, "engine_linked": False,
                      "process_alive": False, "paradigm": None}

        engine = MagicMock(is_engine_ready=False)
        engine.handle_get_status.return_value = _EngineStatus()
        acq = MagicMock()
        acq.handle_get_status.return_value = _AcqStatus()

        def read_stim(_engine_ready):
            threads.append(get_ident())
            return dict(stim_state)

        stim = MagicMock(status=read_stim)
        act = MagicMock(status=lambda _ready: {
            "active": False, "connected": False, "engine_linked": False,
            "process_alive": False, "effector": None, "last_fault": None, "last_state": None,
        })
        projection = RuntimeStateProjection(
            instance_id="inst-1", engine=engine, acquisition=acq, stimulation=stim, actuation=act,
        )

        publisher = asyncio.create_task(broadcaster.publish_runtime_state(projection))
        try:
            await asyncio.sleep(0.02)
            assert received.empty()
            stim_state["connected"] = True
            projection.request_refresh()
            message = json.loads(await asyncio.wait_for(received.get(), 2.0))
            assert message["event"] == "RuntimeStateChanged"
            assert message["data"]["instance_id"] == "inst-1"
            assert message["data"]["revision"] == 2
            assert message["data"]["stimulation"]["connected"] is True
            assert message["data"]["stimulation"]["engine_linked"] is False
            assert threads[-1] != get_ident()
        finally:
            publisher.cancel()
            with pytest.raises(asyncio.CancelledError):
                await publisher


# ---------------------------------------------------------------------------
# Schema tests
# ---------------------------------------------------------------------------

class TestTrialCompletedMessage:
    def test_defaults(self):
        msg = TrialCompletedMessage(
            generation="s", trial_number=1, target_id=0,
            event_id=100, produced_at=datetime.now(timezone.utc),
        )
        assert msg.event == "TrialCompleted"
        assert msg.confidence is None
        assert msg.forced is False

    def test_confidence_out_of_range_raises(self):
        from pydantic import ValidationError
        with pytest.raises(ValidationError):
            TrialCompletedMessage(
                generation="s", trial_number=1, target_id=0,
                event_id=100, confidence=1.5,
                produced_at=datetime.now(timezone.utc),
            )


class TestPingMessage:
    def test_wire_shape(self):
        assert json.loads(PingMessage().model_dump_json()) == {"event": "Ping"}

    def test_ping_is_in_the_frozen_union(self):
        # WebSocket contract freeze. Changing this set must be a
        # deliberate, same-commit change with web/src/api/ws-types.ts.
        import typing
        names = {m.__name__ for m in typing.get_args(WsMessage)}
        assert names == {
            "TrialCompletedMessage", "StimulationAckMessage", "PingMessage",
            "RuntimeStateChangedMessage", "ActuationFaultMessage", "ActuationStateMessage",
        }


class TestHeartbeat:
    def test_start_before_set_loop_raises(self):
        with pytest.raises(RuntimeError):
            ResultsBroadcaster().start_heartbeat()

    @pytest.mark.asyncio
    async def test_heartbeat_sends_ping_periodically(self):
        b = ResultsBroadcaster()
        b.set_loop(asyncio.get_running_loop())
        sent = []
        ws = MagicMock()
        ws.send_text = AsyncMock(side_effect=sent.append)
        b._clients.add(ws)
        b.start_heartbeat(interval_s=0.01)
        await asyncio.sleep(0.05)
        b.stop_heartbeat()
        assert len(sent) >= 2
        assert all(json.loads(m) == {"event": "Ping"} for m in sent)

    @pytest.mark.asyncio
    async def test_heartbeat_reaps_dead_client_during_idle(self):
        b = ResultsBroadcaster()
        b.set_loop(asyncio.get_running_loop())
        dead = MagicMock()
        dead.send_text = AsyncMock(side_effect=Exception("half-open"))
        b._clients.add(dead)
        b.start_heartbeat(interval_s=0.01)
        await asyncio.sleep(0.05)
        b.stop_heartbeat()
        assert dead not in b._clients

    @pytest.mark.asyncio
    async def test_start_heartbeat_is_idempotent(self):
        b = ResultsBroadcaster()
        b.set_loop(asyncio.get_running_loop())
        b.start_heartbeat(interval_s=10)
        task = b._hb_task
        b.start_heartbeat(interval_s=10)
        assert b._hb_task is task  # no second task spawned
        b.stop_heartbeat()


# ---------------------------------------------------------------------------
# WebSocket integration
# ---------------------------------------------------------------------------

class TestWebSocketEndpoint:
    def test_receives_trial_completed(self, api_client):
        broadcaster = api_client.app.state.results_broadcaster

        clf = _clf(target_id=9, event_id=999)
        msg = TrialCompletedMessage(
            generation="test", trial_number=1,
            target_id=clf.target_id, event_id=clf.event_id,
            confidence=clf.confidence, forced=clf.forced,
            produced_at=clf.produced_at,
        ).model_dump_json()

        with api_client.websocket_connect("/api/v1/ws/results") as ws:
            asyncio.run(broadcaster._broadcast(msg))  # get_event_loop() is deprecated & flaky on Py3.10+
            payload = json.loads(ws.receive_text())

        assert payload["event"] == "TrialCompleted"
        assert payload["target_id"] == 9
        assert payload["event_id"] == 999

    def test_separate_apps_have_isolated_results_broadcasters(self):
        from fastapi.testclient import TestClient
        from omnibci.presentation.main import create_app
        from omnibci.presentation.websockets import results as ws_results_mod

        assert not hasattr(ws_results_mod, "results_broadcaster")
        app_a = create_app()
        app_b = create_app()
        assert app_a.state.results_broadcaster is not app_b.state.results_broadcaster

        client_a = TestClient(app_a)
        client_b = TestClient(app_b)
        with client_a.websocket_connect("/api/v1/ws/results") as ws_a:
            with client_b.websocket_connect("/api/v1/ws/results") as ws_b:
                assert len(app_a.state.results_broadcaster._clients) == 1
                assert len(app_b.state.results_broadcaster._clients) == 1
                asyncio.run(app_a.state.results_broadcaster._broadcast('{"event":"Ping"}'))
                assert ws_a.receive_json() == {"event": "Ping"}
                asyncio.run(app_b.state.results_broadcaster._broadcast(
                    '{"event":"StimulationAck","command":"Test","trial_params":null,"status":"ok","message":null}'
                ))
                assert ws_b.receive_json()["event"] == "StimulationAck"


@pytest.mark.asyncio
async def test_runtime_state_publisher_recovers_after_transient_error():
    from dataclasses import dataclass
    from omnibci.application.services.runtime_state_projection import RuntimeStateProjection

    @dataclass
    class _EngineStatus:
        running: bool = False
        acquisition_alive: bool = False
        processor_alive: bool = False
        stimulation_connected: bool = False
        actuation_connected: bool = False

    @dataclass
    class _AcqStatus:
        connected: bool = False
        streaming: bool = False
        source: str | None = None
        sample_rate: float | None = None
        channel_count: int | None = None
        metadata_available: bool = False
        metadata_provenance: str | None = None
        connection_id: str | None = None

    b = ResultsBroadcaster()
    b.set_loop(asyncio.get_running_loop())
    sent = asyncio.Queue()
    ws = MagicMock()
    ws.send_text = AsyncMock(side_effect=sent.put_nowait)
    b._clients.add(ws)
    calls = 0

    def stim_status(_ready):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("transient read error")
        return {
            "active": calls >= 3, "process_alive": calls >= 3, "connected": calls >= 3,
            "engine_linked": False, "paradigm": None,
        }

    engine = MagicMock(is_engine_ready=False)
    engine.handle_get_status.return_value = _EngineStatus()
    acq = MagicMock()
    acq.handle_get_status.return_value = _AcqStatus()
    act = MagicMock(status=lambda _ready: {
        "active": False, "process_alive": False, "connected": False,
        "engine_linked": False, "effector": None, "last_fault": None, "last_state": None,
    })
    projection = RuntimeStateProjection(
        instance_id="inst-recover", engine=engine, acquisition=acq,
        stimulation=MagicMock(status=stim_status), actuation=act,
    )

    task = asyncio.create_task(b.publish_runtime_state(projection))
    try:
        await asyncio.sleep(0.02)
        projection.request_refresh()  # triggers transient error on call #2
        await asyncio.sleep(0.05)
        assert sent.empty()
        projection.request_refresh()  # recovers on call #3
        payload = json.loads(await asyncio.wait_for(sent.get(), 2.0))
        assert payload["event"] == "RuntimeStateChanged"
        assert payload["data"]["stimulation"]["active"] is True
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert calls >= 3


class TestActuationTelemetryBroadcast:
    def test_actuation_fault_and_state_serialize_through_broadcaster(self):
        b = ResultsBroadcaster()
        b.set_loop(asyncio.new_event_loop())
        b._clients.add(MagicMock())
        captured = []
        b._schedule = captured.append

        b.on_actuation_telemetry(_event(EventType.ActuationFault, {
            "code": "COMMAND_FAILED",
            "source": "actuation_subsystem",
            "command_id": "cmd-9",
            "target_id": 4,
            "message": "motor stalled",
            "quarantined": True,
            "session": "sess-1",
            "received_at": "2026-01-01T00:00:00+00:00",
        }))
        b.on_actuation_telemetry(_event(EventType.ActuationState, {
            "state": {"position": 1.25, "armed": True},
            "session": "sess-1",
            "received_at": "2026-01-01T00:00:01+00:00",
        }))

        assert len(captured) == 2
        fault_msg = json.loads(captured[0])
        assert fault_msg["event"] == "ActuationFault"
        assert fault_msg["code"] == "COMMAND_FAILED"
        assert fault_msg["quarantined"] is True
        assert fault_msg["target_id"] == 4
        assert fault_msg["session"] == "sess-1"

        state_msg = json.loads(captured[1])
        assert state_msg["event"] == "ActuationState"
        assert state_msg["state"] == {"position": 1.25, "armed": True}
        assert state_msg["session"] == "sess-1"
