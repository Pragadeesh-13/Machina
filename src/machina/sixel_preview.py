"""Strict native Sixel capability detection, sizing, and atomic PNG frame loading.

Targets Windows Terminal 1.22+ and other Sixel-capable terminals with zero
half-block, quadrant, ASCII, or Braille fallback.
"""

from __future__ import annotations

import importlib
import importlib.util
import io
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

LIVE_PREVIEW_FILENAME = "live_preview.png"

_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes"})
_SIXEL_TERM_PROGRAMS: frozenset[str] = frozenset({"wezterm", "iterm.app", "contour", "mintty"})
_SIXEL_TERM_PREFIXES: tuple[str, ...] = ("foot", "mlterm", "yaft")
_DA1_PATTERN = re.compile(r"\x1b\[\?([0-9;]*)c")
_MISSING_DEPS_REASON = (
    "Missing required Sixel dependency: {missing}. "
    "Install Pillow and textual-image (half-block fallback is disabled)."
)


class SixelUnsupportedError(RuntimeError):
    """Raised when Sixel support or a required Sixel dependency is missing."""


@dataclass(frozen=True)
class SixelCapability:
    """Result of strict native Sixel capability detection."""

    supported: bool
    reason: str
    terminal: str = ""
    backend: str = ""  # "textual-image" | "direct-sixel" | ""


@dataclass(frozen=True)
class LivePreviewFrame:
    """Validated PNG frame read atomically for live Sixel preview rendering."""

    path: Path
    mtime_ns: int
    width: int
    height: int
    png_bytes: bytes


def _is_truthy_flag(env: Mapping[str, str], key: str) -> bool:
    return str(env.get(key) or "").strip().lower() in _TRUTHY_ENV_VALUES


def _find_missing_sixel_deps(dep_finder: Callable[[str], object] | None) -> list[str]:
    missing: list[str] = []
    if dep_finder is not None:
        for dep in ("PIL", "textual_image.widget.SixelImage"):
            try:
                found = bool(dep_finder(dep))
            except (ImportError, ModuleNotFoundError):
                found = False
            if not found:
                missing.append(dep)
        return missing

    if importlib.util.find_spec("PIL") is None:
        missing.append("PIL")
    try:
        has_widget_mod = importlib.util.find_spec("textual_image.widget") is not None
        if not has_widget_mod:
            missing.append("textual_image.widget.SixelImage")
        else:
            widget_mod = importlib.import_module("textual_image.widget")
            if getattr(widget_mod, "SixelImage", None) is None:
                missing.append("textual_image.widget.SixelImage")
    except (ImportError, ModuleNotFoundError):
        missing.append("textual_image.widget.SixelImage")
    return missing


def _detect_terminal_label(env: Mapping[str, str]) -> str:
    if str(env.get("WT_SESSION") or "").strip():
        return "Windows Terminal"
    term_program = str(env.get("TERM_PROGRAM") or "").strip()
    if term_program.lower() in _SIXEL_TERM_PROGRAMS:
        return term_program
    term = str(env.get("TERM") or "").strip()
    term_low = term.lower()
    if "sixel" in term_low or term_low.startswith(_SIXEL_TERM_PREFIXES):
        return term
    return ""


def _evaluate_da1_response(
    query_da1: Callable[[], str],
    env: Mapping[str, str],
) -> SixelCapability | None:
    try:
        response = str(query_da1() or "")
    except Exception:  # noqa: BLE001
        return None
    match = _DA1_PATTERN.search(response)
    if match is None:
        return None
    params = {part.strip() for part in match.group(1).split(";") if part.strip()}
    terminal = _detect_terminal_label(env)
    if "4" in params:
        return SixelCapability(
            supported=True,
            reason="Terminal advertised Sixel support (DA1 param 4).",
            terminal=terminal or "DA1",
            backend="textual-image",
        )
    return SixelCapability(
        supported=False,
        reason=(
            "Terminal did not advertise Sixel (DA1 param 4 missing); "
            "half-block fallback is disabled."
        ),
        terminal=terminal,
    )


