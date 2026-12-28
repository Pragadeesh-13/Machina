"""Shared context, state schema, and T3 dispatch/wait helpers for the sprint LangGraph."""

from __future__ import annotations

import asyncio
import contextlib
import json
import operator
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, TypedDict

from machina.config import holdouts_dir, load_config
from machina.models import RunRecord, RunStatus, TaskStatus
from machina.t3_runtime import T3ThreadCancelled, T3ThreadTimeout
from machina.utils import mutate_store_metrics

POST_PLAN_STATUSES = (RunStatus.RUNNING, RunStatus.INTEGRATING, RunStatus.COMPLETED)

_SLOT_METRIC_KEYS = {
    "plan": "plan_thread_id",
    "tester": "tester_thread_id",
    "exec": "exec_thread_id",
    "review": "review_thread_id",
}
_SLOT_CONFIG_ATTRS = {
    "plan": "t3_plan_thread_id",
    "tester": "t3_tester_thread_id",
    "exec": "t3_exec_thread_id",
    "review": "t3_review_thread_id",
}


class SprintGraphState(TypedDict, total=False):
    run_id: str
    repo_path: str
    profile: str
    provider: str
    model: str
    thought_option_id: str
    thought_level: str | None
    intent: str
    title: str
    fast_mode: bool
    auto_approve: bool
    human_escalation: bool
    timeout_seconds: float | None
    poll_interval: float
    max_parallel: int
    plan_status: str
    plan_thread_id: str
    revision_feedback: str
    tester_thread_id: str
    tester_done: bool
    tester_ok: bool
    wave_index: int
    pending_task_ids: list[str]
    retry_task_ids: list[str]
    task_results: Annotated[list[dict[str, Any]], operator.add]
    merged_task_ids: Annotated[list[str], operator.add]
    escalated_task_ids: Annotated[list[str], operator.add]
    failed_task_ids: Annotated[list[str], operator.add]
    status: str
    error: str
    pr_url: str | None
    report_path: str | None


def _is_holdout_only_failure(trace: str) -> bool:
    """Return True when lint/typecheck/unit tests passed and only holdouts failed."""
    text = trace or ""
    if "=== holdout (" not in text:
        return False
    return not any(
        marker in text for marker in ("=== lint (", "=== typecheck (", "=== test (")
    )


def _extract_message_text(msg: dict[str, Any]) -> str:
    text = msg.get("text")
    if isinstance(text, str) and text.strip():
        return text.strip()
    content = msg.get("content")
    if isinstance(content, str) and content.strip():
        return content.strip()
    if isinstance(content, list):
        parts = [
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("text")
        ]
        return "\n".join(parts).strip()
    return ""


def _extract_last_assistant_text(raw: dict[str, Any] | None) -> str:
    if not isinstance(raw, dict):
        return ""
    messages = raw.get("messages")
    if not isinstance(messages, list):
        return ""
    for msg in reversed(messages):
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").strip().lower()
        if role and role != "assistant":
            continue
        extracted = _extract_message_text(msg)
        if extracted:
            return extracted
    return ""


def _normalize_review_verdict(raw_verdict: str) -> str:
    v = (raw_verdict or "").strip().lower()
    if v in ("holdout", "tester"):
        return "holdout"
    if v in ("planner", "plan"):
        return "planner"
    if v in ("fixed", "self_fixed", "resolved"):
        return "fixed"
    return "code"


def _parse_code_review_verdict(snapshot: Any) -> tuple[str, str]:
    """Parse `{"verdict": "code"|"holdout"|"planner"|"fixed", "hint": "..."}` from a snapshot."""
    raw = getattr(snapshot, "raw", None)
    text = _extract_last_assistant_text(raw)
    if not text and isinstance(raw, dict) and raw.get("verdict"):
        return (
            _normalize_review_verdict(str(raw.get("verdict") or "code")),
            str(raw.get("hint") or "").strip(),
        )
    if text:
        candidates = [text]
        for match in re.finditer(r'\{[^{}]*"verdict"[^{}]*\}', text, flags=re.DOTALL):
            candidates.insert(0, match.group(0))
        for cand in candidates:
            try:
                parsed = json.loads(cand)
            except ValueError:
                continue
            if isinstance(parsed, dict) and parsed.get("verdict"):
                return (
                    _normalize_review_verdict(str(parsed.get("verdict") or "code")),
                    str(parsed.get("hint") or "").strip(),
                )
    return ("code", "")


