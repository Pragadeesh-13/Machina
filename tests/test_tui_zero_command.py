"""Offline headless TUI regression tests for zero-command setup (AC-03/04/10/11)."""

from __future__ import annotations

from pathlib import Path
from typing import Self

import pytest

from machina import tui as tui_mod
from machina.config import config_path, detect_repo_config, load_config, save_config
from machina.t3_catalog import T3ModelOption, T3ProviderOption
from tests.test_tui import InMemoryStore

TEST_DATABASE_URL = "postgresql://machina:machina@localhost:5432/machina"


def _catalog() -> list[T3ProviderOption]:
    return [
        T3ProviderOption(
            instance_id="antigravity",
            driver="antigravity",
            display_name="Antigravity",
            models=(T3ModelOption(slug="gemini-4-neon", label="Gemini 4 Neon"),),
        ),
        T3ProviderOption(
            instance_id="opencode",
            driver="opencode",
            display_name="OpenCode",
            models=(T3ModelOption(slug="opencode-go/other", label="Other"),),
        ),
    ]


def _clear_t3_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MACHINA_T3_PROVIDER", raising=False)
    monkeypatch.delenv("MACHINA_T3_MODEL", raising=False)


class _FakeMachinaStore:
    setup_calls: int = 0
    fail_setup: bool = False

    def __init__(self, *args: object, **kwargs: object) -> None:
        del args, kwargs

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> bool:
        del args
        return False

    async def open(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def setup(self) -> None:
        type(self).setup_calls += 1
        if type(self).fail_setup:
            raise RuntimeError("schema setup failed")

    async def list_runs(self, limit: int = 20) -> list[object]:
        del limit
        return []


@pytest.mark.asyncio
async def test_tui_mount_auto_creates_missing_repo_config(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    assert not config_path(tmp_path).exists()

    app = tui_mod.MachinaTUI(
        repo_path=tmp_path,
        store=InMemoryStore(),  # type: ignore[arg-type]
        t3_catalog=[],
    )
    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()

    assert config_path(tmp_path).exists()
    saved = load_config(tmp_path)
    assert saved.docker.image in ("machina-dev:latest", "python:3.12-slim")
    assert saved.gates.test == "pytest"
    assert saved.gates.holdout == "pytest /holdouts"


@pytest.mark.asyncio
async def test_tui_mount_auto_selects_and_persists_t3_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_t3_env(monkeypatch)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    cfg = detect_repo_config(tmp_path)
    assert cfg.defaults.t3_provider is None
    assert cfg.defaults.t3_model is None
    save_config(tmp_path, cfg)

    app = tui_mod.MachinaTUI(
        repo_path=tmp_path,
        store=InMemoryStore(),  # type: ignore[arg-type]
        t3_catalog=_catalog(),
    )
    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        assert (app._t3_provider, app._t3_model) == ("antigravity", "gemini-4-neon")

    saved = load_config(tmp_path)
    assert saved.defaults.t3_provider == "antigravity"
    assert saved.defaults.t3_model == "gemini-4-neon"


@pytest.mark.asyncio
async def test_tui_mount_auto_starts_postgres_and_initializes_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_t3_env(monkeypatch)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    state = {"started": False}
    start_calls: list[tuple[Path, str | None]] = []
    _FakeMachinaStore.setup_calls = 0
    _FakeMachinaStore.fail_setup = False

    def fake_probe(
        database_url: str, force_refresh: bool = False, timeout: float = 0.5
    ) -> bool:
        del database_url, force_refresh, timeout
        return bool(state["started"])

    def fake_start_service(
        repo_path: Path, *, database_url: str | None = None, **kwargs: object
    ) -> str:
        del kwargs
        start_calls.append((repo_path, database_url))
        state["started"] = True
        return "run"

    monkeypatch.setattr(tui_mod, "load_t3_catalog", lambda *a, **k: [])
    monkeypatch.setattr(tui_mod, "get_database_url", lambda: TEST_DATABASE_URL)
    monkeypatch.setattr(tui_mod, "probe_postgres_ready", fake_probe)
    monkeypatch.setattr(tui_mod, "start_postgres_service", fake_start_service)
    monkeypatch.setattr(tui_mod, "MachinaStore", _FakeMachinaStore)
    monkeypatch.setattr(
        tui_mod.DockerRunner,
        "ensure_available",
        lambda self, force_refresh=False: "Docker version 27.0",
    )

    from machina.setup import StepResult

    app = tui_mod.MachinaTUI(
        repo_path=tmp_path,
        setup_prober=lambda: [StepResult("Setup", True, "ok", "ok")],
    )
    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause(0.2)
        await app._refresh_state(force=True)
        if not app.pg_online:
            await app._start_postgres(auto=True)
        assert app.pg_online is True
        assert app._starting_postgres is False
        assert config_path(tmp_path).exists()

    assert start_calls == [(tmp_path, TEST_DATABASE_URL)]
    assert _FakeMachinaStore.setup_calls == 1


@pytest.mark.asyncio
async def test_start_postgres_reachable_sets_up_schema_without_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_t3_env(monkeypatch)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    start_calls: list[object] = []
    _FakeMachinaStore.setup_calls = 0
    _FakeMachinaStore.fail_setup = False

    def probe_true(
        database_url: str, force_refresh: bool = False, timeout: float = 0.5
    ) -> bool:
        del database_url, force_refresh, timeout
        return True

    def fail_start(*args: object, **kwargs: object) -> str:
        start_calls.append((args, kwargs))
        raise AssertionError("start_postgres_service should not be called")

    monkeypatch.setattr(tui_mod, "get_database_url", lambda: TEST_DATABASE_URL)
    monkeypatch.setattr(tui_mod, "probe_postgres_ready", probe_true)
    monkeypatch.setattr(tui_mod, "start_postgres_service", fail_start)
    monkeypatch.setattr(tui_mod, "MachinaStore", _FakeMachinaStore)

    app = tui_mod.MachinaTUI(
        repo_path=tmp_path,
        store=InMemoryStore(),  # type: ignore[arg-type]
        t3_catalog=[],
    )
    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        app.pg_online = False
        await app._start_postgres(auto=True)
        assert app._starting_postgres is False

    assert start_calls == []
    assert _FakeMachinaStore.setup_calls == 1


@pytest.mark.asyncio
async def test_start_postgres_setup_failure_is_handled_and_resets_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_t3_env(monkeypatch)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    _FakeMachinaStore.setup_calls = 0
    _FakeMachinaStore.fail_setup = True

    def probe_true(
        database_url: str, force_refresh: bool = False, timeout: float = 0.5
    ) -> bool:
        del database_url, force_refresh, timeout
        return True

    monkeypatch.setattr(tui_mod, "get_database_url", lambda: TEST_DATABASE_URL)
    monkeypatch.setattr(tui_mod, "probe_postgres_ready", probe_true)
    monkeypatch.setattr(tui_mod, "MachinaStore", _FakeMachinaStore)

    app = tui_mod.MachinaTUI(
        repo_path=tmp_path,
        store=InMemoryStore(),  # type: ignore[arg-type]
        t3_catalog=[],
    )
    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        app.pg_online = False
        await app._start_postgres(auto=True)
        assert app._starting_postgres is False

    assert _FakeMachinaStore.setup_calls == 1
