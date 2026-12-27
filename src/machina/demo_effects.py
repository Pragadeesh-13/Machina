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
    "TerminalDriver",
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


def _require_positive_int(value: int, name: str) -> int:
    if value <= 0:
        raise ValueError(f"{name} must be > 0, got {value!r}.")
    return int(value)


def _require_min_int(value: int, minimum: int, name: str) -> int:
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value!r}.")
    return int(value)


def _validate_overlay_params(
    accent_color: str,
    cursor_size: int,
    ripple_duration_ms: int,
    zoom_duration_ms: int,
) -> tuple[str, str, str, str]:
    """Validate overlay parameters and return their JSON-encoded JS literals."""
    if not isinstance(accent_color, str) or not accent_color.strip():
        raise ValueError("accent_color must be a non-empty string.")
    if cursor_size < 8 or cursor_size > 128:
        raise ValueError(f"cursor_size must be between 8 and 128, got {cursor_size!r}.")
    ripple_ms = _require_positive_int(ripple_duration_ms, "ripple_duration_ms")
    zoom_ms = _require_positive_int(zoom_duration_ms, "zoom_duration_ms")
    return (
        json.dumps(accent_color.strip()),
        json.dumps(int(cursor_size)),
        json.dumps(ripple_ms),
        json.dumps(zoom_ms),
    )


_OVERLAY_STYLE_JS = """  function ensureStyle() {
    if (styleEl && styleEl.isConnected) return styleEl;
    const existing = document.getElementById("__machina_demo_style__");
    if (existing) {
      styleEl = existing;
      return styleEl;
    }
    const head = document.head || document.documentElement;
    if (!head) return null;
    styleEl = document.createElement("style");
    styleEl.id = "__machina_demo_style__";
    styleEl.textContent = `
      @keyframes __machina_ripple_expand__ {
        0% {
          transform: translate(-50%, -50%) scale(0.18);
          opacity: 0.92;
        }
        100% {
          transform: translate(-50%, -50%) scale(1.95);
          opacity: 0;
        }
      }
      #__machina_cursor__ {
        position: fixed;
        top: 0;
        left: 0;
        width: ${CURSOR_SIZE}px;
        height: ${CURSOR_SIZE}px;
        pointer-events: none;
        z-index: 2147483647;
        transform-origin: 3px 2px;
        will-change: transform, opacity;
        transition: opacity 160ms ease;
        filter: drop-shadow(0 2px 6px rgba(15, 23, 42, 0.55));
      }
      #__machina_cursor__ svg {
        display: block;
        width: 100%;
        height: 100%;
      }
      .__machina_ripple__ {
        position: fixed;
        width: ${Math.max(28, Math.round(CURSOR_SIZE * 1.9))}px;
        height: ${Math.max(28, Math.round(CURSOR_SIZE * 1.9))}px;
        border-radius: 9999px;
        pointer-events: none;
        z-index: 2147483646;
        border: 3px solid ${ACCENT_COLOR};
        background: radial-gradient(circle, rgba(255, 255, 255, 0.28) 0%, transparent 72%);
        box-shadow: 0 0 12px ${ACCENT_COLOR};
        animation: __machina_ripple_expand__ ${RIPPLE_DURATION_MS}ms cubic-bezier(0.22, 1, 0.36, 1) forwards;
        will-change: transform, opacity;
      }
      #__machina_caption__ {
        position: fixed;
        left: 50%;
        bottom: 18px;
        transform: translateX(-50%);
        max-width: 82%;
        padding: 8px 18px;
        border-radius: 9999px;
        background: rgba(15, 23, 42, 0.90);
        border: 1.5px solid ${ACCENT_COLOR};
        color: #f8fafc;
        font: 600 14px/1.35 system-ui, -apple-system, "Segoe UI", sans-serif;
        letter-spacing: 0.01em;
        box-shadow: 0 6px 24px rgba(0, 0, 0, 0.45);
        pointer-events: none;
        z-index: 2147483645;
        opacity: 0;
        transition: opacity 180ms ease;
        white-space: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
      }
    `;
    head.appendChild(styleEl);
    return styleEl;
  }"""

