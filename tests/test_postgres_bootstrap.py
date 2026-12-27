"""Tests for Docker PostgreSQL bootstrap helpers (AC-07, AC-08, AC-09)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from machina.postgres_bootstrap import (
    DEFAULT_POSTGRES_CONTAINER,
    DEFAULT_POSTGRES_IMAGE,
    DEFAULT_POSTGRES_VOLUME,
    find_compose_dir,
    postgres_run_command,
    postgres_settings_from_url,
    start_postgres_service,
)

URL = "postgresql://alice:s3cret@localhost:55432/mydb"


class FakeDocker:
    def __init__(self, responses: list[subprocess.CompletedProcess[str]]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(
        self, command: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append((command, kwargs))
        return self.responses.pop(0)


def _completed(
    command: list[str], returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(command, returncode, stdout, stderr)


def test_settings_parse_url_with_defaults() -> None:
    settings = postgres_settings_from_url(URL)
    assert settings.user == "alice"
    assert settings.password == "s3cret"
    assert settings.database == "mydb"
    assert settings.port == 55432

    defaults = postgres_settings_from_url("postgresql://localhost")
    assert defaults.user == "machina"
    assert defaults.password == "machina"
    assert defaults.database == "machina"
    assert defaults.port == 5439


def test_run_command_exact_argv() -> None:
    settings = postgres_settings_from_url(URL)
    assert postgres_run_command(settings) == [
        "docker",
        "run",
        "-d",
        "--name",
        "machina-postgres",
        "--restart",
        "unless-stopped",
        "-e",
        "POSTGRES_USER=alice",
        "-e",
        "POSTGRES_PASSWORD=s3cret",
        "-e",
        "POSTGRES_DB=mydb",
        "-p",
        "55432:5432",
        "-v",
        "machina_pgdata:/var/lib/postgresql/data",
        "postgres:16-alpine",
    ]
    assert DEFAULT_POSTGRES_IMAGE == "postgres:16-alpine"
    assert DEFAULT_POSTGRES_CONTAINER == "machina-postgres"
    assert DEFAULT_POSTGRES_VOLUME == "machina_pgdata"


def test_find_compose_dir_checks_repo_root_only(tmp_path: Path) -> None:
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "docker-compose.yml").write_text(
        "services:\n  postgres:\n    container_name: machina-postgres\n",
        encoding="utf-8",
    )
    assert find_compose_dir(tmp_path) is None

    # Unrelated project docker-compose.yml must NOT be hijacked
    (tmp_path / "compose.yaml").write_text("services:\n  db:\n    image: postgres\n", encoding="utf-8")
    assert find_compose_dir(tmp_path) is None

    (tmp_path / "compose.yaml").write_text(
        "services:\n  postgres:\n    container_name: machina-postgres\n",
        encoding="utf-8",
    )
    assert find_compose_dir(tmp_path) == tmp_path.resolve()


def test_start_postgres_service_without_compose_uses_builtin_run(tmp_path: Path) -> None:
    expected = postgres_run_command(postgres_settings_from_url(URL))
    docker = FakeDocker([_completed(expected)])

    result = start_postgres_service(tmp_path, database_url=URL, run_fn=docker)

    assert result == "run"
    assert len(docker.calls) == 1
    command, kwargs = docker.calls[0]
    assert command == expected
    assert "cwd" not in kwargs
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["capture_output"] is True
    assert kwargs["text"] is True
    assert kwargs["encoding"] == "utf-8"
    assert kwargs["errors"] == "replace"
    assert kwargs["check"] is False


def test_start_postgres_service_prefers_repo_compose(tmp_path: Path) -> None:
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n  postgres:\n    container_name: machina-postgres\n",
        encoding="utf-8",
    )
    command = ["docker", "compose", "up", "-d"]
    docker = FakeDocker([_completed(command)])

    result = start_postgres_service(tmp_path, database_url=URL, run_fn=docker)

    assert result == "compose"
    assert len(docker.calls) == 1
    called, kwargs = docker.calls[0]
    assert called == command
    assert kwargs["cwd"] == str(tmp_path.resolve())


def test_start_postgres_service_compose_failure_raises_with_detail(tmp_path: Path) -> None:
    (tmp_path / "compose.yaml").write_text(
        "services:\n  postgres:\n    container_name: machina-postgres\n",
        encoding="utf-8",
    )
    command = ["docker", "compose", "up", "-d"]
    docker = FakeDocker([_completed(command, 1, stderr="compose boom")])

    with pytest.raises(RuntimeError, match="compose boom"):
        start_postgres_service(tmp_path, database_url=URL, run_fn=docker)


def test_start_postgres_service_recovers_from_container_name_conflict(
    tmp_path: Path,
) -> None:
    run_cmd = postgres_run_command(postgres_settings_from_url(URL))
    start_cmd = ["docker", "start", "machina-postgres"]
    port_cmd = ["docker", "port", "machina-postgres", "5432/tcp"]
    docker = FakeDocker(
        [
            _completed(
                run_cmd,
                125,
                stderr=(
                    'docker: Error response from daemon: Conflict. The container name '
                    '"/machina-postgres" is already in use by container "abc123".'
                ),
            ),
            _completed(start_cmd),
            _completed(port_cmd, stdout="0.0.0.0:55432\n"),
        ]
    )

    result = start_postgres_service(tmp_path, database_url=URL, run_fn=docker)

    assert result == "start"
    assert [call[0] for call in docker.calls] == [run_cmd, start_cmd, port_cmd]
    assert "cwd" not in docker.calls[1][1]


def test_start_postgres_service_raises_when_start_also_fails(tmp_path: Path) -> None:
    run_cmd = postgres_run_command(postgres_settings_from_url(URL))
    start_cmd = ["docker", "start", "machina-postgres"]
    rm_cmd = ["docker", "rm", "-f", "machina-postgres"]
    docker = FakeDocker(
        [
            _completed(run_cmd, 125, stderr="Conflict: container name already in use"),
            _completed(start_cmd, 1, stderr="start exploded"),
            _completed(rm_cmd),
            _completed(run_cmd, 125, stderr="recreate exploded"),
        ]
    )

    with pytest.raises(RuntimeError) as exc_info:
        start_postgres_service(tmp_path, database_url=URL, run_fn=docker)

    message = str(exc_info.value)
    assert "already in use" in message
    assert "start exploded" in message
    assert "recreate exploded" in message


def test_start_postgres_service_non_conflict_failure_does_not_start(tmp_path: Path) -> None:
    run_cmd = postgres_run_command(postgres_settings_from_url(URL))
    docker = FakeDocker(
        [
            _completed(
                run_cmd,
                125,
                stderr="Bind for 0.0.0.0:55432 failed: port is already allocated",
            )
        ]
    )

    with pytest.raises(RuntimeError, match="port is already allocated"):
        start_postgres_service(tmp_path, database_url=URL, run_fn=docker)

    assert len(docker.calls) == 1
    assert docker.calls[0][0] == run_cmd


def test_dynamic_postgres_port_discovery_and_conflict_rebind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When no explicit URL is set, Machina dynamically discovers or allocates a free Postgres port."""
    from machina.db import store as store_mod

    monkeypatch.delenv("MACHINA_DATABASE_URL", raising=False)
    monkeypatch.delenv("MACHINA_PG_PORT", raising=False)
    store_mod.invalidate_postgres_port_cache()

    # 1. Dynamic discovery of a running container bound to a custom port (5447).
    monkeypatch.setattr(
        store_mod,
        "discover_running_postgres_port",
        lambda container="machina-postgres", force_refresh=False: 5447,
    )
    assert store_mod.get_database_url() == "postgresql://machina:machina@localhost:5447/machina"

    # 2. Automatic OS-assigned free port when default port is already allocated.
    monkeypatch.setattr(
        store_mod,
        "discover_running_postgres_port",
        lambda container="machina-postgres", force_refresh=False: None,
    )
    from machina import postgres_bootstrap as pb

    monkeypatch.setattr(pb, "find_free_port", lambda preferred=0: 56789)
    default_cmd = postgres_run_command(postgres_settings_from_url(store_mod.DEFAULT_DATABASE_URL))
    rm_cmd = ["docker", "rm", "-f", "machina-postgres"]
    dyn_cmd = postgres_run_command(
        postgres_settings_from_url("postgresql://machina:machina@localhost:56789/machina")
    )
    docker = FakeDocker(
        [
            _completed(default_cmd, 125, stderr="Bind for 0.0.0.0:5439 failed: port is already allocated"),
            _completed(rm_cmd, 0),
            _completed(dyn_cmd, 0),
        ]
    )
    result = start_postgres_service(tmp_path, run_fn=docker)
    assert result == "run"
    assert store_mod.get_database_url() == "postgresql://machina:machina@localhost:56789/machina"
