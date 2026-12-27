"""Isolated Docker Xvfb virtual-display sandbox and FFmpeg x11grab recorder for PR demos."""

from __future__ import annotations

import logging
import os
import re
import shlex
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from machina.sandbox.docker_runner import DockerUnavailableError

DEFAULT_DEMO_IMAGE = "machina-demo:latest"
DEFAULT_DISPLAY = ":99"
DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 720
DEFAULT_FPS = 24
LIVE_PREVIEW_FILENAME = "live_preview.png"
DEFAULT_PREVIEW_WIDTH = 800
DEFAULT_PREVIEW_HEIGHT = 450
DEFAULT_PREVIEW_FPS = 3
_ESTIMATED_DEMO_BUILD_SECONDS = 180.0

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DockerBuildProgress:
    """Snapshot of a live `docker build` with percentage and rolling ETA."""

    image: str
    percent: int
    eta_seconds: int | None
    stage: str
    done: bool = False


def format_eta(seconds: int | None) -> str:
    """Format an ETA in seconds as a compact human string (e.g. `~1m 25s left`)."""
    if seconds is None:
        return "estimating ETA…"
    sec = max(0, int(seconds))
    if sec < 60:
        return f"~{sec}s left"
    mins, rem = divmod(sec, 60)
    return f"~{mins}m {rem:02d}s left"


def format_build_progress_bar(progress: DockerBuildProgress, *, width: int = 18) -> str:
    """Render a crisp text progress bar with percent, ETA, and current stage."""
    pct = max(0, min(100, int(progress.percent)))
    filled = round((pct / 100.0) * max(4, width))
    bar = "█" * filled + "░" * (max(4, width) - filled)
    if progress.done:
        return f"[{bar}] 100% · ready"
    eta_str = format_eta(progress.eta_seconds)
    stage = f" · {progress.stage}" if progress.stage else ""
    return f"[{bar}] {pct:>3d}% · {eta_str}{stage}"


def _parse_build_progress_line(line: str, current_pct: int) -> tuple[int, str | None]:
    """Infer `(percent, stage_label)` from a BuildKit `--progress=plain` output line."""
    text = (line or "").strip()
    if not text:
        return current_pct, None
    low = text.lower()
    if "exporting layers" in low:
        return max(current_pct, 82), "Exporting image layers…"
    if "unpacking to" in low:
        return max(current_pct, 92), "Unpacking image…"
    if "naming to" in low:
        return max(current_pct, 90), "Tagging image…"
    if "chrome headless shell" in low or "chromium" in low:
        m = re.search(r"(\d{1,3})%", text)
        if m:
            dl = min(100, int(m.group(1)))
            return max(current_pct, 50 + int(dl * 0.28)), f"Downloading Chromium ({dl}%)…"
        return max(current_pct, 52), "Downloading Playwright Chromium…"
    if "pip install" in low or "collecting playwright" in low or "installing collected packages" in low:
        return max(current_pct, 36), "Installing Playwright & textual-serve…"
    if "apt-get" in low or "fetched " in low or "unpacking " in low:
        return max(current_pct, 16), "Installing Xvfb, FFmpeg & fonts…"
    if "load metadata" in low or "from docker.io" in low:
        return max(current_pct, 6), "Pulling base Python image…"
    m_pct = re.search(r"\|\s*(\d{1,3})%", text)
    if m_pct and current_pct >= 45:
        dl = min(100, int(m_pct.group(1)))
        return max(current_pct, 50 + int(dl * 0.28)), f"Downloading browser assets ({dl}%)…"
    return current_pct, None


