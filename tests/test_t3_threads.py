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


def test_activity_kinds_constant() -> None:
    assert t3_threads.ACTIVITY_KINDS == frozenset(
        {
            "user",
            "assistant",
            "thinking",
            "read",
            "search",
            "command",
            "tool",
            "status",
            "error",
        }
    )


def test_normalize_t3_activity_item_empty_and_invalid() -> None:
    assert t3_threads.normalize_t3_activity_item({}) is None
    assert t3_threads.normalize_t3_activity_item("not-a-dict") is None  # type: ignore[arg-type]
    assert t3_threads.normalize_t3_activity_item({"id": "x", "position": 2}) is None


def test_normalize_t3_activity_item_all_kinds_and_precedence() -> None:
    # user
    user_item = t3_threads.normalize_t3_activity_item(
        {
            "itemId": "u-1",
            "position": 1,
            "role": "user",
            "content": [{"type": "text", "text": "Hello"}, {"type": "text", "text": "world"}],
            "createdAt": "2026-12-27T12:00:00Z",
        }
    )
    assert user_item is not None
    assert user_item.kind == "user"
    assert user_item.item_id == "u-1"
    assert user_item.position == 1
    assert user_item.text == "Hello\nworld"
    assert user_item.timestamp == "2026-12-27T12:00:00Z"

    # assistant
    asst_item = t3_threads.normalize_t3_activity_item(
        {"id": "a-1", "position": 2, "role": "assistant", "text": "Answer", "status": "COMPLETED"}
    )
    assert asst_item is not None
    assert asst_item.kind == "assistant"
    assert asst_item.status == "completed"

    # assistant with failed status stays assistant
    asst_err = t3_threads.normalize_t3_activity_item(
        {"kind": "assistant", "text": "partial", "status": "failed"}
    )
    assert asst_err is not None
    assert asst_err.kind == "assistant"

    # thinking beats assistant role
    think_item = t3_threads.normalize_t3_activity_item(
        {"role": "assistant", "type": "reasoning", "reasoning": "Let me inspect"}
    )
    assert think_item is not None
    assert think_item.kind == "thinking"
    assert think_item.text == "Let me inspect"

    # read with Path argument
    read_item = t3_threads.normalize_t3_activity_item(
        {
            "role": "assistant",
            "kind": "tool_call",
            "toolName": "read_file",
            "arguments": {"Path": "src/machina/t3_threads.py"},
            "nextTextOffset": 500,
        }
    )
    assert read_item is not None
    assert read_item.kind == "read"
    assert read_item.tool_name == "read_file"
    assert read_item.title == "src/machina/t3_threads.py"
    assert read_item.truncated is True

    # search with pattern argument
    search_item = t3_threads.normalize_t3_activity_item(
        {
            "tool_name": "grep_search",
            "params": {"pattern": "ACTIVITY_KINDS"},
            "output": "src/machina/t3_threads.py:14",
        }
    )
    assert search_item is not None
    assert search_item.kind == "search"
    assert search_item.title == "ACTIVITY_KINDS"
    assert search_item.text == "src/machina/t3_threads.py:14"

    # command with failed status stays command (not error)
    cmd_item = t3_threads.normalize_t3_activity_item(
        {
            "kind": "command",
            "toolName": "run_command",
            "input": {"CommandLine": "pytest tests/test_t3_threads.py"},
            "status": "failed",
        }
    )
    assert cmd_item is not None
    assert cmd_item.kind == "command"
    assert cmd_item.title == "pytest tests/test_t3_threads.py"
    assert cmd_item.status == "failed"

    # generic tool (and ensure false substrings like review / locate / thread do not become read)
    for name in ("custom_tool", "review_code", "locate_symbol", "t3_thread_list"):
        tool_item = t3_threads.normalize_t3_activity_item({"tool": name})
        assert tool_item is not None
        assert tool_item.kind == "tool", f"unexpected kind for {name}: {tool_item.kind}"
        assert tool_item.title == name

    # status (thread_status must not misclassify as read)
    status_item = t3_threads.normalize_t3_activity_item(
        {"kind": "thread_status", "message": "Preparing"}
    )
    assert status_item is not None
    assert status_item.kind == "status"
    assert status_item.text == "Preparing"

    # unknown kind with non-empty text falls back to status
    fallback_item = t3_threads.normalize_t3_activity_item(
        {"kind": "custom_notice", "text": "Heads up"}
    )
    assert fallback_item is not None
    assert fallback_item.kind == "status"

    # error (explicit kind + dict error.message + failed tool_call)
    err_item = t3_threads.normalize_t3_activity_item(
        {"kind": "tool_error", "error": {"code": 500, "message": "boom"}, "position": True},
        fallback_position=9,
    )
    assert err_item is not None
    assert err_item.kind == "error"
    assert err_item.text == "boom"
    assert err_item.position == 9
    assert err_item.item_id == "pos-9"

    failed_tool = t3_threads.normalize_t3_activity_item(
        {"kind": "tool_call", "toolName": "write_file", "status": "error", "error": "denied"}
    )
    assert failed_tool is not None
    assert failed_tool.kind == "error"
    assert failed_tool.text == "denied"

    # raw dict is copied
    src = {"id": "raw-1", "kind": "status", "text": "ok"}
    copied = t3_threads.normalize_t3_activity_item(src)
    assert copied is not None
    src["text"] = "mutated"
    assert copied.raw["text"] == "ok"


