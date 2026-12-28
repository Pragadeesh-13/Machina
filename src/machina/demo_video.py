"""FFprobe/FFmpeg video probing, motion detection, validation, frame extraction, and trimming."""

from __future__ import annotations

import itertools
import json
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

_VIDEO_EXTENSIONS = {".mp4", ".webm", ".mov", ".m4v", ".mkv"}
_SCAN_WIDTH = 96
_SCAN_HEIGHT = 54
_SCAN_FRAME_BYTES = _SCAN_WIDTH * _SCAN_HEIGHT * 3


def find_tool(name: str) -> str | None:
    """Locate a CLI tool even when the parent environment PATH is minimal (e.g. T3 MCP)."""
    found = shutil.which(name)
    if found:
        return found
    home = Path.home()
    local_app = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
    winget_globs = {
        "ffmpeg": ("Gyan.FFmpeg*", "ffmpeg.exe"),
        "ffprobe": ("Gyan.FFmpeg*", "ffprobe.exe"),
    }
    if name in winget_globs:
        pattern, exe_name = winget_globs[name]
        roots = local_app / "Microsoft" / "WinGet" / "Packages"
        if roots.exists():
            matches = sorted(roots.glob(f"{pattern}/**/{exe_name}"), reverse=True)
            if matches:
                return str(matches[0])
    fallbacks = [
        local_app / "Microsoft" / "WinGet" / "Links" / f"{name}.exe",
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / name / f"{name}.exe",
        home / "scoop" / "shims" / f"{name}.exe",
        home / "go" / "bin" / f"{name}.exe",
        Path(r"C:\ProgramData\chocolatey\bin") / f"{name}.exe",
    ]
    for candidate in fallbacks:
        if candidate.exists():
            return str(candidate)
    return None


def looks_like_video_file(path: Path) -> bool:
    """Return True when `path` starts with a recognized MP4, WebM/Matroska, or AVI header."""
    try:
        with path.open("rb") as fh:
            head = fh.read(16)
    except OSError:
        return False
    if len(head) < 8:
        return False
    return (
        b"ftyp" in head
        or head.startswith(b"\x1a\x45\xdf\xa3")
        or (head[:4] == b"RIFF" and head[8:12] == b"AVI ")
    )


