"""Offline unit tests for one-command `machina setup` helpers."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Self

import pytest

from machina import setup as setup_mod


def test_ensure_postgres_running_handles_str_return_from_bootstrap(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls = [0]

    def _fake_probe(_url: str, *, force_refresh: bool = False) -> bool:
        del force_refresh
        calls[0] += 1
        return calls[0] >= 2

    monkeypatch.setattr(setup_mod, "probe_postgres_ready", _fake_probe)

    class _FakeConn:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def execute(self, _sql: str) -> None:
            return None

    import psycopg

    monkeypatch.setattr(psycopg, "connect", lambda *_a, **_kw: _FakeConn())
    monkeypatch.setattr(
        setup_mod,
        "start_postgres_service",
        lambda _repo: "Started machina-postgres",
    )
    res = setup_mod.ensure_postgres_running(tmp_path)
    assert res.ok is True
    assert res.status == "ok"


def test_build_dev_sandbox_image_skips_when_already_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(setup_mod, "docker_image_exists", lambda _img: True)
    res = setup_mod.build_dev_sandbox_image(rebuild=False)
    assert res.ok is True
    assert res.status == "skipped"
    assert "already present" in res.detail


def test_build_dev_sandbox_image_builds_when_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    df_dir = tmp_path / "docker"
    df_dir.mkdir()
    (df_dir / "Dockerfile.dev").write_text("FROM python:3.12-slim\n", encoding="utf-8")

    monkeypatch.setattr(setup_mod, "docker_image_exists", lambda _img: False)
    seen_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        seen_cmds.append(cmd)
        return SimpleNamespace(returncode=0, stdout="built", stderr="")

    monkeypatch.setattr(setup_mod.subprocess, "run", _fake_run)
    res = setup_mod.build_dev_sandbox_image(repo_root=tmp_path)
    assert res.ok is True
    assert res.status == "ok"
    assert seen_cmds and seen_cmds[0][:3] == ["docker", "build", "-t"]


def test_register_t3_mcp_server_missing_t3(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(setup_mod, "find_t3_binary", lambda: None)
    res = setup_mod.register_t3_mcp_server()
    assert res.ok is False
    assert res.status == "warn"
    assert "t3 CLI not found" in res.detail


def test_register_t3_mcp_server_happy_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(setup_mod, "_t3_runtime_origin", lambda: "http://127.0.0.1:4321")
    fake_py = tmp_path / "python.exe"
    fake_py.write_text("", encoding="utf-8")

    commands: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        commands.append(cmd)
        if "issue" in cmd:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"token": "tok-123", "sessionId": "sid-456"}),
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    mcp_calls: list[dict[str, object]] = []

    def _fake_post(
        url: str, payload: dict[str, object], headers: dict[str, str]
    ) -> tuple[int, dict[str, str], str]:
        del url, headers
        mcp_calls.append(payload)
        if payload.get("method") == "initialize":
            return 200, {"mcp-session-id": "msid-1"}, "{}"
        return 200, {}, '{"result":{"isError":false}}'

    monkeypatch.setattr(setup_mod.subprocess, "run", _fake_run)
    monkeypatch.setattr(setup_mod, "_mcp_post", _fake_post)

    res = setup_mod.register_t3_mcp_server(
        python_executable=str(fake_py),
        server_name="machina",
        t3_bin="t3",
    )
    assert res.ok is True
    assert res.status == "ok"
    assert any(c.get("method") == "tools/call" for c in mcp_calls)
    # Revoked the temporary bearer session cleanly
    assert any("revoke" in cmd and "sid-456" in cmd for cmd in commands)


def test_is_t3_mcp_configured_reads_enabled_and_disabled(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(setup_mod, "_t3_settings_path", lambda: settings_file)

    settings_file.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    ok, _ = setup_mod.is_t3_mcp_configured("machina")
    assert ok is False

    settings_file.write_text(
        json.dumps({"mcpServers": {"machina": {"enabled": False}}}),
        encoding="utf-8",
    )
    ok_dis, msg_dis = setup_mod.is_t3_mcp_configured("machina")
    assert ok_dis is False
    assert "disabled" in msg_dis

    settings_file.write_text(
        json.dumps({"mcpServers": {"machina": {"enabled": True}}}),
        encoding="utf-8",
    )
    ok_en, msg_en = setup_mod.is_t3_mcp_configured("machina")
    assert ok_en is True
    assert "Connected" in msg_en


@pytest.mark.asyncio
async def test_tui_setup_gate_blocks_until_all_ticks_and_counts_down(
    tmp_path: Path,
) -> None:
    from textual.widgets import Static

    from machina.setup import StepResult
    from machina.tui import MachinaTUI
    from tests.test_tui import InMemoryStore

    mcp_ready = [False]

    def _probe() -> list[StepResult]:
        return [
            StepResult("Git", True, "ok", "git"),
            StepResult("Docker", True, "ok", "Server 29"),
            StepResult("PostgreSQL", True, "ok", "Online"),
            StepResult("Sandbox image", True, "ok", "machina-dev:latest"),
            StepResult(
                "T3 Code & MCP",
                mcp_ready[0],
                "ok" if mcp_ready[0] else "warn",
                "Connected" if mcp_ready[0] else "`machina` MCP server not added in T3 Code yet",
            ),
        ]

    app = MachinaTUI(
        repo_path=tmp_path,
        store=InMemoryStore(),  # type: ignore[arg-type]
        setup_prober=_probe,
        setup_gate_countdown_seconds=2,
    )
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        # Blocked in setup gate while MCP is not connected
        assert app._setup_gate_active is True
        assert app.query_one("#setup-gate").display is True
        assert app.query_one("#main").display is False
        body = str(app.query_one("#setup-gate-body", Static).render())
        assert "First-Time Setup Gate" in body
        assert "Connect Machina MCP in T3 Code" in body

        # User connects MCP in T3 Code -> checklist turns green & countdown starts
        mcp_ready[0] = True
        await app._refresh_setup_checks()
        assert app._setup_countdown == 2
        body2 = str(app.query_one("#setup-gate-body", Static).render())
        assert "opening Machina in 2s" in body2

        # Countdown ticks down and automatically opens Machina
        await app._tick_setup_gate()
        assert app._setup_countdown == 1
        await app._tick_setup_gate()
        assert app._setup_gate_active is False
        assert app.query_one("#setup-gate").display is False
        assert app.query_one("#main").display is True
        assert app.query_one("#sidebar").display is True


@pytest.mark.asyncio
async def test_tui_setup_gate_always_runs_checklist_and_5s_countdown_when_ready(
    tmp_path: Path,
) -> None:
    from machina.setup import StepResult
    from machina.tui import MachinaTUI
    from tests.test_tui import InMemoryStore

    def _all_ok() -> list[StepResult]:
        return [
            StepResult("Git", True, "ok", "git"),
            StepResult("Docker", True, "ok", "Server 29"),
            StepResult("PostgreSQL", True, "ok", "Online"),
            StepResult("Sandbox image", True, "ok", "machina-dev:latest"),
            StepResult("Demo image", True, "ok", "machina-demo:latest"),
            StepResult("T3 Code & MCP", True, "ok", "Connected"),
        ]

    app = MachinaTUI(
        repo_path=tmp_path,
        store=InMemoryStore(),  # type: ignore[arg-type]
        setup_prober=_all_ok,
        setup_gate_countdown_seconds=5,
    )
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        # Even when all checks pass, the checklist stays shown for the 5s countdown.
        assert app._setup_gate_active is True
        assert app._setup_countdown == 5
        assert app.query_one("#setup-gate").display is True
        assert app.query_one("#main").display is False
        for _ in range(5):
            await app._tick_setup_gate()
        assert app._setup_gate_active is False
        assert app.query_one("#setup-gate").display is False
        assert app.query_one("#main").display is True


def test_ensure_machina_git_excluded_writes_git_info_exclude_idempotently(
    tmp_path: Path,
) -> None:
    from machina.repo_setup import ensure_machina_git_excluded

    (tmp_path / ".git" / "info").mkdir(parents=True)
    assert ensure_machina_git_excluded(tmp_path) is True
    exclude_text = (tmp_path / ".git" / "info" / "exclude").read_text(encoding="utf-8")
    assert ".machina/" in exclude_text
    assert not (tmp_path / ".gitignore").exists()
    # Second call is a no-op (no duplicate entry)
    assert ensure_machina_git_excluded(tmp_path) is False
    assert (tmp_path / ".git" / "info" / "exclude").read_text(encoding="utf-8") == exclude_text