_OVERLAY_DOM_JS = """  function buildCursorSvg() {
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
  }

  function applyCursorTransform(pressed) {
    if (!cursorEl) return;
    const scaleStr = pressed ? " scale(0.84)" : "";
    cursorEl.style.transform = `translate3d(${state.x}px, ${state.y}px, 0)${scaleStr}`;
  }

  function ensureCursor() {
    ensureStyle();
    if (cursorEl && cursorEl.isConnected) return cursorEl;
    const existing = document.getElementById("__machina_cursor__");
    if (existing) {
      cursorEl = existing;
      return cursorEl;
    }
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
  }

  function spawnRipple(x, y, force) {
    if (!state.enabled) return;
    if (!ensureCursor()) return;
    const now = Date.now();
    const dx = x - lastRippleX;
    const dy = y - lastRippleY;
    if (!force && now - lastRippleTime < 40 && dx * dx + dy * dy <= 4) {
      return;
    }
    lastRippleTime = now;
    lastRippleX = x;
    lastRippleY = y;

    const ripple = document.createElement("div");
    ripple.className = "__machina_ripple__";
    ripple.style.left = `${x}px`;
    ripple.style.top = `${y}px`;
    ripple.style.pointerEvents = "none";
    document.body.appendChild(ripple);
    window.setTimeout(() => {
      if (ripple.parentNode) {
        ripple.parentNode.removeChild(ripple);
      }
    }, RIPPLE_DURATION_MS + 40);
  }

  function pulsePress() {
    applyCursorTransform(true);
    if (pressTimer !== null) {
      window.clearTimeout(pressTimer);
    }
    pressTimer = window.setTimeout(() => {
      pressTimer = null;
      applyCursorTransform(false);
    }, 140);
  }"""

_OVERLAY_ACTIONS_JS = """  function clampNumber(val, lo, hi) {
    const num = Number(val);
    if (!Number.isFinite(num)) return lo;
    return Math.min(Math.max(num, lo), hi);
  }

  function moveTo(x, y) {
    if (Number.isFinite(Number(x))) state.x = Number(x);
    if (Number.isFinite(Number(y))) state.y = Number(y);
    ensureCursor();
    applyCursorTransform(false);
    return { x: state.x, y: state.y };
  }

  function click(x, y) {
    moveTo(x, y);
    state.clicks += 1;
    pulsePress();
    spawnRipple(state.x, state.y, true);
    return { x: state.x, y: state.y, clicks: state.clicks };
  }

  function zoomTo(x, y, scale, durationMs) {
    const vw = window.innerWidth || 1280;
    const vh = window.innerHeight || 720;
    const cx = clampNumber(x, 0, vw);
    const cy = clampNumber(y, 0, vh);
    const cscale = clampNumber(scale, MIN_SCALE, MAX_SCALE);
    const dur = Number.isFinite(Number(durationMs)) && Number(durationMs) >= 0
      ? Number(durationMs)
      : DEFAULT_ZOOM_DURATION_MS;

    const root = document.documentElement;
    if (root) {
      root.style.transition = `transform ${dur}ms cubic-bezier(0.22, 1, 0.36, 1), transform-origin ${dur}ms cubic-bezier(0.22, 1, 0.36, 1)`;
      root.style.transformOrigin = `${cx}px ${cy}px`;
      root.style.transform = `scale(${cscale})`;
    }
    state.scale = cscale;
    return { x: cx, y: cy, scale: cscale, durationMs: dur };
  }

  function zoomOut(durationMs) {
    const dur = Number.isFinite(Number(durationMs)) && Number(durationMs) >= 0
      ? Number(durationMs)
      : DEFAULT_ZOOM_DURATION_MS;
    const root = document.documentElement;
    if (root) {
      root.style.transition = `transform ${dur}ms cubic-bezier(0.22, 1, 0.36, 1), transform-origin ${dur}ms cubic-bezier(0.22, 1, 0.36, 1)`;
      root.style.transform = "scale(1)";
    }
    state.scale = 1.0;
    return { scale: 1.0, durationMs: dur };
  }

  function getState() {
    return {
      x: state.x,
      y: state.y,
      scale: state.scale,
      clicks: state.clicks,
      enabled: state.enabled,
    };
  }

  function setEnabled(enabled) {
    state.enabled = Boolean(enabled);
    if (cursorEl) {
      cursorEl.style.opacity = state.enabled ? "1" : "0";
      cursorEl.style.display = state.enabled ? "block" : "none";
    }
    return state.enabled;
  }

  function ensureCaption() {
    ensureStyle();
    if (captionEl && captionEl.isConnected) return captionEl;
    const existing = document.getElementById("__machina_caption__");
    if (existing) {
      captionEl = existing;
      return captionEl;
    }
    if (!document.body) return null;
    captionEl = document.createElement("div");
    captionEl.id = "__machina_caption__";
    document.body.appendChild(captionEl);
    return captionEl;
  }

  function setCaption(text) {
    const el = ensureCaption();
    if (!el) return "";
    const msg = String(text || "").trim();
    if (!msg) {
      el.style.opacity = "0";
      el.textContent = "";
      return "";
    }
    el.textContent = msg;
    el.style.opacity = "1";
    return msg;
  }

  function clearCaption() {
    return setCaption("");
  }"""

