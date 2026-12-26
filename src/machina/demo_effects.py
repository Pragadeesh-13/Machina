"""Cinematic Playwright cursor, click ripple, and smooth zoom helpers.

Provides a self-contained, idempotent JavaScript overlay (no external assets
or CDNs) along with Python easing, motion-path, zoom-clamping, and pointer
orchestration helpers for PR walkthrough videos.
"""

from __future__ import annotations

import json
import logging
import math
from typing import Any

_LOGGER = logging.getLogger(__name__)

__all__ = [
    "CinematicPointer",
    "attach_cinematic_effects",
    "build_cinematic_overlay_script",
    "build_motion_path",
    "clamp_zoom_params",
    "cubic_ease_in_out",
]


def _require_finite(value: float, name: str) -> float:
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be a finite number, got {value!r}.")
    return fval


def cubic_ease_in_out(t: float) -> float:
    """Compute a smooth cubic ease-in-out factor for human-like cursor motion."""
    val = _require_finite(t, "t")
    if val <= 0.0:
        return 0.0
    if val >= 1.0:
        return 1.0
    if val < 0.5:
        return 4.0 * val * val * val
    return 1.0 - ((-2.0 * val + 2.0) ** 3) / 2.0


def build_motion_path(
    start: tuple[float, float],
    end: tuple[float, float],
    *,
    steps: int = 18,
) -> list[tuple[float, float]]:
    """Build an eased sequence of ``(x, y)`` coordinates from ``start`` to ``end``."""
    if steps < 1:
        raise ValueError(f"steps must be >= 1, got {steps!r}.")

    sx = _require_finite(start[0], "start[0]")
    sy = _require_finite(start[1], "start[1]")
    ex = _require_finite(end[0], "end[0]")
    ey = _require_finite(end[1], "end[1]")

    end_pt = (ex, ey)
    if steps == 1:
        return [end_pt]
    if sx == ex and sy == ey:
        return [end_pt for _ in range(steps)]

    dx = ex - sx
    dy = ey - sy
    path: list[tuple[float, float]] = []
    for i in range(1, steps + 1):
        if i == steps:
            path.append(end_pt)
        else:
            factor = cubic_ease_in_out(i / steps)
            path.append((sx + dx * factor, sy + dy * factor))
    return path


def clamp_zoom_params(
    x: float,
    y: float,
    scale: float,
    *,
    viewport_width: int = 1280,
    viewport_height: int = 720,
    min_scale: float = 1.0,
    max_scale: float = 2.5,
) -> tuple[float, float, float]:
    """Clamp focal point ``(x, y)`` to viewport bounds and ``scale`` to ``[min_scale, max_scale]``."""
    if viewport_width <= 0:
        raise ValueError(f"viewport_width must be > 0, got {viewport_width!r}.")
    if viewport_height <= 0:
        raise ValueError(f"viewport_height must be > 0, got {viewport_height!r}.")

    fx = _require_finite(x, "x")
    fy = _require_finite(y, "y")
    fscale = _require_finite(scale, "scale")
    fmin = _require_finite(min_scale, "min_scale")
    fmax = _require_finite(max_scale, "max_scale")

    if fmin <= 0.0:
        raise ValueError(f"min_scale must be > 0, got {min_scale!r}.")
    if fmax < fmin:
        raise ValueError(f"max_scale ({max_scale!r}) must be >= min_scale ({min_scale!r}).")

    clamped_x = min(max(fx, 0.0), float(viewport_width))
    clamped_y = min(max(fy, 0.0), float(viewport_height))
    clamped_scale = min(max(fscale, fmin), fmax)
    return (clamped_x, clamped_y, clamped_scale)