def _run_text_cmd(
    cmd: list[str],
    *,
    timeout: int,
    run_fn: Callable[..., Any] | None = None,
) -> subprocess.CompletedProcess[str] | None:
    runner = run_fn or subprocess.run
    try:
        return runner(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _parse_ffprobe_payload(raw_stdout: str) -> dict[str, Any]:
    try:
        data = json.loads(raw_stdout or "{}")
    except ValueError:
        return {"valid": False, "error": "ffprobe returned non-JSON output"}
    streams = data.get("streams") or []
    v_stream = next(
        (s for s in streams if isinstance(s, dict) and s.get("codec_type") == "video"),
        None,
    )
    if v_stream is None:
        return {"valid": False, "error": "no video stream found"}
    fmt = data.get("format") if isinstance(data.get("format"), dict) else {}
    return {
        "valid": True,
        "width": _safe_int(v_stream.get("width")),
        "height": _safe_int(v_stream.get("height")),
        "duration": _safe_float(v_stream.get("duration") or fmt.get("duration")),
    }


def _safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _safe_float(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def probe_video_metadata_raw(
    video_path: Path,
    ffprobe: str,
    *,
    run_fn: Callable[..., Any] | None = None,
) -> dict[str, Any] | None:
    """Return detailed ffprobe metadata dict, or `None` if ffprobe cannot be executed."""
    cmd = [
        ffprobe,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(video_path),
    ]
    proc = _run_text_cmd(cmd, timeout=20, run_fn=run_fn)
    if proc is None:
        return None
    if proc.returncode != 0:
        return {"valid": False, "error": (proc.stderr or proc.stdout or "").strip()[:200]}
    return _parse_ffprobe_payload(proc.stdout or "")


def probe_video_metadata(
    video_path: Path,
    *,
    find_tool: Callable[[str], str | None] | None = None,
    run_fn: Callable[..., Any] | None = None,
) -> tuple[int, int, float]:
    """Return `(width, height, duration_seconds)` via `ffprobe`, or `(0, 0, 0.0)` on failure."""
    tool_finder = find_tool or _default_find_tool
    ffprobe = tool_finder("ffprobe")
    if not ffprobe:
        return 0, 0, 0.0
    meta = probe_video_metadata_raw(video_path, ffprobe, run_fn=run_fn)
    if not meta or not meta.get("valid"):
        return 0, 0, 0.0
    return int(meta["width"]), int(meta["height"]), float(meta["duration"])


def frame_has_content(frame: bytes, width: int, height: int) -> bool:
    """Return True when a low-res RGB frame has more than a blank/flat background."""
    total = width * height
    if total <= 0 or len(frame) < total * 3:
        return False
    red = green = blue = 0
    for idx in range(0, total * 3, 3):
        red += frame[idx]
        green += frame[idx + 1]
        blue += frame[idx + 2]
    avg_r, avg_g, avg_b = red / total, green / total, blue / total
    changed = sum(
        1
        for idx in range(0, total * 3, 3)
        if abs(frame[idx] - avg_r) + abs(frame[idx + 1] - avg_g) + abs(frame[idx + 2] - avg_b) > 55
    )
    return changed >= max(12, int(total * 0.004))


def frames_differ(frame_a: bytes, frame_b: bytes, width: int, height: int) -> bool:
    """Return True when two low-res RGB frames show meaningful visible UI change."""
    total = width * height
    if total <= 0 or len(frame_a) < total * 3 or len(frame_b) < total * 3:
        return False
    changed = sum(
        1
        for idx in range(0, total * 3, 3)
        if (
            abs(frame_a[idx] - frame_b[idx])
            + abs(frame_a[idx + 1] - frame_b[idx + 1])
            + abs(frame_a[idx + 2] - frame_b[idx + 2])
        )
        > 40
    )
    return changed >= max(10, int(total * 0.003))


def _decode_lowres_frames(
    video_path: Path,
    ffmpeg: str,
    *,
    fps: int,
    max_frames: int,
    run_fn: Callable[..., Any] | None = None,
) -> list[bytes] | None:
    """Decode up to `max_frames` low-res RGB24 frames from `video_path` via `ffmpeg`."""
    runner = run_fn or subprocess.run
    try:
        proc = runner(
            [
                ffmpeg,
                "-v",
                "error",
                "-i",
                str(video_path),
                "-vf",
                f"fps={fps},scale={_SCAN_WIDTH}:{_SCAN_HEIGHT}",
                "-frames:v",
                str(max_frames),
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    raw = proc.stdout
    if isinstance(raw, str):
        raw = raw.encode("latin-1", errors="ignore")
    if not isinstance(raw, (bytes, bytearray)) or len(raw) < _SCAN_FRAME_BYTES:
        return []
    count = min(max_frames, len(raw) // _SCAN_FRAME_BYTES)
    return [
        bytes(raw[i * _SCAN_FRAME_BYTES : (i + 1) * _SCAN_FRAME_BYTES])
        for i in range(count)
    ]


def check_video_motion(
    video_path: Path,
    duration: float,
    *,
    find_tool: Callable[[str], str | None] | None = None,
    run_fn: Callable[..., Any] | None = None,
) -> tuple[bool, str]:
    """Sample frames across `video_path` and verify visible UI content and motion."""
    tool_finder = find_tool or _default_find_tool
    ffmpeg = tool_finder("ffmpeg")
    if not ffmpeg:
        return True, ""

    sample_fps = max(2, min(10, round(4.0 / max(duration, 0.25)))) if 0.0 < duration < 1.5 else 2
    frames = _decode_lowres_frames(
        video_path,
        ffmpeg,
        fps=sample_fps,
        max_frames=120,
        run_fn=run_fn,
    )
    if not frames:
        return True, ""

    has_content = any(frame_has_content(f, _SCAN_WIDTH, _SCAN_HEIGHT) for f in frames)
    if not has_content:
        return False, "Video contains only blank/uniform frames (no visible UI content)."

    first_frame = frames[0]
    has_motion = any(
        frames_differ(prev, curr, _SCAN_WIDTH, _SCAN_HEIGHT)
        or frames_differ(first_frame, curr, _SCAN_WIDTH, _SCAN_HEIGHT)
        for prev, curr in itertools.pairwise(frames)
    )
    if len(frames) >= 2 and not has_motion:
        return (
            False,
            "Video is completely static/frozen (no visible interaction or UI change detected across frames).",
        )
    return True, ""


def _check_video_file_basics(video_path: Path) -> str | None:
    if not video_path.exists():
        return f"Video file does not exist: {video_path.name}"
    try:
        size = video_path.stat().st_size
    except OSError as exc:
        return f"Could not stat video file: {exc}"
    if size <= 0:
        return f"Video file {video_path.name} is empty (0 bytes)."
    if not looks_like_video_file(video_path):
        return (
            f"Output file {video_path.name} is not a valid MP4/WebM video container "
            "(missing container header)."
        )
    return None


def _check_video_probe_bounds(
    video_path: Path,
    *,
    min_duration_s: float,
    min_width: int,
    min_height: int,
    tool_finder: Callable[[str], str | None],
    run_fn: Callable[..., Any] | None,
) -> tuple[list[str], float, bool]:
    """Return `(errors, duration, fatal_corrupt)` from ffprobe metadata inspection."""
    ffprobe = tool_finder("ffprobe")
    if not ffprobe:
        return [], 0.0, False
    meta = probe_video_metadata_raw(video_path, ffprobe, run_fn=run_fn)
    if meta is None:
        return [], 0.0, False
    if not meta.get("valid"):
        detail = str(meta.get("error") or "unreadable stream")
        return [f"Invalid or corrupt video file ({detail})."], 0.0, True

    errors: list[str] = []
    width, height = int(meta.get("width") or 0), int(meta.get("height") or 0)
    duration = float(meta.get("duration") or 0.0)
    if width < min_width or height < min_height:
        errors.append(
            f"Video resolution {width}x{height} is below minimum "
            f"{min_width}x{min_height} (expected 1280x720)."
        )
    if duration < min_duration_s:
        errors.append(
            f"Video duration {duration:.2f}s is too short (< {min_duration_s:g}s) "
            "to clearly show before, interaction, and outcome."
        )
    return errors, duration, False


def collect_video_validation_errors(
    video_path: Path,
    *,
    min_duration_s: float = 2.0,
    min_width: int = 800,
    min_height: int = 450,
    find_tool: Callable[[str], str | None] | None = None,
    run_fn: Callable[..., Any] | None = None,
) -> list[str]:
    """Run deterministic programmatic quality checks and return all failure messages."""
    basic_err = _check_video_file_basics(video_path)
    if basic_err is not None:
        return [basic_err]

    tool_finder = find_tool or _default_find_tool
    errors, duration, fatal = _check_video_probe_bounds(
        video_path,
        min_duration_s=min_duration_s,
        min_width=min_width,
        min_height=min_height,
        tool_finder=tool_finder,
        run_fn=run_fn,
    )
    if fatal:
        return errors

    motion_ok, motion_err = check_video_motion(
        video_path,
        duration,
        find_tool=tool_finder,
        run_fn=run_fn,
    )
    if not motion_ok and motion_err:
        errors.append(motion_err)
    return errors


def validate_demo_video(
    video_path: Path,
    *,
    min_duration_s: float = 2.0,
    min_width: int = 800,
    min_height: int = 450,
    find_tool: Callable[[str], str | None] | None = None,
    run_fn: Callable[..., Any] | None = None,
) -> tuple[bool, str]:
    """Validate a recorded demo video and return `(is_valid, reason)`."""
    errors = collect_video_validation_errors(
        video_path,
        min_duration_s=min_duration_s,
        min_width=min_width,
        min_height=min_height,
        find_tool=find_tool,
        run_fn=run_fn,
    )
    if errors:
        return False, "; ".join(errors)
    return True, ""


def _compute_frame_timestamps(duration: float, count: int) -> list[float]:
    n = max(2, min(int(count), 10))
    if duration <= 0.5:
        return [0.1, 0.5]
    span = max(0.2, duration - 0.35)
    return [0.2, *(round(0.2 + span * (idx / (n - 1)), 2) for idx in range(1, n))]


def _extract_single_frame(
    ffmpeg: str,
    video_path: Path,
    ts: float,
    frame_path: Path,
    runner: Callable[..., Any],
) -> bool:
    try:
        proc = runner(
            [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{ts:.2f}",
                "-i",
                str(video_path),
                "-frames:v",
                "1",
                str(frame_path),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and frame_path.exists() and frame_path.stat().st_size > 0


def extract_review_frames(
    video_path: Path,
    out_dir: Path,
    *,
    duration: float = 0.0,
    count: int = 6,
    find_tool: Callable[[str], str | None] | None = None,
    run_fn: Callable[..., Any] | None = None,
) -> list[Path]:
    """Extract evenly spaced PNG frames across `video_path` for Beyonder vision review."""
    tool_finder = find_tool or _default_find_tool
    runner = run_fn or subprocess.run
    ffmpeg = tool_finder("ffmpeg")
    if not ffmpeg or not video_path.exists():
        return []

    effective_duration = float(duration or 0.0)
    if effective_duration <= 0.0:
        _, _, effective_duration = probe_video_metadata(
            video_path,
            find_tool=tool_finder,
            run_fn=runner,
        )

    out_dir.mkdir(parents=True, exist_ok=True)
    frames: list[Path] = []
    for idx, ts in enumerate(_compute_frame_timestamps(effective_duration, count), start=1):
        frame_path = out_dir / f"frame_{idx:02d}_t{ts:.2f}s.png"
        if _extract_single_frame(ffmpeg, video_path, ts, frame_path, runner):
            frames.append(frame_path)
    return frames


def _find_first_content_time(
    video_path: Path,
    ffmpeg: str,
    *,
    run_fn: Callable[..., Any] | None = None,
) -> float:
    """Scan low-res frames from `ffmpeg` and return when visible content first appears."""
    scan_fps = 10
    frames = _decode_lowres_frames(
        video_path,
        ffmpeg,
        fps=scan_fps,
        max_frames=300,
        run_fn=run_fn,
    )
    if not frames:
        return 0.0
    for index, frame in enumerate(frames):
        if frame_has_content(frame, _SCAN_WIDTH, _SCAN_HEIGHT):
            return index / scan_fps
    return 0.0


def _codec_args_for_suffix(suffix: str) -> list[str]:
    if suffix == ".webm":
        return ["-c:v", "libvpx-vp9", "-b:v", "0", "-crf", "34"]
    return [
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
    ]


def trim_leading_blank(
    video_path: Path,
    *,
    find_tool: Callable[[str], str | None] | None = None,
    run_fn: Callable[..., Any] | None = None,
) -> bool:
    """Trim leading blank/uniform frames in place. Returns True if the file was trimmed."""
    suffix = video_path.suffix.lower()
    if suffix not in _VIDEO_EXTENSIONS:
        return False
    tool_finder = find_tool or _default_find_tool
    ffmpeg = tool_finder("ffmpeg")
    if not ffmpeg or not video_path.exists() or not looks_like_video_file(video_path):
        return False

    content_time = _find_first_content_time(video_path, ffmpeg, run_fn=run_fn)
    if content_time <= 0.15:
        return False

    trimmed = video_path.with_name(f".{video_path.stem}.trimmed{video_path.suffix}")
    cmd = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        f"{max(0.0, content_time - 0.05):.3f}",
        "-i",
        str(video_path),
        "-an",
        *_codec_args_for_suffix(suffix),
        str(trimmed),
    ]
    proc = _run_text_cmd(cmd, timeout=120, run_fn=run_fn)
    if proc is not None and proc.returncode == 0 and trimmed.exists() and trimmed.stat().st_size > 0:
        os.replace(trimmed, video_path)
        return True
    trimmed.unlink(missing_ok=True)
    return False


_default_find_tool = find_tool