def test_parse_t3_activity_payload_metadata_filtering_and_fallback_keys() -> None:
    payload = {
        "thread": {
            "status": "RUNNING",
            "activeRunId": "run-abc",
            "waitingForInput": True,
        },
        "items": [
            {"id": "i-1", "position": 1, "role": "user", "text": "old"},
            {"id": "i-2", "position": 2, "role": "assistant", "text": "new"},
            {"id": "i-3", "role": "assistant", "text": "no explicit pos"},
            {},
        ],
        "hasMore": True,
    }
    page = t3_threads.parse_t3_activity_payload("t-1", payload, after_position=1, source="mcp")
    assert page.thread_id == "t-1"
    assert page.thread_status == "running"
    assert page.active_run_id == "run-abc"
    assert page.waiting_for_input is True
    assert page.has_more is True
    assert page.source == "mcp"
    assert [it.item_id for it in page.items] == ["i-2", "i-3"]
    assert page.next_position == 2

    # Explicit nextPosition and messages fallback (CLI shape)
    cli_page = t3_threads.parse_t3_activity_payload(
        "t-2",
        {
            "status": "completed",
            "messages": [{"id": "m-1", "role": "user", "content": "hi"}],
            "nextPosition": 7,
            "has_more": False,
        },
        source="cli",
    )
    assert cli_page.source == "cli"
    assert cli_page.thread_status == "completed"
    assert cli_page.active_run_id is None
    assert cli_page.waiting_for_input is False
    assert cli_page.next_position == 7
    assert len(cli_page.items) == 1

    # Non-dict payload is handled safely
    empty_page = t3_threads.parse_t3_activity_payload("t-3", None)  # type: ignore[arg-type]
    assert empty_page.thread_id == "t-3"
    assert empty_page.items == ()


def test_merge_t3_activity_items_dedup_updates_and_orders() -> None:
    assert t3_threads.merge_t3_activity_items([], []) == []

    a_old = t3_threads.T3ActivityItem(item_id="a", position=0, kind="assistant", text="hi", status="running")
    a_new = t3_threads.T3ActivityItem(item_id="a", position=0, kind="assistant", text="hi there", status="completed")
    merged = t3_threads.merge_t3_activity_items([a_old], [a_new])
    assert len(merged) == 1
    assert merged[0].text == "hi there"
    assert merged[0].status == "completed"

    b = t3_threads.T3ActivityItem(item_id="b", position=2, kind="status", text="second")
    a = t3_threads.T3ActivityItem(item_id="a", position=1, kind="status", text="first")
    c = t3_threads.T3ActivityItem(item_id="c", position=1, kind="status", text="first-tie")
    ordered = t3_threads.merge_t3_activity_items([b, a], [c])
    assert [it.item_id for it in ordered] == ["a", "c", "b"]