_OVERLAY_EVENTS_JS = """  function onMouseMove(evt) {
    if (!state.enabled) return;
    moveTo(evt.clientX, evt.clientY);
  }

  function onPress(evt) {
    if (!state.enabled) return;
    moveTo(evt.clientX, evt.clientY);
    state.clicks += 1;
    pulsePress();
    spawnRipple(evt.clientX, evt.clientY, false);
  }

  function onRelease() {
    if (!state.enabled) return;
    applyCursorTransform(false);
  }

  window.addEventListener("mousemove", onMouseMove, { capture: true, passive: true });
  window.addEventListener("pointerdown", onPress, { capture: true, passive: true });
  window.addEventListener("mousedown", onPress, { capture: true, passive: true });
  window.addEventListener("mouseup", onRelease, { capture: true, passive: true });

  if (document.body) {
    ensureCursor();
  } else {
    document.addEventListener("DOMContentLoaded", ensureCursor, { once: true });
  }

  const api = {
    moveTo,
    click,
    zoomTo,
    zoomOut,
    getState,
    setEnabled,
    setCaption,
    clearCaption,
  };
  window.__machinaDemo = api;
  return api;
})();"""


def _extract_locator_center(box: Any) -> tuple[float, float]:
    """Validate a Playwright bounding box dict and return its ``(cx, cy)`` center."""
    if (
        not isinstance(box, dict)
        or not all(k in box for k in ("x", "y", "width", "height"))
        or box["width"] is None
        or box["height"] is None
        or box["width"] <= 0
        or box["height"] <= 0
    ):
        raise ValueError("Locator has no visible bounding box.")
    return (
        float(box["x"]) + float(box["width"]) / 2.0,
        float(box["y"]) + float(box["height"]) / 2.0,
    )