def _parse_plan_approval_decision(decision: Any) -> tuple[bool, str, str]:
    """Normalize a plan-approval interrupt decision into `(approved, action, feedback)`."""
    if isinstance(decision, dict):
        action = str(decision.get("action") or "").strip().lower()
        feedback = str(decision.get("feedback") or decision.get("changes") or "").strip()
        approved = bool(decision.get("approved", action != "revise"))
        return approved, action, feedback
    if isinstance(decision, bool):
        return decision, "", ""
    if isinstance(decision, str):
        low = decision.strip().lower()
        if low.startswith("revise:"):
            return False, "revise", decision.split(":", 1)[1].strip()
        return low not in ("reject", "abort", "false", "no"), "", ""
    return True, "", ""


def _append_plan_revision_turns(
    metrics: dict[str, Any] | None,
    feedback: str,
) -> dict[str, Any] | None:
    """Return updated metrics with Plan Revision divider + user turn, or None if unchanged."""
    if not feedback:
        return None
    updated = dict(metrics or {})
    turns = list(updated.get("turns") or [])
    last_turn = turns[-1] if turns and isinstance(turns[-1], dict) else None
    if (
        last_turn is not None
        and last_turn.get("role") == "user"
        and str(last_turn.get("text") or "") == feedback
    ):
        return None
    turns.append({"role": "divider", "text": "Plan Revision"})
    turns.append({"role": "user", "text": feedback})
    updated["turns"] = turns[-120:]
    return updated


async def _maybe_sleep(seconds: float) -> None:
    await asyncio.sleep(max(0.0, seconds))