def test_read_t3_thread_activity_mcp_success_clamping_and_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    monkeypatch.setenv("MACHINA_T3_ORIGIN", "http://127.0.0.1:3773")
    run_calls: list[tuple[list[str], dict[str, Any]]] = []
    http_calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        run_calls.append((list(cmd), dict(kwargs)))
        if "issue" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout='{"sessionId":"sid-r1","token":"tok-r1"}', stderr=""
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

    tool_payload = {
        "thread": {"status": "running", "activeRunId": "run-7", "waitingForInput": False},
        "items": [
            {"id": "x-1", "position": 0, "role": "user", "text": "What is here?"},
            {"id": "x-2", "position": 1, "kind": "thinking", "text": "Checking files"},
        ],
        "nextPosition": 1,
        "hasMore": False,
    }

    def _fake_request(
        method: str,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any] | None,
        **_kwargs: Any,
    ) -> tuple[int, dict[str, str], str]:
        http_calls.append((method, url, payload))
        if method == "DELETE":
            return 200, {}, ""
        assert payload is not None
        if payload.get("method") == "initialize":
            return 200, {"mcp-session-id": "mcp-s1"}, '{"jsonrpc":"2.0","id":1,"result":{}}'
        if payload.get("method") == "notifications/initialized":
            return 200, {}, ""
        if payload.get("method") == "tools/call":
            return (
                200,
                {},
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "result": {"structuredContent": tool_payload},
                    }
                ),
            )
        return 200, {}, "{}"

    page = t3_threads.read_t3_thread_activity(
        "  ask-1  ",
        after_position=-99,
        limit=999,
        max_chars_per_item=999999,
        timeout=7.5,
        which_fn=lambda name: "/usr/bin/t3" if name == "t3" else None,
        run_fn=_fake_run,
        request_fn=_fake_request,
    )

    assert page.source == "mcp"
    assert page.thread_id == "ask-1"
    assert page.thread_status == "running"
    assert page.active_run_id == "run-7"
    assert page.next_position == 1
    assert [it.kind for it in page.items] == ["user", "thinking"]
    assert page.error is None

    # Verify issue uses orchestration:read and revoke ran
    assert "orchestration:read" in run_calls[0][0]
    assert "machina-ask-read" in run_calls[0][0]
    assert any("revoke" in cmd and "sid-r1" in cmd for cmd, _ in run_calls)
    for _cmd, kw in run_calls:
        assert kw.get("stdin") is subprocess.DEVNULL
        assert isinstance(kw.get("timeout"), (int, float))

    # Verify clamped arguments passed to t3_thread_read and DELETE sent
    tool_call = next(
        p for _m, _u, p in http_calls if isinstance(p, dict) and p.get("method") == "tools/call"
    )
    assert tool_call["params"]["name"] == "t3_thread_read"
    assert tool_call["params"]["arguments"] == {
        "threadId": "ask-1",
        "view": "activity",
        "afterPosition": -1,
        "limit": 100,
        "maxCharsPerItem": 20000,
    }
    assert any(m == "DELETE" for m, _u, _p in http_calls)


def test_read_t3_thread_activity_mcp_error_cleans_up_and_falls_back_to_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MACHINA_T3_ORIGIN", "http://127.0.0.1:3773")
    run_calls: list[tuple[list[str], dict[str, Any]]] = []
    deleted = False

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        run_calls.append((list(cmd), dict(kwargs)))
        if "issue" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout='{"sessionId":"sid-r2","token":"tok-r2"}', stderr=""
            )
        if "show" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout='{"status":"completed","messages":[{"id":"m1","position":0,"role":"assistant","text":"from cli"}]}',
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

    def _fake_request(
        method: str,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any] | None,
        **_kwargs: Any,
    ) -> tuple[int, dict[str, str], str]:
        nonlocal deleted
        if method == "DELETE":
            deleted = True
            return 200, {}, ""
        assert payload is not None
        if payload.get("method") == "initialize":
            return 200, {"mcp-session-id": "mcp-s2"}, '{"jsonrpc":"2.0","id":1,"result":{}}'
        if payload.get("method") == "notifications/initialized":
            return 200, {}, ""
        raise RuntimeError("MCP exploded")

    page = t3_threads.read_t3_thread_activity(
        "ask-2",
        limit=0,
        max_chars_per_item=0,
        which_fn=lambda name: "/usr/bin/t3" if name == "t3" else None,
        run_fn=_fake_run,
        request_fn=_fake_request,
    )

    assert deleted is True
    assert any("revoke" in cmd and "sid-r2" in cmd for cmd, _ in run_calls)
    cli_cmds = [item for item in run_calls if "show" in item[0]]
    assert len(cli_cmds) == 1
    assert cli_cmds[0][0] == ["/usr/bin/t3", "thread", "show", "--json", "--messages", "50", "ask-2"]
    assert cli_cmds[0][1]["stdin"] is subprocess.DEVNULL
    assert isinstance(cli_cmds[0][1]["timeout"], (int, float))
    assert page.source == "cli"
    assert page.thread_status == "completed"
    assert page.items[0].text == "from cli"


