"""Stimulation subprocess cooperative lifecycle and escalation semantics."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import threading

import pytest

from omnibci.infrastructure.plugin_management.preparation import execution_receipt
from tests.plugin_configuration_helpers import prepared_snapshot

from omnibci.infrastructure.process_lifecycle import (
    CLEAN_FAILURE_EXITCODE,
    ChildProcessStartupError,
    ChildProcessStartupTimeout,
    ChildProcessState,
    StartupReport,
)
from omnibci.infrastructure.stimulation import process_manager as process_manager_module
from omnibci.infrastructure.stimulation.process_manager import (
    StimulationProcessManager,
    _run_stimulation,
)
from omnibci.application.commands.stimulation_commands import StartStimulationCommand
from omnibci.application.configuration.definitions import PreparedModuleConfig


def _paradigm_snapshot():
    return prepared_snapshot({"CONFIG.module_revisions": {"stimulation": "a" * 64},
            "CONFIG.engine_revision": "b" * 64, "CONFIG.generation": "run",
            "PLUGINS.bindings": [{
        "slot": "stimulation.paradigm", "kind": "paradigm", "profile_id": None,
        "selection": {"package_id": "omnibci.classic40_ssvep",
                      "contribution_id": "default", "version": "0.1.0"},
        "parameters": {}, "configuration_version": 1, "profile_revision": 0,
    }]}, ("stimulation",))


def _mock_process(*, exits_after_join=None, alive=True, pid=4321):
    process = MagicMock()
    state = {"alive": alive, "join_count": 0}
    process.pid = pid
    process.exitcode = 0
    process.is_alive.side_effect = lambda: state["alive"]

    def join(*, timeout):
        state["join_count"] += 1
        if exits_after_join == state["join_count"]:
            state["alive"] = False

    process.join.side_effect = join
    return process, state


@pytest.fixture(autouse=True)
def startup_pipe(monkeypatch):
    monkeypatch.setattr(process_manager_module, "uuid4", lambda: SimpleNamespace(hex="prepare-1"))
    receiver = MagicMock()
    receiver.poll.return_value = True
    receiver.recv.return_value = StartupReport.ready(
        "Stimulation", module_revisions={"stimulation": "a" * 64}, engine_revision="b" * 64, generation="run",
        execution=execution_receipt(_paradigm_snapshot(), "stimulation", "prepare-1"))
    sender = MagicMock()
    pipe = MagicMock(return_value=(receiver, sender))
    monkeypatch.setattr(process_manager_module.mp, "Pipe", pipe)
    return SimpleNamespace(receiver=receiver, sender=sender, factory=pipe)


def test_no_spawn_mode_is_a_noop() -> None:
    manager = StimulationProcessManager()
    manager.start(settings_snapshot={**_paradigm_snapshot(), "STIMULATION.auto_spawn": False})
    manager.stop()
    assert manager.is_alive is False
    assert manager.state is ChildProcessState.STOPPED


def test_default_timeout_allows_cold_renderer_startup() -> None:
    manager = StimulationProcessManager()

    assert manager._startup_timeout_s >= 30.0


@patch("omnibci.infrastructure.stimulation.process_manager.mp.Event")
@patch("omnibci.infrastructure.stimulation.process_manager.mp.Process")
def test_start_passes_cooperative_stop_event(
    mock_process_cls, mock_event_cls, startup_pipe
):
    process, _ = _mock_process()
    stop_event = MagicMock()
    mock_process_cls.return_value = process
    mock_event_cls.return_value = stop_event
    manager = StimulationProcessManager()

    manager.start(settings_snapshot=_paradigm_snapshot())

    assert mock_process_cls.call_args.kwargs["args"] == (
        stop_event,
        startup_pipe.sender,
    )
    assert manager.is_alive is True
    assert manager.is_ready is True
    assert manager.state is ChildProcessState.READY


@patch("omnibci.infrastructure.stimulation.process_manager.mp.Event")
@patch("omnibci.infrastructure.stimulation.process_manager.mp.Process")
def test_same_paradigm_start_is_idempotent(
    mock_process_cls, mock_event_cls, startup_pipe
):
    process, _ = _mock_process()
    mock_process_cls.return_value = process
    manager = StimulationProcessManager()

    manager.start(settings_snapshot=_paradigm_snapshot())
    manager.start(settings_snapshot=_paradigm_snapshot())

    assert mock_process_cls.call_count == 1
    assert mock_event_cls.call_count == 1
    assert startup_pipe.factory.call_count == 1


@pytest.mark.parametrize("legacy_alias", [None, "stale-paradigm"])
@patch("omnibci.infrastructure.stimulation.process_manager.mp.Event")
@patch("omnibci.infrastructure.stimulation.process_manager.mp.Process")
def test_ready_status_reports_paradigm_from_pinned_binding(
    mock_process_cls, mock_event_cls, legacy_alias, api_client, stimulation_service, engine_service, startup_pipe,
):
    process, _ = _mock_process(exits_after_join=1)
    mock_process_cls.return_value = process
    manager = StimulationProcessManager()
    snapshot = _paradigm_snapshot()
    snapshot.update({"CONFIG.module_revisions": {"stimulation": "a" * 64}, "CONFIG.engine_revision": "b" * 64, "CONFIG.generation": "run"})
    def ready():
        launched = mock_process_cls.call_args.kwargs["kwargs"]["settings_snapshot"]
        return StartupReport.ready("Stimulation", module_revisions={"stimulation": "a" * 64},
                                    engine_revision=None, generation=launched["CONFIG.generation"],
                                    execution=execution_receipt(launched, "stimulation", launched["CONFIG.operation_id"]))
    startup_pipe.receiver.recv.side_effect = ready
    if legacy_alias is not None:
        snapshot["STIMULATION.paradigm"] = legacy_alias
    # A dormant processing profile must not participate in stimulation startup.
    snapshot["PLUGINS.bindings"].append({"slot": "processing.decoder", "processing_input": "invalid"})
    stimulation_service._process_manager = manager
    engine_service._running = engine_service._accepting_commands = True
    engine_service._engine_thread = MagicMock()
    engine_service._engine_thread.is_alive.return_value = True
    import asyncio
    engine_service._applied_config = PreparedModuleConfig.from_snapshot(snapshot)
    asyncio.run(stimulation_service.handle_start_stimulation(StartStimulationCommand(), settings_snapshot=snapshot))

    paradigm = "omnibci.classic40_ssvep/default@0.1.0"
    assert manager.current_paradigm == paradigm
    assert mock_process_cls.call_args.kwargs["kwargs"]["settings_snapshot"] == {
        **stimulation_service.applied_snapshot, "PLUGINS.bindings": [snapshot["PLUGINS.bindings"][0]],
    }
    status = api_client.get("/api/v1/stimulation/status").json()["data"]
    assert status["active"] is True and status["process_alive"] is True
    assert status["paradigm"] == paradigm
    manager.stop()
    assert manager.current_paradigm is None


@patch("omnibci.infrastructure.stimulation.process_manager.mp.Process")
def test_managed_start_requires_a_pinned_paradigm(mock_process_cls):
    manager = StimulationProcessManager()
    with pytest.raises(RuntimeError, match="No paradigm selected"):
        manager.start(settings_snapshot={"PLUGINS.bindings": []})
    mock_process_cls.assert_not_called()


@patch("omnibci.infrastructure.stimulation.process_manager.mp.Process")
def test_external_mode_does_not_resolve_local_paradigm(mock_process_cls):
    manager = StimulationProcessManager()
    manager.start(settings_snapshot={"STIMULATION.auto_spawn": False})
    assert manager.auto_spawn is False
    assert manager.current_paradigm is None
    mock_process_cls.assert_not_called()


@patch("omnibci.infrastructure.stimulation.process_manager.mp.Event")
@patch("omnibci.infrastructure.stimulation.process_manager.mp.Process")
def test_concurrent_start_creates_one_renderer(mock_process_cls, mock_event_cls):
    process, _ = _mock_process()
    mock_process_cls.return_value = process
    manager = StimulationProcessManager()
    threads = [
        threading.Thread(target=manager.start, kwargs={"settings_snapshot": _paradigm_snapshot()})
        for _ in range(2)
    ]

    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert mock_process_cls.call_count == 1
    assert mock_event_cls.call_count == 1


@patch("omnibci.infrastructure.stimulation.process_manager.mp.Event")
@patch("omnibci.infrastructure.stimulation.process_manager.mp.Process")
def test_stop_prefers_cooperative_exit(mock_process_cls, mock_event_cls):
    process, _ = _mock_process(exits_after_join=1)
    stop_event = MagicMock()
    mock_process_cls.return_value = process
    mock_event_cls.return_value = stop_event
    manager = StimulationProcessManager()
    manager.start(settings_snapshot=_paradigm_snapshot())

    manager.stop()

    stop_event.set.assert_called_once_with()
    process.terminate.assert_not_called()
    process.kill.assert_not_called()
    process.close.assert_called_once_with()
    assert manager._process is None and manager._stop_event is None
    assert manager.state is ChildProcessState.STOPPED


@patch("omnibci.infrastructure.stimulation.process_manager.mp.Event")
@patch("omnibci.infrastructure.stimulation.process_manager.mp.Process")
def test_stop_escalates_through_kill(mock_process_cls, mock_event_cls):
    process, _ = _mock_process(exits_after_join=3)
    mock_process_cls.return_value = process
    mock_event_cls.return_value = MagicMock()
    manager = StimulationProcessManager()
    manager.start(settings_snapshot=_paradigm_snapshot())

    with pytest.raises(RuntimeError, match="cleanup.*not confirmed"):
        manager.stop()

    process.terminate.assert_called_once_with()
    process.kill.assert_called_once_with()
    assert [call.kwargs["timeout"] for call in process.join.call_args_list] == [
        manager._GRACEFUL_TIMEOUT_S,
        manager._TERMINATE_TIMEOUT_S,
        manager._KILL_TIMEOUT_S,
    ]


@patch("omnibci.infrastructure.stimulation.process_manager.mp.Event")
@patch("omnibci.infrastructure.stimulation.process_manager.mp.Process")
def test_unstoppable_process_is_retained_and_blocks_restart(
    mock_process_cls, mock_event_cls
):
    process, _ = _mock_process(exits_after_join=None)
    stop_event = MagicMock()
    mock_process_cls.return_value = process
    mock_event_cls.return_value = stop_event
    manager = StimulationProcessManager()
    manager.start(settings_snapshot=_paradigm_snapshot())

    with pytest.raises(RuntimeError, match="still alive"):
        manager.stop()

    assert manager._process is process
    assert manager._stop_event is stop_event
    assert manager.state is ChildProcessState.FAILED
    with pytest.raises(RuntimeError, match="still alive"):
        manager.start(settings_snapshot=_paradigm_snapshot())
    assert mock_process_cls.call_count == 1


@patch("omnibci.infrastructure.stimulation.process_manager.mp.Event")
@patch("omnibci.infrastructure.stimulation.process_manager.mp.Process")
def test_failed_startup_report_is_raised_and_child_is_reaped(
    mock_process_cls,
    mock_event_cls,
    startup_pipe,
):
    process, _ = _mock_process(exits_after_join=1)
    mock_process_cls.return_value = process
    mock_event_cls.return_value = MagicMock()
    startup_pipe.receiver.recv.return_value = StartupReport.failed(
        "Stimulation",
        stage="initialization",
        error=RuntimeError("renderer unavailable"),
        module_revisions={"stimulation": "a" * 64}, engine_revision="b" * 64, generation="run",
    )
    manager = StimulationProcessManager()

    with pytest.raises(
        ChildProcessStartupError,
        match="renderer unavailable",
    ):
        manager.start(settings_snapshot=_paradigm_snapshot())

    assert manager.state is ChildProcessState.FAILED
    assert manager.is_alive is False
    assert manager._process is None


@patch("omnibci.infrastructure.stimulation.process_manager.mp.Event")
@patch("omnibci.infrastructure.stimulation.process_manager.mp.Process")
def test_startup_timeout_stops_child_and_remains_failed(
    mock_process_cls,
    mock_event_cls,
    startup_pipe,
):
    process, _ = _mock_process(exits_after_join=1)
    mock_process_cls.return_value = process
    mock_event_cls.return_value = MagicMock()
    startup_pipe.receiver.poll.return_value = False
    manager = StimulationProcessManager(startup_timeout_s=0.001)

    with pytest.raises(ChildProcessStartupTimeout):
        manager.start(settings_snapshot=_paradigm_snapshot())

    assert manager.state is ChildProcessState.FAILED
    assert manager._process is None


@patch("omnibci.infrastructure.stimulation.process_manager.mp.Event")
@patch("omnibci.infrastructure.stimulation.process_manager.mp.Process")
def test_ready_state_detects_child_that_dies_later(
    mock_process_cls,
    mock_event_cls,
):
    process, state = _mock_process()
    mock_process_cls.return_value = process
    mock_event_cls.return_value = MagicMock()
    manager = StimulationProcessManager()
    manager.start(settings_snapshot=_paradigm_snapshot())

    state["alive"] = False

    assert manager.is_ready is False
    assert manager.state is ChildProcessState.FAILED


@patch("omnibci.infrastructure.stimulation.application.Stimulation")
def test_child_entrypoint_forwards_stop_event(mock_stimulation_cls, monkeypatch):
    stop_event = object()
    snapshot = _paradigm_snapshot()

    _run_stimulation(stop_event=stop_event, settings_snapshot=snapshot)

    mock_stimulation_cls.assert_called_once_with(stop_event=stop_event, settings_snapshot=snapshot)
    mock_stimulation_cls.return_value.run.assert_called_once_with()


@pytest.mark.parametrize("exitcode", [1, -15, None])
@patch("omnibci.infrastructure.stimulation.process_manager.mp.Process")
def test_unclean_exit_keeps_failure_and_blocks_replacement(process_factory, exitcode):
    process, state = _mock_process()
    process_factory.return_value = process
    manager = StimulationProcessManager()
    manager.start(settings_snapshot=_paradigm_snapshot())
    state["alive"] = False
    process.exitcode = exitcode

    with pytest.raises(RuntimeError, match="cleanup.*not confirmed"):
        manager.stop()
    assert manager.state is ChildProcessState.FAILED
    assert not manager.is_alive
    process.close.assert_called_once()
    with pytest.raises(RuntimeError, match="cleanup.*not confirmed"):
        manager.start(settings_snapshot=_paradigm_snapshot())
    with pytest.raises(RuntimeError, match="cleanup.*not confirmed"):
        manager.stop()
    assert process_factory.call_count == 1

@patch("omnibci.infrastructure.stimulation.process_manager.mp.Process")
def test_forced_exit_cannot_claim_cleanup_even_with_zero_exitcode(process_factory):
    process, _ = _mock_process(exits_after_join=2)
    process_factory.return_value = process
    manager = StimulationProcessManager()
    manager.start(settings_snapshot=_paradigm_snapshot())
    with pytest.raises(RuntimeError, match="cleanup.*not confirmed"):
        manager.stop()
    process.terminate.assert_called_once()
    assert manager.state is ChildProcessState.FAILED
    with pytest.raises(RuntimeError, match="cleanup.*not confirmed"):
        manager.start(settings_snapshot=_paradigm_snapshot())
    assert process_factory.call_count == 1


@patch("omnibci.infrastructure.stimulation.process_manager.mp.Event")
@patch("omnibci.infrastructure.stimulation.process_manager.mp.Process")
def test_clean_failure_exitcode_confirms_cleanup_and_allows_retry(
    mock_process_cls, mock_event_cls, startup_pipe
):
    failed_startup_proc, _ = _mock_process(exits_after_join=1, pid=4001)
    failed_startup_proc.exitcode = CLEAN_FAILURE_EXITCODE
    mid_run_proc, mid_run_state = _mock_process(pid=4002)
    retry_proc, _ = _mock_process(exits_after_join=1, pid=4003)
    mock_process_cls.side_effect = [failed_startup_proc, mid_run_proc, retry_proc]
    mock_event_cls.side_effect = [MagicMock(), MagicMock(), MagicMock()]
    ready_report = StartupReport.ready(
        "Stimulation",
        module_revisions={"stimulation": "a" * 64},
        engine_revision="b" * 64,
        generation="run",
        execution=execution_receipt(_paradigm_snapshot(), "stimulation", "prepare-1"),
    )
    startup_pipe.receiver.recv.side_effect = [
        StartupReport.failed(
            "Stimulation",
            stage="initialization",
            error=RuntimeError("display refresh rate mismatch"),
            module_revisions={"stimulation": "a" * 64},
            engine_revision="b" * 64,
            generation="run",
        ),
        ready_report,
        ready_report,
    ]
    manager = StimulationProcessManager()

    # Startup failure with confirmed teardown does not latch cleanup error.
    with pytest.raises(ChildProcessStartupError, match="display refresh rate mismatch"):
        manager.start(settings_snapshot=_paradigm_snapshot())
    assert manager.state is ChildProcessState.FAILED
    assert not manager.is_alive
    failed_startup_proc.close.assert_called_once()
    manager.stop()

    # Retry succeeds immediately, and a later mid-run clean failure also recovers.
    manager.start(settings_snapshot=_paradigm_snapshot())
    mid_run_state["alive"] = False
    mid_run_proc.exitcode = CLEAN_FAILURE_EXITCODE
    manager.stop()
    assert manager.state is ChildProcessState.FAILED
    assert not manager.is_alive
    mid_run_proc.close.assert_called_once()

    manager.start(settings_snapshot=_paradigm_snapshot())
    assert manager.state is ChildProcessState.READY
    assert mock_process_cls.call_count == 3
    manager.stop()
    assert manager.state is ChildProcessState.STOPPED


@patch("omnibci.infrastructure.stimulation.process_manager.mp.Process")
def test_forced_exit_cannot_claim_cleanup_even_with_clean_failure_exitcode(process_factory):
    process, _ = _mock_process(exits_after_join=2)
    process.exitcode = CLEAN_FAILURE_EXITCODE
    process_factory.return_value = process
    manager = StimulationProcessManager()
    manager.start(settings_snapshot=_paradigm_snapshot())
    with pytest.raises(RuntimeError, match="cleanup.*not confirmed"):
        manager.stop()
    process.terminate.assert_called_once()
    assert manager.state is ChildProcessState.FAILED
    with pytest.raises(RuntimeError, match="cleanup.*not confirmed"):
        manager.start(settings_snapshot=_paradigm_snapshot())
    assert process_factory.call_count == 1
