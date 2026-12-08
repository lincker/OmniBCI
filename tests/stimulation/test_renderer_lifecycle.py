"""Both renderer adapters release partial resources without a display server."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.mark.parametrize('adapter', ['pyopengl_renderer', 'moderngl_renderer'])
def test_shutdown_before_initialization_is_safe(adapter):
    import importlib
    module = importlib.import_module('omnibci.infrastructure.stimulation.adapters.' + adapter)
    implementation = module.PyOpenGLRenderer if adapter.startswith('py') else module.ModernGLRenderer
    implementation().shutdown()


def test_pyopengl_partial_setup_keeps_window_and_completed_program(monkeypatch):
    from omnibci.infrastructure.stimulation.adapters import pyopengl_renderer as module
    window = Mock()
    monkeypatch.setattr(module, 'UIWindow', Mock(return_value=window))
    monkeypatch.setattr(module, 'compileShader', Mock(return_value=1))
    monkeypatch.setattr(module, 'compileProgram', Mock(side_effect=[11, RuntimeError('second program failed')]))
    delete = Mock()
    monkeypatch.setattr(module, 'glDeleteProgram', delete, raising=False)
    renderer = module.PyOpenGLRenderer()
    with pytest.raises(RuntimeError, match='second program failed'):
        renderer.initialize(10, 10, 'test')
    renderer.shutdown()
    delete.assert_called_once_with(11)
    window.teardown.assert_called_once()
    renderer.shutdown()
    window.teardown.assert_called_once()


def test_pyopengl_release_failure_still_closes_window(monkeypatch):
    from omnibci.infrastructure.stimulation.adapters import pyopengl_renderer as module
    window = Mock()
    renderer = module.PyOpenGLRenderer()
    renderer._win = window
    renderer._ebo = 12
    monkeypatch.setattr(module, 'glDeleteBuffers', Mock(side_effect=RuntimeError('buffer release failed')))
    with pytest.raises(BaseException, match='release|cleanup'):
        renderer.shutdown()
    window.teardown.assert_called_once()


@pytest.mark.parametrize('release_error', [False, True])
def test_moderngl_partial_setup_releases_completed_resources_and_window(monkeypatch, release_error):
    from omnibci.infrastructure.stimulation.adapters import moderngl_renderer as module
    glfw = Mock()
    ctx = Mock()
    program = Mock()
    if release_error:
        program.release.side_effect = RuntimeError('program release failed')
    ctx.program.side_effect = [program, RuntimeError('second program failed')]
    monkeypatch.setattr(module, 'glfw', glfw)
    monkeypatch.setattr(module.mgl, 'create_context', Mock(return_value=ctx))
    renderer = module.ModernGLRenderer()
    with pytest.raises(RuntimeError, match='second program failed'):
        renderer.initialize(10, 10, 'test')
    if release_error:
        with pytest.raises(BaseException, match='release|cleanup'):
            renderer.shutdown()
    else:
        renderer.shutdown()
        renderer.shutdown()
    program.release.assert_called_once()
    ctx.release.assert_called_once()
    glfw.destroy_window.assert_called_once_with(glfw.create_window.return_value)
    glfw.terminate.assert_called_once()


@pytest.mark.parametrize('failure', ['init', 'create_window', 'make_context_current'])
def test_window_constructor_raises_and_releases_partial_initialization(monkeypatch, failure):
    from omnibci.infrastructure.stimulation.ui import window as module
    glfw = Mock()
    if failure in ('init', 'create_window'):
        getattr(glfw, failure).return_value = False
    else:
        glfw.make_context_current.side_effect = RuntimeError('context failed')
    monkeypatch.setattr(module, 'glfw', glfw)
    with pytest.raises(RuntimeError):
        module.UIWindow('test', 10, 10)
    glfw.terminate.assert_called_once()
    if failure == 'make_context_current':
        glfw.destroy_window.assert_called_once_with(glfw.create_window.return_value)


def test_window_current_context_precedes_vsync(monkeypatch):
    from omnibci.infrastructure.stimulation.ui import window as module
    glfw = Mock()
    monkeypatch.setattr(module, 'glfw', glfw)
    for name in ('glGetString', 'glClearColor', 'glClear'):
        monkeypatch.setattr(module, name, Mock())
    window = module.UIWindow('test', 10, 10)
    names = [call[0] for call in glfw.mock_calls]
    assert names.index('make_context_current') < names.index('swap_interval')
    window.teardown()


def test_window_refresh_rate_selects_monitor_with_largest_overlap(monkeypatch):
    from omnibci.infrastructure.stimulation.ui import window as module
    primary = object()
    secondary = object()
    glfw = Mock()
    glfw.get_monitors.return_value = [primary, secondary]
    glfw.get_window_pos.return_value = (1920, 0)
    glfw.get_window_size.return_value = (1920, 1080)
    glfw.get_monitor_pos.side_effect = lambda m: (0, 0) if m is primary else (1920, 0)
    glfw.get_video_mode.side_effect = lambda m: SimpleNamespace(
        size=SimpleNamespace(width=1920, height=1080),
        refresh_rate=120 if m is primary else 60,
    )
    monkeypatch.setattr(module, 'glfw', glfw)
    assert module.window_refresh_rate_hz(object()) == 60.0

    glfw.get_monitors.return_value = []
    assert module.window_refresh_rate_hz(object()) is None


@pytest.mark.parametrize("case", ["offscreen", "edge_only", "unavailable_mode_on_window_monitor"])
def test_window_refresh_rate_requires_positive_monitor_overlap(monkeypatch, case):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock, patch
    from omnibci.infrastructure.stimulation.stimulator import Stimulator
    from omnibci.infrastructure.stimulation.ui import window as module

    monitor_a = object()
    monitor_b = object()
    glfw = Mock()
    glfw.get_monitors.return_value = [monitor_a, monitor_b]
    glfw.get_monitor_pos.side_effect = lambda m: (0, 0) if m is monitor_a else (1920, 0)
    if case == "offscreen":
        glfw.get_window_pos.return_value = (5000, 5000)
        glfw.get_window_size.return_value = (800, 600)
        glfw.get_video_mode.return_value = SimpleNamespace(
            size=SimpleNamespace(width=1920, height=1080), refresh_rate=60,
        )
    elif case == "edge_only":
        glfw.get_window_pos.return_value = (1920, 0)
        glfw.get_window_size.return_value = (800, 600)
        glfw.get_monitors.return_value = [monitor_a]
        glfw.get_video_mode.return_value = SimpleNamespace(
            size=SimpleNamespace(width=1920, height=1080), refresh_rate=60,
        )
    else:
        glfw.get_window_pos.return_value = (1920, 0)
        glfw.get_window_size.return_value = (1920, 1080)
        glfw.get_video_mode.side_effect = lambda m: (
            SimpleNamespace(size=SimpleNamespace(width=1920, height=1080), refresh_rate=60)
            if m is monitor_a else None
        )
    monkeypatch.setattr(module, 'glfw', glfw)
    observed = module.window_refresh_rate_hz(object())
    assert observed is None

    # Fixed-rate startup rejects unavailable display rate before trigger/paradigm setup.
    stim = Stimulator(settings_snapshot={})
    mock_renderer = MagicMock()
    mock_renderer.initialize.return_value = None
    mock_renderer.shutdown.return_value = None
    mock_renderer.refresh_rate_hz.return_value = observed
    mock_trigger = MagicMock()
    mock_paradigm = MagicMock()
    mock_paradigm.required_refresh_rate_hz = 60.0
    mock_loop = MagicMock()
    mock_loop.run_async = AsyncMock()
    stim._load_trigger = MagicMock(return_value=mock_trigger)
    stim._load_paradigm = MagicMock(return_value=mock_paradigm)
    with patch("omnibci.infrastructure.stimulation.stimulator._create_renderer", return_value=mock_renderer), \
         patch("omnibci.infrastructure.stimulation.stimulator.RenderLoop", return_value=mock_loop):
        with pytest.raises(RuntimeError, match="60 Hz"):
            asyncio.run(stim.start_async())
    mock_trigger.setup.assert_not_called()
    mock_paradigm.setup.assert_not_called()

    # Open-rate paradigm (required_refresh_rate_hz=None) still proceeds cleanly.
    stim_open = Stimulator(settings_snapshot={})
    mock_renderer.reset_mock()
    mock_trigger.reset_mock()
    mock_trigger.setup.return_value = mock_trigger.clear.return_value = mock_trigger.teardown.return_value = None
    mock_paradigm_open = MagicMock()
    mock_paradigm_open.required_refresh_rate_hz = None
    mock_paradigm_open.setup.return_value = mock_paradigm_open.teardown.return_value = None
    stim_open._load_trigger = MagicMock(return_value=mock_trigger)
    stim_open._load_paradigm = MagicMock(return_value=mock_paradigm_open)
    with patch("omnibci.infrastructure.stimulation.stimulator._create_renderer", return_value=mock_renderer), \
         patch("omnibci.infrastructure.stimulation.stimulator.RenderLoop", return_value=mock_loop):
        asyncio.run(stim_open.start_async())
    mock_paradigm_open.setup.assert_called_once()


def test_window_viewport_size_handles_normal_and_minimized_dimensions(monkeypatch):
    from omnibci.infrastructure.stimulation.ui import window as module
    glfw = Mock()
    monkeypatch.setattr(module, 'glfw', glfw)

    assert module.window_viewport_size(None) == (0, 0)

    glfw.get_framebuffer_size.return_value = (1920, 1080)
    assert module.window_viewport_size(object()) == (1920, 1080)

    glfw.get_framebuffer_size.return_value = (0, 0)
    assert module.window_viewport_size(object()) == (0, 0)


def test_both_renderer_adapters_expose_viewport_size_and_refresh_rate(monkeypatch):
    from omnibci.infrastructure.stimulation.adapters import moderngl_renderer, pyopengl_renderer

    py_renderer = pyopengl_renderer.PyOpenGLRenderer()
    with pytest.raises(RuntimeError, match='closed or not initialized'):
        _ = py_renderer.viewport_size
    with pytest.raises(RuntimeError, match='closed or not initialized'):
        py_renderer.refresh_rate_hz()

    handle = object()
    win = Mock()
    win.get_window.return_value = handle
    py_renderer._ready = True
    py_renderer._win = win
    monkeypatch.setattr(pyopengl_renderer, 'window_viewport_size', lambda w: (0, 0) if w is handle else (1, 1))
    monkeypatch.setattr(pyopengl_renderer, 'window_refresh_rate_hz', lambda w: 60.0 if w is handle else None)
    assert py_renderer.viewport_size == (0, 0)
    assert py_renderer.refresh_rate_hz() == 60.0

    mgl_renderer = moderngl_renderer.ModernGLRenderer()
    with pytest.raises(RuntimeError, match='closed or not initialized'):
        _ = mgl_renderer.viewport_size
    with pytest.raises(RuntimeError, match='closed or not initialized'):
        mgl_renderer.refresh_rate_hz()

    mgl_renderer._ready = True
    mgl_renderer._window = handle
    monkeypatch.setattr(moderngl_renderer, 'window_viewport_size', lambda w: (1280, 720) if w is handle else (0, 0))
    monkeypatch.setattr(moderngl_renderer, 'window_refresh_rate_hz', lambda w: 120.0 if w is handle else None)
    assert mgl_renderer.viewport_size == (1280, 720)
    assert mgl_renderer.refresh_rate_hz() == 120.0

    monkeypatch.setattr(moderngl_renderer, 'window_viewport_size', lambda w: (0, 0))
    assert mgl_renderer.viewport_size == (0, 0)
