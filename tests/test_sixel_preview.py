"""Unit tests for strict Sixel capability detection, sizing, and atomic frame loading."""

from __future__ import annotations

import os
import struct
import sys
import types
import zlib
from pathlib import Path
from typing import Self

import pytest

from machina.sixel_preview import (
    LIVE_PREVIEW_FILENAME,
    LivePreviewFrame,
    SixelCapability,
    SixelUnsupportedError,
    compute_preview_box_size,
    detect_sixel_support,
    load_live_preview_frame,
    require_sixel_support,
)


def _make_png_bytes(width: int = 16, height: int = 9) -> bytes:
    """Build a minimal valid RGB PNG without requiring Pillow at test-generation time."""
    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    raw_rows = b"".join(b"\x00" + (b"\x7c\x3a\xed" * width) for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw_rows))
        + _chunk(b"IEND", b"")
    )


def _install_pil_stub_if_missing(monkeypatch: pytest.MonkeyPatch) -> bool:
    """Install a strict PNG-validating PIL.Image stub when Pillow isn't in local host venv."""
    try:
        from PIL import Image as _RealImage  # noqa: F401
        return False
    except ImportError:
        pass

    class _StubImage:
        def __init__(self, data: bytes) -> None:
            if not data.startswith(b"\x89PNG\r\n\x1a\n") or b"IEND" not in data:
                raise OSError("truncated or invalid PNG")
            ihdr_idx = data.find(b"IHDR")
            if ihdr_idx < 0 or len(data) < ihdr_idx + 12:
                raise SyntaxError("missing IHDR")
            self.size = struct.unpack(">II", data[ihdr_idx + 4 : ihdr_idx + 12])

        def load(self) -> None:
            return None

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    image_mod = types.ModuleType("PIL.Image")
    image_mod.open = lambda buf: _StubImage(buf.read())  # type: ignore[attr-defined]
    pil_mod = types.ModuleType("PIL")
    pil_mod.Image = image_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "PIL", pil_mod)
    monkeypatch.setitem(sys.modules, "PIL.Image", image_mod)
    return True


def test_detect_sixel_support_missing_deps_fails_loudly() -> None:
    cap = detect_sixel_support(
        env={"WT_SESSION": "wt-123"},
        check_deps=True,
        dep_finder=lambda name: None if name == "textual_image.widget.SixelImage" else object(),
    )
    assert cap.supported is False
    assert "textual_image.widget.SixelImage" in cap.reason
    assert "half-block" in cap.reason.lower()

    cap_both = detect_sixel_support(
        env={"MACHINA_FORCE_SIXEL": "1"},
        check_deps=True,
        dep_finder=lambda _name: None,
    )
    assert cap_both.supported is False
    assert "PIL" in cap_both.reason
    assert "textual_image.widget.SixelImage" in cap_both.reason


def test_detect_sixel_support_env_flags_and_precedence() -> None:
    def all_deps(_name: str) -> object:
        return object()

    disabled = detect_sixel_support(
        env={"MACHINA_DISABLE_SIXEL": "1", "MACHINA_FORCE_SIXEL": "1", "WT_SESSION": "wt-1"},
        dep_finder=all_deps,
    )
    assert disabled.supported is False
    assert "MACHINA_DISABLE_SIXEL" in disabled.reason

    forced = detect_sixel_support(
        env={"MACHINA_FORCE_SIXEL": "true"},
        dep_finder=all_deps,
    )
    assert forced.supported is True
    assert forced.terminal == "forced"
    assert forced.backend == "textual-image"

    wt = detect_sixel_support(env={"WT_SESSION": "guid-1"}, dep_finder=all_deps)
    assert wt.supported is True
    assert wt.terminal == "Windows Terminal"
    assert wt.backend == "textual-image"

    wez = detect_sixel_support(env={"TERM_PROGRAM": "WezTerm"}, dep_finder=all_deps)
    assert wez.supported is True
    assert wez.terminal == "WezTerm"

    foot = detect_sixel_support(env={"TERM": "foot-extra"}, dep_finder=all_deps)
    assert foot.supported is True
    assert foot.terminal == "foot-extra"

    unknown = detect_sixel_support(env={"TERM": "xterm-256color"}, dep_finder=all_deps)
    assert unknown.supported is False
    assert "Windows Terminal 1.22+" in unknown.reason
    assert "half-block" in unknown.reason.lower()


