"""The sole render loop polls, draws and submits on its caller's thread."""
from __future__ import annotations

import asyncio
import logging
import threading
from unittest.mock import MagicMock

import pytest

from omnibci.domain.ports.paradigm import FrameInfo
from omnibci.infrastructure.stimulation import render_loop as render_loop_module
from omnibci.infrastructure.stimulation.render_loop import RenderLoop


def _make_loop(iterations=0):
    renderer, paradigm = MagicMock(), MagicMock()
    paradigm.render_frame.return_value = None
    renderer.should_close.side_effect = [False] * iterations + [True]
    return RenderLoop(renderer, paradigm), renderer, paradigm


def test_each_frame_polls_draws_submits_in_order():
    loop, renderer, paradigm = _make_loop(2)
    calls = []
    renderer.poll_events.side_effect = lambda: calls.append('poll')
    paradigm.render_frame.side_effect = lambda elapsed: calls.append('draw')
    renderer.end_frame.side_effect = lambda: calls.append('submit')
    asyncio.run(loop.run_async())
    assert calls == ['poll', 'draw', 'submit'] * 2


def test_elapsed_time_is_nonnegative_monotonic_float():
    loop, _, paradigm = _make_loop(2)
    asyncio.run(loop.run_async())
    frames = [call.args[0] for call in paradigm.render_frame.call_args_list]
    assert len(frames) == 2
    assert all(isinstance(frame, FrameInfo) for frame in frames)
    times = [frame.elapsed_seconds for frame in frames]
    assert all(isinstance(t, float) and t >= 0 for t in times)
    assert times == sorted(times)


def test_request_stop_ends_async_run_without_resource_cleanup():
    async def scenario():
        loop, renderer, paradigm = _make_loop()
        renderer.should_close.side_effect = None
        renderer.should_close.return_value = False
        task = asyncio.create_task(loop.run_async())
        await asyncio.sleep(0)
        assert not task.done()
        loop.request_stop()
        await task
        paradigm.teardown.assert_not_called()
        renderer.shutdown.assert_not_called()
    asyncio.run(scenario())


def test_stop_requested_before_running_draws_no_frames():
    loop, renderer, paradigm = _make_loop(1)
    loop.request_stop()
    asyncio.run(loop.run_async())
    paradigm.render_frame.assert_not_called()
    renderer.shutdown.assert_not_called()


def test_window_close_leaves_cleanup_to_owner():
    loop, renderer, paradigm = _make_loop()
    asyncio.run(loop.run_async())
    paradigm.render_frame.assert_not_called()
    paradigm.teardown.assert_not_called()
    renderer.shutdown.assert_not_called()


@pytest.mark.parametrize('operation', ['poll_events', 'render_frame', 'end_frame'])
def test_callback_failure_propagates_to_resource_owner(operation):
    loop, renderer, paradigm = _make_loop(1)
    target = paradigm if operation == 'render_frame' else renderer
    getattr(target, operation).side_effect = RuntimeError(operation)
    with pytest.raises(RuntimeError, match=operation):
        asyncio.run(loop.run_async())
    paradigm.teardown.assert_not_called()
    renderer.shutdown.assert_not_called()


def test_callbacks_run_on_calling_thread():
    loop, renderer, paradigm = _make_loop(1)
    threads = []
    renderer.poll_events.side_effect = lambda: threads.append(threading.get_ident())
    paradigm.render_frame.side_effect = lambda elapsed: threads.append(threading.get_ident())
    renderer.end_frame.side_effect = lambda: threads.append(threading.get_ident())
    asyncio.run(loop.run_async())
    assert threads == [threading.get_ident()] * 3


def test_render_loop_does_not_requery_display_refresh_rate():
    loop, renderer, paradigm = _make_loop(3)
    paradigm.required_refresh_rate_hz = 60.0
    renderer.refresh_rate_hz.return_value = 120.0
    asyncio.run(loop.run_async())
    renderer.refresh_rate_hz.assert_not_called()
    assert paradigm.render_frame.call_count == 3


def test_render_loop_logs_measured_refresh_rate_on_exit(monkeypatch, caplog):
    frame_count = 61
    loop, _, paradigm = _make_loop(frame_count)
    paradigm.required_refresh_rate_hz = 60.0
    samples = iter([0.0, *(i / 59.94 for i in range(frame_count))])
    monkeypatch.setattr(render_loop_module.time, "perf_counter", lambda: next(samples))
    with caplog.at_level(logging.INFO, logger="omnibci.infrastructure.stimulation.render_loop"):
        asyncio.run(loop.run_async())
    assert any(
        "session measured refresh rate: 59.94 Hz" in record.getMessage()
        and "paradigm_required=60 Hz" in record.getMessage()
        for record in caplog.records
    )


def test_render_loop_logs_periodic_measured_refresh_rate(monkeypatch, caplog):
    frame_count = 75
    loop, _, paradigm = _make_loop(frame_count)
    paradigm.required_refresh_rate_hz = 60.0
    monkeypatch.setattr(render_loop_module, "_RATE_LOG_INTERVAL_SECONDS", 1.0)
    samples = iter([0.0, *(i / 59.94 for i in range(frame_count))])
    monkeypatch.setattr(render_loop_module.time, "perf_counter", lambda: next(samples))
    with caplog.at_level(logging.INFO, logger="omnibci.infrastructure.stimulation.render_loop"):
        asyncio.run(loop.run_async())
    messages = [record.getMessage() for record in caplog.records]
    assert any("RenderLoop measured refresh rate: 59.94 Hz" in msg for msg in messages)
    assert any("RenderLoop session measured refresh rate: 59.94 Hz" in msg for msg in messages)


def test_async_render_frame_override_is_rejected_at_construction():
    class _AsyncParadigm:
        async def render_frame(self, frame):
            raise AssertionError("must not run")

    renderer = MagicMock()
    with pytest.raises(TypeError, match="synchronous"):
        RenderLoop(renderer, _AsyncParadigm())
    renderer.end_frame.assert_not_called()


def test_sync_wrapper_returning_coroutine_closes_it_without_warning_or_submission():
    import gc
    import warnings

    class _WrappingParadigm:
        async def _draw(self, frame):
            return None

        def render_frame(self, frame):
            return self._draw(frame)

    renderer = MagicMock()
    renderer.should_close.side_effect = [False, True]
    loop = RenderLoop(renderer, _WrappingParadigm())
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(TypeError, match="must return None"):
            asyncio.run(loop.run_async())
        gc.collect()
    renderer.end_frame.assert_not_called()
    assert not [w for w in caught if issubclass(w.category, RuntimeWarning)]


def test_non_none_render_frame_return_fails_before_submission():
    loop, renderer, paradigm = _make_loop(1)
    paradigm.render_frame.return_value = False
    with pytest.raises(TypeError, match="must return None"):
        asyncio.run(loop.run_async())
    renderer.end_frame.assert_not_called()
    paradigm.teardown.assert_not_called()
    renderer.shutdown.assert_not_called()
