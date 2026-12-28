"""Unified T3 Code CLI & local MCP HTTP transport helpers."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import urllib.request
from collections.abc import Callable, Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from machina.utils import parse_json_object

MCPRequestFn = Callable[..., tuple[int, dict[str, str], str]]
RunSubprocessFn = Callable[..., subprocess.CompletedProcess[str]]


class T3DispatchResult(BaseModel):
    """Result of dispatching a prompt to T3 Code (reusing or starting a thread)."""

    thread_id: str
    reused: bool = False
    fell_back: bool = False


def t3_home_dir() -> Path:
    """Return the local T3 Code data directory (honours `T3CODE_HOME`/`MACHINA_T3_HOME`)."""
    env = (os.environ.get("T3CODE_HOME") or os.environ.get("MACHINA_T3_HOME") or "").strip()
    return Path(env).expanduser() if env else Path.home() / ".t3"


def read_t3_runtime_origin(base: Path) -> str:
    """Read the server `origin` field from `server-runtime.json` under `base`."""
    for rel in ("userdata/server-runtime.json", "server-runtime.json"):
        path = base / rel
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            origin = str(data.get("origin") or "").strip().rstrip("/")
            if origin:
                return origin
    return ""


def t3_origin(*, env_override: bool = True) -> str:
    """Return the running local T3 Code server origin URL, or `""` if unavailable."""
    if env_override:
        env_origin = (os.environ.get("MACHINA_T3_ORIGIN") or "").strip().rstrip("/")
        if env_origin:
            return env_origin
    return read_t3_runtime_origin(t3_home_dir())


def find_t3_binary(
    *,
    which_fn: Callable[[str], str | None] | None = None,
    home: Path | None = None,
) -> str | None:
    """Locate the `t3` CLI executable on PATH or under `<home>/.t3/bin`."""
    which = which_fn or shutil.which
    direct = which("t3")
    if direct:
        return direct
    base_home = home if home is not None else Path.home()
    candidates = (
        base_home / ".t3" / "bin" / "t3.cmd",
        base_home / ".t3" / "bin" / "t3.exe",
        base_home / ".t3" / "bin" / "t3",
    )
    for cand in candidates:
        if cand.exists():
            return str(cand)
    return None


def header_value(headers: dict[str, str], name: str) -> str:
    """Case-insensitive lookup for an HTTP header value."""
    target = name.lower()
    for key, value in headers.items():
        if str(key).lower() == target:
            return str(value)
    return ""


def mcp_http_request(
    method: str,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 10.0,
) -> tuple[int, dict[str, str], str]:
    """Send an HTTP request to T3 Code's local MCP endpoint."""
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read().decode("utf-8", errors="replace")
        response_headers = {
            str(key).lower(): str(value) for key, value in response.headers.items()
        }
        return int(getattr(response, "status", 200)), response_headers, body


def mcp_base_headers(token: str) -> dict[str, str]:
    """Return standard JSON-RPC headers for an authenticated T3 MCP session."""
    return {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "Authorization": f"Bearer {token}",
    }