def build_motion_path(
    start: tuple[float, float],
    end: tuple[float, float],
    *,
    steps: int = 18,
) -> list[tuple[float, float]]:
    """Build an eased sequence of ``(x, y)`` coordinates from ``start`` to ``end``."""
    step_count = _require_min_int(steps, 1, "steps")

    sx = _require_finite(start[0], "start[0]")
    sy = _require_finite(start[1], "start[1]")
    ex = _require_finite(end[0], "end[0]")
    ey = _require_finite(end[1], "end[1]")

    end_pt = (ex, ey)
    if step_count == 1:
        return [end_pt]
    if sx == ex and sy == ey:
        return [end_pt for _ in range(step_count)]

    dx = ex - sx
    dy = ey - sy
    path: list[tuple[float, float]] = []
    for i in range(1, step_count + 1):
        if i == step_count:
            path.append(end_pt)
        else:
            factor = cubic_ease_in_out(i / step_count)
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
    accent_json, cursor_size_json, ripple_ms_json, zoom_ms_json = _validate_overlay_params(
        accent_color,
        cursor_size,
        ripple_duration_ms,
        zoom_duration_ms,
    )
    header = (
        "(() => {\n"
        "  if (window.__machinaDemo) {\n"
        "    return window.__machinaDemo;\n"
        "  }\n\n"
        f"  const ACCENT_COLOR = {accent_json};\n"
        f"  const CURSOR_SIZE = {cursor_size_json};\n"
        f"  const RIPPLE_DURATION_MS = {ripple_ms_json};\n"
        f"  const DEFAULT_ZOOM_DURATION_MS = {zoom_ms_json};\n"
        "  const MIN_SCALE = 1.0;\n"
        "  const MAX_SCALE = 2.5;\n\n"
        "  const state = {\n"
        "    x: Math.round((window.innerWidth || 1280) / 2),\n"
        "    y: Math.round((window.innerHeight || 720) / 2),\n"
        "    scale: 1.0,\n"
        "    clicks: 0,\n"
        "    enabled: true,\n"
        "  };\n\n"
        "  let cursorEl = null;\n"
        "  let captionEl = null;\n"
        "  let styleEl = null;\n"
        "  let lastRippleTime = 0;\n"
        "  let lastRippleX = -9999;\n"
        "  let lastRippleY = -9999;\n"
        "  let pressTimer = null;"
    )
    return (
        f"{header}\n\n"
        f"{_OVERLAY_STYLE_JS}\n\n"
        f"{_OVERLAY_DOM_JS}\n\n"
        f"{_OVERLAY_ACTIONS_JS}\n\n"
        f"{_OVERLAY_EVENTS_JS}"
    )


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
    # Expose textual-serve's closure-scoped xterm.js Terminal instance so TerminalDriver
    # can read the exact character grid without pixel guessing.
    if hasattr(page, "route"):
        def _expose_textual_xterm(route: Any) -> None:
            try:
                resp = route.fetch()
                body = resp.text()
                if "this.terminal.open(" in body and "__machinaXterm" not in body:
                    body = body.replace(
                        "this.terminal.open(",
                        "(window.__machinaXterm=this.terminal).open(",
                        1,
                    )
                route.fulfill(response=resp, body=body)
            except Exception:  # noqa: BLE001
                route.continue_()

        try:
            page.route("**/textual.js*", _expose_textual_xterm)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Skipping textual.js route hook: %s", exc)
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

        self.page = page
        self.viewport = (int(viewport[0]), int(viewport[1]))
        self.position: tuple[float, float] = (
            _require_finite(start[0], "start[0]"),
            _require_finite(start[1], "start[1]"),
        )
        self.zoom_scale = fzoom
        self.zoom_duration_ms = _require_positive_int(zoom_duration_ms, "zoom_duration_ms")
        self.ripple_duration_ms = _require_positive_int(ripple_duration_ms, "ripple_duration_ms")
        self.auto_zoom_on_click = bool(auto_zoom_on_click)

    @staticmethod
    def _resolve_duration_ms(duration_ms: int | None, default_ms: int) -> int:
        if duration_ms is None:
            return default_ms
        return _require_min_int(duration_ms, 0, "duration_ms")

    def move_to(
        self,
        x: float,
        y: float,
        *,
        steps: int = 18,
        step_delay_ms: int = 12,
    ) -> tuple[float, float]:
        """Move the pointer smoothly along a cubic-eased path to ``(x, y)``."""
        step_count = _require_min_int(steps, 1, "steps")
        delay_ms = _require_min_int(step_delay_ms, 0, "step_delay_ms")

        tx = _require_finite(x, "x")
        ty = _require_finite(y, "y")

        points = build_motion_path(self.position, (tx, ty), steps=step_count)
        for px, py in points:
            self.page.mouse.move(px, py)
            if delay_ms > 0:
                self.page.wait_for_timeout(delay_ms)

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
        dur = self._resolve_duration_ms(duration_ms, self.zoom_duration_ms)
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
        dur = self._resolve_duration_ms(duration_ms, self.zoom_duration_ms)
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
        hold_ms = _require_min_int(hold_after_ms, 0, "hold_after_ms")
        step_count = _require_min_int(steps, 1, "steps")

        tx, ty = self.move_to(x, y, steps=step_count)
        do_zoom = self.auto_zoom_on_click if zoom is None else bool(zoom)
        if do_zoom:
            self.zoom_to(tx, ty, scale=zoom_scale)

        self.page.mouse.click(tx, ty)
        if hold_ms > 0:
            self.page.wait_for_timeout(hold_ms)
        if do_zoom:
            self.zoom_out()
        return (tx, ty)

    def step(self, caption: str, *, hold_ms: int = 250) -> str:
        """Display a clean step caption pill at the bottom of the viewport."""
        clean = str(caption or "").strip()
        self.page.evaluate(
            f"window.__machinaDemo && window.__machinaDemo.setCaption({json.dumps(clean)})"
        )
        if hold_ms > 0:
            self.page.wait_for_timeout(hold_ms)
        return clean

    def clear_step(self) -> None:
        """Hide the step caption pill."""
        self.page.evaluate("window.__machinaDemo && window.__machinaDemo.clearCaption()")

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

        cx, cy = _extract_locator_center(locator.bounding_box())
        return self.click_at(
            cx,
            cy,
            zoom=zoom,
            zoom_scale=zoom_scale,
            hold_after_ms=hold_after_ms,
            steps=steps,
        )


