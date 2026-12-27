"""Docker-backed PostgreSQL bootstrap helpers for zero-command TUI startup."""

from __future__ import annotations

import socket
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import unquote, urlparse

from machina.db.store import (
    _parse_docker_port_output,
    get_database_url,
    set_runtime_postgres_port,
)

DEFAULT_POSTGRES_IMAGE = "postgres:16-alpine"
DEFAULT_POSTGRES_CONTAINER = "machina-postgres"
DEFAULT_POSTGRES_VOLUME = "machina_pgdata"
DEFAULT_POSTGRES_PORT = 5439

_RunFn = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class PostgresContainerSettings:
    """Connection settings for the built-in PostgreSQL container."""

    user: str
    password: str
    database: str
    port: int


def postgres_settings_from_url(database_url: str) -> PostgresContainerSettings:
    """Derive container settings from a PostgreSQL connection URL."""
    parsed = urlparse(database_url)
    user = unquote(parsed.username) if parsed.username else "machina"
    password = unquote(parsed.password) if parsed.password else "machina"
    database = unquote(parsed.path.lstrip("/")) if parsed.path else ""
    return PostgresContainerSettings(
        user=user or "machina",
        password=password or "machina",
        database=database or "machina",
        port=parsed.port or DEFAULT_POSTGRES_PORT,
    )


def postgres_run_command(settings: PostgresContainerSettings) -> list[str]:
    """Return the exact `docker run` argv for the built-in PostgreSQL container."""
    return [
        "docker",
        "run",
        "-d",
        "--name",
        DEFAULT_POSTGRES_CONTAINER,
        "--restart",
        "unless-stopped",
        "-e",
        f"POSTGRES_USER={settings.user}",
        "-e",
        f"POSTGRES_PASSWORD={settings.password}",
        "-e",
        f"POSTGRES_DB={settings.database}",
        "-p",
        f"{settings.port}:5432",
        "-v",
        f"{DEFAULT_POSTGRES_VOLUME}:/var/lib/postgresql/data",
        DEFAULT_POSTGRES_IMAGE,
    ]


def find_compose_dir(repo_path: Path) -> Path | None:
    """Return the resolved repository root only when its compose file defines Machina's Postgres."""
    root = repo_path.resolve()
    for filename in ("docker-compose.yml", "compose.yaml"):
        candidate = root / filename
        if candidate.exists():
            try:
                text = candidate.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if DEFAULT_POSTGRES_CONTAINER in text:
                return root
    return None


def _output_detail(proc: subprocess.CompletedProcess[str]) -> str:
    stderr = (proc.stderr or "").strip()
    stdout = (proc.stdout or "").strip()
    if stderr and stdout:
        return f"{stderr}\n{stdout}"
    return stderr or stdout or f"exit code {proc.returncode}"


def find_free_port(preferred: int = DEFAULT_POSTGRES_PORT) -> int:
    """Return `preferred` if available on localhost, else an OS-assigned free TCP port."""
    for candidate in (preferred, 0):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(("127.0.0.1", int(candidate)))
                return int(sock.getsockname()[1])
        except OSError:
            continue
    return preferred


def _is_port_conflict(proc: subprocess.CompletedProcess[str]) -> bool:
    output = f"{proc.stderr or ''}\n{proc.stdout or ''}".lower()
    signals = (
        "port is already allocated",
        "address already in use",
        "ports are not available",
        "failed to bind host port",
    )
    return any(signal in output for signal in signals)


def _is_container_conflict(proc: subprocess.CompletedProcess[str]) -> bool:
    output = f"{proc.stderr or ''}\n{proc.stdout or ''}".lower()
    signals = (
        "conflict",
        "already in use",
        "already exists",
        "container name",
    )
    return any(signal in output for signal in signals)


def start_postgres_service(
    repo_path: Path,
    *,
    database_url: str | None = None,
    run_fn: _RunFn | None = None,
    timeout: float = 120.0,
) -> str:
    """Start PostgreSQL via repo compose if present, else the built-in container."""
    url = database_url if database_url is not None else get_database_url()
    runner: _RunFn = run_fn if run_fn is not None else subprocess.run

    def _invoke(command: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        kwargs: dict[str, object] = {
            "stdin": subprocess.DEVNULL,
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout,
            "check": False,
        }
        if cwd is not None:
            kwargs["cwd"] = str(cwd)
        return runner(command, **kwargs)

    compose_dir = find_compose_dir(repo_path)
    if compose_dir is not None:
        proc = _invoke(["docker", "compose", "up", "-d"], cwd=compose_dir)
        if proc.returncode == 0:
            return "compose"
        raise RuntimeError(f"docker compose up failed: {_output_detail(proc)}")

    settings = postgres_settings_from_url(url)
    run_proc = _invoke(postgres_run_command(settings))
    if run_proc.returncode == 0:
        if database_url is None:
            set_runtime_postgres_port(settings.port)
        return "run"

    run_detail = _output_detail(run_proc)
    if database_url is None and _is_port_conflict(run_proc) and not _is_container_conflict(run_proc):
        free_port = find_free_port(0)
        dyn_settings = replace(settings, port=free_port)
        _invoke(["docker", "rm", "-f", DEFAULT_POSTGRES_CONTAINER])
        dyn_proc = _invoke(postgres_run_command(dyn_settings))
        if dyn_proc.returncode == 0:
            set_runtime_postgres_port(free_port)
            return "run"
        raise RuntimeError(f"docker run failed: {run_detail}; dynamic port retry failed: {_output_detail(dyn_proc)}")

    if not _is_container_conflict(run_proc):
        raise RuntimeError(f"docker run failed: {run_detail}")

    start_proc = _invoke(["docker", "start", DEFAULT_POSTGRES_CONTAINER])
    if start_proc.returncode == 0:
        port_proc = _invoke(["docker", "port", DEFAULT_POSTGRES_CONTAINER, "5432/tcp"])
        mapped_port = _parse_docker_port_output(port_proc.stdout or "") if port_proc.returncode == 0 else None
        if mapped_port is not None:
            if database_url is None:
                # Reuse whatever dynamic host port the existing container is bound to.
                set_runtime_postgres_port(mapped_port)
                return "start"
            if mapped_port == settings.port:
                return "start"
    # Existing `machina-postgres` container failed to start (e.g. bound to an
    # occupied port) or uses a different port -> recreate cleanly while keeping
    # the persistent `machina_pgdata` volume intact.
    _invoke(["docker", "rm", "-f", DEFAULT_POSTGRES_CONTAINER])
    retry_proc = _invoke(postgres_run_command(settings))
    if retry_proc.returncode == 0:
        if database_url is None:
            set_runtime_postgres_port(settings.port)
        return "run"
    if _is_port_conflict(retry_proc):
        free_port = find_free_port(0)
        dyn_settings = replace(settings, port=free_port)
        _invoke(["docker", "rm", "-f", DEFAULT_POSTGRES_CONTAINER])
        dyn_proc = _invoke(postgres_run_command(dyn_settings))
        if dyn_proc.returncode == 0:
            set_runtime_postgres_port(free_port)
            return "run"
    start_detail = _output_detail(start_proc)
    retry_detail = _output_detail(retry_proc)
    raise RuntimeError(
        f"docker run failed: {run_detail}; docker start failed: {start_detail}; "
        f"recreate failed: {retry_detail}"
    )
