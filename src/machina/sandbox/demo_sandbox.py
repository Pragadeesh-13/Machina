"""Isolated Docker Xvfb virtual-display sandbox and FFmpeg x11grab recorder for PR demos."""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from machina.sandbox.docker_runner import DockerUnavailableError

DEFAULT_DEMO_IMAGE = "machina-demo:latest"
DEFAULT_DISPLAY = ":99"
DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 720
DEFAULT_FPS = 24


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
) -> bool:
    """Ensure the `machina-demo` Xvfb + Playwright + FFmpeg image exists, building if needed."""
    if demo_image_exists(image):
        return True
    df = dockerfile_path or find_demo_dockerfile()
    if df is None or not df.is_file():
        return False
    try:
        proc = subprocess.run(
            [
                "docker",
                "build",
                "-f",
                str(df),
                "-t",
                image,
                str(df.parent.parent),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            check=False,
        )
        return proc.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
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


@contextmanager
def xvfb_recorder(
    out_path: str | Path,
    *,
    display: str | None = None,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    fps: int = DEFAULT_FPS,
    draw_mouse: bool = False,
) -> Iterator[Path]:
    """Record the active Xvfb display directly to H.264 MP4 via `ffmpeg -f x11grab`.

    Start this context manager *after* the app is mounted so frame 0 opens
    immediately on live rendered UI with zero startup dead air.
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
    time.sleep(0.25)
    try:
        yield target
    finally:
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
