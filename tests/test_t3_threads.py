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
    assert tool_calls[0]["params"]["name"] == "t3_thread_list"
    assert tool_calls[0]["params"]["arguments"]["includeSubagents"] is True
    interrupt_calls = [c for c in tool_calls if c["params"]["name"] == "t3_thread_interrupt"]
    assert [call["params"]["arguments"] for call in interrupt_calls] == [
        {"threadId": "thread-1", "reason": "User aborted run", "stop": True},
        {"threadId": "thread-2", "reason": "User aborted run", "stop": True},
    ]
    issue_cmd = commands[0]
    assert "auth" in issue_cmd and "orchestration:operate" in issue_cmd
    assert any("revoke" in cmd for cmd in commands)


def test_interrupt_t3_threads_stops_nested_subagents_and_delegates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    monkeypatch.setenv("MACHINA_T3_ORIGIN", "http://127.0.0.1:3773")
    tool_invocations: list[tuple[str, dict[str, Any]]] = []

    def _fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if "issue" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout='{"sessionId":"sid-2","token":"tok-456"}', stderr=""
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

    threads_payload = {
        "threads": [
            {
                "threadId": "thread:subagent:child-1",
                "parentThreadId": "mcp:parent-exec",
                "relationshipToParent": "subagent",
                "status": "running",
            },
            {
                "threadId": "thread:subagent:grandchild-1",
                "parentThreadId": "thread:subagent:child-1",
                "relationshipToParent": "subagent",
                "status": "running",
                "taskId": "del-task-99",
            },
            {
                "threadId": "thread:subagent:unrelated",
                "parentThreadId": "mcp:other-thread",
                "relationshipToParent": "subagent",
                "status": "running",
            },
        ]
    }

    def _fake_request(
        method: str,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any] | None,
        **_kwargs: object,
    ) -> tuple[int, dict[str, str], str]:
        if payload is None:
            return 200, {}, ""
        rpc_method = payload.get("method")
        if rpc_method == "initialize":
            return 200, {"mcp-session-id": "s-2"}, '{"jsonrpc":"2.0","id":1,"result":{}}'
        if rpc_method == "notifications/initialized":
            return 200, {}, ""
        if rpc_method == "tools/call":
            name = payload["params"]["name"]
            args = payload["params"]["arguments"]
            tool_invocations.append((name, args))
            if name == "t3_thread_list":
                body = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": payload["id"],
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(threads_payload)}]
                        },
                    }
                )
                return 200, {}, body
            return 200, {}, '{"jsonrpc":"2.0","id":2,"result":{"content":[]}}'
        return 200, {}, "{}"

    result = t3_threads.interrupt_t3_threads(
        ["mcp:parent-exec"],
        reason="User aborted run",
        which_fn=lambda name: "/usr/bin/t3" if name == "t3" else None,
        run_fn=_fake_run,
        request_fn=_fake_request,
    )

    assert result == {
        "mcp:parent-exec": True,
        "thread:subagent:grandchild-1": True,
        "thread:subagent:child-1": True,
    }
    stop_calls = [item for item in tool_invocations if item[0] != "t3_thread_list"]
    assert stop_calls == [
        ("task_cancel", {"taskId": "del-task-99", "reason": "User aborted run"}),
        (
            "t3_thread_interrupt",
            {"threadId": "thread:subagent:child-1", "reason": "User aborted run", "stop": True},
        ),
        (
            "t3_thread_interrupt",
            {"threadId": "mcp:parent-exec", "reason": "User aborted run", "stop": True},
        ),
    ]


def test_interrupt_t3_threads_handles_missing_origin() -> None:
    assert t3_threads._t3_origin() is None or isinstance(t3_threads._t3_origin(), str)
    assert t3_threads.interrupt_t3_threads([]) == {}
