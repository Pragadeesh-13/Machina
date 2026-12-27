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


_THINKING_KEYWORDS: tuple[str, ...] = ("thinking", "reasoning", "thought")
_IGNORED_ACTIVITY_KINDS: frozenset[str] = frozenset({"checkpoint", "workspace_preparation"})
_USER_KINDS: frozenset[str] = frozenset({"user", "user_message", "prompt"})
_ASSISTANT_KINDS: frozenset[str] = frozenset(
    {"assistant", "assistant_message", "message", "reply"}
)
_ERROR_KINDS: frozenset[str] = frozenset({"error", "tool_error"})
_ERROR_STATUSES: frozenset[str] = frozenset({"error", "failed"})
_NON_ERROR_EXPLICIT_KINDS: frozenset[str] = frozenset({"assistant", "user", "command"})
_TOOL_KIND_TOKENS: frozenset[str] = frozenset(
    {"tool", "call", "command", "exec", "execute", "read", "search", "grep"}
)
_TOOL_KIND_SUBSTRINGS: tuple[str, ...] = ("tool", "call", "command", "grep", "search")
_READ_SUBSTRINGS: tuple[str, ...] = ("list_dir", "read_file", "read_resource")
_READ_TOKENS: frozenset[str] = frozenset({"read", "open", "view", "cat", "glob"})
_SEARCH_SUBSTRINGS: tuple[str, ...] = ("web_search", "list_files", "grep", "search")
_SEARCH_TOKENS: frozenset[str] = frozenset({"search", "grep", "find"})
_COMMAND_SUBSTRINGS: tuple[str, ...] = ("run_command", "powershell", "command", "terminal")
_COMMAND_TOKENS: frozenset[str] = frozenset(
    {"command", "shell", "bash", "terminal", "exec", "execute", "powershell"}
)
_STATUS_SUBSTRINGS: tuple[str, ...] = ("status", "progress", "state", "system", "turn")
_TEXT_FIELD_KEYS: tuple[str, ...] = (
    "text",
    "content",
    "reasoning",
    "output",
    "message",
    "delta",
    "error",
)
_DICT_TEXT_KEYS: tuple[str, ...] = ("message", "text", "reasoning", "output", "content")
_TITLE_FIELD_KEYS: tuple[str, ...] = ("title", "label", "summary")
_TOOL_NAME_KEYS: tuple[str, ...] = ("toolName", "tool_name", "tool")
_TIMESTAMP_KEYS: tuple[str, ...] = ("timestamp", "updatedAt", "updated_at", "createdAt", "created_at")
_TOOL_TITLE_KEYS: dict[str, tuple[str, ...]] = {
    "read": ("Path", "path", "file_path", "filePath", "uri"),
    "search": ("query", "Query", "pattern", "Pattern", "regex", "glob"),
    "command": ("CommandLine", "command", "cmd", "script"),
}


