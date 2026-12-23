"""Docker-backed PostgreSQL bootstrap helpers for zero-command TUI startup."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse

from machina.db.store import get_database_url

DEFAULT_POSTGRES_IMAGE = "postgres:16-alpine"
DEFAULT_POSTGRES_CONTAINER = "machina-postgres"
DEFAULT_POSTGRES_VOLUME = "machina_pgdata"
DEFAULT_POSTGRES_PORT = 5432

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
    """Return the resolved repository root when it contains a compose file."""
    root = repo_path.resolve()
    for filename in ("docker-compose.yml", "compose.yaml"):
        if (root / filename).exists():
            return root
    return None


def _output_detail(proc: subprocess.CompletedProcess[str]) -> str:
    stderr = (proc.stderr or "").strip()
    stdout = (proc.stdout or "").strip()
    if stderr and stdout:
        return f"{stderr}\n{stdout}"
    return stderr or stdout or f"exit code {proc.returncode}"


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
        return "run"

    run_detail = _output_detail(run_proc)
    if not _is_container_conflict(run_proc):
        raise RuntimeError(f"docker run failed: {run_detail}")

    start_proc = _invoke(["docker", "start", DEFAULT_POSTGRES_CONTAINER])
    if start_proc.returncode == 0:
        return "start"
    start_detail = _output_detail(start_proc)
    raise RuntimeError(
        f"docker run failed: {run_detail}; docker start failed: {start_detail}"
    )
