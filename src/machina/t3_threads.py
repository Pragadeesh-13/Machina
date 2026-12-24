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


def interrupt_t3_threads(
    thread_ids: Iterable[str],
    *,
    reason: str = "User aborted run",
    timeout: float = 5.0,
    which_fn: Callable[[str], str | None] = shutil.which,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    request_fn: Callable[..., tuple[int, dict[str, str], str]] | None = None,
) -> dict[str, bool]:
    """Interrupt each T3 Code thread immediately; returns `{thread_id: interrupted}`."""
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
        for idx, tid in enumerate(ids, start=2):
            try:
                status, _, body = requester(
                    "POST",
                    mcp_url,
                    dict(session_headers),
                    {
                        "jsonrpc": "2.0",
                        "id": idx,
                        "method": "tools/call",
                        "params": {
                            "name": "t3_thread_interrupt",
                            "arguments": {"threadId": tid, "reason": reason},
                        },
                    },
                    timeout=timeout,
                )
            except Exception:  # noqa: BLE001, S112
                continue
            payload = _parse_json_object(body)
            is_error = bool(
                status >= 400
                or payload.get("error")
                or (isinstance(payload.get("result"), dict) and payload["result"].get("isError"))
            )
            result[tid] = not is_error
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