def find_demo_dockerfile(repo_path: Path | None = None) -> Path | None:
    """Locate `docker/Dockerfile.demo` inside the Machina package or given repo."""
    candidates: list[Path] = []
    if repo_path is not None:
        candidates.append(repo_path.resolve() / "docker" / "Dockerfile.demo")
    pkg_root = Path(__file__).resolve().parents[3]
    candidates.append(pkg_root / "docker" / "Dockerfile.demo")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def demo_image_exists(image: str = DEFAULT_DEMO_IMAGE) -> bool:
    """Return True when the Docker demo image is already present locally."""
    try:
        proc = subprocess.run(
            ["docker", "image", "inspect", image],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return proc.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False


def ensure_demo_image(
    *,
    image: str = DEFAULT_DEMO_IMAGE,
    dockerfile_path: Path | None = None,
    timeout_seconds: int = 900,
    on_progress: Callable[[DockerBuildProgress], None] | None = None,
) -> bool:
    """Ensure the `machina-demo` Xvfb + Playwright + FFmpeg image exists, building with live progress."""
    if demo_image_exists(image):
        if on_progress is not None:
            on_progress(DockerBuildProgress(image=image, percent=100, eta_seconds=0, stage="Ready", done=True))
        return True
    df = dockerfile_path or find_demo_dockerfile()
    if df is None or not df.is_file():
        return False

    t0 = time.monotonic()
    pct = 3
    stage = "Starting Docker build…"
    if on_progress is not None:
        on_progress(
            DockerBuildProgress(
                image=image,
                percent=pct,
                eta_seconds=int(_ESTIMATED_DEMO_BUILD_SECONDS),
                stage=stage,
            )
        )

    try:
        proc = subprocess.Popen(
            [
                "docker",
                "build",
                "--progress=plain",
                "-f",
                str(df),
                "-t",
                image,
                str(df.parent.parent),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except (FileNotFoundError, OSError):
        return False

    try:
        assert proc.stdout is not None
        last_emit = t0
        for raw_line in proc.stdout:
            now = time.monotonic()
            elapsed = now - t0
            if elapsed > timeout_seconds:
                proc.kill()
                proc.wait(timeout=5)
                return False
            new_pct, new_stage = _parse_build_progress_line(raw_line, pct)
            # Smooth time-based creep so the bar stays alive between big BuildKit steps.
            time_pct = min(94, int((elapsed / _ESTIMATED_DEMO_BUILD_SECONDS) * 90))
            pct = max(pct, new_pct, time_pct)
            if new_stage:
                stage = new_stage
            if on_progress is not None and (new_stage or (now - last_emit) >= 0.75):
                last_emit = now
                if pct >= 8:
                    est_total = max(_ESTIMATED_DEMO_BUILD_SECONDS * 0.4, elapsed / (pct / 100.0))
                    eta = max(1, int(est_total - elapsed))
                else:
                    eta = max(1, int(_ESTIMATED_DEMO_BUILD_SECONDS - elapsed))
                on_progress(
                    DockerBuildProgress(image=image, percent=pct, eta_seconds=eta, stage=stage)
                )
        rc = proc.wait(timeout=30)
    except (OSError, subprocess.SubprocessError):
        with suppress(Exception):
            proc.kill()
        return False
    finally:
        with suppress(Exception):
            if proc.stdout is not None:
                proc.stdout.close()

    if rc == 0:
        if on_progress is not None:
            on_progress(DockerBuildProgress(image=image, percent=100, eta_seconds=0, stage="Ready", done=True))
        return True
    return False


class DockerDemoSandbox:
    """Runs demo walkthrough scripts inside an isolated Linux Docker container with Xvfb :99."""

    def __init__(
        self,
        *,
        image: str = DEFAULT_DEMO_IMAGE,
        width: int = DEFAULT_WIDTH,
        height: int = DEFAULT_HEIGHT,
        cpus: float = 2.0,
        memory: str = "2g",
        display: str = DEFAULT_DISPLAY,
    ) -> None:
        self.image = image
        self.width = int(width)
        self.height = int(height)
        self.cpus = float(cpus)
        self.memory = memory
        self.display = display

    def build_command(
        self,
        *,
        worktree_path: Path,
        out_dir: Path,
        script_path: Path,
        container_name: str | None = None,
        extra_env: dict[str, str] | None = None,
        read_only_workspace: bool = False,
    ) -> list[str]:
        """Build the `docker run` argv executing `script_path` under `Xvfb :99`."""
        name = container_name or f"machina-demo-{uuid.uuid4().hex[:10]}"
        ws_mount = f"{worktree_path.resolve()}:/workspace"
        if read_only_workspace:
            ws_mount += ":ro"
        out_mount = f"{out_dir.resolve()}:/demo_out"
        script_mount = f"{script_path.resolve()}:/demo_script.py:ro"

        env_flags: list[str] = [
            "-e", f"DISPLAY={self.display}",
            "-e", "TERM=xterm-256color",
            "-e", "COLORTERM=truecolor",
            "-e", "FORCE_COLOR=1",
            "-e", "PYTHONUNBUFFERED=1",
            "-e", "PYTHONPATH=/workspace/src:/workspace",
            "-e", f"MACHINA_DEMO_WIDTH={self.width}",
            "-e", f"MACHINA_DEMO_HEIGHT={self.height}",
            "-e", "MACHINA_DEMO_OUT_DIR=/demo_out",
            "-e", "MACHINA_DEMO_IN_DOCKER=1",
        ]
        for key, value in (extra_env or {}).items():
            env_flags.extend(["-e", f"{key}={value}"])

        inner_cmd = (
            f"Xvfb {shlex.quote(self.display)} -screen 0 {self.width}x{self.height}x24 "
            "-ac +extension GLX +render -noreset >/tmp/xvfb.log 2>&1 & "
            "XVFB_PID=$!; "
            "trap 'kill $XVFB_PID 2>/dev/null || true' EXIT; "
            "sleep 0.6; "
            "python3 /demo_script.py"
        )

        return [
            "docker",
            "run",
            "--rm",
            "--init",
            "--name",
            name,
            "--shm-size",
            "1g",
            "--cpus",
            str(self.cpus),
            "--memory",
            self.memory,
            "-w",
            "/workspace",
            "-v",
            ws_mount,
            "-v",
            out_mount,
            "-v",
            script_mount,
            *env_flags,
            self.image,
            "bash",
            "-lc",
            inner_cmd,
        ]

    def run_script(
        self,
        *,
        worktree_path: Path,
        out_dir: Path,
        script_path: Path,
        timeout_seconds: int = 300,
        extra_env: dict[str, str] | None = None,
        read_only_workspace: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        """Execute `script_path` inside the isolated Xvfb container."""
        out_dir.mkdir(parents=True, exist_ok=True)
        argv = self.build_command(
            worktree_path=worktree_path,
            out_dir=out_dir,
            script_path=script_path,
            extra_env=extra_env,
            read_only_workspace=read_only_workspace,
        )
        try:
            return subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
                check=False,
            )
        except FileNotFoundError as exc:
            raise DockerUnavailableError("Docker CLI was not found on PATH.") from exc


def publish_preview_frame_atomic(
    src_path: str | Path,
    dst_path: str | Path,
    *,
    retries: int = 3,
    retry_delay: float = 0.02,
) -> bool:
    """Atomically publish a non-empty preview PNG to `dst_path` with Windows lock retries."""
    src = Path(src_path)
    dst = Path(dst_path)
    try:
        data = src.read_bytes()
    except OSError:
        return False
    if not data:
        return False

    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False

    tmp_path = dst.parent / f".live_preview.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(data)
            fh.flush()
    except OSError:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        return False

    attempts = max(1, int(retries))
    delay = max(0.0, float(retry_delay))
    for attempt in range(attempts):
        try:
            os.replace(tmp_path, dst)
            return True
        except (PermissionError, OSError):
            if attempt < attempts - 1 and delay > 0:
                time.sleep(delay)

    with suppress(OSError):
        tmp_path.unlink(missing_ok=True)
    return False


def cleanup_preview_files(
    out_dir: str | Path,
    *,
    preview_filename: str = LIVE_PREVIEW_FILENAME,
    retries: int = 3,
    retry_delay: float = 0.02,
) -> int:
    """Delete `preview_filename` and leftover `.live_preview.*.tmp` files without raising."""
    root = Path(out_dir)
    if not root.exists() or not root.is_dir():
        return 0

    candidates: list[Path] = [root / preview_filename]
    seen: set[Path] = {candidates[0]}
    try:
        for tmp_file in root.glob(".live_preview.*.tmp"):
            if tmp_file not in seen:
                candidates.append(tmp_file)
                seen.add(tmp_file)
    except OSError:
        pass

    attempts = max(1, int(retries))
    delay = max(0.0, float(retry_delay))
    removed = 0
    for candidate in candidates:
        for attempt in range(attempts):
            try:
                candidate.unlink()
                removed += 1
                break
            except FileNotFoundError:
                break
            except (PermissionError, OSError):
                if attempt < attempts - 1 and delay > 0:
                    time.sleep(delay)
    return removed


def _stop_preview_process(proc: subprocess.Popen[bytes] | None) -> None:
    """Terminate, wait, or kill the secondary preview ffmpeg process within bounded timeouts."""
    if proc is None:
        return
    if proc.poll() is None:
        with suppress(Exception):
            proc.terminate()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            with suppress(Exception):
                proc.kill()
            with suppress(Exception):
                proc.wait(timeout=3.0)
    with suppress(Exception):
        if proc.stdout is not None:
            proc.stdout.close()
    with suppress(Exception):
        if proc.stderr is not None:
            proc.stderr.close()


@contextmanager
def xvfb_recorder(
    out_path: str | Path,
    *,
    display: str | None = None,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    fps: int = DEFAULT_FPS,
    draw_mouse: bool = False,
    live_preview: bool = True,
    preview_filename: str = LIVE_PREVIEW_FILENAME,
    preview_width: int = DEFAULT_PREVIEW_WIDTH,
    preview_height: int = DEFAULT_PREVIEW_HEIGHT,
    preview_fps: int = DEFAULT_PREVIEW_FPS,
) -> Iterator[Path]:
    """Record the active Xvfb display directly to H.264 MP4 via `ffmpeg -f x11grab`.

    Start this context manager *after* the app is mounted so frame 0 opens
    immediately on live rendered UI with zero startup dead air. When
    `live_preview=True`, a secondary lightweight tap writes scaled PNG frames
    to a container-local staging file and atomically publishes them into
    `target.parent / preview_filename` without risking the primary MP4.
    """
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    active_display = display or os.environ.get("DISPLAY", DEFAULT_DISPLAY)
    argv = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "x11grab",
        "-draw_mouse",
        "1" if draw_mouse else "0",
        "-video_size",
        f"{int(width)}x{int(height)}",
        "-framerate",
        str(int(fps)),
        "-i",
        active_display,
        "-an",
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
        str(target),
    ]
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )

    preview_enabled = (
        bool(live_preview)
        and int(preview_fps) > 0
        and int(preview_width) > 0
        and int(preview_height) > 0
    )
    preview_proc: subprocess.Popen[bytes] | None = None
    staging_png: Path | None = None
    stop_event = threading.Event()
    publisher_thread: threading.Thread | None = None

    try:
        if preview_enabled:
            staging_png = (
                Path(tempfile.gettempdir())
                / f"machina_live_preview_{os.getpid()}_{uuid.uuid4().hex[:8]}.png"
            )
            preview_dst = target.parent / preview_filename
            preview_argv = [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "x11grab",
                "-draw_mouse",
                "1" if draw_mouse else "0",
                "-video_size",
                f"{int(width)}x{int(height)}",
                "-framerate",
                str(int(preview_fps)),
                "-i",
                active_display,
                "-vf",
                f"scale={int(preview_width)}:{int(preview_height)}:flags=lanczos",
                "-update",
                "1",
                str(staging_png),
            ]
            try:
                preview_proc = subprocess.Popen(
                    preview_argv,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                logger.warning("Failed to start live preview capture: %s", exc)
                preview_proc = None
            else:
                poll_interval = 1.0 / max(1, int(preview_fps))
                local_staging = staging_png

                def _publish_loop() -> None:
                    last_sig: tuple[int, int] | None = None
                    while not stop_event.is_set():
                        try:
                            try:
                                st = local_staging.stat()
                                sig: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
                            except OSError:
                                sig = None
                            if (
                                sig is not None
                                and sig[1] > 0
                                and sig != last_sig
                                and publish_preview_frame_atomic(local_staging, preview_dst)
                            ):
                                last_sig = sig
                        except OSError as exc:
                            logger.debug("Live preview publish error: %s", exc)
                        stop_event.wait(poll_interval)

                publisher_thread = threading.Thread(
                    target=_publish_loop,
                    name="machina-preview-publisher",
                    daemon=True,
                )
                try:
                    publisher_thread.start()
                except RuntimeError as exc:
                    logger.warning("Failed to start live preview publisher thread: %s", exc)
                    publisher_thread = None

        time.sleep(0.25)
        yield target
    finally:
        # 1. Stop publisher thread.
        stop_event.set()
        if publisher_thread is not None:
            with suppress(Exception):
                publisher_thread.join(timeout=2.0)
        # 2. Stop preview ffmpeg cleanly within bounded timeout.
        _stop_preview_process(preview_proc)
        # 3. Unlink container-local staging PNG.
        if staging_png is not None:
            with suppress(OSError):
                staging_png.unlink(missing_ok=True)
        # 4. Flush & close primary MP4 ffmpeg cleanly.
        if proc.poll() is None:
            # Ask ffmpeg to flush and finalize the MP4 moov atom cleanly.
            with suppress(Exception):
                if proc.stdin is not None:
                    proc.stdin.write(b"q\n")
                    proc.stdin.flush()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                with suppress(Exception):
                    proc.send_signal(signal.SIGINT)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
        with suppress(Exception):
            if proc.stdin is not None:
                proc.stdin.close()
        with suppress(Exception):
            if proc.stderr is not None:
                proc.stderr.close()
        # 5. Remove published preview and leftover temp files.
        if preview_enabled:
            with suppress(Exception):
                cleanup_preview_files(target.parent, preview_filename=preview_filename)
