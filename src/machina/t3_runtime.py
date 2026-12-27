"""Async runtime for driving T3 Code threads from Machina's deterministic orchestrator.

Machina's LangGraph orchestration owns *when* Plan / Tester / Exec workers run and
what happens after they finish. T3 Code stays the execution engine: each worker is
a normal T3 thread created through the local `t3` CLI and polled for completion.
This module isolates all T3 process/CLI/MCP I/O behind a small injectable runtime
so the graph logic can be tested offline with scripted fake threads.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import shutil
import subprocess
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from machina.t3_threads import interrupt_t3_threads
from machina.workers.planner import T3DispatchResult, dispatch_t3_prompt

_ACTIVE_THREAD_STATUSES = frozenset(
    {"preparing", "queued", "starting", "running", "waiting", "busy"}
)
_TERMINAL_THREAD_STATUSES = frozenset({"completed", "failed", "interrupted", "error"})


class T3WaitError(RuntimeError):
    """Base error for deterministic waits on a T3 worker thread."""

    def __init__(self, thread_id: str, message: str, snapshot: T3ThreadSnapshot | None = None):
        super().__init__(message)
        self.thread_id = thread_id
        self.snapshot = snapshot


class T3ThreadTimeout(T3WaitError):
    """Raised when a T3 worker does not finish before the orchestrator deadline."""


class T3ThreadCancelled(T3WaitError):
    """Raised when a run is aborted while waiting on a T3 worker."""


@dataclass(frozen=True)
class T3ThreadSnapshot:
    """Normalized view of one T3 thread's state from `t3 thread show --json`."""

    thread_id: str
    status: str = "unknown"
    active_run_id: str | None = None
    latest_run_id: str | None = None
    waiting_for_input: bool = False
    error: str | None = None
    title: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def is_active(self) -> bool:
        if self.waiting_for_input:
            return False
        return bool(self.active_run_id) or self.status in _ACTIVE_THREAD_STATUSES

    @property
    def is_terminal(self) -> bool:
        if self.waiting_for_input:
            return True
        if self.is_active:
            return False
        return self.status in _TERMINAL_THREAD_STATUSES

    @property
    def is_success(self) -> bool:
        return self.is_terminal and self.status == "completed" and not self.waiting_for_input


def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return value
    return value


async def _resolve(value: Any) -> Any:
    while inspect.isawaitable(value):
        value = await value
    return value


def parse_thread_show_payload(thread_id: str, payload: dict[str, Any]) -> T3ThreadSnapshot:
    """Parse `t3 thread show --json` output into a normalized snapshot."""
    thread = payload.get("thread")
    if not isinstance(thread, dict):
        thread = {}
    raw_error = payload.get("error")
    error_text = ""
    if isinstance(raw_error, dict):
        error_text = str(raw_error.get("message") or raw_error.get("error") or "").strip()
    elif raw_error:
        error_text = str(raw_error).strip()
    status = str(thread.get("status") or payload.get("status") or "").strip().lower()
    active = thread.get("activeRunId")
    latest = thread.get("latestRunId")
    return T3ThreadSnapshot(
        thread_id=str(thread.get("threadId") or payload.get("threadId") or thread_id),
        status=status or "unknown",
        active_run_id=str(active).strip() if active else None,
        latest_run_id=str(latest).strip() if latest else None,
        waiting_for_input=bool(thread.get("waitingForInput")),
        error=error_text or (str(thread.get("error")).strip() if thread.get("error") else None),
        title=str(thread.get("title") or ""),
        raw=payload,
    )


def _json_object(raw: str) -> dict[str, Any]:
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