def test_read_t3_thread_activity_boundary_and_error_cases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    monkeypatch.delenv("MACHINA_T3_ORIGIN", raising=False)
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "missing-t3"))

    # Empty thread_id does not invoke which/run/request
    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("should not be called")

    empty_page = t3_threads.read_t3_thread_activity(
        "   ",
        which_fn=_boom,
        run_fn=_boom,
        request_fn=_boom,
    )
    assert empty_page == t3_threads.T3ActivityPage(
        thread_id="", source="none", error="thread_id is empty"
    )

    # Missing t3 CLI
    missing_cli = t3_threads.read_t3_thread_activity("ask-3", which_fn=lambda _n: None)
    assert missing_cli.source == "none"
    assert missing_cli.error == "`t3` CLI not found"

    # CLI timeout
    def _timeout_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=1.0)

    timed_out = t3_threads.read_t3_thread_activity(
        "ask-4",
        timeout=1.0,
        which_fn=lambda _n: "/usr/bin/t3",
        run_fn=_timeout_run,
    )
    assert timed_out.source == "none"
    assert timed_out.error is not None

    # CLI non-zero exit
    def _fail_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="thread not found")

    failed = t3_threads.read_t3_thread_activity(
        "ask-5",
        which_fn=lambda _n: "/usr/bin/t3",
        run_fn=_fail_run,
    )
    assert failed.source == "none"
    assert failed.error == "thread not found"

    # CLI malformed JSON
    def _bad_json_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout="{not valid json", stderr="")

    bad_cli = t3_threads.read_t3_thread_activity(
        "ask-6",
        which_fn=lambda _n: "/usr/bin/t3",
        run_fn=_bad_json_run,
    )
    assert bad_cli.source == "cli"
    assert bad_cli.items == ()
    assert bad_cli.error is not None

    # MCP malformed JSON
    monkeypatch.setenv("MACHINA_T3_ORIGIN", "http://127.0.0.1:3773")

    def _ok_issue(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "issue" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout='{"sessionId":"s-bad","token":"t-bad"}', stderr=""
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

    def _bad_mcp_request(
        method: str,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any] | None,
        **_kwargs: Any,
    ) -> tuple[int, dict[str, str], str]:
        if method == "DELETE":
            return 200, {}, ""
        assert payload is not None
        if payload.get("method") == "initialize":
            return 200, {"mcp-session-id": "ms-bad"}, '{"jsonrpc":"2.0","id":1,"result":{}}'
        if payload.get("method") == "notifications/initialized":
            return 200, {}, ""
        return 200, {}, "not-json-at-all"

    bad_mcp = t3_threads.read_t3_thread_activity(
        "ask-7",
        which_fn=lambda _n: "/usr/bin/t3",
        run_fn=_ok_issue,
        request_fn=_bad_mcp_request,
    )
    assert bad_mcp.source == "mcp"
    assert bad_mcp.items == ()
    assert bad_mcp.error is not None


def test_normalize_ignores_checkpoint_and_workspace_prep_and_reads_updated_at() -> None:
    """T3 checkpoint ('[]') and workspace-preparation items are ignored; updatedAt & textTruncated parse cleanly."""
    assert (
        t3_threads.normalize_t3_activity_item(
            {"itemId": "cp-1", "position": 3, "type": "checkpoint", "text": "[]"}
        )
        is None
    )
    assert (
        t3_threads.normalize_t3_activity_item(
            {
                "itemId": "turn-item:provider:antigravity:native-item:workspace-preparation%3Arun",
                "position": 1,
                "type": "command_execution",
                "title": "Workspace ready",
            }
        )
        is None
    )
    msg = t3_threads.normalize_t3_activity_item(
        {
            "itemId": "a-1",
            "position": 12,
            "type": "assistant_message",
            "text": "Full answer",
            "textTruncated": True,
            "updatedAt": "2026-12-27T15:58:09.804Z",
        }
    )
    assert msg is not None
    assert msg.kind == "assistant"
    assert msg.truncated is True
    assert msg.timestamp == "2026-12-27T15:58:09.804Z"

