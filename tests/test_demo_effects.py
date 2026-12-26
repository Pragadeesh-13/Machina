"""Unit tests for cinematic Playwright cursor, ripple, and zoom helpers."""

from __future__ import annotations

import math
from typing import Any

import pytest

from machina.demo_effects import (
    CinematicPointer,
    attach_cinematic_effects,
    build_cinematic_overlay_script,
    build_motion_path,
    clamp_zoom_params,
    cubic_ease_in_out,
)


class _FakeMouse:
    def __init__(self, events: list[tuple[str, Any]]) -> None:
        self._events = events

    def move(self, x: float, y: float) -> None:
        self._events.append(("move", (x, y)))

    def click(self, x: float, y: float) -> None:
        self._events.append(("click", (x, y)))


class _FakePage:
    def __init__(self, *, eval_error: Exception | None = None) -> None:
        self.events: list[tuple[str, Any]] = []
        self.mouse = _FakeMouse(self.events)
        self.init_scripts: list[str] = []
        self.eval_calls: list[str] = []
        self._eval_error = eval_error

    def add_init_script(self, script: str) -> None:
        self.init_scripts.append(script)
        self.events.append(("add_init_script", script))

    def evaluate(self, script: str) -> None:
        if self._eval_error is not None:
            raise self._eval_error
        self.eval_calls.append(script)
        self.events.append(("evaluate", script))

    def wait_for_timeout(self, ms: int) -> None:
        self.events.append(("wait", ms))


class _FakeLocator:
    def __init__(
        self,
        box: dict[str, float] | None,
        *,
        with_scroll: bool = True,
    ) -> None:
        self._box = box
        self.scrolled = False
        if not with_scroll:
            self.scroll_into_view_if_needed = None  # type: ignore[assignment]

    def scroll_into_view_if_needed(self) -> None:
        self.scrolled = True

    def bounding_box(self) -> dict[str, float] | None:
        return self._box


# ---------------------------------------------------------------------------
# cubic_ease_in_out
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("t", "expected"),
    [
        (-0.5, 0.0),
        (0.0, 0.0),
        (0.25, 4.0 * 0.25**3),
        (0.5, 0.5),
        (0.75, 1.0 - ((-2.0 * 0.75 + 2.0) ** 3) / 2.0),
        (1.0, 1.0),
        (2.0, 1.0),
    ],
)
def test_cubic_ease_in_out_values(t: float, expected: float) -> None:
    result = cubic_ease_in_out(t)
    assert math.isclose(result, expected, rel_tol=1e-12, abs_tol=1e-12)
    assert isinstance(result, float)


@pytest.mark.parametrize("bad_t", [float("nan"), float("inf"), float("-inf")])
def test_cubic_ease_in_out_non_finite_raises(bad_t: float) -> None:
    with pytest.raises(ValueError):
        cubic_ease_in_out(bad_t)


# ---------------------------------------------------------------------------
# build_motion_path
# ---------------------------------------------------------------------------


def test_build_motion_path_interpolates_and_ends_exactly() -> None:
    path = build_motion_path((10.0, 20.0), (110.0, 220.0), steps=18)
    assert len(path) == 18
    assert path[-1] == (110.0, 220.0)
    assert all(isinstance(px, float) and isinstance(py, float) for px, py in path)
    # Strictly increasing along both axes for a positive delta.
    assert all(path[i][0] < path[i + 1][0] for i in range(len(path) - 1))
    assert all(path[i][1] < path[i + 1][1] for i in range(len(path) - 1))


def test_build_motion_path_single_step_and_same_point() -> None:
    assert build_motion_path((0, 0), (50, 75), steps=1) == [(50.0, 75.0)]
    same = build_motion_path((12, 34), (12.0, 34.0), steps=5)
    assert same == [(12.0, 34.0)] * 5


@pytest.mark.parametrize("bad_steps", [0, -3])
def test_build_motion_path_invalid_steps(bad_steps: int) -> None:
    with pytest.raises(ValueError):
        build_motion_path((0.0, 0.0), (10.0, 10.0), steps=bad_steps)


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ((float("nan"), 0.0), (1.0, 1.0)),
        ((0.0, float("inf")), (1.0, 1.0)),
        ((0.0, 0.0), (float("-inf"), 1.0)),
        ((0.0, 0.0), (1.0, float("nan"))),
    ],
)
def test_build_motion_path_non_finite_coords(
    start: tuple[float, float], end: tuple[float, float]
) -> None:
    with pytest.raises(ValueError):
        build_motion_path(start, end)


# ---------------------------------------------------------------------------
# clamp_zoom_params
# ---------------------------------------------------------------------------