@dataclass
class SprintContext:
    """Shared runtime state, locks, and unified T3 dispatch/wait primitives for sprint nodes."""

    store: Any
    engine: Any
    runtime: Any
    event_callback: Any | None = None
    beyonder_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    merge_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    tester_tasks: dict[str, Any] = field(default_factory=dict)
    metrics_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    exec_slot_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    shared_review_tids: dict[str, str] = field(default_factory=dict)
    shared_exec_tids: dict[str, str] = field(default_factory=dict)
    exec_slot_in_use: set[str] = field(default_factory=set)
    tester_prev_run_ids: dict[str, str] = field(default_factory=dict)

    async def mutate_metrics(
        self,
        run_id: str,
        mutator: Callable[[dict[str, Any]], dict[str, Any] | None],
    ) -> dict[str, Any] | None:
        async with self.metrics_lock:
            engine_mutate = getattr(self.engine, "_mutate_metrics", None)
            if callable(engine_mutate):
                with contextlib.suppress(ValueError):
                    return await engine_mutate(run_id, mutator)
                return None
            return await mutate_store_metrics(self.store, run_id, mutator)

    async def emit_event(
        self,
        run_id: str,
        event_type: str,
        payload: dict[str, Any],
        *,
        task_id: str | None = None,
    ) -> None:
        await self.store.append_event(run_id, event_type, payload, task_id=task_id)
        if self.event_callback is not None:
            with contextlib.suppress(Exception):
                self.event_callback(event_type, payload, task_id)

    async def load_run_or_fail(
        self,
        state: SprintGraphState,
    ) -> tuple[RunRecord | None, SprintGraphState | None]:
        """Load the run referenced by `state` or return a standard failed graph update."""
        run_id = state["run_id"]
        run = await self.store.get_run(run_id)
        if run is None:
            return None, {"status": "failed", "error": f"Run not found: {run_id}"}
        return run, None

    async def is_aborted(self, run_id: str) -> bool:
        run = await self.store.get_run(run_id)
        checker = getattr(self.engine, "_is_run_aborted", None)
        if callable(checker):
            return bool(checker(run))
        return bool(run is not None and getattr(run, "is_aborted", False))

    async def set_worker(self, run_id: str, worker_key: str, **fields: Any) -> dict[str, Any]:
        result_holder: dict[str, Any] = {}

        def _apply(metrics: dict[str, Any]) -> None:
            workers = dict(metrics.get("orchestrator_workers") or {})
            current = dict(workers.get(worker_key) or {})
            current.update(fields)
            workers[worker_key] = current
            metrics["orchestrator_workers"] = workers
            metrics["orchestrator_mode"] = "t3_langgraph"
            result_holder.update(current)

        await self.mutate_metrics(run_id, _apply)
        return result_holder

    async def set_metric(self, run_id: str, key: str, value: Any) -> None:
        def _apply(metrics: dict[str, Any]) -> None:
            metrics[key] = value
            metrics["orchestrator_mode"] = "t3_langgraph"

        await self.mutate_metrics(run_id, _apply)

    async def update_task_status(self, run_id: str, task_id: str, message: str) -> None:
        async with self.metrics_lock:
            await self.engine.update_task_status(run_id, task_id, message)

    async def append_agent_status(
        self,
        run_id: str,
        message: str,
        *,
        agent: str,
        task_id: str | None = None,
    ) -> None:
        with contextlib.suppress(Exception):
            async with self.metrics_lock:
                await self.engine.record_run_output(
                    run_id,
                    message,
                    role="status",
                    task_id=task_id,
                    agent=agent,
                )

    async def append_beyonder_status(
        self,
        run_id: str,
        message: str,
        *,
        task_id: str | None = None,
    ) -> None:
        await self.append_agent_status(run_id, message, agent="beyonder", task_id=task_id)

    async def mark_task_failed(
        self,
        run_id: str,
        task_id: str,
        *,
        reason: str,
        event_type: str = "orchestrator_task_failed",
        extra: dict[str, Any] | None = None,
    ) -> None:
        await self.store.update_task(
            run_id,
            task_id,
            status=TaskStatus.FAILED,
            status_message=reason[:240],
        )
        await self.emit_event(
            run_id,
            event_type,
            {"task_id": task_id, "reason": reason[:500], **(extra or {})},
            task_id=task_id,
        )

    async def resolve_saved_slot(self, repo_path: Path, run_id: str, slot: str) -> str:
        """Return the saved T3 thread ID for `slot` (`plan`, `tester`, `exec`, `review`)."""
        metric_key = _SLOT_METRIC_KEYS.get(slot, "")
        cfg_attr = _SLOT_CONFIG_ATTRS.get(slot, "")
        if metric_key:
            latest = await self.store.get_run(run_id)
            if latest is not None:
                val = str((latest.baseline_metrics or {}).get(metric_key) or "").strip()
                if val:
                    return val
        if cfg_attr:
            with contextlib.suppress(Exception):
                cfg_defaults = load_config(repo_path).defaults
                val = str(getattr(cfg_defaults, cfg_attr, None) or "").strip()
                if val:
                    return val
        return ""

    async def get_beyonder_tid(self, repo_path: Path, run_id: str) -> str:
        tid = self.shared_review_tids.get(run_id, "").strip()
        if tid:
            return tid
        tid = await self.resolve_saved_slot(repo_path, run_id, "review")
        if tid:
            self.shared_review_tids[run_id] = tid
        return tid

    async def remember_beyonder_tid(self, run_id: str, tid: str) -> None:
        clean = str(tid or "").strip()
        if not clean:
            return
        self.shared_review_tids[run_id] = clean
        await self.set_metric(run_id, "review_thread_id", clean)

    async def lease_exec_slot(self, repo_path: Path, run_id: str) -> tuple[str, bool]:
        async with self.exec_slot_lock:
            if run_id in self.exec_slot_in_use:
                return "", False
            saved_exec = self.shared_exec_tids.get(run_id, "").strip()
            if not saved_exec:
                with contextlib.suppress(Exception):
                    saved_exec = str(
                        getattr(load_config(repo_path).defaults, "t3_exec_thread_id", None) or ""
                    ).strip()
                if saved_exec:
                    self.shared_exec_tids[run_id] = saved_exec
            if not saved_exec:
                return "", False
            self.exec_slot_in_use.add(run_id)
            return saved_exec, True

    async def release_exec_slot(self, run_id: str, owned: bool) -> None:
        if not owned:
            return
        async with self.exec_slot_lock:
            self.exec_slot_in_use.discard(run_id)

    async def read_holdout_files(self, repo_path: Path, run_id: str) -> dict[str, str]:
        h_dir = holdouts_dir(repo_path, run_id)
        if not h_dir.exists():
            return {}
        files: dict[str, str] = {}
        for path in sorted(h_dir.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            rel = path.relative_to(h_dir).as_posix()
            with contextlib.suppress(OSError):
                files[rel] = path.read_text(encoding="utf-8", errors="replace")
        return files

    def _holdouts_poll_decision(self, run: RunRecord | None, task_id: str) -> bool | None:
        """Return True when ready, False when aborted/failed, or None to keep polling."""
        if run is None or getattr(run, "is_aborted", False) or getattr(run, "status", None) == RunStatus.ABORTED:
            return False
        metrics = dict(run.baseline_metrics or {})
        ready = {str(t) for t in (metrics.get("holdouts_ready_tasks") or []) if str(t)}
        if task_id in ready or str(metrics.get("holdouts_status") or "").strip().lower() == "ready":
            return True
        if bool(metrics.get("orchestrator_tester_done")) and not bool(metrics.get("orchestrator_tester_ok")):
            return False
        return None

    async def wait_for_holdouts_ready(
        self,
        run_id: str,
        task_id: str,
        *,
        timeout_seconds: float | None,
        poll_interval: float,
    ) -> bool:
        deadline = (
            asyncio.get_running_loop().time() + max(0.2, float(timeout_seconds))
            if timeout_seconds is not None and float(timeout_seconds) > 0
            else None
        )
        while True:
            decision = self._holdouts_poll_decision(await self.store.get_run(run_id), task_id)
            if decision is not None:
                return decision
            if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                return False
            await _maybe_sleep(poll_interval)

    async def _capture_previous_run_id(self, existing_thread_id: str | None) -> str:
        if not existing_thread_id:
            return ""
        with contextlib.suppress(Exception):
            prev = await self.runtime.snapshot(existing_thread_id)
            return str(getattr(prev, "latest_run_id", "") or "")
        return ""

    async def _record_worker_running(
        self,
        run_id: str,
        worker_key: str,
        worker_role: str,
        thread_id: str,
        *,
        task_id: str | None,
        provider: str,
        model: str,
    ) -> None:
        fields: dict[str, Any] = {"role": worker_role, "thread_id": thread_id, "status": "running"}
        if task_id is not None:
            fields["task_id"] = task_id
        if provider:
            fields["provider"] = provider
        if model:
            fields["model"] = model
        await self.set_worker(run_id, worker_key, **fields)

    async def _wait_for_worker(
        self,
        *,
        run_id: str,
        worker_key: str,
        thread_id: str,
        timeout_seconds: float | None,
        poll_interval: float,
        abort_reason: str,
        previous_run_id: str,
    ) -> Any:
        try:
            snapshot = await self.runtime.wait(
                thread_id,
                timeout_seconds=timeout_seconds,
                poll_interval=poll_interval,
                abort_check=lambda: self.is_aborted(run_id),
                reason=abort_reason,
                previous_run_id=previous_run_id,
            )
        except T3ThreadCancelled:
            await self.set_worker(run_id, worker_key, status="cancelled")
            raise
        except T3ThreadTimeout:
            await self.set_worker(run_id, worker_key, status="timeout")
            raise
        await self.set_worker(run_id, worker_key, status=snapshot.status)
        return snapshot

    async def dispatch_and_wait(
        self,
        *,
        run_id: str,
        repo_path: Path,
        title: str,
        prompt_text: str,
        worker_key: str,
        worker_role: str,
        task_id: str | None = None,
        existing_thread_id: str | None = None,
        provider: str = "",
        model: str = "",
        thought_option_id: str = "thought_level",
        thought_level: str | None = None,
        timeout_seconds: float | None = None,
        poll_interval: float = 0.5,
        abort_reason: str = "Machina run aborted",
        on_thread_id: Callable[[str], Awaitable[None]] | None = None,
    ) -> tuple[str, Any]:
        """Dispatch a T3 worker thread, track lifecycle metrics, and wait for settlement."""
        previous_run_id = await self._capture_previous_run_id(existing_thread_id)
        dispatch = await self.runtime.dispatch(
            repo_path=repo_path,
            title=title,
            prompt_text=prompt_text,
            existing_thread_id=existing_thread_id or None,
            provider=provider,
            model=model,
            thought_option_id=thought_option_id,
            thought_level=thought_level,
        )
        thread_id = str(getattr(dispatch, "thread_id", "") or existing_thread_id or "")
        if not thread_id:
            raise RuntimeError(f"{worker_role} dispatch returned no thread id.")

        await self._record_worker_running(
            run_id,
            worker_key,
            worker_role,
            thread_id,
            task_id=task_id,
            provider=provider,
            model=model,
        )
        if on_thread_id is not None:
            await on_thread_id(thread_id)

        snapshot = await self._wait_for_worker(
            run_id=run_id,
            worker_key=worker_key,
            thread_id=thread_id,
            timeout_seconds=timeout_seconds,
            poll_interval=poll_interval,
            abort_reason=abort_reason,
            previous_run_id=previous_run_id,
        )
        return thread_id, snapshot