class T3ThreadRuntime:
    """Start, observe, wait on, and interrupt T3 Code worker threads."""

    def __init__(
        self,
        *,
        which_fn: Callable[[str], str | None] = shutil.which,
        run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        dispatch_fn: Callable[..., Any] | None = None,
        snapshot_fn: Callable[..., Any] | None = None,
        interrupt_fn: Callable[..., Any] | None = None,
        sleep_fn: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.which_fn = which_fn
        self.run_fn = run_fn
        self.dispatch_fn = dispatch_fn
        self.snapshot_fn = snapshot_fn
        self.interrupt_fn = interrupt_fn
        self.sleep_fn = sleep_fn
        self.monotonic = monotonic
        self._active_threads: set[str] = set()

    @property
    def active_thread_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._active_threads))

    async def _read_snapshot(self, thread_id: str) -> T3ThreadSnapshot:
        if self.snapshot_fn is not None:
            value = await _resolve(
                _maybe_await(self.snapshot_fn(thread_id))
            )
            if isinstance(value, T3ThreadSnapshot):
                return value
            if isinstance(value, dict):
                if "thread" in value or "messages" in value:
                    return parse_thread_show_payload(thread_id, value)
                return T3ThreadSnapshot(thread_id=thread_id, **{
                    k: v for k, v in value.items() if k in {
                        "status", "active_run_id", "latest_run_id",
                        "waiting_for_input", "error", "title", "raw",
                    }
                })
            raise TypeError(f"Unsupported snapshot result: {type(value).__name__}")

        t3_bin = self.which_fn("t3")
        if not t3_bin:
            raise RuntimeError("`t3` CLI not found on PATH.")
        proc = await asyncio.to_thread(
            self.run_fn,
            [t3_bin, "thread", "show", "--json", "--messages", "1", thread_id],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=20,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(
                f"t3 thread show failed for {thread_id} (exit {proc.returncode}): {detail[:300]}"
            )
        return parse_thread_show_payload(thread_id, _json_object(proc.stdout or ""))

    async def snapshot(self, thread_id: str) -> T3ThreadSnapshot:
        return await self._read_snapshot(thread_id)

    async def dispatch(
        self,
        *,
        repo_path: str | Path,
        title: str,
        prompt_text: str,
        existing_thread_id: str | None = None,
        provider: str = "",
        model: str = "",
        thought_option_id: str = "thought_level",
        thought_level: str | None = None,
        timeout: int = 30,
    ) -> T3DispatchResult:
        """Start (or message) a T3 thread without waiting for the agent to finish."""
        kwargs: dict[str, Any] = {
            "repo_path": repo_path,
            "title": title,
            "prompt_text": prompt_text,
            "existing_thread_id": existing_thread_id,
            "provider": provider,
            "model": model,
            "thought_option_id": thought_option_id,
            "thought_level": thought_level,
            "timeout": timeout,
        }
        if self.dispatch_fn is None:
            result = await asyncio.to_thread(
                dispatch_t3_prompt,
                **kwargs,
                which_fn=self.which_fn,
                run_fn=self.run_fn,
            )
        else:
            result = await _resolve(_maybe_await(self.dispatch_fn(**kwargs)))
        if isinstance(result, T3DispatchResult):
            parsed = result
        elif isinstance(result, str):
            parsed = T3DispatchResult(thread_id=result)
        elif isinstance(result, dict):
            parsed = T3DispatchResult(
                thread_id=str(result.get("thread_id") or result.get("threadId") or ""),
                reused=bool(result.get("reused")),
                fell_back=bool(result.get("fell_back")),
            )
        elif hasattr(result, "thread_id"):
            parsed = T3DispatchResult(
                thread_id=str(getattr(result, "thread_id", "") or ""),
                reused=bool(getattr(result, "reused", False)),
                fell_back=bool(getattr(result, "fell_back", False)),
            )
        else:
            raise TypeError(f"Unsupported dispatch result: {type(result).__name__}")
        if parsed.thread_id:
            self._active_threads.add(parsed.thread_id)
        return parsed

    async def interrupt(
        self,
        thread_ids: list[str] | tuple[str, ...] | set[str],
        *,
        reason: str = "Machina orchestrator cancelled worker",
    ) -> dict[str, bool]:
        ids = [str(tid) for tid in thread_ids if str(tid or "").strip()]
        if not ids:
            return {}
        if self.interrupt_fn is None:
            result = await asyncio.to_thread(
                interrupt_t3_threads,
                ids,
                reason=reason,
                which_fn=self.which_fn,
                run_fn=self.run_fn,
            )
            return dict(result or {})
        result = await _resolve(_maybe_await(self.interrupt_fn(ids, reason=reason)))
        if isinstance(result, dict):
            return {str(k): bool(v) for k, v in result.items()}
        return {tid: bool(result) for tid in ids}

    async def interrupt_active(self, *, reason: str) -> dict[str, bool]:
        ids = list(self._active_threads)
        if not ids:
            return {}
        return await self.interrupt(ids, reason=reason)

    async def wait(
        self,
        thread_id: str,
        *,
        timeout_seconds: float | None = None,
        poll_interval: float = 1.0,
        abort_check: Callable[[], Any] | None = None,
        interrupt_on_cancel: bool = True,
        reason: str = "Machina orchestrator cancelled worker",
        previous_run_id: str = "",
    ) -> T3ThreadSnapshot:
        """Poll a T3 thread until it settles or is cancelled cleanly.

        By default (`timeout_seconds=None`), there is no artificial timer cutoff —
        workers run until completion or user abort. `previous_run_id` guards reused
        threads so an old terminal snapshot is not mistaken for the new turn.
        """
        deadline = (
            self.monotonic() + max(0.1, float(timeout_seconds))
            if timeout_seconds is not None and float(timeout_seconds) > 0
            else None
        )
        last: T3ThreadSnapshot | None = None
        last_error = ""
        while True:
            try:
                snap = await self._read_snapshot(thread_id)
                last = snap
                last_error = ""
            except Exception as exc:  # noqa: BLE001 - transient CLI errors should retry
                last_error = str(exc)
                snap = None

            if snap is not None and snap.is_terminal:
                stale_reused = bool(
                    previous_run_id
                    and not snap.is_active
                    and snap.latest_run_id == previous_run_id
                )
                if not stale_reused:
                    self._active_threads.discard(thread_id)
                    return snap

            if abort_check is not None:
                aborted = bool(await _resolve(_maybe_await(abort_check())))
                if aborted:
                    if interrupt_on_cancel:
                        await self.interrupt([thread_id], reason=reason)
                    self._active_threads.discard(thread_id)
                    raise T3ThreadCancelled(thread_id, reason, last)

            if deadline is not None and self.monotonic() >= deadline:
                assert timeout_seconds is not None
                if interrupt_on_cancel:
                    await self.interrupt(
                        [thread_id],
                        reason=f"Machina worker timed out after {timeout_seconds:.0f}s",
                    )
                self._active_threads.discard(thread_id)
                detail = last_error or (
                    f"status={last.status} waiting_for_input={last.waiting_for_input}"
                    if last is not None
                    else "no snapshot"
                )
                raise T3ThreadTimeout(
                    thread_id,
                    f"T3 thread {thread_id} did not complete within "
                    f"{timeout_seconds:.0f}s ({detail})",
                    last,
                )

            await self.sleep_fn(max(0.02, float(poll_interval)))


def show_t3_thread_snapshot(
    thread_id: str,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    timeout: int = 20,
) -> T3ThreadSnapshot | None:
    """Synchronous helper to inspect one T3 thread via `t3 thread show --json`."""
    t3_bin = which_fn("t3")
    if not t3_bin or not str(thread_id or "").strip():
        return None
    try:
        proc = run_fn(
            [t3_bin, "thread", "show", "--json", "--messages", "1", str(thread_id).strip()],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return parse_thread_show_payload(str(thread_id).strip(), _json_object(proc.stdout or ""))


async def wait_for_t3_thread(
    thread_id: str,
    *,
    timeout_seconds: float | None = None,
    poll_interval: float = 1.0,
    runtime: T3ThreadRuntime | None = None,
    abort_check: Callable[[], Any] | None = None,
) -> T3ThreadSnapshot:
    """Convenience wrapper for waiting on a single T3 thread."""
    rt = runtime or T3ThreadRuntime()
    return await rt.wait(
        thread_id,
        timeout_seconds=timeout_seconds,
        poll_interval=poll_interval,
        abort_check=abort_check,
    )