def build_cinematic_overlay_script(
    *,
    accent_color: str = "#38bdf8",
    cursor_size: int = 24,
    ripple_duration_ms: int = 520,
    zoom_duration_ms: int = 550,
) -> str:
    """Return a self-contained, idempotent JS snippet for cursor, ripple, and zoom effects."""
    if not isinstance(accent_color, str) or not accent_color.strip():
        raise ValueError("accent_color must be a non-empty string.")
    if cursor_size < 8 or cursor_size > 128:
        raise ValueError(f"cursor_size must be between 8 and 128, got {cursor_size!r}.")
    if ripple_duration_ms <= 0:
        raise ValueError(f"ripple_duration_ms must be > 0, got {ripple_duration_ms!r}.")
    if zoom_duration_ms <= 0:
        raise ValueError(f"zoom_duration_ms must be > 0, got {zoom_duration_ms!r}.")

    accent_json = json.dumps(accent_color.strip())
    cursor_size_json = json.dumps(int(cursor_size))
    ripple_ms_json = json.dumps(int(ripple_duration_ms))
    zoom_ms_json = json.dumps(int(zoom_duration_ms))

    return f"""(() => {{
  if (window.__machinaDemo) {{
    return window.__machinaDemo;
  }}

  const ACCENT_COLOR = {accent_json};
  const CURSOR_SIZE = {cursor_size_json};
  const RIPPLE_DURATION_MS = {ripple_ms_json};
  const DEFAULT_ZOOM_DURATION_MS = {zoom_ms_json};
  const MIN_SCALE = 1.0;
  const MAX_SCALE = 2.5;

  const state = {{
    x: Math.round((window.innerWidth || 1280) / 2),
    y: Math.round((window.innerHeight || 720) / 2),
    scale: 1.0,
    clicks: 0,
    enabled: true,
  }};

  let cursorEl = null;
  let styleEl = null;
  let lastRippleTime = 0;
  let lastRippleX = -9999;
  let lastRippleY = -9999;
  let pressTimer = null;

  function ensureStyle() {{
    if (styleEl && styleEl.isConnected) return styleEl;
    const existing = document.getElementById("__machina_demo_style__");
    if (existing) {{
      styleEl = existing;
      return styleEl;
    }}
    const head = document.head || document.documentElement;
    if (!head) return null;
    styleEl = document.createElement("style");
    styleEl.id = "__machina_demo_style__";
    styleEl.textContent = `
      @keyframes __machina_ripple_expand__ {{
        0% {{
          transform: translate(-50%, -50%) scale(0.18);
          opacity: 0.92;
        }}
        100% {{
          transform: translate(-50%, -50%) scale(1.95);
          opacity: 0;
        }}
      }}
      #__machina_cursor__ {{
        position: fixed;
        top: 0;
        left: 0;
        width: ${{CURSOR_SIZE}}px;
        height: ${{CURSOR_SIZE}}px;
        pointer-events: none;
        z-index: 2147483647;
        transform-origin: 3px 2px;
        will-change: transform, opacity;
        transition: opacity 160ms ease;
        filter: drop-shadow(0 2px 6px rgba(15, 23, 42, 0.55));
      }}
      #__machina_cursor__ svg {{
        display: block;
        width: 100%;
        height: 100%;
      }}
      .__machina_ripple__ {{
        position: fixed;
        width: ${{Math.max(28, Math.round(CURSOR_SIZE * 1.9))}}px;
        height: ${{Math.max(28, Math.round(CURSOR_SIZE * 1.9))}}px;
        border-radius: 9999px;
        pointer-events: none;
        z-index: 2147483646;
        border: 3px solid ${{ACCENT_COLOR}};
        background: radial-gradient(circle, rgba(255, 255, 255, 0.28) 0%, transparent 72%);
        box-shadow: 0 0 12px ${{ACCENT_COLOR}};
        animation: __machina_ripple_expand__ ${{RIPPLE_DURATION_MS}}ms cubic-bezier(0.22, 1, 0.36, 1) forwards;
        will-change: transform, opacity;
      }}
    `;
    head.appendChild(styleEl);
    return styleEl;
  }}

  function buildCursorSvg() {{
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none");
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("d", "M4 2L20 11.2L12.6 13.4L9.2 21L4 2Z");
    path.setAttribute("fill", ACCENT_COLOR);
    path.setAttribute("stroke", "#0f172a");
    path.setAttribute("stroke-width", "1.75");
    path.setAttribute("stroke-linejoin", "round");
    svg.appendChild(path);
    return svg;
  }}

  function applyCursorTransform(pressed) {{
    if (!cursorEl) return;
    const scaleStr = pressed ? " scale(0.84)" : "";
    cursorEl.style.transform = `translate3d(${{state.x}}px, ${{state.y}}px, 0)${{scaleStr}}`;
  }}

  function ensureCursor() {{
    ensureStyle();
    if (cursorEl && cursorEl.isConnected) return cursorEl;
    const existing = document.getElementById("__machina_cursor__");
    if (existing) {{
      cursorEl = existing;
      return cursorEl;
    }}
    if (!document.body) return null;
    cursorEl = document.createElement("div");
    cursorEl.id = "__machina_cursor__";
    cursorEl.style.pointerEvents = "none";
    cursorEl.style.zIndex = "2147483647";
    cursorEl.style.opacity = state.enabled ? "1" : "0";
    cursorEl.appendChild(buildCursorSvg());
    document.body.appendChild(cursorEl);
    applyCursorTransform(false);
    return cursorEl;
  }}

  function spawnRipple(x, y, force) {{
    if (!state.enabled) return;
    if (!ensureCursor()) return;
    const now = Date.now();
    const dx = x - lastRippleX;
    const dy = y - lastRippleY;
    if (!force && now - lastRippleTime < 40 && dx * dx + dy * dy <= 4) {{
      return;
    }}
    lastRippleTime = now;
    lastRippleX = x;
    lastRippleY = y;

    const ripple = document.createElement("div");
    ripple.className = "__machina_ripple__";
    ripple.style.left = `${{x}}px`;
    ripple.style.top = `${{y}}px`;
    ripple.style.pointerEvents = "none";
    document.body.appendChild(ripple);
    window.setTimeout(() => {{
      if (ripple.parentNode) {{
        ripple.parentNode.removeChild(ripple);
      }}
    }}, RIPPLE_DURATION_MS + 40);
  }}

  function pulsePress() {{
    applyCursorTransform(true);
    if (pressTimer !== null) {{
      window.clearTimeout(pressTimer);
    }}
    pressTimer = window.setTimeout(() => {{
      pressTimer = null;
      applyCursorTransform(false);
    }}, 140);
  }}

  function clampNumber(val, lo, hi) {{
    const num = Number(val);
    if (!Number.isFinite(num)) return lo;
    return Math.min(Math.max(num, lo), hi);
  }}

  function moveTo(x, y) {{
    if (Number.isFinite(Number(x))) state.x = Number(x);
    if (Number.isFinite(Number(y))) state.y = Number(y);
    ensureCursor();
    applyCursorTransform(false);
    return {{ x: state.x, y: state.y }};
  }}

  function click(x, y) {{
    moveTo(x, y);
    state.clicks += 1;
    pulsePress();
    spawnRipple(state.x, state.y, true);
    return {{ x: state.x, y: state.y, clicks: state.clicks }};
  }}

  function zoomTo(x, y, scale, durationMs) {{
    const vw = window.innerWidth || 1280;
    const vh = window.innerHeight || 720;
    const cx = clampNumber(x, 0, vw);
    const cy = clampNumber(y, 0, vh);
    const cscale = clampNumber(scale, MIN_SCALE, MAX_SCALE);
    const dur = Number.isFinite(Number(durationMs)) && Number(durationMs) >= 0
      ? Number(durationMs)
      : DEFAULT_ZOOM_DURATION_MS;

    const root = document.documentElement;
    if (root) {{
      root.style.transition = `transform ${{dur}}ms cubic-bezier(0.22, 1, 0.36, 1), transform-origin ${{dur}}ms cubic-bezier(0.22, 1, 0.36, 1)`;
      root.style.transformOrigin = `${{cx}}px ${{cy}}px`;
      root.style.transform = `scale(${{cscale}})`;
    }}
    state.scale = cscale;
    return {{ x: cx, y: cy, scale: cscale, durationMs: dur }};
  }}

  function zoomOut(durationMs) {{
    const dur = Number.isFinite(Number(durationMs)) && Number(durationMs) >= 0
      ? Number(durationMs)
      : DEFAULT_ZOOM_DURATION_MS;
    const root = document.documentElement;
    if (root) {{
      root.style.transition = `transform ${{dur}}ms cubic-bezier(0.22, 1, 0.36, 1), transform-origin ${{dur}}ms cubic-bezier(0.22, 1, 0.36, 1)`;
      root.style.transform = "scale(1)";
    }}
    state.scale = 1.0;
    return {{ scale: 1.0, durationMs: dur }};
  }}

  function getState() {{
    return {{
      x: state.x,
      y: state.y,
      scale: state.scale,
      clicks: state.clicks,
      enabled: state.enabled,
    }};
  }}

  function setEnabled(enabled) {{
    state.enabled = Boolean(enabled);
    if (cursorEl) {{
      cursorEl.style.opacity = state.enabled ? "1" : "0";
      cursorEl.style.display = state.enabled ? "block" : "none";
    }}
    return state.enabled;
  }}

  function onMouseMove(evt) {{
    if (!state.enabled) return;
    moveTo(evt.clientX, evt.clientY);
  }}

  function onPress(evt) {{
    if (!state.enabled) return;
    moveTo(evt.clientX, evt.clientY);
    state.clicks += 1;
    pulsePress();
    spawnRipple(evt.clientX, evt.clientY, false);
  }}

  function onRelease() {{
    if (!state.enabled) return;
    applyCursorTransform(false);
  }}

  window.addEventListener("mousemove", onMouseMove, {{ capture: true, passive: true }});
  window.addEventListener("pointerdown", onPress, {{ capture: true, passive: true }});
  window.addEventListener("mousedown", onPress, {{ capture: true, passive: true }});
  window.addEventListener("mouseup", onRelease, {{ capture: true, passive: true }});

  if (document.body) {{
    ensureCursor();
  }} else {{
    document.addEventListener("DOMContentLoaded", ensureCursor, {{ once: true }});
  }}

  const api = {{
    moveTo,
    click,
    zoomTo,
    zoomOut,
    getState,
    setEnabled,
  }};
  window.__machinaDemo = api;
  return api;
}})();"""


