"""Offline unit tests for one-command `machina setup` helpers."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from machina import setup as setup_mod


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