def _first_nonempty_str(mapping: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        candidate = mapping.get(key)
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return ""


def _extract_list_activity_text(items: list[Any]) -> str:
    parts = [
        extracted
        for entry in items
        if (extracted := _extract_activity_text(entry)) and extracted.strip()
    ]
    return "\n".join(parts)


def _extract_activity_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in _DICT_TEXT_KEYS:
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate
        return ""
    if isinstance(value, list):
        return _extract_list_activity_text(value)
    return ""


def _extract_item_text(raw_item: dict[str, Any]) -> str:
    for key in _TEXT_FIELD_KEYS:
        extracted = _extract_activity_text(raw_item.get(key))
        if extracted.strip():
            return extracted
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
    keys = _TOOL_TITLE_KEYS.get(kind)
    if not keys:
        return ""
    args_dict = next(
        (
            raw_item[key]
            for key in ("arguments", "input", "params")
            if isinstance(raw_item.get(key), dict)
        ),
        None,
    )
    if not args_dict:
        return ""
    for key in keys:
        snippet = _compact_snippet(args_dict.get(key))
        if snippet:
            return snippet
    return ""


def _is_error_entry(raw_kind: str, raw_role: str, status: str) -> bool:
    if raw_kind in _ERROR_KINDS or raw_role == "error":
        return True
    return status in _ERROR_STATUSES and raw_kind not in _NON_ERROR_EXPLICIT_KINDS


def _classify_tool_kind(raw_kind: str, tool_name: str) -> str | None:
    kind_tokens = _tokenize_label(raw_kind)
    is_tool = (
        bool(tool_name)
        or bool(kind_tokens & _TOOL_KIND_TOKENS)
        or any(sub in raw_kind for sub in _TOOL_KIND_SUBSTRINGS)
    )
    if not is_tool:
        return None
    all_tokens = kind_tokens | _tokenize_label(tool_name)
    combined = f"{tool_name} {raw_kind}".lower()
    if any(sub in combined for sub in _READ_SUBSTRINGS) or (all_tokens & _READ_TOKENS):
        return "read"
    if any(sub in combined for sub in _SEARCH_SUBSTRINGS) or (all_tokens & _SEARCH_TOKENS):
        return "search"
    if any(sub in combined for sub in _COMMAND_SUBSTRINGS) or (all_tokens & _COMMAND_TOKENS):
        return "command"
    return "tool"


def _classify_activity_kind(
    raw_kind: str,
    raw_role: str,
    tool_name: str,
    status: str,
) -> tuple[str, bool]:
    """Return `(kind, matched_explicit_rule)` for a raw activity entry."""
    if _is_error_entry(raw_kind, raw_role, status):
        return "error", True
    if any(tok in raw_kind or tok in raw_role for tok in _THINKING_KEYWORDS):
        return "thinking", True
    if raw_role == "user" or raw_kind in _USER_KINDS:
        return "user", True
    if not tool_name and (raw_role == "assistant" or raw_kind in _ASSISTANT_KINDS):
        return "assistant", True
    if (tool_kind := _classify_tool_kind(raw_kind, tool_name)) is not None:
        return tool_kind, True
    if any(tok in raw_kind for tok in _STATUS_SUBSTRINGS):
        return "status", True
    return "status", False


def _resolve_item_id(raw_item: dict[str, Any], position: int) -> str:
    raw_id = raw_item.get("itemId")
    if raw_id is None or not str(raw_id).strip():
        raw_id = raw_item.get("id")
    cleaned = str(raw_id).strip() if raw_id is not None else ""
    return cleaned or f"pos-{position}"


def _extract_item_meta(raw_item: dict[str, Any]) -> tuple[str, str, str, str, str, bool]:
    raw_kind = _first_nonempty_str(raw_item, ("kind", "type")).lower()
    raw_role = _first_nonempty_str(raw_item, ("role",)).lower()
    tool_name = _first_nonempty_str(raw_item, _TOOL_NAME_KEYS)
    status = _first_nonempty_str(raw_item, ("status",)).lower()
    timestamp = _first_nonempty_str(raw_item, _TIMESTAMP_KEYS)
    truncated = bool(
        raw_item.get("truncated")
        or raw_item.get("textTruncated")
        or raw_item.get("nextTextOffset")
    )
    return raw_kind, raw_role, tool_name, status, timestamp, truncated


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
    item_id = _resolve_item_id(raw_item, position)
    raw_kind, raw_role, tool_name, status, timestamp, truncated = _extract_item_meta(raw_item)
    if raw_kind in _IGNORED_ACTIVITY_KINDS:
        return None
    if raw_kind == "command_execution" and "workspace-preparation" in item_id.lower():
        return None
    kind, matched_explicit = _classify_activity_kind(raw_kind, raw_role, tool_name, status)
    text = _extract_item_text(raw_item)
    title = (
        _first_nonempty_str(raw_item, _TITLE_FIELD_KEYS)
        or _extract_tool_title_snippet(kind, raw_item)
        or tool_name
    )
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


def _get_camel_or_snake(
    primary: dict[str, Any],
    fallback: dict[str, Any],
    camel: str,
    snake: str,
) -> Any:
    for obj in (primary, fallback):
        if obj.get(camel) is not None:
            return obj[camel]
        if obj.get(snake) is not None:
            return obj[snake]
        if obj is fallback:
            break
    return None


def _parse_activity_items(
    raw_entries: list[Any],
    after_position: int,
) -> list[T3ActivityItem]:
    items: list[T3ActivityItem] = []
    for idx, entry in enumerate(raw_entries):
        explicit_pos = _coerce_int(entry.get("position")) if isinstance(entry, dict) else None
        item = normalize_t3_activity_item(entry, fallback_position=idx)
        if item is None:
            continue
        if after_position >= 0 and explicit_pos is not None and explicit_pos <= after_position:
            continue
        items.append(item)
    return items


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

    thread_obj = payload["thread"] if isinstance(payload.get("thread"), dict) else payload
    thread_status = (
        str(thread_obj.get("status") or payload.get("status") or "unknown").strip().lower()
        or "unknown"
    )
    raw_run_id = _get_camel_or_snake(thread_obj, payload, "activeRunId", "active_run_id")
    active_run_id = str(raw_run_id or "").strip() or None
    waiting_for_input = bool(
        _get_camel_or_snake(thread_obj, payload, "waitingForInput", "waiting_for_input")
    )

    raw_entries = next(
        (
            payload[key]
            for key in ("items", "activity", "events", "messages")
            if isinstance(payload.get(key), list)
        ),
        [],
    )
    items = _parse_activity_items(raw_entries, after_position)

    explicit_next = _coerce_int(
        _get_camel_or_snake(payload, payload, "nextPosition", "next_position")
    )
    next_position = (
        explicit_next
        if explicit_next is not None
        else max([after_position, *(it.position for it in items)])
    )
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
    for item in (*existing, *incoming):
        if item.item_id in by_id:
            prev_idx, _ = by_id[item.item_id]
            by_id[item.item_id] = (prev_idx, item)
        else:
            by_id[item.item_id] = (order_seq, item)
            order_seq += 1
    ordered = sorted(by_id.values(), key=lambda pair: (pair[1].position, pair[0]))
    return [pair[1] for pair in ordered]


def _run_t3_cmd(
    run_fn: Callable[..., subprocess.CompletedProcess[str]],
    args: list[str],
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    return run_fn(
        args,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=timeout,
    )


def _issue_read_token(
    t3_bin: str,
    run_fn: Callable[..., subprocess.CompletedProcess[str]],
    timeout: float,
) -> tuple[str, str, str | None]:
    issue = _run_t3_cmd(
        run_fn,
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
        timeout,
    )
    if issue.returncode != 0:
        err = (
            (issue.stderr or issue.stdout or "").strip()
            or f"t3 auth session issue exited with code {issue.returncode}"
        )
        return "", "", err
    issue_data = _parse_json_object(issue.stdout or "")
    token = str(issue_data.get("token") or "").strip()
    session_id = str(issue_data.get("sessionId") or "").strip()
    return token, session_id, None


def _revoke_read_token(
    t3_bin: str,
    session_id: str,
    run_fn: Callable[..., subprocess.CompletedProcess[str]],
    timeout: float,
) -> None:
    if not session_id:
        return
    with suppress(Exception):
        _run_t3_cmd(
            run_fn,
            [t3_bin, "auth", "session", "revoke", session_id],
            min(timeout, 3.0),
        )


def _mcp_error_page(clean_id: str, clamped_after: int, error: str) -> T3ActivityPage:
    return T3ActivityPage(
        thread_id=clean_id,
        next_position=clamped_after,
        source="mcp",
        error=error,
    )


def _is_mcp_tool_error(payload: dict[str, Any], res_obj: Any) -> bool:
    if payload.get("error"):
        return True
    if not isinstance(res_obj, dict):
        return False
    meta = res_obj.get("_meta")
    meta_err = isinstance(meta, dict) and bool(meta.get("website.effect/toolError"))
    return bool(meta_err or res_obj.get("isError"))


def _has_nonempty_mcp_text_content(res_obj: Any) -> bool:
    if not isinstance(res_obj, dict):
        return False
    content = res_obj.get("content")
    if not isinstance(content, list):
        return False
    return any(
        isinstance(entry, dict)
        and isinstance(entry.get("text"), str)
        and entry["text"].strip()
        for entry in content
    )


def _parse_mcp_activity_response(
    clean_id: str,
    body: str,
    clamped_after: int,
) -> tuple[T3ActivityPage | None, str | None]:
    """Return `(page, fallback_error)` from an MCP `t3_thread_read` response body."""
    payload = _parse_json_object(body)
    if not payload and (body or "").strip():
        return _mcp_error_page(clean_id, clamped_after, "Malformed JSON in MCP response"), None
    res_obj = payload.get("result")
    if _is_mcp_tool_error(payload, res_obj):
        return None, "MCP t3_thread_read returned an error"

    parsed = _extract_tool_json(payload)
    if not parsed and _has_nonempty_mcp_text_content(res_obj):
        return _mcp_error_page(clean_id, clamped_after, "Malformed JSON in MCP tool content"), None
    page = parse_t3_activity_payload(
        clean_id, parsed, after_position=clamped_after, source="mcp"
    )
    return page, None


def _build_mcp_init_payload() -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "machina", "version": "1.0"},
        },
    }


