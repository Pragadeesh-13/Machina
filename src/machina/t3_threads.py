"""Control T3 Code threads through the local server's MCP endpoint."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import urllib.request
from collections.abc import Callable, Iterable
from contextlib import suppress
from pathlib import Path
from typing import Any


def _t3_origin() -> str:
    env_origin = (os.environ.get("MACHINA_T3_ORIGIN") or "").strip()
    if env_origin:
        return env_origin.rstrip("/")
    home = (
        os.environ.get("T3CODE_HOME")
        or os.environ.get("MACHINA_T3_HOME")
        or ""
    ).strip()
    base = Path(home).expanduser() if home else Path.home() / ".t3"
    try:
        runtime = json.loads((base / "userdata" / "server-runtime.json").read_text())
    except (OSError, ValueError):
        return ""
    return str(runtime.get("origin") or "").strip().rstrip("/")


def _default_mcp_request(
    method: str,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any] | None,
    *,
    timeout: float = 5.0,
) -> tuple[int, dict[str, str], str]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read().decode("utf-8", errors="replace")
        response_headers = {
            str(key).lower(): str(value) for key, value in response.headers.items()
        }
        return int(getattr(response, "status", 200)), response_headers, body


def _parse_json_object(raw: str) -> dict[str, Any]:
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    for line in reversed(text.splitlines()):
        candidate = line.strip()
        if candidate.startswith("data:"):
            candidate = candidate[5:].strip()
        if not candidate.startswith("{"):
            continue
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return {}


def _extract_tool_json(payload: dict[str, Any]) -> dict[str, Any]:
    """Extract a JSON object from an MCP `tools/call` response payload."""
    res = payload.get("result")
    if not isinstance(res, dict):
        return {}
    structured = res.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    content = res.get("content")
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                continue
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                parsed = _parse_json_object(text)
                if parsed:
                    return parsed
    return {}


def _discover_descendant_threads(
    requester: Callable[..., tuple[int, dict[str, str], str]],
    mcp_url: str,
    session_headers: dict[str, str],
    root_ids: list[str],
    *,
    start_rpc_id: int,
    timeout: float,
) -> tuple[list[tuple[str, str, str]], dict[str, str], int]:
    """Find active child/subagent threads under `root_ids` (deepest descendants first).

    Returns `(descendants, run_ids_by_thread, next_rpc_id)` where each descendant
    entry is `(thread_id, task_id, latest_run_id)`.
    """
    rpc_id = start_rpc_id
    all_threads: list[dict[str, Any]] = []
    cursor: int | None = None
    for _ in range(5):
        args: dict[str, Any] = {
            "allProjects": True,
            "includeSubagents": True,
            "statuses": ["preparing", "queued", "starting", "running", "waiting"],
            "limit": 100,
        }
        if cursor is not None:
            args["cursor"] = cursor
        try:
            status, _, body = requester(
                "POST",
                mcp_url,
                dict(session_headers),
                {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "method": "tools/call",
                    "params": {"name": "t3_thread_list", "arguments": args},
                },
                timeout=timeout,
            )
        except Exception:  # noqa: BLE001
            break
        rpc_id += 1
        if status >= 400:
            break
        parsed = _extract_tool_json(_parse_json_object(body))
        threads = parsed.get("threads")
        if not isinstance(threads, list) or not threads:
            break
        all_threads.extend(t for t in threads if isinstance(t, dict))
        next_cursor = parsed.get("nextCursor")
        if isinstance(next_cursor, int) and next_cursor > 0:
            cursor = next_cursor
        else:
            break

    children_by_parent: dict[str, list[dict[str, Any]]] = {}
    run_ids_by_thread: dict[str, str] = {}
    for thread in all_threads:
        parent_id = str(thread.get("parentThreadId") or "").strip()
        tid = str(thread.get("threadId") or thread.get("id") or "").strip()
        latest_run_id = str(thread.get("latestRunId") or "").strip()
        if tid and latest_run_id:
            run_ids_by_thread[tid] = latest_run_id
        if parent_id and tid:
            children_by_parent.setdefault(parent_id, []).append(thread)

    seen: set[str] = set(root_ids)
    queue: list[str] = list(root_ids)
    descendants: list[tuple[str, str, str]] = []
    while queue:
        parent = queue.pop(0)
        for child in children_by_parent.get(parent, ()):
            cid = str(child.get("threadId") or child.get("id") or "").strip()
            if not cid or cid in seen:
                continue
            seen.add(cid)
            task_id = str(
                child.get("taskId")
                or child.get("delegatedTaskId")
                or ""
            ).strip()
            latest_run_id = str(child.get("latestRunId") or "").strip()
            descendants.append((cid, task_id, latest_run_id))
            queue.append(cid)

    # Stop deepest subagents before their parent subagents / top-level threads.
    descendants.reverse()
    return descendants, run_ids_by_thread, rpc_id


def interrupt_t3_threads(
    thread_ids: Iterable[str],
    *,
    reason: str = "User aborted run",
    timeout: float = 10.0,
    which_fn: Callable[[str], str | None] = shutil.which,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    request_fn: Callable[..., tuple[int, dict[str, str], str]] | None = None,
) -> dict[str, bool]:
    """Interrupt each T3 Code thread and any active child subagents immediately."""
    ids: list[str] = []
    for raw in thread_ids:
        tid = str(raw or "").strip()
        if tid and tid not in ids:
            ids.append(tid)
    result: dict[str, bool] = {tid: False for tid in ids}
    if not ids:
        return result

    origin = _t3_origin()
    t3_bin = which_fn("t3")
    if not origin or not t3_bin:
        return result

    try:
        issue = run_fn(
            [
                t3_bin,
                "auth",
                "session",
                "issue",
                "--json",
                "--scope",
                "orchestration:read",
                "--scope",
                "orchestration:operate",
                "--ttl",
                "1m",
                "--subject",
                "mcp-client",
                "--label",
                "machina-abort",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return result
    if issue.returncode != 0:
        return result
    issue_data = _parse_json_object(issue.stdout or "")
    token = str(issue_data.get("token") or "").strip()
    issued_session_id = str(issue_data.get("sessionId") or "").strip()
    if not token:
        return result

    requester = request_fn or _default_mcp_request
    mcp_url = f"{origin}/mcp"
    base_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Authorization": f"Bearer {token}",
    }
    mcp_session_id = ""
    try:
        status, response_headers, _ = requester(
            "POST",
            mcp_url,
            dict(base_headers),
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "machina", "version": "1.0"},
                },
            },
            timeout=timeout,
        )
        if status >= 400:
            return result
        mcp_session_id = response_headers.get("mcp-session-id", "")
        session_headers = dict(base_headers)
        if mcp_session_id:
            session_headers["mcp-session-id"] = mcp_session_id
        with suppress(Exception):
            requester(
                "POST",
                mcp_url,
                dict(session_headers),
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                timeout=timeout,
            )

        descendants, run_ids_by_thread, rpc_id = _discover_descendant_threads(
            requester,
            mcp_url,
            session_headers,
            ids,
            start_rpc_id=2,
            timeout=timeout,
        )

        def _call_tool(name: str, arguments: dict[str, Any]) -> bool:
            nonlocal rpc_id
            req_id = rpc_id
            rpc_id += 1
            try:
                resp_status, _, body = requester(
                    "POST",
                    mcp_url,
                    dict(session_headers),
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "method": "tools/call",
                        "params": {"name": name, "arguments": arguments},
                    },
                    timeout=timeout,
                )
            except Exception:  # noqa: BLE001
                return False
            payload = _parse_json_object(body)
            res_obj = payload.get("result")
            meta_err = (
                isinstance(res_obj, dict)
                and isinstance(res_obj.get("_meta"), dict)
                and bool(res_obj["_meta"].get("website.effect/toolError"))
            )
            is_error = bool(
                resp_status >= 400
                or payload.get("error")
                or meta_err
                or (isinstance(res_obj, dict) and res_obj.get("isError"))
            )
            return not is_error

        def _stop_thread(thread_id: str, latest_run_id: str = "") -> bool:
            interrupt_args: dict[str, Any] = {
                "threadId": thread_id,
                "reason": reason,
                "stop": True,
            }
            if latest_run_id:
                interrupt_args["runId"] = latest_run_id
            stopped = _call_tool("t3_thread_interrupt", interrupt_args)
            if not stopped and latest_run_id:
                # Retry without runId in case latestRunId raced with a new turn.
                stopped = _call_tool(
                    "t3_thread_interrupt",
                    {"threadId": thread_id, "reason": reason, "stop": True},
                )
            if not stopped and latest_run_id:
                stopped = _call_tool(
                    "t3_thread_force_stop",
                    {"threadId": thread_id, "runId": latest_run_id},
                )
            elif not stopped:
                stopped = _call_tool("t3_thread_force_stop", {"threadId": thread_id})
            return stopped

        # Stop active subagents/delegates first so they cannot wake the parent thread.
        for child_tid, task_id, latest_run_id in descendants:
            stopped = False
            if task_id:
                stopped = _call_tool(
                    "task_cancel", {"taskId": task_id, "reason": reason}
                )
            if not stopped:
                stopped = _stop_thread(child_tid, latest_run_id)
            result[child_tid] = stopped

        for tid in ids:
            result[tid] = _stop_thread(tid, run_ids_by_thread.get(tid, ""))
    except Exception:  # noqa: BLE001, S110
        pass
    finally:
        if mcp_session_id:
            with suppress(Exception):
                close_headers = dict(base_headers)
                close_headers["mcp-session-id"] = mcp_session_id
                requester("DELETE", mcp_url, close_headers, None, timeout=min(timeout, 3.0))
        if issued_session_id:
            with suppress(Exception):
                run_fn(
                    [t3_bin, "auth", "session", "revoke", issued_session_id],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                    timeout=min(timeout, 3.0),
                )
    return result