def test_detect_sixel_support_da1_parsing_and_require_raises() -> None:
    cap_yes = detect_sixel_support(
        env={"TERM": "xterm-256color"},
        check_deps=False,
        query_da1=lambda: "\x1b[?62;1;2;4;6c",
    )
    assert cap_yes.supported is True
    assert cap_yes.backend == "textual-image"

    cap_no = detect_sixel_support(
        env={"WT_SESSION": "wt-1"},
        check_deps=False,
        query_da1=lambda: "\x1b[?62;1;2;6c",
    )
    assert cap_no.supported is False
    assert "DA1 param 4" in cap_no.reason

    # Empty or raising DA1 falls back cleanly to terminal env detection
    cap_empty = detect_sixel_support(
        env={"WT_SESSION": "wt-1"},
        check_deps=False,
        query_da1=lambda: "",
    )
    assert cap_empty.supported is True
    assert cap_empty.terminal == "Windows Terminal"

    def _boom() -> str:
        raise TimeoutError("da1 timeout")

    cap_err = detect_sixel_support(
        env={"WT_SESSION": "wt-1"},
        check_deps=False,
        query_da1=_boom,
    )
    assert cap_err.supported is True

    with pytest.raises(SixelUnsupportedError, match="half-block"):
        require_sixel_support(env={"TERM": "dumb"}, check_deps=False)

    ok_cap = require_sixel_support(env={"WT_SESSION": "wt-1"}, check_deps=False)
    assert isinstance(ok_cap, SixelCapability)
    assert ok_cap.supported is True


@pytest.mark.parametrize(
    ("board_width", "expected"),
    [
        (-10, (24, 7)),
        (0, (24, 7)),
        (12, (24, 7)),
        (24, (24, 7)),
        (64, (64, 18)),
        (96, (96, 27)),
        (200, (120, 34)),
    ],
)
def test_compute_preview_box_size_boundaries(
    board_width: int, expected: tuple[int, int]
) -> None:
    assert compute_preview_box_size(board_width) == expected


def test_load_live_preview_frame_missing_and_mtime_gating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_pil_stub_if_missing(monkeypatch)
    path = tmp_path / LIVE_PREVIEW_FILENAME
    assert load_live_preview_frame(path) is None

    png = _make_png_bytes(32, 18)
    path.write_bytes(png)
    frame = load_live_preview_frame(path)
    assert isinstance(frame, LivePreviewFrame)
    assert frame.path == path
    assert frame.width == 32
    assert frame.height == 18
    assert frame.png_bytes == png

    # Same mtime_ns skips re-read and returns None
    assert load_live_preview_frame(path, last_mtime_ns=frame.mtime_ns) is None

    # Advancing mtime_ns triggers reload
    newer_ns = frame.mtime_ns + 1_000_000
    os.utime(path, ns=(newer_ns, newer_ns))
    frame2 = load_live_preview_frame(path, last_mtime_ns=frame.mtime_ns)
    assert frame2 is not None
    assert frame2.mtime_ns == newer_ns


def test_load_live_preview_frame_retries_transient_errors_and_rejects_corrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_pil_stub_if_missing(monkeypatch)
    path = tmp_path / LIVE_PREVIEW_FILENAME
    png = _make_png_bytes(16, 9)
    path.write_bytes(png)

    sleeps: list[float] = []
    calls = 0
    real_read_bytes = Path.read_bytes

    def _flaky_read_bytes(self: Path) -> bytes:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise PermissionError("locked by bind mount")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _flaky_read_bytes)
    frame = load_live_preview_frame(
        path, retries=3, retry_delay=0.05, sleep_fn=sleeps.append
    )
    assert frame is not None
    assert calls == 3
    assert sleeps == [0.05, 0.05]

    # Truncated / corrupt PNG returns None after retries
    monkeypatch.setattr(Path, "read_bytes", real_read_bytes)
    path.write_bytes(b"\x89PNG\r\n\x1a\ntruncated")
    sleeps.clear()
    assert (
        load_live_preview_frame(
            path, retries=3, retry_delay=0.01, sleep_fn=sleeps.append
        )
        is None
    )
    assert len(sleeps) == 2

    # Empty file returns None after retries
    path.write_bytes(b"")
    assert load_live_preview_frame(path, retries=2, retry_delay=0.0) is None