def _build_mcp_thread_read_payload(
    clean_id: str,
    clamped_after: int,
    clamped_limit: int,
    clamped_max_chars: int,
) -> dict[str, Any]:
    return {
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
    }


def _mcp_call_thread_read(
    requester: Callable[..., tuple[int, dict[str, str], str]],
    mcp_url: str,
    base_headers: dict[str, str],
    *,
    clean_id: str,
    clamped_after: int,
    clamped_limit: int,
    clamped_max_chars: int,
    timeout: float,
    session_state: dict[str, str],
) -> tuple[T3ActivityPage | None, str | None]:
    """Initialize MCP session and call `t3_thread_read` with safe session tracking."""
    init_status, response_headers, _ = requester(
        "POST", mcp_url, dict(base_headers), _build_mcp_init_payload(), timeout=timeout
    )
    if init_status >= 400:
        return None, f"MCP initialize returned HTTP {init_status}"

    mcp_session_id = response_headers.get("mcp-session-id", "")
    session_state["mcp_session_id"] = mcp_session_id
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
    read_payload = _build_mcp_thread_read_payload(
        clean_id, clamped_after, clamped_limit, clamped_max_chars
    )
    resp_status, _, body = requester(
        "POST", mcp_url, dict(session_headers), read_payload, timeout=timeout
    )
    if resp_status >= 400:
        return None, f"MCP t3_thread_read returned HTTP {resp_status}"
    return _parse_mcp_activity_response(clean_id, body, clamped_after)