def attach_cinematic_effects(
    page: Any,
    *,
    accent_color: str = "#38bdf8",
    cursor_size: int = 24,
    ripple_duration_ms: int = 520,
    zoom_duration_ms: int = 550,
) -> None:
    """Attach the cinematic overlay script to future and current page documents."""
    script = build_cinematic_overlay_script(
        accent_color=accent_color,
        cursor_size=cursor_size,
        ripple_duration_ms=ripple_duration_ms,
        zoom_duration_ms=zoom_duration_ms,
    )
    page.add_init_script(script)
    try:
        page.evaluate(script)
    except Exception as exc:  # noqa: BLE001
        # Already-loaded evaluation can legitimately fail on about:blank or before navigation.
        _LOGGER.debug("Skipping immediate cinematic overlay eval: %s", exc)


class CinematicPointer:
    """Orchestrates smooth eased cursor motion, click ripples, and zoom on a Playwright page."""

    def __init__(
        self,
        page: Any,
        *,
        viewport: tuple[int, int] = (1280, 720),
        start: tuple[float, float] = (640.0, 360.0),
        zoom_scale: float = 1.35,
        zoom_duration_ms: int = 550,
        ripple_duration_ms: int = 520,
        auto_zoom_on_click: bool = True,
    ) -> None:
        if viewport[0] <= 0 or viewport[1] <= 0:
            raise ValueError(f"viewport dimensions must be > 0, got {viewport!r}.")
        fzoom = _require_finite(zoom_scale, "zoom_scale")
        if fzoom < 1.0 or fzoom > 2.5:
            raise ValueError(f"zoom_scale must be in [1.0, 2.5], got {zoom_scale!r}.")
        if zoom_duration_ms <= 0:
            raise ValueError(f"zoom_duration_ms must be > 0, got {zoom_duration_ms!r}.")
        if ripple_duration_ms <= 0:
            raise ValueError(f"ripple_duration_ms must be > 0, got {ripple_duration_ms!r}.")

        start_x = _require_finite(start[0], "start[0]")
        start_y = _require_finite(start[1], "start[1]")

        self.page = page
        self.viewport = (int(viewport[0]), int(viewport[1]))
        self.position: tuple[float, float] = (start_x, start_y)
        self.zoom_scale = fzoom
        self.zoom_duration_ms = int(zoom_duration_ms)
        self.ripple_duration_ms = int(ripple_duration_ms)
        self.auto_zoom_on_click = bool(auto_zoom_on_click)

    def move_to(
        self,
        x: float,
        y: float,
        *,
        steps: int = 18,
        step_delay_ms: int = 12,
    ) -> tuple[float, float]:
        """Move the pointer smoothly along a cubic-eased path to ``(x, y)``."""
        if steps < 1:
            raise ValueError(f"steps must be >= 1, got {steps!r}.")
        if step_delay_ms < 0:
            raise ValueError(f"step_delay_ms must be >= 0, got {step_delay_ms!r}.")

        tx = _require_finite(x, "x")
        ty = _require_finite(y, "y")

        points = build_motion_path(self.position, (tx, ty), steps=steps)
        for px, py in points:
            self.page.mouse.move(px, py)
            if step_delay_ms > 0:
                self.page.wait_for_timeout(step_delay_ms)

        self.position = (tx, ty)
        return self.position

    def zoom_to(
        self,
        x: float,
        y: float,
        *,
        scale: float | None = None,
        duration_ms: int | None = None,
    ) -> tuple[float, float, float]:
        """Smoothly zoom toward clamped focal point ``(x, y)``."""
        if duration_ms is not None and duration_ms < 0:
            raise ValueError(f"duration_ms must be >= 0, got {duration_ms!r}.")

        dur = self.zoom_duration_ms if duration_ms is None else int(duration_ms)
        target_scale = self.zoom_scale if scale is None else scale
        cx, cy, cscale = clamp_zoom_params(
            x,
            y,
            target_scale,
            viewport_width=self.viewport[0],
            viewport_height=self.viewport[1],
        )
        self.page.evaluate(
            f"window.__machinaDemo && window.__machinaDemo.zoomTo({cx}, {cy}, {cscale}, {dur})"
        )
        if dur > 0:
            self.page.wait_for_timeout(dur)
        return (cx, cy, cscale)

    def zoom_out(self, *, duration_ms: int | None = None) -> None:
        """Smoothly reset zoom back to ``scale(1)``."""
        if duration_ms is not None and duration_ms < 0:
            raise ValueError(f"duration_ms must be >= 0, got {duration_ms!r}.")

        dur = self.zoom_duration_ms if duration_ms is None else int(duration_ms)
        self.page.evaluate(f"window.__machinaDemo && window.__machinaDemo.zoomOut({dur})")
        if dur > 0:
            self.page.wait_for_timeout(dur)

    def click_at(
        self,
        x: float,
        y: float,
        *,
        zoom: bool | None = None,
        zoom_scale: float | None = None,
        hold_after_ms: int = 650,
        steps: int = 18,
    ) -> tuple[float, float]:
        """Move smoothly to ``(x, y)``, optionally zoom in, click, hold, and zoom out."""
        if hold_after_ms < 0:
            raise ValueError(f"hold_after_ms must be >= 0, got {hold_after_ms!r}.")
        if steps < 1:
            raise ValueError(f"steps must be >= 1, got {steps!r}.")

        tx, ty = self.move_to(x, y, steps=steps)
        do_zoom = self.auto_zoom_on_click if zoom is None else bool(zoom)
        if do_zoom:
            self.zoom_to(tx, ty, scale=zoom_scale)

        self.page.mouse.click(tx, ty)
        if hold_after_ms > 0:
            self.page.wait_for_timeout(hold_after_ms)
        if do_zoom:
            self.zoom_out()
        return (tx, ty)

    def click_locator(
        self,
        locator: Any,
        *,
        zoom: bool | None = None,
        zoom_scale: float | None = None,
        hold_after_ms: int = 650,
        steps: int = 18,
    ) -> tuple[float, float]:
        """Scroll locator into view if supported, then click its center via :meth:`click_at`."""
        scroll = getattr(locator, "scroll_into_view_if_needed", None)
        if callable(scroll):
            scroll()

        box = locator.bounding_box()
        if (
            box is None
            or "x" not in box
            or "y" not in box
            or "width" not in box
            or "height" not in box
            or box["width"] is None
            or box["height"] is None
            or box["width"] <= 0
            or box["height"] <= 0
        ):
            raise ValueError("Locator has no visible bounding box.")

        cx = float(box["x"]) + float(box["width"]) / 2.0
        cy = float(box["y"]) + float(box["height"]) / 2.0
        return self.click_at(
            cx,
            cy,
            zoom=zoom,
            zoom_scale=zoom_scale,
            hold_after_ms=hold_after_ms,
            steps=steps,
        )
