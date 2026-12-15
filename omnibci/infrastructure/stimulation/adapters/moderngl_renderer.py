#!/usr/bin/env python
# -*- coding: utf-8 -*-
# @Author   : lincker <haolin.d.wu@gmail.com>
"""ModernGL adapter — implements Renderer protocol via moderngl + GLFW.

Advantages over PyOpenGLRenderer:
- Reusable dynamic VBOs: one ``vbo.write()`` per draw, no per-draw VAO/VBO
  creation and deletion.
- Object-oriented moderngl API: no ctypes, no manual attrib pointers.
- GLSL shaders are identical to PyOpenGLRenderer — zero shader divergence.

Requires:
    pip install moderngl pyglfw
"""
from __future__ import annotations

import sys
from typing import Any

import numpy as np
import moderngl as mgl
import glfw

from omnibci.domain.ports.renderer import (
    ColorLike, RectLike, TextureHandle, coerce_color, coerce_rect,
)
from omnibci.infrastructure.stimulation.ui.window import (
    window_refresh_rate_hz, window_viewport_size,
)


# ---------------------------------------------------------------------------
# GLSL sources (identical to PyOpenGLRenderer)
# ---------------------------------------------------------------------------

_VERT_TEXTURE = """
#version 330 core
in vec2 aPos;
in vec2 aTexCoord;
out vec2 vTexCoord;
void main() {
    gl_Position = vec4(aPos, 0.0, 1.0);
    vTexCoord   = aTexCoord;
}
"""

_FRAG_TEXTURE = """
#version 330 core
in  vec2 vTexCoord;
out vec4 FragColor;
uniform sampler2D uTexture;
void main() {
    FragColor = texture(uTexture, vTexCoord);
}
"""

_VERT_COLOR = """
#version 330 core
in vec2 aPos;
void main() {
    gl_Position = vec4(aPos, 0.0, 1.0);
}
"""

_FRAG_COLOR = """
#version 330 core
out vec4 FragColor;
uniform vec4 uColor;
void main() {
    FragColor = uColor;
}
"""

_INDICES = np.array([0, 1, 2, 2, 3, 0], dtype=np.uint32)


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------