def _read_t3_thread_activity_mcp(
    origin: str,
    t3_bin: str,
    *,
    clean_id: str,
    clamped_after: int,
    clamped_limit: int,
    clamped_max_chars: int,
    timeout: float,
    run_fn: Callable[..., subprocess.CompletedProcess[str]],
    request_fn: Callable[..., tuple[int, dict[str, str], str]] | None,
) -> tuple[T3ActivityPage | None, str | None]:
    issued_session_id = ""
    session_state = {"mcp_session_id": ""}
    requester = request_fn or _default_mcp_request
    mcp_url = f"{origin}/mcp"
    base_headers: dict[str, str] = {}
    try:
        token, issued_session_id, err = _issue_read_token(t3_bin, run_fn, timeout)
        if err or not token:
            return None, err
        base_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {token}",
        }
        return _mcp_call_thread_read(
            requester,
            mcp_url,
            base_headers,
            clean_id=clean_id,
            clamped_after=clamped_after,
            clamped_limit=clamped_limit,
            clamped_max_chars=clamped_max_chars,
            timeout=timeout,
            session_state=session_state,
        )
    except Exception as exc:  # noqa: BLE001
        return None, str(exc) or type(exc).__name__
    finally:
        mcp_session_id = session_state["mcp_session_id"]
        if mcp_session_id:
            with suppress(Exception):
                close_headers = dict(base_headers)
                close_headers["mcp-session-id"] = mcp_session_id
                requester("DELETE", mcp_url, close_headers, None, timeout=min(timeout, 3.0))
        _revoke_read_token(t3_bin, issued_session_id, run_fn, timeout)


def _read_t3_thread_activity_cli(
    t3_bin: str,
    clean_id: str,
    clamped_after: int,
    timeout: float,
    run_fn: Callable[..., subprocess.CompletedProcess[str]],
    mcp_error: str | None,
) -> T3ActivityPage:
    try:
        proc = _run_t3_cmd(
            run_fn,
            [t3_bin, "thread", "show", "--json", "--messages", "50", clean_id],
            timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return T3ActivityPage(
            thread_id=clean_id,
            next_position=clamped_after,
            source="none",
            error=str(exc) or type(exc).__name__,
        )

    if proc.returncode != 0:
        raw_err = (proc.stderr or proc.stdout or "").strip()
        err_msg = raw_err or f"t3 thread show exited with code {proc.returncode}"
        if mcp_error and not raw_err:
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


def read_t3_thread_activity(
    thread_id: str,
    *,
    after_position: int = -1,
    limit: int = 100,
    max_chars_per_item: int = 20000,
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
        page, mcp_error = _read_t3_thread_activity_mcp(
            origin,
            t3_bin,
            clean_id=clean_id,
            clamped_after=clamped_after,
            clamped_limit=clamped_limit,
            clamped_max_chars=clamped_max_chars,
            timeout=timeout,
            run_fn=run_fn,
            request_fn=request_fn,
        )
        if page is not None:
            return page

    return _read_t3_thread_activity_cli(
        t3_bin,
        clean_id,
        clamped_after,
        timeout,
        run_fn,
        mcp_error,
    )