_READ_XTERM_SNAPSHOT_JS = """() => {
  function findXtermInstance() {
    if (window.__machinaXterm && window.__machinaXterm.buffer && window.__machinaXterm.buffer.active) {
      return window.__machinaXterm;
    }
    if (window.term && window.term.buffer && window.term.buffer.active) {
      return window.term;
    }
    for (const key of Object.keys(window)) {
      try {
        const val = window[key];
        if (val && typeof val === "object" && val.buffer && val.buffer.active && typeof val.buffer.active.getLine === "function") {
          return val;
        }
      } catch (_e) {}
    }
    const candidates = document.querySelectorAll(".textual-terminal, .xterm, [data-terminal]");
    for (const el of candidates) {
      for (const prop of Object.keys(el)) {
        try {
          const val = el[prop];
          if (val && typeof val === "object" && val.buffer && val.buffer.active && typeof val.buffer.active.getLine === "function") {
            return val;
          }
        } catch (_e) {}
      }
    }
    return null;
  }

  const screenEl =
    document.querySelector(".xterm-screen")
    || document.querySelector(".xterm canvas")
    || document.querySelector(".xterm")
    || document.body;
  const r = screenEl ? screenEl.getBoundingClientRect() : { x: 0, y: 0, width: window.innerWidth || 1280, height: window.innerHeight || 720 };
  const rect = { x: r.x, y: r.y, width: r.width, height: r.height };

  const term = findXtermInstance();
  if (term) {
    const buf = term.buffer.active;
    const rows = Number(term.rows || 0);
    const cols = Number(term.cols || 0);
    const baseY = Number(buf.viewportY ?? buf.baseY ?? 0);
    const lines = [];
    for (let i = 0; i < rows; i += 1) {
      const line = buf.getLine(baseY + i);
      lines.push(line ? line.translateToString(false) : "");
    }
    return { lines, cols, rows, rect, source: "xterm_buffer" };
  }

  const domRows = Array.from(document.querySelectorAll(".xterm-rows > div"));
  if (domRows.length > 0) {
    const lines = domRows.map((d) => d.textContent || "");
    const cols = Math.max(1, ...lines.map((l) => l.length));
    return { lines, cols, rows: lines.length, rect, source: "xterm_dom" };
  }

  const text = (document.body && document.body.innerText) ? document.body.innerText : "";
  const lines = text.split(/\\r?\\n/);
  const cols = Math.max(1, ...lines.map((l) => l.length));
  return { lines, cols, rows: Math.max(1, lines.length), rect, source: "body_text" };
}"""


def _locate_text_in_grid(
    lines: list[str],
    target: str,
    *,
    near: str | None = None,
    occurrence: int = 0,
) -> tuple[int, int] | None:
    """Find `(col, row)` of `target` inside a terminal character grid.

    When `near` is given, picks the match whose `(row, col)` is closest to the
    first occurrence of `near` (e.g. clicking `×` on the same row as a run title).
    """
    if not target:
        return None
    matches: list[tuple[int, int]] = []
    for row_idx, line in enumerate(lines):
        start = 0
        while True:
            col = line.find(target, start)
            if col < 0:
                break
            matches.append((col, row_idx))
            start = col + 1
    if not matches:
        return None
    if near:
        anchor: tuple[int, int] | None = None
        for row_idx, line in enumerate(lines):
            col = line.find(near)
            if col >= 0:
                anchor = (col, row_idx)
                break
        if anchor is not None:
            ax, ay = anchor
            # Strongly prefer the same row as `near`, then horizontal proximity.
            matches.sort(key=lambda m: (abs(m[1] - ay) * 1000 + abs(m[0] - ax)))
            return matches[0]
    idx = max(0, min(occurrence, len(matches) - 1))
    return matches[idx]


