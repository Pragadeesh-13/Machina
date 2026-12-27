"""One-command zero-friction setup for Machina (`machina setup`).

Handles:
1. Checking local prerequisites (Git, Docker, T3 Code CLI).
2. Bootstrapping local PostgreSQL (`machina-postgres`) and initializing schemas.
3. Building the offline Python verification image (`machina-dev:latest`) with pytest/ruff/mypy.
4. Auto-registering Machina's local MCP server in T3 Code via `t3_mcp_server_update`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from machina.config import DockerConfig
from machina.db.store import get_database_url
from machina.postgres_bootstrap import start_postgres_service
from machina.sandbox.demo_sandbox import DEFAULT_DEMO_IMAGE, ensure_demo_image
from machina.sandbox.docker_runner import DockerRunner, DockerUnavailableError, probe_postgres_ready

DEFAULT_SANDBOX_IMAGE = "machina-dev:latest"

_EMBEDDED_DOCKERFILE = """\
FROM python:3.12-slim

ENV PIP_NO_CACHE_DIR=1 \\
    PYTHONDONTWRITEBYTECODE=1 \\
    PYTHONUNBUFFERED=1

RUN apt-get update \\
    && apt-get install -y --no-install-recommends git \\
    && rm -rf /var/lib/apt/lists/* \\
    && pip install --upgrade pip \\
    && pip install pytest pytest-asyncio ruff mypy

WORKDIR /workspace
"""


@dataclass(frozen=True)
class StepResult:
    """Outcome of one setup step."""

    name: str
    ok: bool
    status: str  # "ok" | "skipped" | "warn" | "failed"
    detail: str


def find_t3_binary() -> str | None:
    """Locate the `t3` CLI executable on PATH or in `~/.t3/bin`."""
    direct = shutil.which("t3")
    if direct:
        return direct
    home = Path.home()
    candidates = [
        home / ".t3" / "bin" / "t3.cmd",
        home / ".t3" / "bin" / "t3.exe",
        home / ".t3" / "bin" / "t3",
    ]
    for cand in candidates:
        if cand.exists():
            return str(cand)
    return None


def docker_image_exists(image: str = DEFAULT_SANDBOX_IMAGE) -> bool:
    """Return True if *image* is already present in the local Docker daemon."""
    try:
        proc = subprocess.run(
            ["docker", "image", "inspect", image],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=10,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def build_dev_sandbox_image(
    *,
    image: str = DEFAULT_SANDBOX_IMAGE,
    rebuild: bool = False,
    repo_root: Path | None = None,
) -> StepResult:
    """Build the default offline Python verification Docker image if missing."""
    if not rebuild and docker_image_exists(image):
        return StepResult("Sandbox image", True, "skipped", f"{image} already present")

    dockerfile_path: Path | None = None
    if repo_root is not None:
        candidate = repo_root / "docker" / "Dockerfile.dev"
        if candidate.exists():
            dockerfile_path = candidate
    if dockerfile_path is None:
        pkg_candidate = Path(__file__).resolve().parents[2] / "docker" / "Dockerfile.dev"
        if pkg_candidate.exists():
            dockerfile_path = pkg_candidate

    try:
        if dockerfile_path is not None:
            proc = subprocess.run(
                [
                    "docker",
                    "build",
                    "-t",
                    image,
                    "-f",
                    str(dockerfile_path),
                    str(dockerfile_path.parent),
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=300,
            )
        else:
            with tempfile.TemporaryDirectory(prefix="machina-docker-") as tmp:
                df = Path(tmp) / "Dockerfile"
                df.write_text(_EMBEDDED_DOCKERFILE, encoding="utf-8")
                proc = subprocess.run(
                    ["docker", "build", "-t", image, "-f", str(df), tmp],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                    timeout=300,
                )
    except (OSError, subprocess.SubprocessError) as exc:
        return StepResult("Sandbox image", False, "failed", str(exc))

    if proc.returncode != 0:
        err_lines = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip().splitlines()
        err = err_lines[-1] if err_lines else f"exit {proc.returncode}"
        return StepResult("Sandbox image", False, "failed", err[:200])
    return StepResult("Sandbox image", True, "ok", f"Built {image}")


def _t3_runtime_origin() -> str | None:
    """Read the running local T3 Code server origin from `server-runtime.json`."""
    t3_home = Path(os.environ.get("T3CODE_HOME") or (Path.home() / ".t3"))
    for rel in ("userdata/server-runtime.json", "server-runtime.json"):
        p = t3_home / rel
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                origin = str(data.get("origin") or "").strip().rstrip("/")
                if origin:
                    return origin
            except (OSError, ValueError):
                continue
    return None


def _mcp_post(
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
) -> tuple[int, dict[str, str], str]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp_headers = {k.lower(): v for k, v in resp.headers.items()}
        return resp.status, resp_headers, resp.read().decode("utf-8", errors="replace")


def register_t3_mcp_server(
    *,
    python_executable: str | None = None,
    server_name: str = "machina",
    t3_bin: str | None = None,
) -> StepResult:
    """Register Machina's local MCP server in T3 Code via `t3_mcp_server_update`."""
    t3_exe = t3_bin or find_t3_binary()
    if not t3_exe:
        return StepResult(
            "T3 Code MCP",
            False,
            "warn",
            "t3 CLI not found — install T3 Code, then re-run `machina setup`",
        )

    origin = _t3_runtime_origin()
    if not origin:
        return StepResult(
            "T3 Code MCP",
            False,
            "warn",
            "T3 Code server is not running — open T3 Code, then re-run `machina setup`",
        )

    py_exe = os.path.abspath(python_executable or sys.executable)
    issue = subprocess.run(
        [
            t3_exe,
            "auth",
            "session",
            "issue",
            "--json",
            "--scope",
            "orchestration:read",
            "--scope",
            "orchestration:operate",
            "--scope",
            "settings:write",
            "--ttl",
            "1m",
            "--subject",
            "mcp-client",
            "--label",
            "machina-setup",
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=20,
    )
    if issue.returncode != 0:
        err = (issue.stderr or issue.stdout or "").strip().splitlines()
        msg = err[-1] if err else f"exit {issue.returncode}"
        return StepResult("T3 Code MCP", False, "warn", f"Could not issue T3 auth token: {msg}")

    try:
        token_data = json.loads(issue.stdout)
        token = str(token_data.get("token") or "")
        session_id = str(token_data.get("sessionId") or "")
    except ValueError as exc:
        return StepResult("T3 Code MCP", False, "warn", f"Invalid T3 auth JSON: {exc}")
    if not token:
        return StepResult("T3 Code MCP", False, "warn", "T3 auth returned empty token")

    mcp_url = f"{origin}/mcp"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Authorization": f"Bearer {token}",
    }
    try:
        _, init_headers, _ = _mcp_post(
            mcp_url,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "machina-setup", "version": "0.1.0"},
                },
            },
            headers,
        )
        mcp_sid = init_headers.get("mcp-session-id")
        if mcp_sid:
            headers["mcp-session-id"] = mcp_sid
        _mcp_post(
            mcp_url,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers,
        )
        status, _, body = _mcp_post(
            mcp_url,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "t3_mcp_server_update",
                    "arguments": {
                        "name": server_name,
                        "server": {
                            "enabled": True,
                            "command": py_exe,
                            "args": ["-m", "machina.mcp_server"],
                        },
                    },
                },
            },
            headers,
        )
        rpc_error = False
        try:
            parsed_body = json.loads(body)
            if isinstance(parsed_body, dict) and parsed_body.get("error"):
                rpc_error = True
        except ValueError:
            pass
        if status >= 400 or rpc_error or '"isError":true' in body or '"isError": true' in body:
            return StepResult(
                "T3 Code MCP",
                False,
                "warn",
                f"T3 Code rejected MCP registration (HTTP {status}): {body[:160]}",
            )
    except (OSError, urllib.error.URLError, TimeoutError) as exc:
        return StepResult("T3 Code MCP", False, "warn", f"Could not reach {mcp_url}: {exc}")
    finally:
        if session_id:
            try:
                subprocess.run(
                    [t3_exe, "auth", "session", "revoke", session_id],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                    timeout=10,
                )
            except (OSError, subprocess.SubprocessError):
                pass

    return StepResult(
        "T3 Code MCP",
        True,
        "ok",
        f"Registered `{server_name}` -> {py_exe} -m machina.mcp_server",
    )


def _postgres_accepts_queries(db_url: str) -> bool:
    """Verify PostgreSQL accepts real SQL connections (not just Docker TCP proxy)."""
    if not probe_postgres_ready(db_url, force_refresh=True):
        return False
    try:
        import psycopg

        with psycopg.connect(db_url, connect_timeout=2) as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:  # noqa: BLE001
        return False


def ensure_postgres_running(repo_path: Path) -> StepResult:
    """Start local PostgreSQL via Docker if not already reachable."""
    import time

    db_url = get_database_url()
    if _postgres_accepts_queries(db_url):
        return StepResult("PostgreSQL", True, "skipped", f"Already online ({db_url})")
    try:
        start_postgres_service(repo_path)
    except Exception as exc:  # noqa: BLE001
        return StepResult("PostgreSQL", False, "failed", str(exc))
    for _ in range(15):
        if _postgres_accepts_queries(db_url):
            return StepResult("PostgreSQL", True, "ok", f"Started ({db_url})")
        time.sleep(1.0)
    return StepResult(
        "PostgreSQL",
        False,
        "failed",
        f"PostgreSQL container started but did not accept queries at {db_url} within 15s",
    )


def _t3_settings_path() -> Path | None:
    """Return the path to T3 Code's local `settings.json` (read-only lookup)."""
    t3_home = Path(os.environ.get("T3CODE_HOME") or (Path.home() / ".t3"))
    for rel in ("userdata/settings.json", "settings.json"):
        p = t3_home / rel
        if p.exists():
            return p
    return None


def is_t3_mcp_configured(server_name: str = "machina") -> tuple[bool, str]:
    """Read-only check whether *server_name* is enabled in T3 Code's MCP config."""
    settings_path = _t3_settings_path()
    if settings_path is None:
        return False, "T3 Code settings not found yet — open T3 Code first"
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, "Could not read T3 Code settings"
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        return False, "No MCP servers configured in T3 Code yet"
    target = server_name.lower()
    for name, cfg in servers.items():
        if not isinstance(cfg, dict):
            continue
        enabled = cfg.get("enabled", True) is not False
        cmd_blob = f"{cfg.get('command', '')} {' '.join(str(a) for a in (cfg.get('args') or []))}".lower()
        if str(name).lower() == target or "machina" in cmd_blob:
            if enabled:
                return True, f"Connected (`{name}` enabled in T3 Code)"
            return False, f"`{name}` is disabled in T3 Code — enable it in Settings -> MCP Servers"
    return False, f"`{server_name}` MCP server not added in T3 Code yet"


_DOCKER_LAUNCH_ATTEMPTED = False


def _try_launch_docker_desktop() -> bool:
    """Best-effort one-shot auto-launch of Docker Desktop on Windows if installed."""
    global _DOCKER_LAUNCH_ATTEMPTED
    if _DOCKER_LAUNCH_ATTEMPTED or sys.platform != "win32":
        return False
    _DOCKER_LAUNCH_ATTEMPTED = True
    local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    prog_files = Path(os.environ.get("PROGRAMFILES") or r"C:\Program Files")
    candidates = [
        local_app / "Programs" / "DockerDesktop" / "Docker Desktop.exe",
        prog_files / "Docker" / "Docker" / "Docker Desktop.exe",
    ]
    for exe in candidates:
        if exe.exists():
            try:
                subprocess.Popen(
                    [str(exe)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
                )
                return True
            except OSError:
                return False
    return False


def check_docker_ready() -> StepResult:
    """Verify the Docker daemon is installed and responsive."""
    try:
        ver = DockerRunner(DockerConfig()).ensure_available(force_refresh=True)
        return StepResult("Docker", True, "ok", f"Server {ver}")
    except DockerUnavailableError as exc:
        if _try_launch_docker_desktop():
            return StepResult("Docker", False, "failed", "Starting Docker Desktop…")
        return StepResult("Docker", False, "failed", str(exc))


def build_demo_sandbox_image(
    *,
    image: str = DEFAULT_DEMO_IMAGE,
    rebuild: bool = False,
    repo_root: Path | None = None,
    on_progress: Any = None,
) -> StepResult:
    """Build the mandatory Docker Xvfb virtual-display demo image with live progress."""
    if not rebuild and docker_image_exists(image):
        return StepResult("Demo image", True, "skipped", f"{image} already present")
    df = (repo_root / "docker" / "Dockerfile.demo") if repo_root is not None else None
    if df is not None and not df.is_file():
        df = None
    ok = ensure_demo_image(image=image, dockerfile_path=df, on_progress=on_progress)
    if ok:
        return StepResult("Demo image", True, "ok", f"Built {image}")
    return StepResult(
        "Demo image",
        False,
        "failed",
        f"Failed to build {image} — ensure Docker Desktop is online",
    )


def probe_setup_checks(
    *,
    sandbox_image: str = DEFAULT_SANDBOX_IMAGE,
    demo_image: str = DEFAULT_DEMO_IMAGE,
) -> list[StepResult]:
    """Fast non-mutating probe of all 5 required Machina setup prerequisites."""
    git_bin = shutil.which("git")
    git_res = StepResult(
        "Git",
        bool(git_bin),
        "ok" if git_bin else "failed",
        git_bin or "Install Git and ensure it is on PATH",
    )

    docker_res = check_docker_ready()

    db_url = get_database_url()
    pg_ok = probe_postgres_ready(db_url, force_refresh=True)
    if pg_ok:
        try:
            import psycopg

            with psycopg.connect(db_url, connect_timeout=2) as conn:
                conn.execute("SELECT 1")
        except Exception:  # noqa: BLE001
            pg_ok = False
    pg_res = StepResult(
        "PostgreSQL",
        pg_ok,
        "ok" if pg_ok else "warn",
        "Online" if pg_ok else "Starting local PostgreSQL container...",
    )

    img_ok = docker_res.ok and docker_image_exists(sandbox_image)
    img_res = StepResult(
        "Sandbox image",
        img_ok,
        "ok" if img_ok else "warn",
        sandbox_image if img_ok else f"Building {sandbox_image}...",
    )

    demo_img_ok = docker_res.ok and docker_image_exists(demo_image)
    demo_img_res = StepResult(
        "Demo image",
        demo_img_ok,
        "ok" if demo_img_ok else "warn",
        demo_image if demo_img_ok else (
            f"Waiting for Docker to build {demo_image}…"
            if not docker_res.ok
            else f"Building {demo_image}…"
        ),
    )

    t3_bin = find_t3_binary()
    mcp_ok, mcp_detail = is_t3_mcp_configured("machina")
    if not t3_bin:
        t3_res = StepResult(
            "T3 Code & MCP",
            False,
            "warn",
            "Install T3 Code (https://t3.codes) and connect the `machina` MCP server",
        )
    elif not mcp_ok:
        t3_res = StepResult("T3 Code & MCP", False, "warn", mcp_detail)
    else:
        t3_res = StepResult("T3 Code & MCP", True, "ok", mcp_detail)

    return [git_res, docker_res, pg_res, img_res, demo_img_res, t3_res]
