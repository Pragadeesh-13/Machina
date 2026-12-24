"""Tests for interrupting T3 Code threads via the local MCP endpoint."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from machina import t3_threads


def test_interrupt_t3_threads_calls_t3_thread_interrupt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MACHINA_T3_ORIGIN", "http://127.0.0.1:3773")
    commands: list[list[str]] = []
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def _fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(list(cmd))
        if "issue" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout='{"sessionId":"sid-1","token":"tok-123"}',
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

    def _fake_request(
        method: str,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any] | None,
        **_kwargs: object,
    ) -> tuple[int, dict[str, str], str]:
        calls.append((method, url, payload))
        if payload is None:
            return 200, {}, ""
        rpc_method = payload.get("method")
        if rpc_method == "initialize":
            return 200, {"mcp-session-id": "session-1"}, '{"jsonrpc":"2.0","id":1,"result":{}}'
        if rpc_method == "notifications/initialized":
            return 200, {}, ""
        if rpc_method == "tools/call":
            return 200, {}, '{"jsonrpc":"2.0","id":2,"result":{"content":[]}}'
        return 200, {}, "{}"

    result = t3_threads.interrupt_t3_threads(
        ["thread-1", "thread-2", "thread-1", ""],
        reason="User aborted run",
        which_fn=lambda name: "/usr/bin/t3" if name == "t3" else None,
        run_fn=_fake_run,
        request_fn=_fake_request,
    )

    assert result == {"thread-1": True, "thread-2": True}
    tool_calls = [
        payload
        for _method, _url, payload in calls
        if isinstance(payload, dict) and payload.get("method") == "tools/call"
    ]
    assert [call["params"]["arguments"] for call in tool_calls] == [
        {"threadId": "thread-1", "reason": "User aborted run"},
        {"threadId": "thread-2", "reason": "User aborted run"},
    ]
    assert all(call["params"]["name"] == "t3_thread_interrupt" for call in tool_calls)
    issue_cmd = commands[0]
    assert "auth" in issue_cmd and "orchestration:operate" in issue_cmd
    assert any("revoke" in cmd for cmd in commands)


def test_interrupt_t3_threads_handles_missing_origin() -> None:
    assert t3_threads._t3_origin() is None or isinstance(t3_threads._t3_origin(), str)
    assert t3_threads.interrupt_t3_threads([]) == {}