class TerminalDriver:
    """Precision text-aware Playwright driver for xterm.js / textual-serve terminals.

    Reads the live terminal character grid so clicks target exact visible text
    coordinates (never guessing pixels) and assertions verify real screen output.
    """

    def __init__(
        self,
        page: Any,
        *,
        pointer: CinematicPointer | None = None,
        viewport: tuple[int, int] = (1280, 720),
    ) -> None:
        self.page = page
        self.pointer = pointer or CinematicPointer(
            page,
            viewport=viewport,
            auto_zoom_on_click=False,
        )

    def snapshot(self) -> dict[str, Any]:
        """Return `{lines, cols, rows, rect, source}` from the live terminal."""
        data = self.page.evaluate(_READ_XTERM_SNAPSHOT_JS)
        if not isinstance(data, dict):
            return {"lines": [], "cols": 0, "rows": 0, "rect": {"x": 0, "y": 0, "width": 0, "height": 0}, "source": "none"}
        return data

    def screen_text(self) -> str:
        """Return the full visible terminal screen joined by newlines."""
        snap = self.snapshot()
        return "\n".join(str(line) for line in snap.get("lines") or [])

    def step(self, caption: str, *, hold_ms: int = 250) -> str:
        """Show a bottom step caption pill."""
        return self.pointer.step(caption, hold_ms=hold_ms)

    def wait_for(self, text: str, *, timeout_ms: int = 15000, poll_ms: int = 200) -> str:
        """Wait until `text` is visibly rendered in the terminal, else raise AssertionError."""
        elapsed = 0
        last_screen = ""
        while elapsed <= timeout_ms:
            last_screen = self.screen_text()
            if text in last_screen:
                return last_screen
            self.page.wait_for_timeout(poll_ms)
            elapsed += poll_ms
        snippet = "\n".join(last_screen.splitlines()[:20])
        raise AssertionError(f"Timed out after {timeout_ms}ms waiting for {text!r} in terminal.\nScreen:\n{snippet}")

    def find_text(
        self,
        text: str,
        *,
        near: str | None = None,
        occurrence: int = 0,
    ) -> tuple[float, float]:
        """Return exact viewport `(x, y)` center of `text` in the terminal grid."""
        snap = self.snapshot()
        lines = [str(line) for line in (snap.get("lines") or [])]
        cols = int(snap.get("cols") or 0)
        rows = int(snap.get("rows") or 0)
        rect = snap.get("rect") or {}
        width = float(rect.get("width") or 0)
        height = float(rect.get("height") or 0)
        if cols <= 0 or rows <= 0 or width <= 0 or height <= 0:
            raise AssertionError(f"Terminal grid unavailable while searching for {text!r}.")
        pos = _locate_text_in_grid(lines, text, near=near, occurrence=occurrence)
        if pos is None:
            raise AssertionError(f"Text {text!r} not found in live terminal screen.")
        col, row = pos
        cell_w = width / cols
        cell_h = height / rows
        x = float(rect.get("x") or 0) + (col + max(0.5, len(text) / 2.0)) * cell_w
        y = float(rect.get("y") or 0) + (row + 0.5) * cell_h
        return (x, y)

    def click_text(
        self,
        text: str,
        *,
        near: str | None = None,
        occurrence: int = 0,
        caption: str | None = None,
        hold_after_ms: int = 650,
    ) -> tuple[float, float]:
        """Glide cursor to exact `(x, y)` of `text` in the terminal and click it."""
        if caption:
            self.step(caption)
        x, y = self.find_text(text, near=near, occurrence=occurrence)
        return self.pointer.click_at(x, y, zoom=False, hold_after_ms=hold_after_ms)

    def type_text(self, text: str, *, delay_ms: int = 25, enter: bool = False) -> None:
        """Type text into the live terminal."""
        self.page.keyboard.type(text, delay=delay_ms)
        if enter:
            self.page.keyboard.press("Enter")

    def assert_text(self, text: str) -> None:
        """Assert `text` is currently visible on the terminal screen."""
        screen = self.screen_text()
        if text not in screen:
            raise AssertionError(f"Expected {text!r} to be visible in terminal screen.")

    def assert_not_text(self, text: str) -> None:
        """Assert `text` is NOT currently visible on the terminal screen."""
        screen = self.screen_text()
        if text in screen:
            raise AssertionError(f"Expected {text!r} NOT to be visible in terminal screen.")