def test_clamp_zoom_params_bounds() -> None:
    assert clamp_zoom_params(-50, 900, 4.0, viewport_width=1280, viewport_height=720) == (
        0.0,
        720.0,
        2.5,
    )
    assert clamp_zoom_params(300, 400, 0.3) == (300.0, 400.0, 1.0)
    assert clamp_zoom_params(1500, -10, 1.8) == (1280.0, 0.0, 1.8)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"viewport_width": 0},
        {"viewport_height": -1},
        {"min_scale": 0.0},
        {"min_scale": -0.5},
        {"min_scale": 2.0, "max_scale": 1.5},
    ],
)
def test_clamp_zoom_params_invalid_bounds(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        clamp_zoom_params(100.0, 100.0, 1.2, **kwargs)


@pytest.mark.parametrize(
    ("x", "y", "scale", "min_scale", "max_scale"),
    [
        (float("nan"), 0.0, 1.2, 1.0, 2.5),
        (0.0, float("inf"), 1.2, 1.0, 2.5),
        (0.0, 0.0, float("-inf"), 1.0, 2.5),
        (0.0, 0.0, 1.2, float("nan"), 2.5),
        (0.0, 0.0, 1.2, 1.0, float("inf")),
    ],
)
def test_clamp_zoom_params_non_finite(
    x: float, y: float, scale: float, min_scale: float, max_scale: float
) -> None:
    with pytest.raises(ValueError):
        clamp_zoom_params(x, y, scale, min_scale=min_scale, max_scale=max_scale)


# ---------------------------------------------------------------------------
# build_cinematic_overlay_script
# ---------------------------------------------------------------------------


def test_build_cinematic_overlay_script_contains_required_api_and_elements() -> None:
    script = build_cinematic_overlay_script(
        accent_color='#ff00aa"; alert(1); //',
        cursor_size=32,
        ripple_duration_ms=480,
        zoom_duration_ms=600,
    )
    # Idempotency guard & API methods
    assert "window.__machinaDemo" in script
    for method in ("moveTo", "click", "zoomTo", "zoomOut", "getState", "setEnabled"):
        assert method in script
    # DOM markers & listeners
    assert "__machina_cursor__" in script
    assert "__machina_ripple__" in script
    assert "2147483647" in script
    assert "pointer-events" in script
    assert "DOMContentLoaded" in script
    for evt in ("mousemove", "pointerdown", "mousedown", "mouseup"):
        assert evt in script
    # Parameters are JSON-encoded so quotes cannot break JS syntax
    assert '"#ff00aa\\"; alert(1); //"' in script
    assert "32" in script
    assert "480" in script
    assert "600" in script
    # Self-contained (no external CDN URLs; only the standard SVG XML namespace URI is allowed)
    scrubbed = script.replace("http://www.w3.org/2000/svg", "")
    assert "http://" not in scrubbed
    assert "https://" not in scrubbed


@pytest.mark.parametrize(
    "kwargs",
    [
        {"accent_color": ""},
        {"accent_color": "   "},
        {"cursor_size": 4},
        {"cursor_size": 200},
        {"ripple_duration_ms": 0},
        {"zoom_duration_ms": -10},
    ],
)
def test_build_cinematic_overlay_script_validation(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        build_cinematic_overlay_script(**kwargs)


# ---------------------------------------------------------------------------
# attach_cinematic_effects
# ---------------------------------------------------------------------------


def test_attach_cinematic_effects_registers_and_evaluates() -> None:
    page = _FakePage()
    attach_cinematic_effects(page, accent_color="#22d3ee", cursor_size=28)
    assert len(page.init_scripts) == 1
    assert len(page.eval_calls) == 1
    assert page.init_scripts[0] == page.eval_calls[0]
    assert "__machina_cursor__" in page.init_scripts[0]


def test_attach_cinematic_effects_suppresses_evaluate_error() -> None:
    page = _FakePage(eval_error=RuntimeError("frame detached"))
    attach_cinematic_effects(page)
    assert len(page.init_scripts) == 1
    assert len(page.eval_calls) == 0


def test_attach_cinematic_effects_propagates_invalid_params() -> None:
    page = _FakePage()
    with pytest.raises(ValueError):
        attach_cinematic_effects(page, cursor_size=2)
    assert page.init_scripts == []


# ---------------------------------------------------------------------------
# CinematicPointer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"viewport": (0, 720)},
        {"viewport": (1280, -1)},
        {"zoom_scale": 0.9},
        {"zoom_scale": 2.6},
        {"zoom_scale": float("nan")},
        {"zoom_duration_ms": 0},
        {"ripple_duration_ms": -5},
        {"start": (float("inf"), 0.0)},
    ],
)
def test_cinematic_pointer_init_validation(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        CinematicPointer(_FakePage(), **kwargs)


def test_cinematic_pointer_move_to_and_validation() -> None:
    page = _FakePage()
    ptr = CinematicPointer(page, start=(0.0, 0.0))
    pos = ptr.move_to(100.0, 50.0, steps=4, step_delay_ms=10)
    assert pos == (100.0, 50.0)
    assert ptr.position == (100.0, 50.0)

    moves = [data for kind, data in page.events if kind == "move"]
    waits = [data for kind, data in page.events if kind == "wait"]
    assert len(moves) == 4
    assert moves[-1] == (100.0, 50.0)
    assert waits == [10, 10, 10, 10]

    with pytest.raises(ValueError):
        ptr.move_to(10.0, 10.0, steps=0)
    with pytest.raises(ValueError):
        ptr.move_to(10.0, 10.0, step_delay_ms=-1)
    with pytest.raises(ValueError):
        ptr.move_to(float("nan"), 10.0)


def test_cinematic_pointer_zoom_to_and_out() -> None:
    page = _FakePage()
    ptr = CinematicPointer(page, viewport=(1000, 600), zoom_scale=1.5, zoom_duration_ms=400)
    cx, cy, cscale = ptr.zoom_to(-20.0, 900.0, scale=3.0)
    assert (cx, cy, cscale) == (0.0, 600.0, 2.5)
    assert "window.__machinaDemo.zoomTo(0.0, 600.0, 2.5, 400)" in page.eval_calls[0]
    assert ("wait", 400) in page.events

    ptr.zoom_out(duration_ms=0)
    assert "window.__machinaDemo.zoomOut(0)" in page.eval_calls[1]
    assert page.events[-1][0] == "evaluate"

    with pytest.raises(ValueError):
        ptr.zoom_to(10, 10, duration_ms=-1)
    with pytest.raises(ValueError):
        ptr.zoom_out(duration_ms=-1)


def test_cinematic_pointer_click_at_zoom_and_no_zoom() -> None:
    page = _FakePage()
    ptr = CinematicPointer(page, zoom_duration_ms=300, auto_zoom_on_click=True)
    result = ptr.click_at(200.0, 150.0, hold_after_ms=500, steps=2)
    assert result == (200.0, 150.0)
    kinds = [k for k, _ in page.events]
    assert "evaluate" in kinds
    assert ("click", (200.0, 150.0)) in page.events
    assert ("wait", 500) in page.events
    assert any("zoomTo" in s for s in page.eval_calls)
    assert any("zoomOut" in s for s in page.eval_calls)

    # Disable zoom and omit post-click hold
    page2 = _FakePage()
    ptr2 = CinematicPointer(page2, auto_zoom_on_click=True)
    result2 = ptr2.click_at(300.0, 200.0, zoom=False, hold_after_ms=0, steps=1)
    assert result2 == (300.0, 200.0)
    assert page2.eval_calls == []
    assert ("click", (300.0, 200.0)) in page2.events
    # Only the move step wait should be present, not a post-click hold of 0.
    waits2 = [d for k, d in page2.events if k == "wait"]
    assert waits2 == [12]

    with pytest.raises(ValueError):
        ptr2.click_at(10, 10, hold_after_ms=-1)
    with pytest.raises(ValueError):
        ptr2.click_at(10, 10, steps=0)


def test_cinematic_pointer_click_locator() -> None:
    page = _FakePage()
    ptr = CinematicPointer(page, auto_zoom_on_click=False)
    loc = _FakeLocator({"x": 100.0, "y": 200.0, "width": 80.0, "height": 40.0})
    pos = ptr.click_locator(loc, hold_after_ms=0, steps=2)
    assert loc.scrolled is True
    assert pos == (140.0, 220.0)
    assert ("click", (140.0, 220.0)) in page.events

    # Locator without scroll_into_view_if_needed still works
    loc_no_scroll = _FakeLocator(
        {"x": 10.0, "y": 20.0, "width": 10.0, "height": 10.0},
        with_scroll=False,
    )
    assert ptr.click_locator(loc_no_scroll, hold_after_ms=0, steps=1) == (15.0, 25.0)

    # Missing or non-positive bounding box raises ValueError
    for bad_box in (None, {"x": 0, "y": 0, "width": 0, "height": 10}, {"x": 0, "y": 0, "width": 10}):
        with pytest.raises(ValueError, match="Locator has no visible bounding box"):
            ptr.click_locator(_FakeLocator(bad_box))  # type: ignore[arg-type]