class ModernGLRenderer:
    """Renderer backed by moderngl (OpenGL 3.3 Core Profile) + GLFW."""

    def __init__(self) -> None:
        self._glfw_started = False
        self._window = None
        self._textures: dict[TextureHandle, mgl.Texture] = {}
        self._texture_owner = object()
        self._started = False
        self._ready = False
        self._closed = False
        self._shutdown_error: ExceptionGroup[Exception] | None = None
        self._ctx: Any = None
        self._prog_tex: Any = None
        self._prog_col: Any = None
        self._ibo: Any = None
        self._vbo_tex: Any = None
        self._vbo_col: Any = None
        self._vao_tex: Any = None
        self._vao_col: Any = None

    # ── Lifecycle ──────────────────────────────────────────────────────────

    def initialize(self, width: int, height: int, title: str) -> None:
        if self._started or self._closed:
            raise RuntimeError("Renderer already started or closed")
        self._started = True
        self._glfw_started = True
        if not glfw.init():
            raise RuntimeError("glfw.init() failed")

        glfw.window_hint(glfw.CONTEXT_VERSION_MAJOR, 3)
        glfw.window_hint(glfw.CONTEXT_VERSION_MINOR, 3)
        glfw.window_hint(glfw.OPENGL_PROFILE, glfw.OPENGL_CORE_PROFILE)
        glfw.window_hint(glfw.RESIZABLE, glfw.FALSE)
        if sys.platform == "darwin":
            glfw.window_hint(glfw.OPENGL_FORWARD_COMPAT, True)

        self._window = glfw.create_window(width, height, title, None, None)
        if not self._window:
            raise RuntimeError("glfw.create_window() failed")

        glfw.make_context_current(self._window)
        glfw.swap_interval(1)           # VSync: lock to display refresh rate
        glfw.set_window_pos(self._window, 0, 0)

        # moderngl wraps the current GL context
        self._ctx = mgl.create_context()
        self._ctx.enable(mgl.BLEND)
        self._ctx.blend_func = mgl.SRC_ALPHA, mgl.ONE_MINUS_SRC_ALPHA

        # Compile programs
        self._prog_tex = self._ctx.program(
            vertex_shader=_VERT_TEXTURE,
            fragment_shader=_FRAG_TEXTURE,
        )
        self._prog_col = self._ctx.program(
            vertex_shader=_VERT_COLOR,
            fragment_shader=_FRAG_COLOR,
        )

        # Shared index buffer (two CCW triangles per quad)
        self._ibo = self._ctx.buffer(_INDICES.tobytes())

        # Reusable dynamic VBOs — written fresh on each draw call.
        # Textured quad: 4 verts × [x, y, u, v] = 64 bytes
        self._vbo_tex = self._ctx.buffer(reserve=4 * 4 * 4, dynamic=True)
        # Colored quad:  4 verts × [x, y]        = 32 bytes
        self._vbo_col = self._ctx.buffer(reserve=4 * 2 * 4, dynamic=True)

        self._vao_tex = self._ctx.vertex_array(
            self._prog_tex,
            [(self._vbo_tex, "2f 2f", "aPos", "aTexCoord")],
            self._ibo,
        )
        self._vao_col = self._ctx.vertex_array(
            self._prog_col,
            [(self._vbo_col, "2f", "aPos")],
            self._ibo,
        )

        self._ready = True

    def shutdown(self) -> None:
        if self._shutdown_error is not None:
            raise self._shutdown_error
        if self._closed:
            return
        errors = []
        resources = list(self._textures.values()) + [getattr(self, name) for name in (
            "_vao_tex", "_vao_col", "_vbo_tex", "_vbo_col", "_ibo", "_prog_tex", "_prog_col", "_ctx")]
        for resource in resources:
            if resource is not None:
                try:
                    resource.release()
                except Exception as exc:
                    errors.append(exc)
        if self._window:
            try:
                glfw.destroy_window(self._window)
            except Exception as exc:
                errors.append(exc)
        if self._glfw_started:
            try:
                glfw.terminate()
            except Exception as exc:
                errors.append(exc)
        self._closed = True
        self._textures.clear()
        if errors:
            self._shutdown_error = ExceptionGroup("ModernGL resource cleanup failed", errors)
            raise self._shutdown_error

    # ── Window ─────────────────────────────────────────────────────────────

    def poll_events(self) -> None:
        self._ensure_open()
        glfw.poll_events()

    def should_close(self) -> bool:
        self._ensure_open()
        return glfw.window_should_close(self._window)

    @property
    def viewport_size(self) -> tuple[int, int]:
        self._ensure_open()
        return window_viewport_size(self._window)

    def refresh_rate_hz(self) -> float | None:
        self._ensure_open()
        return window_refresh_rate_hz(self._window)

    def end_frame(self) -> None:
        self._ensure_open()
        glfw.swap_buffers(self._window)

    # ── Texture management ──────────────────────────────────────────────────

    def upload_texture(self, image: np.ndarray) -> TextureHandle:
        """Upload an H×W luminance, RGB, or RGBA image."""
        self._ensure_open()
        if not isinstance(image, np.ndarray):
            raise TypeError("Texture image must be a numpy.ndarray")
        if image.dtype != np.uint8:
            raise TypeError(f"Texture image dtype must be uint8, got {image.dtype}")
        if image.ndim != 3 or min(image.shape[:2]) <= 0 or image.shape[2] not in (1, 3, 4):
            raise ValueError(
                "Texture image shape must be positive-size (H, W, C) with C in (1, 3, 4), "
                f"got {image.shape}"
            )
        image = np.ascontiguousarray(image)
        h, w, components = image.shape
        tex = self._ctx.texture((w, h), components, image.tobytes())
        handle = TextureHandle(_owner=self._texture_owner)
        self._textures[handle] = tex
        try:
            tex.filter = (mgl.NEAREST, mgl.NEAREST)
            if components == 1:
                tex.swizzle = "RRR1"
        except BaseException as failure:
            try:
                self.release_texture(handle)
            except BaseException as cleanup:
                raise BaseExceptionGroup("Texture upload and cleanup failed", [failure, cleanup])
            raise
        return handle

    def _ensure_open(self) -> None:
        if self._closed or not self._ready:
            raise RuntimeError("Renderer is closed or not initialized")

    def _check_handle(self, handle: TextureHandle) -> None:
        self._ensure_open()
        if not isinstance(handle, TextureHandle) or handle._owner is not self._texture_owner:
            raise ValueError("Texture handle belongs to another surface")

    def release_texture(self, handle: TextureHandle) -> None:
        self._check_handle(handle)
        tex = self._textures.get(handle)
        if tex is not None:
            tex.release()
            del self._textures[handle]

    # ── Drawing ─────────────────────────────────────────────────────────────

    def clear(self, color: ColorLike = (0.0, 0.0, 0.0, 1.0)) -> None:
        self._ensure_open()
        resolved = coerce_color(color)
        self._ctx.clear(resolved.r, resolved.g, resolved.b, resolved.a)

    def draw_texture(self, handle: TextureHandle, rect: RectLike) -> None:
        self._check_handle(handle)
        if handle not in self._textures:
            raise ValueError("Texture handle has been released")
        resolved_rect = coerce_rect(rect)
        x, y, w, h = resolved_rect.x, resolved_rect.y, resolved_rect.w, resolved_rect.h
        verts = np.array([
            x,     y,     0.0, 0.0,   # bottom-left
            x + w, y,     1.0, 0.0,   # bottom-right
            x + w, y + h, 1.0, 1.0,   # top-right
            x,     y + h, 0.0, 1.0,   # top-left
        ], dtype=np.float32)
        self._vbo_tex.write(verts.tobytes())
        self._textures[handle].use(location=0)
        self._prog_tex["uTexture"].value = 0
        self._vao_tex.render(mgl.TRIANGLES)

    def draw_rect(self, rect: RectLike, color: ColorLike) -> None:
        self._ensure_open()
        resolved_rect = coerce_rect(rect)
        resolved_color = coerce_color(color)
        x, y, w, h = resolved_rect.x, resolved_rect.y, resolved_rect.w, resolved_rect.h
        verts = np.array([
            x,     y,
            x + w, y,
            x + w, y + h,
            x,     y + h,
        ], dtype=np.float32)
        self._vbo_col.write(verts.tobytes())
        self._prog_col["uColor"].value = (
            resolved_color.r, resolved_color.g, resolved_color.b, resolved_color.a,
        )
        self._vao_col.render(mgl.TRIANGLES)