def run_t3_subprocess(
    run_fn: RunSubprocessFn,
    cmd: list[str],
    *,
    timeout: float,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a `t3` CLI command with safe UTF-8 decoding and explicit timeout."""
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "check": False,
        "timeout": timeout,
    }
    if input_text is None:
        kwargs["stdin"] = subprocess.DEVNULL
    else:
        kwargs["input"] = input_text
    return run_fn(cmd, **kwargs)


def issue_t3_auth_session(
    t3_bin: str,
    *,
    scopes: Sequence[str],
    label: str,
    timeout: float = 10.0,
    run_fn: RunSubprocessFn = subprocess.run,
) -> tuple[str, str, str | None]:
    """Issue a short-lived local T3 MCP auth session; return `(token, session_id, error)`."""
    cmd = [t3_bin, "auth", "session", "issue", "--json"]
    for scope in scopes:
        cmd.extend(["--scope", scope])
    cmd.extend(["--ttl", "1m", "--subject", "mcp-client", "--label", label])
    try:
        proc = run_t3_subprocess(run_fn, cmd, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return "", "", str(exc) or type(exc).__name__
    if proc.returncode != 0:
        err = (
            (proc.stderr or proc.stdout or "").strip()
            or f"t3 auth session issue exited with code {proc.returncode}"
        )
        return "", "", err
    issue_data = parse_json_object(proc.stdout or "")
    token = str(issue_data.get("token") or "").strip()
    session_id = str(issue_data.get("sessionId") or "").strip()
    return token, session_id, None


def revoke_t3_auth_session(
    t3_bin: str,
    session_id: str,
    *,
    timeout: float = 5.0,
    run_fn: RunSubprocessFn = subprocess.run,
) -> None:
    """Best-effort revocation of a temporary T3 MCP auth session."""
    if not session_id:
        return
    with suppress(Exception):
        run_t3_subprocess(
            run_fn,
            [t3_bin, "auth", "session", "revoke", session_id],
            timeout=timeout,
        )


def mcp_initialize_session(
    requester: MCPRequestFn,
    mcp_url: str,
    base_headers: dict[str, str],
    *,
    client_name: str = "machina",
    client_version: str = "1.0",
    timeout: float = 10.0,
) -> tuple[int, str, dict[str, str]]:
    """Initialize an MCP session and return `(status, session_id, session_headers)`."""
    init_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": client_name, "version": client_version},
        },
    }
    status, response_headers, _ = requester(
        "POST", mcp_url, dict(base_headers), init_payload, timeout=timeout
    )
    if status >= 400:
        return status, "", dict(base_headers)
    mcp_session_id = header_value(response_headers, "mcp-session-id")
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
    return status, mcp_session_id, session_headers


def mcp_close_session(
    requester: MCPRequestFn,
    mcp_url: str,
    base_headers: dict[str, str],
    mcp_session_id: str,
    *,
    timeout: float = 5.0,
) -> None:
    """Best-effort HTTP `DELETE` to tear down an open MCP session."""
    if not mcp_session_id:
        return
    with suppress(Exception):
        close_headers = dict(base_headers)
        close_headers["mcp-session-id"] = mcp_session_id
        requester("DELETE", mcp_url, close_headers, None, timeout=timeout)


def _extract_thread_id_from_dict(parsed: dict[str, Any]) -> str:
    thread_obj = parsed.get("thread")
    nested_id = (
        (thread_obj.get("threadId") or thread_obj.get("id"))
        if isinstance(thread_obj, dict)
        else None
    )
    value = parsed.get("threadId") or parsed.get("id") or nested_id
    return str(value) if value else ""


def parse_t3_thread_id(raw_stdout: str) -> str:
    """Extract a T3 Code thread identifier from JSON or plain-text stdout."""
    raw_out = (raw_stdout or "").strip()
    if not raw_out:
        return ""
    parsed = parse_json_object(raw_out)
    if parsed:
        extracted = _extract_thread_id_from_dict(parsed)
        if extracted:
            return extracted
    return raw_out


def _build_t3_option_cmd(
    base_cmd: list[str],
    *,
    option_id: str,
    thought_level: str | None,
    tail: list[str] | None = None,
) -> list[str]:
    cmd = list(base_cmd)
    if thought_level:
        cmd.extend(["--option", f"{option_id}={thought_level}"])
    cmd.append("--json")
    if tail:
        cmd.extend(tail)
    return cmd


def _try_reuse_t3_thread(
    runner: RunSubprocessFn,
    t3_bin: str,
    existing: str,
    *,
    prompt_text: str,
    provider: str,
    model: str,
    option_id: str,
    thought_level: str | None,
    timeout: int,
) -> bool:
    if provider and model:
        cfg_base = [
            t3_bin,
            "thread",
            "configure",
            existing,
            "--provider",
            provider,
            "--model",
            model,
        ]
        cfg_cmd = _build_t3_option_cmd(
            cfg_base, option_id=option_id, thought_level=thought_level
        )
        cfg_proc = run_t3_subprocess(runner, cfg_cmd, timeout=timeout)
        if cfg_proc.returncode != 0:
            return False
    send_cmd = [t3_bin, "thread", "send", "--json", existing, "-"]
    send_proc = run_t3_subprocess(runner, send_cmd, timeout=timeout, input_text=prompt_text)
    return send_proc.returncode == 0


def _start_fresh_t3_thread(
    runner: RunSubprocessFn,
    t3_bin: str,
    repo_path: str | Path,
    title: str,
    prompt_text: str,
    *,
    provider: str,
    model: str,
    option_id: str,
    thought_level: str | None,
    timeout: int,
) -> str:
    start_base = [t3_bin, "thread", "start", "--title", title]
    if provider and model:
        start_base.extend(["--provider", provider, "--model", model])
    start_cmd = _build_t3_option_cmd(
        start_base,
        option_id=option_id,
        thought_level=thought_level,
        tail=[str(repo_path), "-"],
    )
    start_proc = run_t3_subprocess(runner, start_cmd, timeout=timeout, input_text=prompt_text)
    if start_proc.returncode != 0:
        detail = (start_proc.stderr or start_proc.stdout).strip() or f"exit {start_proc.returncode}"
        raise RuntimeError(detail)
    return parse_t3_thread_id(start_proc.stdout)


def dispatch_t3_prompt(
    *,
    repo_path: str | Path,
    title: str,
    prompt_text: str,
    existing_thread_id: str | None = None,
    provider: str = "",
    model: str = "",
    thought_level: str | None = None,
    thought_option_id: str = "thought_level",
    timeout: int = 30,
    which_fn: Callable[[str], str | None] | None = None,
    run_fn: RunSubprocessFn | None = None,
) -> T3DispatchResult:
    """Dispatch a prompt to T3 Code, reusing an existing thread with stale-thread fallback."""
    which = which_fn or shutil.which
    runner = run_fn or subprocess.run

    t3_bin = which("t3")
    if not t3_bin:
        raise FileNotFoundError("`t3` CLI not found on PATH.")

    existing = (existing_thread_id or "").strip()
    clean_prov = provider.strip()
    clean_model = model.strip()
    option_id = (thought_option_id or "thought_level").strip() or "thought_level"
    fell_back = False

    if existing:
        reused = _try_reuse_t3_thread(
            runner,
            t3_bin,
            existing,
            prompt_text=prompt_text,
            provider=clean_prov,
            model=clean_model,
            option_id=option_id,
            thought_level=thought_level,
            timeout=timeout,
        )
        if reused:
            return T3DispatchResult(thread_id=existing, reused=True, fell_back=False)
        fell_back = True

    new_thread_id = _start_fresh_t3_thread(
        runner,
        t3_bin,
        repo_path,
        title,
        prompt_text,
        provider=clean_prov,
        model=clean_model,
        option_id=option_id,
        thought_level=thought_level,
        timeout=timeout,
    )
    return T3DispatchResult(thread_id=new_thread_id, reused=False, fell_back=fell_back)
