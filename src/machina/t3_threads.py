"""Control T3 Code threads through the local server's MCP endpoint."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import urllib.request
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ACTIVITY_KINDS: frozenset[str] = frozenset(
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


@dataclass(frozen=True)
class T3ActivityItem:
    item_id: str
    position: int
    kind: str  # One of ACTIVITY_KINDS
    title: str = ""
    text: str = ""
    tool_name: str = ""
    status: str = ""
    timestamp: str = ""
    truncated: bool = False
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class T3ActivityPage:
    thread_id: str
    items: tuple[T3ActivityItem, ...] = ()
    next_position: int = -1
    has_more: bool = False
    thread_status: str = "unknown"
    active_run_id: str | None = None
    waiting_for_input: bool = False
    source: str = "mcp"  # "mcp" | "cli" | "none"
    error: str | None = None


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


def _coerce_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped and (
            stripped.isdigit()
            or (stripped.startswith("-") and stripped[1:].isdigit())
        ):
            return int(stripped)
    return None


def _tokenize_label(value: str) -> set[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", value)
    return {tok for tok in re.split(r"[^a-z0-9]+", spaced.lower()) if tok}


def _extract_activity_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("message", "text", "reasoning", "output", "content"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate
        return ""
    if isinstance(value, list):
        parts: list[str] = []
        for entry in value:
            if isinstance(entry, str):
                if entry.strip():
                    parts.append(entry)
            elif isinstance(entry, dict):
                extracted = _extract_activity_text(entry)
                if extracted.strip():
                    parts.append(extracted)
        return "\n".join(parts)
    return ""


def _compact_snippet(value: Any, *, max_len: int = 120) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = " ".join(value.split())
    if not cleaned:
        return ""
    if len(cleaned) <= max_len:
        return cleaned
    return f"{cleaned[: max_len - 3]}..."


def _extract_tool_title_snippet(kind: str, raw_item: dict[str, Any]) -> str:
    args_dict: dict[str, Any] | None = None
    for key in ("arguments", "input", "params"):
        candidate = raw_item.get(key)
        if isinstance(candidate, dict):
            args_dict = candidate
            break
    if not args_dict:
        return ""
    if kind == "read":
        keys = ("Path", "path", "file_path", "filePath", "uri")
    elif kind == "search":
        keys = ("query", "Query", "pattern", "Pattern", "regex", "glob")
    elif kind == "command":
        keys = ("CommandLine", "command", "cmd", "script")
    else:
        return ""
    for key in keys:
        snippet = _compact_snippet(args_dict.get(key))
        if snippet:
            return snippet
    return ""


def _classify_activity_kind(
    raw_kind: str,
    raw_role: str,
    tool_name: str,
    status: str,
) -> tuple[str, bool]:
    """Return `(kind, matched_explicit_rule)` for a raw activity entry."""
    # 2. Explicit error
    if (
        raw_kind in {"error", "tool_error"}
        or raw_role == "error"
        or (
            status in {"error", "failed"}
            and raw_kind not in {"assistant", "user", "command"}
        )
    ):
        return "error", True

    # 3. Reasoning / thinking
    if any(
        tok in raw_kind or tok in raw_role
        for tok in ("thinking", "reasoning", "thought")
    ):
        return "thinking", True

    # 4. User message
    if raw_role == "user" or raw_kind in {"user", "user_message", "prompt"}:
        return "user", True

    # 5. Assistant message (only when no tool name)
    if (
        raw_role == "assistant"
        or raw_kind in {"assistant", "assistant_message", "message", "reply"}
    ) and not tool_name:
        return "assistant", True

    # 6. Tool call / result
    kind_tokens = _tokenize_label(raw_kind)
    tool_tokens = _tokenize_label(tool_name)
    all_tokens = kind_tokens | tool_tokens
    combined_lower = f"{tool_name} {raw_kind}".lower()
    is_tool = bool(tool_name) or bool(
        kind_tokens
        & {
            "tool",
            "call",
            "command",
            "exec",
            "execute",
            "read",
            "search",
            "grep",
        }
    ) or any(tok in raw_kind for tok in ("tool", "call", "command", "grep", "search"))
    if is_tool:
        if (
            "list_dir" in combined_lower
            or "read_file" in combined_lower
            or "read_resource" in combined_lower
            or bool(all_tokens & {"read", "open", "view", "cat", "glob"})
        ):
            return "read", True
        if (
            "web_search" in combined_lower
            or "list_files" in combined_lower
            or "grep" in combined_lower
            or "search" in combined_lower
            or bool(all_tokens & {"search", "grep", "find"})
        ):
            return "search", True
        if (
            "run_command" in combined_lower
            or "powershell" in combined_lower
            or "command" in combined_lower
            or "terminal" in combined_lower
            or bool(all_tokens & {"command", "shell", "bash", "terminal", "exec", "execute", "powershell"})
        ):
            return "command", True
        return "tool", True

    # 7. Status / lifecycle
    if any(
        tok in raw_kind
        for tok in ("status", "progress", "state", "system", "turn")
    ):
        return "status", True

    # 8. Fallback
    return "status", False


def normalize_t3_activity_item(
    raw_item: dict[str, Any],
    *,
    fallback_position: int = 0,
) -> T3ActivityItem | None:
    """Convert one raw MCP/CLI activity entry into a normalized `T3ActivityItem`."""
    if not isinstance(raw_item, dict) or not raw_item:
        return None

    parsed_pos = _coerce_int(raw_item.get("position"))
    position = parsed_pos if parsed_pos is not None else fallback_position

    raw_id = raw_item.get("itemId") or raw_item.get("id")
    item_id = str(raw_id).strip() if raw_id is not None else ""
    if not item_id:
        item_id = f"pos-{position}"

    raw_kind = str(raw_item.get("kind") or raw_item.get("type") or "").strip().lower()
    raw_role = str(raw_item.get("role") or "").strip().lower()
    tool_name = str(
        raw_item.get("toolName")
        or raw_item.get("tool_name")
        or raw_item.get("tool")
        or ""
    ).strip()
    status = str(raw_item.get("status") or "").strip().lower()
    timestamp = str(
        raw_item.get("timestamp")
        or raw_item.get("createdAt")
        or raw_item.get("created_at")
        or ""
    ).strip()
    truncated = bool(raw_item.get("truncated") or raw_item.get("nextTextOffset"))

    kind, matched_explicit = _classify_activity_kind(
        raw_kind, raw_role, tool_name, status
    )

    text = ""
    for key in ("text", "content", "reasoning", "output", "message", "delta", "error"):
        extracted = _extract_activity_text(raw_item.get(key))
        if extracted.strip():
            text = extracted
            break

    title = ""
    for key in ("title", "label", "summary"):
        candidate = raw_item.get(key)
        if isinstance(candidate, str) and candidate.strip():
            title = candidate.strip()
            break
    if not title:
        title = _extract_tool_title_snippet(kind, raw_item) or tool_name

    if not matched_explicit and not (title or text or tool_name):
        return None

    return T3ActivityItem(
        item_id=item_id,
        position=position,
        kind=kind,
        title=title,
        text=text,
        tool_name=tool_name,
        status=status,
        timestamp=timestamp,
        truncated=truncated,
        raw=dict(raw_item),
    )


def parse_t3_activity_payload(
    thread_id: str,
    payload: dict[str, Any],
    *,
    after_position: int = -1,
    source: str = "mcp",
) -> T3ActivityPage:
    """Parse an MCP `t3_thread_read(view='activity')` or CLI JSON payload."""
    clean_id = str(thread_id or "").strip()
    if not isinstance(payload, dict):
        return T3ActivityPage(
            thread_id=clean_id,
            next_position=max(-1, int(after_position)),
            source=source,
        )

    thread_obj = (
        payload.get("thread") if isinstance(payload.get("thread"), dict) else payload
    )
    thread_status = (
        str(thread_obj.get("status") or payload.get("status") or "unknown")
        .strip()
        .lower()
        or "unknown"
    )
    raw_run_id = (
        thread_obj.get("activeRunId")
        if thread_obj.get("activeRunId") is not None
        else thread_obj.get("active_run_id")
    )
    if raw_run_id is None and thread_obj is not payload:
        raw_run_id = (
            payload.get("activeRunId")
            if payload.get("activeRunId") is not None
            else payload.get("active_run_id")
        )
    active_run_id = str(raw_run_id or "").strip() or None
    waiting_for_input = bool(
        thread_obj.get("waitingForInput")
        or thread_obj.get("waiting_for_input")
        or payload.get("waitingForInput")
        or payload.get("waiting_for_input")
    )

    raw_entries: list[Any] = []
    for key in ("items", "activity", "events", "messages"):
        candidate = payload.get(key)
        if isinstance(candidate, list):
            raw_entries = candidate
            break

    items: list[T3ActivityItem] = []
    for idx, entry in enumerate(raw_entries):
        explicit_pos = (
            _coerce_int(entry.get("position")) if isinstance(entry, dict) else None
        )
        item = normalize_t3_activity_item(entry, fallback_position=idx)
        if item is None:
            continue
        if (
            after_position >= 0
            and explicit_pos is not None
            and explicit_pos <= after_position
        ):
            continue
        items.append(item)

    explicit_next = _coerce_int(payload.get("nextPosition"))
    if explicit_next is None:
        explicit_next = _coerce_int(payload.get("next_position"))
    if explicit_next is not None:
        next_position = explicit_next
    else:
        next_position = max([after_position, *(it.position for it in items)])

    has_more = bool(payload.get("hasMore") or payload.get("has_more"))
    return T3ActivityPage(
        thread_id=clean_id,
        items=tuple(items),
        next_position=next_position,
        has_more=has_more,
        thread_status=thread_status,
        active_run_id=active_run_id,
        waiting_for_input=waiting_for_input,
        source=source,
    )


def merge_t3_activity_items(
    existing: list[T3ActivityItem] | tuple[T3ActivityItem, ...],
    incoming: list[T3ActivityItem] | tuple[T3ActivityItem, ...],
) -> list[T3ActivityItem]:
    """Merge activity items in place by `item_id`, ordered by `(position, insertion_index)`."""
    by_id: dict[str, tuple[int, T3ActivityItem]] = {}
    order_seq = 0
    for item in existing:
        if item.item_id in by_id:
            prev_idx, _ = by_id[item.item_id]
            by_id[item.item_id] = (prev_idx, item)
        else:
            by_id[item.item_id] = (order_seq, item)
            order_seq += 1
    for item in incoming:
        if item.item_id in by_id:
            prev_idx, _ = by_id[item.item_id]
            by_id[item.item_id] = (prev_idx, item)
        else:
            by_id[item.item_id] = (order_seq, item)
            order_seq += 1
    ordered = sorted(by_id.values(), key=lambda pair: (pair[1].position, pair[0]))
    return [pair[1] for pair in ordered]


def read_t3_thread_activity(
    thread_id: str,
    *,
    after_position: int = -1,
    limit: int = 100,
    max_chars_per_item: int = 4000,
    timeout: float = 10.0,
    which_fn: Callable[[str], str | None] = shutil.which,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    request_fn: Callable[..., tuple[int, dict[str, str], str]] | None = None,
) -> T3ActivityPage:
    """Read incremental activity for a T3 Code thread via MCP with CLI fallback."""
    clean_id = str(thread_id or "").strip()
    if not clean_id:
        return T3ActivityPage(
            thread_id="",
            source="none",
            error="thread_id is empty",
        )

    clamped_after = max(-1, int(after_position))
    clamped_limit = max(1, min(100, int(limit)))
    clamped_max_chars = max(1, min(20000, int(max_chars_per_item)))

    t3_bin = which_fn("t3")
    if not t3_bin:
        return T3ActivityPage(
            thread_id=clean_id,
            next_position=clamped_after,
            source="none",
            error="`t3` CLI not found",
        )

    origin = _t3_origin()
    mcp_error: str | None = None
    if origin:
        token = ""
        issued_session_id = ""
        mcp_session_id = ""
        requester = request_fn or _default_mcp_request
        mcp_url = f"{origin}/mcp"
        base_headers: dict[str, str] = {}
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
                    "--ttl",
                    "1m",
                    "--subject",
                    "mcp-client",
                    "--label",
                    "machina-ask-read",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=timeout,
            )
            if issue.returncode == 0:
                issue_data = _parse_json_object(issue.stdout or "")
                token = str(issue_data.get("token") or "").strip()
                issued_session_id = str(issue_data.get("sessionId") or "").strip()
            else:
                mcp_error = (
                    (issue.stderr or issue.stdout or "").strip()
                    or f"t3 auth session issue exited with code {issue.returncode}"
                )

            if token:
                base_headers = {
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                    "Authorization": f"Bearer {token}",
                }
                init_status, response_headers, _ = requester(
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
                if init_status >= 400:
                    mcp_error = f"MCP initialize returned HTTP {init_status}"
                else:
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
                    resp_status, _, body = requester(
                        "POST",
                        mcp_url,
                        dict(session_headers),
                        {
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "tools/call",
                            "params": {
                                "name": "t3_thread_read",
                                "arguments": {
                                    "threadId": clean_id,
                                    "view": "activity",
                                    "afterPosition": clamped_after,
                                    "limit": clamped_limit,
                                    "maxCharsPerItem": clamped_max_chars,
                                },
                            },
                        },
                        timeout=timeout,
                    )
                    if resp_status >= 400:
                        mcp_error = f"MCP t3_thread_read returned HTTP {resp_status}"
                    else:
                        payload = _parse_json_object(body)
                        if not payload and (body or "").strip():
                            return T3ActivityPage(
                                thread_id=clean_id,
                                next_position=clamped_after,
                                source="mcp",
                                error="Malformed JSON in MCP response",
                            )
                        res_obj = payload.get("result")
                        meta_err = (
                            isinstance(res_obj, dict)
                            and isinstance(res_obj.get("_meta"), dict)
                            and bool(res_obj["_meta"].get("website.effect/toolError"))
                        )
                        is_error = bool(
                            payload.get("error")
                            or meta_err
                            or (isinstance(res_obj, dict) and res_obj.get("isError"))
                        )
                        if is_error:
                            mcp_error = "MCP t3_thread_read returned an error"
                        else:
                            parsed = _extract_tool_json(payload)
                            if not parsed and isinstance(res_obj, dict):
                                content = res_obj.get("content")
                                has_nonempty_text = isinstance(content, list) and any(
                                    isinstance(entry, dict)
                                    and isinstance(entry.get("text"), str)
                                    and entry["text"].strip()
                                    for entry in content
                                )
                                if has_nonempty_text:
                                    return T3ActivityPage(
                                        thread_id=clean_id,
                                        next_position=clamped_after,
                                        source="mcp",
                                        error="Malformed JSON in MCP tool content",
                                    )
                            return parse_t3_activity_payload(
                                clean_id,
                                parsed,
                                after_position=clamped_after,
                                source="mcp",
                            )
        except Exception as exc:  # noqa: BLE001
            mcp_error = str(exc) or type(exc).__name__
        finally:
            if mcp_session_id:
                with suppress(Exception):
                    close_headers = dict(base_headers)
                    close_headers["mcp-session-id"] = mcp_session_id
                    requester(
                        "DELETE",
                        mcp_url,
                        close_headers,
                        None,
                        timeout=min(timeout, 3.0),
                    )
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

    # CLI fallback
    try:
        proc = run_fn(
            [t3_bin, "thread", "show", "--json", "--messages", "50", clean_id],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return T3ActivityPage(
            thread_id=clean_id,
            next_position=clamped_after,
            source="none",
            error=str(exc) or type(exc).__name__,
        )

    if proc.returncode != 0:
        err_msg = (
            (proc.stderr or proc.stdout or "").strip()
            or f"t3 thread show exited with code {proc.returncode}"
        )
        if mcp_error and not (proc.stderr or proc.stdout or "").strip():
            err_msg = f"{mcp_error}; {err_msg}"
        return T3ActivityPage(
            thread_id=clean_id,
            next_position=clamped_after,
            source="none",
            error=err_msg,
        )

    stdout_text = proc.stdout or ""
    parsed_cli = _parse_json_object(stdout_text)
    if not parsed_cli and stdout_text.strip():
        return T3ActivityPage(
            thread_id=clean_id,
            next_position=clamped_after,
            source="cli",
            error="Malformed JSON in CLI output",
        )
    return parse_t3_activity_payload(
        clean_id,
        parsed_cli,
        after_position=clamped_after,
        source="cli",
    )