def detect_sixel_support(
    *,
    env: Mapping[str, str] | None = None,
    check_deps: bool = True,
    dep_finder: Callable[[str], object] | None = None,
    query_da1: Callable[[], str] | None = None,
) -> SixelCapability:
    """Detect strict native Sixel support with no half-block fallback."""
    if check_deps:
        missing = _find_missing_sixel_deps(dep_finder)
        if missing:
            return SixelCapability(
                supported=False,
                reason=_MISSING_DEPS_REASON.format(missing=", ".join(missing)),
            )

    active_env = os.environ if env is None else env
    if _is_truthy_flag(active_env, "MACHINA_DISABLE_SIXEL"):
        return SixelCapability(
            supported=False,
            reason="Sixel disabled by MACHINA_DISABLE_SIXEL (half-block fallback is disabled).",
        )
    if _is_truthy_flag(active_env, "MACHINA_FORCE_SIXEL"):
        return SixelCapability(
            supported=True,
            reason="Forced via MACHINA_FORCE_SIXEL",
            terminal="forced",
            backend="textual-image",
        )

    if query_da1 is not None:
        da1_cap = _evaluate_da1_response(query_da1, active_env)
        if da1_cap is not None:
            return da1_cap

    terminal = _detect_terminal_label(active_env)
    if terminal:
        return SixelCapability(
            supported=True,
            reason=f"Sixel-capable terminal detected ({terminal}).",
            terminal=terminal,
            backend="textual-image",
        )
    return SixelCapability(
        supported=False,
        reason=(
            "Sixel live preview requires a Sixel-capable terminal "
            "(e.g. Windows Terminal 1.22+); half-block fallback is disabled."
        ),
    )


def require_sixel_support(
    *,
    env: Mapping[str, str] | None = None,
    check_deps: bool = True,
    dep_finder: Callable[[str], object] | None = None,
    query_da1: Callable[[], str] | None = None,
) -> SixelCapability:
    """Return a supported `SixelCapability` or raise `SixelUnsupportedError`."""
    cap = detect_sixel_support(
        env=env,
        check_deps=check_deps,
        dep_finder=dep_finder,
        query_da1=query_da1,
    )
    if not cap.supported:
        raise SixelUnsupportedError(cap.reason)
    return cap


def compute_preview_box_size(
    board_width_cells: int,
    *,
    aspect_ratio: float = 16.0 / 9.0,
    cell_aspect: float = 2.0,
    min_cols: int = 24,
    max_cols: int = 120,
) -> tuple[int, int]:
    """Compute a clamped 16:9 `(cols, rows)` terminal cell box for preview frames."""
    cols = max(min_cols, min(max_cols, int(board_width_cells)))
    rows = max(4, round(cols / (aspect_ratio * cell_aspect)))
    return cols, rows


def _decode_validated_png(data: bytes) -> tuple[int, int]:
    from PIL import Image

    with Image.open(io.BytesIO(data)) as img:
        img.load()
        width, height = img.size
    if width <= 0 or height <= 0:
        raise ValueError(f"Invalid PNG dimensions: {width}x{height}")
    return int(width), int(height)


def load_live_preview_frame(
    preview_path: str | Path,
    *,
    last_mtime_ns: int | None = None,
    retries: int = 3,
    retry_delay: float = 0.02,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> LivePreviewFrame | None:
    """Load and validate a new PNG frame only when `st_mtime_ns` changes."""
    path = Path(preview_path)
    attempts = max(1, int(retries))

    for attempt in range(attempts):
        try:
            mtime_ns = path.stat().st_mtime_ns
        except FileNotFoundError:
            return None
        except (PermissionError, OSError):
            if attempt + 1 < attempts and retry_delay > 0:
                sleep_fn(retry_delay)
            continue

        if last_mtime_ns is not None and mtime_ns == last_mtime_ns:
            return None

        try:
            data = path.read_bytes()
            if not data:
                raise EOFError("Preview PNG is empty")
            width, height = _decode_validated_png(data)
        except FileNotFoundError:
            return None
        except (PermissionError, OSError, SyntaxError, ValueError, EOFError):
            if attempt + 1 < attempts and retry_delay > 0:
                sleep_fn(retry_delay)
            continue

        return LivePreviewFrame(
            path=path,
            mtime_ns=mtime_ns,
            width=width,
            height=height,
            png_bytes=data,
        )

    return None
