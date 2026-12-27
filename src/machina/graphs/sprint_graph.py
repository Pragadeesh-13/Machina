"""LangGraph sprint orchestration driven by T3 Code worker threads.

Unlike the interactive `run_graph`/`task_graph` pair (which pauses at `interrupt()`
and waits for an external T3 Code agent to call MCP tools), this graph owns the
control loop itself:

- Plan / Tester / Exec agents are T3 Code threads launched deterministically in code.
- Each T3 worker is tracked with its thread id, lifecycle status, and retry count.
- Waves fan out with LangGraph `Send` (bounded by the graph's run config), and each
  `run_task` branch performs claim -> T3 implementation -> Docker DoD gate -> bounded
  retries -> merge without relying on an LLM to remember orchestration steps.
- Aborts/timeouts interrupt active T3 threads and propagate as failed/cancelled state.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import operator
import re
import subprocess
from pathlib import Path
from typing import Annotated, Any, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from machina.config import (
    holdouts_dir,
    load_config,
    run_dir,
    worktrees_dir,
)
from machina.db.store import MachinaStore
from machina.demos import record_run_demos
from machina.engine import MachinaEngine
from machina.gates.dag import is_dag_complete
from machina.gates.dod import evaluate_dod
from machina.gates.slop import analyze_worktree_slop
from machina.models import (
    GateType,
    RunProfile,
    RunRecord,
    RunStatus,
    TaskStatus,
    get_run_mode_policy,
)
from machina.reports import build_pr_title, open_github_pr, write_report
from machina.sandbox.docker_runner import DockerRunner
from machina.sandbox.worktree import MergeConflictError, WorktreeManager
from machina.t3_runtime import (
    T3ThreadCancelled,
    T3ThreadRuntime,
    T3ThreadTimeout,
)
from machina.workers.t3_prompts import (
    build_beyonder_fast_split_prompt,
    build_code_review_prompt,
    build_merge_conflict_prompt,
    build_plan_prompt,
    build_plan_revision_prompt,
    build_slop_cleanup_prompt,
    build_slop_reviewer_prompt,
    build_task_prompt,
    build_tester_prompt,
    build_tester_repair_prompt,
)


def _is_holdout_only_failure(trace: str) -> bool:
    """Return True when lint/typecheck/unit tests passed and only holdouts failed."""
    text = trace or ""
    if "=== holdout (" not in text:
        return False
    return not any(
        marker in text for marker in ("=== lint (", "=== typecheck (", "=== test (")
    )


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
            joined = "\n".join(parts).strip()
            if joined:
                return joined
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
    """Parse `{\"verdict\": \"code\"|\"holdout\"|\"planner\", \"hint\": \"...\"}` from a Code Review snapshot."""
    raw = getattr(snapshot, "raw", None)
    text = _extract_last_assistant_text(raw)
    if not text and isinstance(raw, dict) and raw.get("verdict"):
        verdict = _normalize_review_verdict(str(raw.get("verdict") or "code"))
        return (verdict, str(raw.get("hint") or "").strip())
    if text:
        candidates = [text]
        for match in re.finditer(r"\{[^{}]*\"verdict\"[^{}]*\}", text, flags=re.DOTALL):
            candidates.insert(0, match.group(0))
        for cand in candidates:
            try:
                parsed = json.loads(cand)
            except ValueError:
                continue
            if isinstance(parsed, dict) and parsed.get("verdict"):
                verdict = _normalize_review_verdict(str(parsed.get("verdict") or "code"))
                hint = str(parsed.get("hint") or "").strip()
                return (verdict, hint)
    return ("code", "")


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


def sprint_thread_id(run_id: str, iteration: int = 1) -> str:
    return f"sprint:{run_id}:r{iteration}" if iteration > 1 else f"sprint:{run_id}"


async def _maybe_sleep(seconds: float) -> None:
    await asyncio.sleep(max(0.0, seconds))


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


def build_sprint_graph(
    store: MachinaStore,
    checkpointer: BaseCheckpointSaver[Any],
    *,
    runtime: T3ThreadRuntime | Any | None = None,
    docker_runner: DockerRunner | None = None,
    event_callback: Any | None = None,
) -> Any:
    """Compile the deterministic T3-driven LangGraph sprint graph."""
    rt = runtime or T3ThreadRuntime()
    engine = MachinaEngine(store, checkpointer=checkpointer, docker_runner=docker_runner)
    merge_gate_lock = asyncio.Lock()
    metrics_lock = asyncio.Lock()
    beyonder_lock = asyncio.Lock()
    exec_slot_lock = asyncio.Lock()
    shared_review_tids: dict[str, str] = {}
    shared_exec_tids: dict[str, str] = {}
    exec_slot_in_use: set[str] = set()
    tester_prev_run_ids: dict[str, str] = {}

    async def _resolve_saved_slot(repo_path: Path, run_id: str, slot: str) -> str:
        """Return the saved T3 thread ID for `slot` (`plan`, `tester`, `exec`, `review`)."""
        metric_key = {
            "plan": "plan_thread_id",
            "tester": "tester_thread_id",
            "exec": "exec_thread_id",
            "review": "review_thread_id",
        }.get(slot, "")
        cfg_attr = {
            "plan": "t3_plan_thread_id",
            "tester": "t3_tester_thread_id",
            "exec": "t3_exec_thread_id",
            "review": "t3_review_thread_id",
        }.get(slot, "")
        if metric_key:
            latest = await store.get_run(run_id)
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

    async def _get_beyonder_tid(repo_path: Path, run_id: str) -> str:
        tid = shared_review_tids.get(run_id, "").strip()
        if tid:
            return tid
        tid = await _resolve_saved_slot(repo_path, run_id, "review")
        if tid:
            shared_review_tids[run_id] = tid
        return tid

    async def _remember_beyonder_tid(run_id: str, tid: str) -> None:
        clean = str(tid or "").strip()
        if not clean:
            return
        shared_review_tids[run_id] = clean
        await _set_metric(run_id, "review_thread_id", clean)

    async def _event(
        run_id: str,
        event_type: str,
        payload: dict[str, Any],
        *,
        task_id: str | None = None,
    ) -> None:
        await store.append_event(run_id, event_type, payload, task_id=task_id)
        if event_callback is not None:
            # Progress UI must never break orchestration.
            with contextlib.suppress(Exception):
                event_callback(event_type, payload, task_id)

    async def _is_aborted(run_id: str) -> bool:
        run = await store.get_run(run_id)
        return engine._is_run_aborted(run)

    async def _set_worker(
        run_id: str,
        worker_key: str,
        **fields: Any,
    ) -> dict[str, Any]:
        result_holder: dict[str, Any] = {}

        def _apply(metrics: dict[str, Any]) -> None:
            workers = dict(metrics.get("orchestrator_workers") or {})
            current = dict(workers.get(worker_key) or {})
            current.update(fields)
            workers[worker_key] = current
            metrics["orchestrator_workers"] = workers
            metrics["orchestrator_mode"] = "t3_langgraph"
            result_holder.update(current)

        async with metrics_lock:
            with contextlib.suppress(ValueError):
                await engine._mutate_metrics(run_id, _apply)
            return result_holder

    async def _set_metric(run_id: str, key: str, value: Any) -> None:
        def _apply(metrics: dict[str, Any]) -> None:
            metrics[key] = value
            metrics["orchestrator_mode"] = "t3_langgraph"

        async with metrics_lock:
            with contextlib.suppress(ValueError):
                await engine._mutate_metrics(run_id, _apply)

    async def _update_task_status(run_id: str, task_id: str, message: str) -> None:
        async with metrics_lock:
            await engine.update_task_status(run_id, task_id, message)

    async def _append_beyonder_status(
        run_id: str, message: str, *, task_id: str | None = None
    ) -> None:
        with contextlib.suppress(Exception):
            async with metrics_lock:
                await engine.record_run_output(
                    run_id,
                    message,
                    role="status",
                    task_id=task_id,
                    agent="beyonder",
                )

    async def _mark_task_failed(
        run_id: str,
        task_id: str,
        *,
        reason: str,
        event_type: str = "orchestrator_task_failed",
        extra: dict[str, Any] | None = None,
    ) -> None:
        await store.update_task(
            run_id,
            task_id,
            status=TaskStatus.FAILED,
            status_message=reason[:240],
        )
        await _event(
            run_id,
            event_type,
            {"task_id": task_id, "reason": reason[:500], **(extra or {})},
            task_id=task_id,
        )

    async def _read_holdout_files(repo_path: Path, run_id: str) -> dict[str, str]:
        h_dir = holdouts_dir(repo_path, run_id)
        if not h_dir.exists():
            return {}
        files: dict[str, str] = {}
        for path in sorted(h_dir.rglob("*")):
            if not path.is_file():
                continue
            if any(part == "__pycache__" for part in path.parts):
                continue
            rel = path.relative_to(h_dir).as_posix()
            try:
                files[rel] = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
        return files

    async def _wait_for_holdouts_ready(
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
            run = await store.get_run(run_id)
            if engine._is_run_aborted(run):
                return False
            metrics = dict((run.baseline_metrics or {}) if run else {})
            ready = {str(t) for t in (metrics.get("holdouts_ready_tasks") or []) if str(t)}
            holdout_status = str(metrics.get("holdouts_status") or "").strip().lower()
            if task_id in ready or holdout_status == "ready":
                return True
            if (
                task_id not in ready
                and bool(metrics.get("orchestrator_tester_done"))
                and not bool(metrics.get("orchestrator_tester_ok"))
            ):
                # Tester finished without usable holdouts for this task.
                return False
            if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                return False
            await _maybe_sleep(poll_interval)

    # ------------------------------------------------------------------
    # Nodes
    # ------------------------------------------------------------------

    async def prepare_plan_node(state: SprintGraphState) -> SprintGraphState:
        run_id = state["run_id"]
        repo_path = Path(state["repo_path"]).resolve()
        from machina.repo_setup import ensure_repo_config

        await asyncio.to_thread(ensure_repo_config, repo_path)
        config = load_config(repo_path)

        run = await store.get_run(run_id)
        if run is None:
            intent = str(state.get("intent") or "").strip()
            if not intent:
                return {
                    "status": "failed",
                    "error": f"Run {run_id} does not exist and no intent was provided.",
                }
            profile = RunProfile(state.get("profile") or RunProfile.FEATURE.value)
            wm = WorktreeManager(repo_path)
            base_commit = await asyncio.to_thread(wm.resolve_base_commit, config.defaults.base_branch)
            title = str(state.get("title") or "").strip()
            if not title:
                first_line = next(
                    (ln.strip().lstrip("#").strip() for ln in intent.splitlines() if ln.strip()),
                    "",
                )
                title = (first_line or run_id)[:60]
            await store.create_run(
                RunRecord(
                    id=run_id,
                    title=title,
                    repo_path=str(repo_path),
                    profile=profile,
                    base_commit=base_commit,
                    integration_branch="pending",
                    status=RunStatus.PLANNING,
                    baseline_metrics={
                        "turns": [{"role": "user", "text": intent}],
                        "orchestrator_mode": "t3_langgraph",
                        "orchestrator_state": "planning",
                    },
                )
            )
            await _event(
                run_id,
                "orchestrator_run_created",
                {"profile": profile.value, "intent_preview": intent[:200]},
            )
            run = await store.get_run(run_id)
        assert run is not None
        if engine._is_run_aborted(run):
            return {"status": "aborted"}

        tasks = await store.list_tasks(run_id)
        intent_text = str(state.get("intent") or "").strip()
        policy = get_run_mode_policy(run, fast_mode=bool(state.get("fast_mode")))
        if policy.require_approval and (
            run.status
            in (
                RunStatus.AWAITING_APPROVAL,
                RunStatus.RUNNING,
                RunStatus.INTEGRATING,
                RunStatus.COMPLETED,
            )
            or (tasks and not intent_text)
        ):
            return {
                "repo_path": str(repo_path),
                "profile": run.profile.value,
                "plan_status": run.status.value,
            }
        if not policy.require_approval and tasks and not intent_text:
            return {
                "repo_path": str(repo_path),
                "profile": run.profile.value,
                "plan_status": run.status.value,
            }

        intent = intent_text
        if not intent:
            return {
                "status": "failed",
                "error": (
                    f"Run {run_id} is still in planning with no tasks; pass an intent "
                    "or submit a plan before orchestrating."
                ),
            }

        run_metrics = dict(run.baseline_metrics or {})
        title_prefix = (
            f"[beyonder:fast-split] {(run.title or run_id)[:30]}"
            if policy.is_fast
            else f"[plan:{run.profile.value}] {(run.title or run_id)[:38]}"
        )
        iteration = run.iteration
        is_revision = str(state.get("plan_status") or "") == "revise"
        revision_feedback = str(state.get("revision_feedback") or "").strip()
        existing_branch = (
            run.integration_branch
            if run.integration_branch and run.integration_branch not in ("pending", "fast")
            else ""
        )
        if policy.is_fast:
            existing_plan_tid = await _get_beyonder_tid(repo_path, run_id)
        else:
            existing_plan_tid = str(
                state.get("plan_thread_id") or run_metrics.get("plan_thread_id") or ""
            ).strip()
            if not existing_plan_tid:
                existing_plan_tid = await _resolve_saved_slot(repo_path, run_id, "plan")
        prev_plan_run_id = ""
        if existing_plan_tid:
            with contextlib.suppress(Exception):
                prev_ps = await rt.snapshot(existing_plan_tid)
                prev_plan_run_id = str(getattr(prev_ps, "latest_run_id", "") or "")
        if policy.is_fast:
            prompt = build_beyonder_fast_split_prompt(
                run_id=run_id,
                repo_path=str(repo_path),
                profile=run.profile.value,
                intent=intent,
                title=run.title,
                iteration=iteration,
                existing_branch=existing_branch,
            )
        elif is_revision and existing_plan_tid and revision_feedback:
            prompt = build_plan_revision_prompt(
                run_id=run_id,
                repo_path=str(repo_path),
                profile=run.profile.value,
                feedback=revision_feedback,
            )
        else:
            prompt = build_plan_prompt(
                run_id=run_id,
                repo_path=str(repo_path),
                profile=run.profile.value,
                intent=intent,
                title=run.title,
                iteration=iteration,
                existing_branch=existing_branch,
            )
        try:
            dispatch = await rt.dispatch(
                repo_path=repo_path,
                title=title_prefix,
                prompt_text=prompt,
                existing_thread_id=existing_plan_tid or None,
                provider=str(state.get("provider") or ""),
                model=str(state.get("model") or ""),
                thought_option_id=str(state.get("thought_option_id") or "thought_level"),
                thought_level=state.get("thought_level"),
            )
        except Exception as exc:  # noqa: BLE001
            await _event(run_id, "orchestrator_plan_dispatch_failed", {"error": str(exc)})
            return {"status": "failed", "error": f"Planner dispatch failed: {exc}"}

        plan_thread_id = str(dispatch.thread_id or existing_plan_tid or "")
        if not plan_thread_id:
            return {"status": "failed", "error": "Planner dispatch returned no thread id."}
        await _set_metric(run_id, "plan_thread_id", plan_thread_id)
        if policy.is_fast:
            await _remember_beyonder_tid(run_id, plan_thread_id)
        await _set_metric(run_id, "orchestrator_state", policy.lead_orchestrator_state)
        await _set_worker(
            run_id,
            policy.lead_worker_key,
            role=policy.lead_agent,
            thread_id=plan_thread_id,
            status="running",
            provider=str(state.get("provider") or ""),
            model=str(state.get("model") or ""),
        )
        if policy.is_fast:
            await _event(
                run_id,
                "orchestrator_code_review_dispatched",
                {"thread_id": plan_thread_id, "role": "beyonder_fast_split"},
            )
            await _append_beyonder_status(
                run_id,
                "Reading the repo and splitting this into parallel tasks…",
            )
        await _event(
            run_id,
            "orchestrator_plan_dispatched",
            {"thread_id": plan_thread_id, "provider": state.get("provider", ""), "model": state.get("model", "")},
        )

        raw_timeout = state.get("timeout_seconds")
        timeout = float(raw_timeout) if raw_timeout is not None else None
        poll_interval = float(state.get("poll_interval") or 0.5)
        try:
            snapshot = await rt.wait(
                plan_thread_id,
                timeout_seconds=timeout,
                poll_interval=poll_interval,
                abort_check=lambda: _is_aborted(run_id),
                reason="Machina run aborted during planning",
                previous_run_id=prev_plan_run_id,
            )
        except T3ThreadCancelled as exc:
            await _set_worker(run_id, "planner", status="cancelled")
            await _event(run_id, "orchestrator_plan_cancelled", {"thread_id": plan_thread_id})
            return {"status": "aborted", "error": str(exc)}
        except T3ThreadTimeout as exc:
            await _set_worker(run_id, "planner", status="timeout")
            await _event(run_id, "orchestrator_plan_timeout", {"thread_id": plan_thread_id, "error": str(exc)})
            return {"status": "failed", "error": str(exc)}

        await _set_worker(run_id, policy.lead_worker_key, status=snapshot.status)

        refreshed = await store.get_run(run_id)
        tasks = await store.list_tasks(run_id)
        planned = bool(tasks) and refreshed is not None and refreshed.status in (
            RunStatus.AWAITING_APPROVAL,
            RunStatus.RUNNING,
            RunStatus.INTEGRATING,
            RunStatus.COMPLETED,
        )
        if not planned:
            detail = snapshot.error or (
                f"planner thread finished with status={snapshot.status} "
                "without submitting a plan via machina_submit_plan"
            )
            await _event(
                run_id,
                "orchestrator_plan_failed",
                {"thread_id": plan_thread_id, "status": snapshot.status, "detail": detail},
            )
            return {"status": "failed", "error": detail, "plan_thread_id": plan_thread_id}
        await _event(
            run_id,
            "orchestrator_plan_completed",
            {"thread_id": plan_thread_id, "task_ids": [t.id for t in tasks]},
        )
        if policy.is_fast:
            t_labels = ", ".join(t.id for t in tasks)
            await _append_beyonder_status(
                run_id,
                f"Split into {len(tasks)} task(s) ({t_labels}) — handing off to Tester & Exec.",
            )
        return {
            "plan_thread_id": plan_thread_id,
            "plan_status": refreshed.status.value if refreshed else "awaiting_approval",
        }

    async def approve_plan_node(state: SprintGraphState) -> SprintGraphState:
        if state.get("status") in ("failed", "aborted"):
            return {}
        run_id = state["run_id"]
        run = await store.get_run(run_id)
        if run is None:
            return {"status": "failed", "error": f"Run not found: {run_id}"}
        if run.status in (RunStatus.RUNNING, RunStatus.INTEGRATING, RunStatus.COMPLETED):
            return {}
        if engine._is_run_aborted(run):
            return {"status": "aborted"}

        tasks = await store.list_tasks(run_id)
        if not tasks:
            return {"status": "failed", "error": "Cannot execute a run with no tasks."}

        policy = get_run_mode_policy(run, fast_mode=bool(state.get("fast_mode")))
        user_approved = (
            bool((run.baseline_metrics or {}).get("user_approved")) or not policy.require_approval
        )
        if not bool(state.get("auto_approve", False)) and not user_approved:
            decision = interrupt(
                {
                    "type": "await_plan_approval",
                    "run_id": run_id,
                    "status": run.status.value,
                    "tasks": [{"id": t.id, "title": t.title} for t in tasks],
                }
            )
            approved, action, feedback = _parse_plan_approval_decision(decision)
            if not approved and (action == "revise" or feedback):
                updated_metrics = _append_plan_revision_turns(run.baseline_metrics, feedback)
                if updated_metrics is not None:
                    await store.update_run_metrics(run_id, updated_metrics)
                base_intent = str(state.get("intent") or "").strip()
                revised_intent = (
                    f"{base_intent}\n\nRequested plan changes:\n{feedback}"
                    if base_intent and feedback
                    else (feedback or base_intent)
                )
                await store.update_run_status(run_id, RunStatus.PLANNING)
                await _event(
                    run_id,
                    "orchestrator_plan_revision_requested",
                    {"feedback": feedback[:500]},
                )
                return {
                    "intent": revised_intent,
                    "plan_status": "revise",
                    "revision_feedback": feedback,
                }
            if not approved:
                await store.update_run_status(run_id, RunStatus.ABORTED)
                await _event(run_id, "orchestrator_plan_rejected", {})
                return {"status": "aborted"}

        if run.is_pre_execution:
            result = await engine.approve_run(run_id, approved=True)
            await _event(
                run_id,
                "orchestrator_plan_approved",
                {"ready_tasks": result.get("ready_tasks", []), "status": result.get("status")},
            )
        return {"plan_status": "approved"}

    async def start_sprint_node(state: SprintGraphState) -> SprintGraphState:
        if state.get("status") in ("failed", "aborted"):
            return {}
        run_id = state["run_id"]
        run = await store.get_run(run_id)
        if run is None:
            return {"status": "failed", "error": f"Run not found: {run_id}"}
        if engine._is_run_aborted(run):
            return {"status": "aborted"}
        if run.status == RunStatus.COMPLETED:
            return {"status": "completed"}

        tasks = await store.list_tasks(run_id)
        metrics = dict(run.baseline_metrics or {})
        ready_set = {str(t) for t in (metrics.get("holdouts_ready_tasks") or []) if str(t)}
        all_ids = {t.id for t in tasks}
        holdouts_ready = bool(
            tasks
            and (
                str(metrics.get("holdouts_status") or "").strip().lower() == "ready"
                or all_ids.issubset(ready_set)
            )
        )
        if holdouts_ready:
            await _set_metric(run_id, "orchestrator_tester_done", True)
            await _set_metric(run_id, "orchestrator_tester_ok", True)
            return {"tester_done": True, "tester_ok": True, "tester_thread_id": ""}

        repo_path = Path(state.get("repo_path") or run.repo_path).resolve()
        contract_file = run_dir(repo_path, run_id) / "contract.md"
        contract = contract_file.read_text(encoding="utf-8") if contract_file.exists() else ""
        stories = await store.list_stories(run_id)
        story_lines = [
            f"{story.id}: {story.title} — {story.story_text}"
            for story in stories
        ]
        ac_lines = [
            f"{ac.id}: Given {ac.given}, When {ac.when}, Then {ac.then}"
            for story in stories
            for ac in story.acceptance_criteria
        ]
        task_dicts = [
            {
                "id": t.id,
                "title": t.title,
                "allowed_files": t.allowed_files,
                "depends_on": t.depends_on,
            }
            for t in tasks
        ]
        prompt = build_tester_prompt(
            run_id=run_id,
            repo_path=str(repo_path),
            holdouts_dir=str(holdouts_dir(repo_path, run_id)),
            tasks=task_dicts,
            contract=contract,
            stories=story_lines,
            acceptance_criteria=ac_lines,
        )
        existing_tester_tid = (
            str(state.get("tester_thread_id") or "").strip()
            or await _resolve_saved_slot(repo_path, run_id, "tester")
        )
        prev_tester_run_id = ""
        if existing_tester_tid:
            with contextlib.suppress(Exception):
                prev_ts = await rt.snapshot(existing_tester_tid)
                prev_tester_run_id = str(getattr(prev_ts, "latest_run_id", "") or "")
        try:
            dispatch = await rt.dispatch(
                repo_path=repo_path,
                title=f"[tester] {(run.title or run_id)[:44]}",
                prompt_text=prompt,
                existing_thread_id=existing_tester_tid or None,
                provider=str(state.get("provider") or ""),
                model=str(state.get("model") or ""),
                thought_option_id=str(state.get("thought_option_id") or "thought_level"),
                thought_level=state.get("thought_level"),
            )
            tester_tid = str(dispatch.thread_id or existing_tester_tid or "")
        except Exception as exc:  # noqa: BLE001
            await _event(run_id, "orchestrator_tester_dispatch_failed", {"error": str(exc)})
            await _set_metric(run_id, "orchestrator_tester_done", True)
            await _set_metric(run_id, "orchestrator_tester_ok", False)
            return {"tester_done": True, "tester_ok": False, "tester_thread_id": ""}

        if not tester_tid:
            await _set_metric(run_id, "orchestrator_tester_done", True)
            await _set_metric(run_id, "orchestrator_tester_ok", False)
            return {"tester_done": True, "tester_ok": False, "tester_thread_id": ""}

        await _set_metric(run_id, "tester_thread_id", tester_tid)
        tester_prev_run_ids[run_id] = prev_tester_run_id
        await _set_worker(
            run_id,
            "tester",
            role="tester",
            thread_id=tester_tid,
            status="running",
            provider=str(state.get("provider") or ""),
            model=str(state.get("model") or ""),
        )
        await _event(
            run_id,
            "orchestrator_tester_dispatched",
            {"thread_id": tester_tid, "task_ids": sorted(all_ids)},
        )
        try:
            task_list_lbl = ", ".join(sorted(all_ids)) if all_ids else "sprint tasks"
            async with metrics_lock:
                await engine.record_run_output(
                    run_id,
                    f"Writing hidden acceptance holdout tests for {task_list_lbl}…",
                    role="status",
                    agent="tester",
                )
        except Exception:  # noqa: BLE001, S110
            pass
        return {
            "tester_thread_id": tester_tid,
            "tester_done": False,
            "tester_ok": False,
        }

    async def finish_tester_node(state: SprintGraphState) -> SprintGraphState:
        run_id = state["run_id"]
        tester_tid = str(state.get("tester_thread_id") or "")
        if not tester_tid:
            return {}
        raw_timeout = state.get("timeout_seconds")
        timeout = float(raw_timeout) if raw_timeout is not None else None
        poll_interval = float(state.get("poll_interval") or 0.5)
        try:
            snapshot = await rt.wait(
                tester_tid,
                timeout_seconds=timeout,
                poll_interval=poll_interval,
                abort_check=lambda: _is_aborted(run_id),
                reason="Machina run aborted during holdout authoring",
                previous_run_id=tester_prev_run_ids.pop(run_id, ""),
            )
        except T3ThreadCancelled as exc:
            await _set_worker(run_id, "tester", status="cancelled")
            await _set_metric(run_id, "orchestrator_tester_done", True)
            await _set_metric(run_id, "orchestrator_tester_ok", False)
            await _event(run_id, "orchestrator_tester_cancelled", {"thread_id": tester_tid})
            try:
                async with metrics_lock:
                    await engine.record_run_output(
                        run_id,
                        "Holdout authoring cancelled.",
                        role="status",
                        agent="tester",
                    )
            except Exception:  # noqa: BLE001, S110
                pass
            return {"tester_done": True, "tester_ok": False, "error": str(exc)}
        except T3ThreadTimeout as exc:
            await _set_worker(run_id, "tester", status="timeout")
            await _set_metric(run_id, "orchestrator_tester_done", True)
            await _set_metric(run_id, "orchestrator_tester_ok", False)
            await _event(
                run_id,
                "orchestrator_tester_timeout",
                {"thread_id": tester_tid, "error": str(exc)},
            )
            try:
                async with metrics_lock:
                    await engine.record_run_output(
                        run_id,
                        "✗ Holdout authoring timed out.",
                        role="status",
                        agent="tester",
                    )
            except Exception:  # noqa: BLE001, S110
                pass
            return {"tester_done": True, "tester_ok": False, "error": str(exc)}

        await _set_worker(run_id, "tester", status=snapshot.status)
        run = await store.get_run(run_id)
        if run is None:
            return {"tester_done": True, "tester_ok": False}
        repo_path = Path(state.get("repo_path") or run.repo_path).resolve()
        files = await _read_holdout_files(repo_path, run_id)
        submitted_tasks: list[str] = []

        if snapshot.is_success and files:
            tasks = await store.list_tasks(run_id)
            metrics = dict(run.baseline_metrics or {})
            ready_set = {str(t) for t in (metrics.get("holdouts_ready_tasks") or []) if str(t)}
            for task in tasks:
                if task.id in ready_set:
                    continue
                matched = {
                    name: content
                    for name, content in files.items()
                    if task.id.lower() in name.lower()
                }
                if not matched:
                    matched = dict(files)
                try:
                    async with metrics_lock:
                        res = await engine.submit_holdouts(run_id, matched, task_id=task.id)
                    if task.id in (res.get("ready_tasks") or []):
                        submitted_tasks.append(task.id)
                except Exception as exc:  # noqa: BLE001
                    await _event(
                        run_id,
                        "orchestrator_holdouts_submit_failed",
                        {"task_id": task.id, "error": str(exc)},
                        task_id=task.id,
                    )

        refreshed = await store.get_run(run_id)
        metrics = dict((refreshed.baseline_metrics or {}) if refreshed else {})
        tasks = await store.list_tasks(run_id)
        ready_set = {str(t) for t in (metrics.get("holdouts_ready_tasks") or []) if str(t)}
        all_ready = bool(tasks) and all(t.id in ready_set for t in tasks)
        ok = bool(snapshot.is_success and files and all_ready)
        await _set_metric(run_id, "orchestrator_tester_done", True)
        await _set_metric(run_id, "orchestrator_tester_ok", ok)
        await _event(
            run_id,
            "orchestrator_tester_completed"
            if ok
            else "orchestrator_tester_failed",
            {
                "thread_id": tester_tid,
                "status": snapshot.status,
                "files": sorted(files),
                "submitted_tasks": submitted_tasks,
                "all_holdouts_ready": all_ready,
            },
        )
        try:
            file_count = len(files)
            ready_lbl = ", ".join(sorted(ready_set)) if ready_set else "all tasks"
            summary_msg = (
                f"✓ Submitted {file_count} hidden holdout file(s) for {ready_lbl} — ready for Docker verification."
                if ok
                else f"✗ Holdout authoring finished without ready holdouts (status: {snapshot.status})."
            )
            async with metrics_lock:
                await engine.record_run_output(
                    run_id,
                    summary_msg,
                    role="status",
                    agent="tester",
                )
        except Exception:  # noqa: BLE001, S110
            pass
        return {"tester_done": True, "tester_ok": ok}

    async def run_task_node(args: dict[str, Any]) -> SprintGraphState:
        run_id = str(args["run_id"])
        repo_path = Path(str(args["repo_path"])).resolve()
        leased_exec_tid = ""
        owns_exec_slot = False
        async with exec_slot_lock:
            if run_id not in exec_slot_in_use:
                saved_exec = shared_exec_tids.get(run_id, "").strip()
                if not saved_exec:
                    with contextlib.suppress(Exception):
                        saved_exec = str(
                            getattr(load_config(repo_path).defaults, "t3_exec_thread_id", None)
                            or ""
                        ).strip()
                    if saved_exec:
                        shared_exec_tids[run_id] = saved_exec
                if saved_exec:
                    exec_slot_in_use.add(run_id)
                    leased_exec_tid = saved_exec
                    owns_exec_slot = True
        try:
            return await _run_task_body(args, leased_exec_tid=leased_exec_tid)
        finally:
            if owns_exec_slot:
                async with exec_slot_lock:
                    exec_slot_in_use.discard(run_id)

    async def _run_task_body(
        args: dict[str, Any], *, leased_exec_tid: str = ""
    ) -> SprintGraphState:
        run_id = str(args["run_id"])
        task_id = str(args["task_id"])
        repo_path = Path(str(args["repo_path"])).resolve()
        provider = str(args.get("provider") or "")
        model = str(args.get("model") or "")
        thought_option_id = str(args.get("thought_option_id") or "thought_level")
        thought_level = args.get("thought_level")
        raw_timeout = args.get("timeout_seconds")
        timeout = float(raw_timeout) if raw_timeout is not None else None
        poll_interval = float(args.get("poll_interval") or 0.5)

        run = await store.get_run(run_id)
        if run is None:
            return {
                "failed_task_ids": [task_id],
                "task_results": [
                    {"task_id": task_id, "status": "failed", "error": "run missing"}
                ],
            }
        if engine._is_run_aborted(run):
            return {
                "task_results": [
                    {"task_id": task_id, "status": "aborted", "error": "run aborted"}
                ]
            }

        task = await store.get_task(run_id, task_id)
        if task is None:
            return {
                "failed_task_ids": [task_id],
                "task_results": [
                    {"task_id": task_id, "status": "failed", "error": "task missing"}
                ],
            }

        try:
            brief = await engine.claim_task(
                run_id,
                task_id,
                claimed_by="orchestrator",
                model_name=model or None,
                platform="t3-code",
            )
        except Exception as exc:  # noqa: BLE001
            await _mark_task_failed(
                run_id,
                task_id,
                reason=f"Claim failed: {exc}",
                event_type="orchestrator_claim_failed",
            )
            return {
                "failed_task_ids": [task_id],
                "task_results": [
                    {"task_id": task_id, "status": "failed", "error": f"claim failed: {exc}"}
                ],
            }

        worktree_path = str(brief.get("worktree_path") or "")
        await _set_worker(
            run_id,
            task_id,
            role="exec",
            task_id=task_id,
            status="claimed",
            worktree_path=worktree_path,
            attempts=0,
            thread_ids=[],
        )
        await _update_task_status(
            run_id, task_id, "Orchestrator claimed task and prepared isolated worktree."
        )
        await _event(
            run_id,
            "orchestrator_task_claimed",
            {
                "thread_status": "claimed",
                "worktree_path": worktree_path,
                "branch_name": brief.get("branch_name"),
                "max_retries": task.max_retries,
            },
            task_id=task_id,
        )

        thread_id = leased_exec_tid
        thread_ids: list[str] = []
        trace = ""
        code_review_hint = ""
        consecutive_holdout_failures = 0
        attempt = 0
        max_retries = max(0, int(task.max_retries or 0))

        while True:
            if await _is_aborted(run_id):
                if thread_id:
                    await rt.interrupt([thread_id], reason="Machina run aborted")
                await _set_worker(run_id, task_id, status="cancelled", thread_ids=thread_ids)
                await _event(
                    run_id,
                    "orchestrator_task_cancelled",
                    {"thread_ids": thread_ids, "reason": "run aborted"},
                    task_id=task_id,
                )
                return {
                    "task_results": [
                        {"task_id": task_id, "status": "aborted", "thread_ids": thread_ids}
                    ]
                }

            attempt += 1
            prompt = build_task_prompt(
                run_id=run_id,
                brief=brief,
                attempt=attempt,
                max_retries=max_retries,
                sanitized_trace=trace,
                code_review_hint=code_review_hint,
            )
            code_review_hint = ""
            previous_run_id = ""
            if thread_id:
                try:
                    previous = await rt.snapshot(thread_id)
                    previous_run_id = str(getattr(previous, "latest_run_id", "") or "")
                except Exception:  # noqa: BLE001
                    previous_run_id = ""

            try:
                dispatch = await rt.dispatch(
                    repo_path=repo_path,
                    title=f"[exec {task_id}] {(run.title or run_id)[:38]}",
                    prompt_text=prompt,
                    existing_thread_id=thread_id or None,
                    provider=provider,
                    model=model,
                    thought_option_id=thought_option_id,
                    thought_level=thought_level,
                )
            except Exception as exc:  # noqa: BLE001
                await _mark_task_failed(
                    run_id,
                    task_id,
                    reason=f"Exec worker dispatch failed: {exc}",
                    event_type="orchestrator_worker_dispatch_failed",
                    extra={"attempt": attempt, "thread_ids": thread_ids},
                )
                await _set_worker(run_id, task_id, status="failed", thread_ids=thread_ids)
                return {
                    "failed_task_ids": [task_id],
                    "task_results": [
                        {
                            "task_id": task_id,
                            "status": "failed",
                            "attempts": attempt,
                            "error": f"dispatch failed: {exc}",
                            "thread_ids": thread_ids,
                        }
                    ],
                }

            thread_id = str(dispatch.thread_id or thread_id)
            if not thread_id:
                await _mark_task_failed(
                    run_id,
                    task_id,
                    reason="Exec worker dispatch returned no thread id.",
                    event_type="orchestrator_worker_dispatch_failed",
                )
                await _set_worker(run_id, task_id, status="failed", thread_ids=thread_ids)
                return {
                    "failed_task_ids": [task_id],
                    "task_results": [
                        {"task_id": task_id, "status": "failed", "attempts": attempt}
                    ],
                }
            if thread_id not in thread_ids:
                thread_ids.append(thread_id)

            await _set_worker(
                run_id,
                task_id,
                status="running",
                thread_id=thread_id,
                thread_ids=thread_ids,
                attempts=attempt,
            )
            await _set_metric(run_id, "exec_thread_id", thread_ids[0])
            await _update_task_status(
                run_id,
                task_id,
                "Implementing task…"
                if attempt == 1
                else f"Fixing verification issues (attempt {attempt})…",
            )
            await _event(
                run_id,
                "orchestrator_worker_dispatched",
                {
                    "thread_id": thread_id,
                    "attempt": attempt,
                    "max_retries": max_retries,
                    "task_status": "running",
                },
                task_id=task_id,
            )

            try:
                snapshot = await rt.wait(
                    thread_id,
                    timeout_seconds=timeout,
                    poll_interval=poll_interval,
                    abort_check=lambda: _is_aborted(run_id),
                    reason=f"Machina run aborted during {task_id}",
                    previous_run_id=previous_run_id,
                )
            except T3ThreadCancelled as exc:
                await _set_worker(run_id, task_id, status="cancelled", thread_ids=thread_ids)
                await _event(
                    run_id,
                    "orchestrator_worker_cancelled",
                    {"thread_id": thread_id, "attempt": attempt},
                    task_id=task_id,
                )
                return {
                    "task_results": [
                        {
                            "task_id": task_id,
                            "status": "aborted",
                            "thread_ids": thread_ids,
                            "attempts": attempt,
                            "error": str(exc),
                        }
                    ]
                }
            except T3ThreadTimeout as exc:
                await _mark_task_failed(
                    run_id,
                    task_id,
                    reason=str(exc),
                    event_type="orchestrator_worker_timeout",
                    extra={"thread_id": thread_id, "attempt": attempt},
                )
                await _set_worker(run_id, task_id, status="timeout", thread_ids=thread_ids)
                return {
                    "failed_task_ids": [task_id],
                    "task_results": [
                        {
                            "task_id": task_id,
                            "status": "failed",
                            "attempts": attempt,
                            "error": str(exc),
                            "thread_ids": thread_ids,
                        }
                    ],
                }

            await _set_worker(
                run_id,
                task_id,
                status=snapshot.status,
                thread_ids=thread_ids,
                attempts=attempt,
            )
            await _event(
                run_id,
                "orchestrator_worker_finished",
                {
                    "thread_id": thread_id,
                    "status": snapshot.status,
                    "waiting_for_input": snapshot.waiting_for_input,
                    "error": snapshot.error,
                    "attempt": attempt,
                },
                task_id=task_id,
            )
            if not snapshot.is_success:
                reason = (
                    f"Exec worker thread {thread_id} ended with status={snapshot.status}"
                    + (" (waiting for input)" if snapshot.waiting_for_input else "")
                    + (f": {snapshot.error}" if snapshot.error else "")
                )
                await _mark_task_failed(
                    run_id,
                    task_id,
                    reason=reason,
                    event_type="orchestrator_worker_failed",
                    extra={"thread_id": thread_id, "status": snapshot.status, "attempt": attempt},
                )
                await _set_worker(run_id, task_id, status="failed", thread_ids=thread_ids)
                return {
                    "failed_task_ids": [task_id],
                    "task_results": [
                        {
                            "task_id": task_id,
                            "status": "failed",
                            "attempts": attempt,
                            "error": reason,
                            "thread_ids": thread_ids,
                        }
                    ],
                }

            holdouts_ready = await _wait_for_holdouts_ready(
                run_id,
                task_id,
                timeout_seconds=timeout,
                poll_interval=poll_interval,
            )
            if not holdouts_ready:
                if await _is_aborted(run_id):
                    await _set_worker(run_id, task_id, status="cancelled", thread_ids=thread_ids)
                    return {
                        "status": "aborted",
                        "task_results": [
                            {
                                "task_id": task_id,
                                "status": "aborted",
                                "attempts": attempt,
                                "error": "Run aborted while waiting for holdouts",
                                "thread_ids": thread_ids,
                            }
                        ],
                    }
                reason = f"Holdout tests for {task_id} were not ready before verification."
                await _mark_task_failed(
                    run_id,
                    task_id,
                    reason=reason,
                    event_type="orchestrator_holdouts_missing",
                    extra={"thread_id": thread_id, "attempt": attempt},
                )
                await _set_worker(run_id, task_id, status="holdouts_missing", thread_ids=thread_ids)
                return {
                    "failed_task_ids": [task_id],
                    "task_results": [
                        {
                            "task_id": task_id,
                            "status": "failed",
                            "attempts": attempt,
                            "error": reason,
                            "thread_ids": thread_ids,
                        }
                    ],
                }

            # Deterministic Docker DoD verification loop (defensive against holdout race).
            try:
                verify = await engine.verify_task(run_id, task_id)
                while verify.get("waiting_for_holdouts"):
                    ready_now = await _wait_for_holdouts_ready(
                        run_id,
                        task_id,
                        timeout_seconds=timeout,
                        poll_interval=poll_interval,
                    )
                    if not ready_now:
                        if await _is_aborted(run_id):
                            await _set_worker(
                                run_id, task_id, status="cancelled", thread_ids=thread_ids
                            )
                            return {
                                "status": "aborted",
                                "task_results": [
                                    {
                                        "task_id": task_id,
                                        "status": "aborted",
                                        "attempts": attempt,
                                        "error": "Run aborted while waiting for holdouts",
                                        "thread_ids": thread_ids,
                                    }
                                ],
                            }
                        reason = f"Holdout tests for {task_id} were not ready before verification."
                        await _mark_task_failed(
                            run_id,
                            task_id,
                            reason=reason,
                            event_type="orchestrator_holdouts_missing",
                            extra={"thread_id": thread_id, "attempt": attempt},
                        )
                        await _set_worker(
                            run_id, task_id, status="holdouts_missing", thread_ids=thread_ids
                        )
                        return {
                            "failed_task_ids": [task_id],
                            "task_results": [
                                {
                                    "task_id": task_id,
                                    "status": "failed",
                                    "attempts": attempt,
                                    "error": reason,
                                    "thread_ids": thread_ids,
                                }
                            ],
                        }
                    verify = await engine.verify_task(run_id, task_id)
            except ValueError as exc:
                if await _is_aborted(run_id):
                    await _set_worker(run_id, task_id, status="cancelled", thread_ids=thread_ids)
                    return {
                        "status": "aborted",
                        "task_results": [
                            {
                                "task_id": task_id,
                                "status": "aborted",
                                "attempts": attempt,
                                "error": str(exc),
                                "thread_ids": thread_ids,
                            }
                        ],
                    }
                await _mark_task_failed(
                    run_id,
                    task_id,
                    reason=f"Verification error: {exc}",
                    event_type="orchestrator_verification_error",
                    extra={"thread_id": thread_id, "attempt": attempt},
                )
                return {
                    "failed_task_ids": [task_id],
                    "task_results": [
                        {
                            "task_id": task_id,
                            "status": "failed",
                            "attempts": attempt,
                            "error": str(exc),
                            "thread_ids": thread_ids,
                        }
                    ],
                }

            if verify.get("passed"):
                break

            trace = str(verify.get("sanitized_trace") or "")
            verify_status = str(verify.get("status") or "")
            attempts_recorded = int(verify.get("attempts") or attempt)
            raw_max_rec = verify.get("max_retries")
            max_recorded = int(raw_max_rec if raw_max_rec is not None else max_retries)
            await _set_worker(
                run_id,
                task_id,
                status="verification_failed",
                attempts=attempt,
                dod_attempts=attempts_recorded,
                last_gate_id=verify.get("gate_id"),
                thread_ids=thread_ids,
            )
            await _event(
                run_id,
                "orchestrator_verification_failed",
                {
                    "thread_id": thread_id,
                    "worker_attempt": attempt,
                    "dod_attempt": attempts_recorded,
                    "max_retries": max_recorded,
                    "trace": trace[:1200],
                    "task_status": verify_status,
                },
                task_id=task_id,
            )

            if _is_holdout_only_failure(trace):
                consecutive_holdout_failures += 1
            else:
                consecutive_holdout_failures = 0

            # Mandatory Code Review on every failed verification attempt (reuses the single
            # Code Review thread for this task and routes fixes to Exec, Tester, or Planner).
            if not await _is_aborted(run_id):
                await _update_task_status(
                    run_id,
                    task_id,
                    "Beyonder reviewing failure…",
                )
                await _append_beyonder_status(
                    run_id,
                    f"Checking why {task_id} failed verification…",
                    task_id=task_id,
                )
                code_review_prompt = build_code_review_prompt(
                    run_id=run_id,
                    task_id=task_id,
                    worktree_path=worktree_path,
                    holdouts_dir=str(holdouts_dir(repo_path, run_id)),
                    allowed_files=list(brief.get("allowed_files") or []),
                    contract=str(brief.get("contract") or ""),
                    sanitized_trace=trace,
                )
                try:
                    async with beyonder_lock:
                        code_review_thread_id = await _get_beyonder_tid(repo_path, run_id)
                        prev_review_run_id = ""
                        if code_review_thread_id:
                            with contextlib.suppress(Exception):
                                prev_rev = await rt.snapshot(code_review_thread_id)
                                prev_review_run_id = str(getattr(prev_rev, "latest_run_id", "") or "")
                        review_disp = await rt.dispatch(
                            repo_path=repo_path,
                            title=f"[beyonder {task_id}] {(run.title or run_id)[:32]}",
                            prompt_text=code_review_prompt,
                            existing_thread_id=code_review_thread_id or None,
                            provider=provider,
                            model=model,
                            thought_option_id=thought_option_id,
                            thought_level=thought_level,
                        )
                        review_tid = str(review_disp.thread_id or code_review_thread_id or "")
                        if review_tid:
                            await _remember_beyonder_tid(run_id, review_tid)
                            await _set_worker(
                                run_id,
                                f"code-review:{task_id}",
                                role="code_review",
                                task_id=task_id,
                                thread_id=review_tid,
                                status="running",
                            )
                            await _event(
                                run_id,
                                "orchestrator_code_review_dispatched",
                                {"thread_id": review_tid, "attempt": attempt},
                                task_id=task_id,
                            )
                            review_snap = await rt.wait(
                                review_tid,
                                timeout_seconds=timeout,
                                poll_interval=poll_interval,
                                abort_check=lambda: _is_aborted(run_id),
                                reason=f"Machina run aborted during code review for {task_id}",
                                previous_run_id=prev_review_run_id,
                            )
                            verdict, hint = _parse_code_review_verdict(review_snap)
                            await _set_worker(
                                run_id,
                                f"code-review:{task_id}",
                                status=review_snap.status,
                                verdict=verdict,
                                hint=hint[:400],
                            )
                        else:
                            verdict, hint = "", ""
                    if review_tid:
                        await _event(
                            run_id,
                            "orchestrator_code_review_verdict",
                            {
                                "thread_id": review_tid,
                                "verdict": verdict,
                                "hint": hint[:400],
                            },
                            task_id=task_id,
                        )
                        if verdict == "fixed":
                            fix_msg = hint or "Applied out-of-scope fix directly in task worktree."
                            await _append_beyonder_status(
                                run_id,
                                f"Fixed the out-of-scope issue on {task_id} directly — re-running checks.",
                                task_id=task_id,
                            )
                            await _update_task_status(
                                run_id,
                                task_id,
                                f"Beyonder stepped in & fixed out-of-scope issue: {fix_msg[:130]}",
                            )
                            if verify_status == TaskStatus.ESCALATED.value or (
                                max_recorded > 0 and attempts_recorded >= max_recorded
                            ):
                                await engine.resume_escalated_task(
                                    run_id,
                                    task_id,
                                    action="grant_retries",
                                    extra_retries=1,
                                )
                            verify = await engine.verify_task(run_id, task_id)
                            if verify.get("passed"):
                                break
                            trace = str(verify.get("sanitized_trace") or "")
                            verify_status = str(verify.get("status") or "")
                            attempts_recorded = int(verify.get("attempts") or attempt)
                            raw_max_rec = verify.get("max_retries")
                            max_recorded = int(
                                raw_max_rec if raw_max_rec is not None else max_retries
                            )
                        elif verdict == "planner":
                            planner_hint = hint or "Clarify contract/plan scope for failing verification."
                            await _append_beyonder_status(
                                run_id,
                                f"Spotted a contract ambiguity on {task_id} — clarifying with Planner.",
                                task_id=task_id,
                            )
                            latest_for_plan = await store.get_run(run_id)
                            existing_plan_tid = str(
                                ((latest_for_plan.baseline_metrics or {}).get("plan_thread_id"))
                                if latest_for_plan is not None
                                else ""
                            ).strip()
                            await _update_task_status(
                                run_id,
                                task_id,
                                f"Beyonder routed plan/contract issue to Planner: {planner_hint[:120]}",
                            )
                            if existing_plan_tid:
                                prev_plan_run_id = ""
                                with contextlib.suppress(Exception):
                                    prev_p = await rt.snapshot(existing_plan_tid)
                                    prev_plan_run_id = str(getattr(prev_p, "latest_run_id", "") or "")
                                plan_clarify_prompt = (
                                    f"Beyonder flagged a plan/contract ambiguity on task `{task_id}` "
                                    f"of run `{run_id}`:\n{planner_hint}\n\n"
                                    "Reply concisely with the exact clarified contract/scope requirement "
                                    "so Exec and Tester can align cleanly."
                                )
                                plan_disp = await rt.dispatch(
                                    repo_path=repo_path,
                                    title=f"[plan:{run.profile.value}] {(run.title or run_id)[:38]}",
                                    prompt_text=plan_clarify_prompt,
                                    existing_thread_id=existing_plan_tid,
                                    provider=provider,
                                    model=model,
                                    thought_option_id=thought_option_id,
                                    thought_level=thought_level,
                                )
                                plan_tid = str(plan_disp.thread_id or existing_plan_tid)
                                plan_snap = await rt.wait(
                                    plan_tid,
                                    timeout_seconds=timeout,
                                    poll_interval=poll_interval,
                                    abort_check=lambda: _is_aborted(run_id),
                                    reason=f"Machina run aborted during plan clarification for {task_id}",
                                    previous_run_id=prev_plan_run_id,
                                )
                                clarified = _extract_last_assistant_text(getattr(plan_snap, "raw", None))
                                code_review_hint = clarified or planner_hint
                            else:
                                code_review_hint = planner_hint
                            if "=== holdout" in trace and code_review_hint:
                                hint = code_review_hint

                        if verdict == "holdout" or (
                            verdict == "planner" and "=== holdout" in trace and hint
                        ):
                            repair_prompt = build_tester_repair_prompt(
                                run_id=run_id,
                                task_id=task_id,
                                holdouts_dir=str(holdouts_dir(repo_path, run_id)),
                                contract=str(brief.get("contract") or ""),
                                code_review_hint=hint,
                            )
                            latest_for_tester = await store.get_run(run_id)
                            existing_tester_tid = str(
                                ((latest_for_tester.baseline_metrics or {}).get("tester_thread_id"))
                                if latest_for_tester is not None
                                else ""
                            ).strip()
                            prev_tester_run_id = ""
                            if existing_tester_tid:
                                with contextlib.suppress(Exception):
                                    prev_t = await rt.snapshot(existing_tester_tid)
                                    prev_tester_run_id = str(getattr(prev_t, "latest_run_id", "") or "")
                            rep_disp = await rt.dispatch(
                                repo_path=repo_path,
                                title=f"[tester-repair {task_id}] {(run.title or run_id)[:30]}",
                                prompt_text=repair_prompt,
                                existing_thread_id=existing_tester_tid or None,
                                provider=provider,
                                model=model,
                                thought_option_id=thought_option_id,
                                thought_level=thought_level,
                            )
                            rep_tid = str(rep_disp.thread_id or existing_tester_tid or "")
                            if rep_tid:
                                await _append_beyonder_status(
                                    run_id,
                                    f"Looks like a holdout test mismatch on {task_id} — asking Tester to adjust.",
                                    task_id=task_id,
                                )
                                await _set_worker(
                                    run_id,
                                    f"tester-repair:{task_id}",
                                    role="tester",
                                    task_id=task_id,
                                    thread_id=rep_tid,
                                    status="running",
                                )
                                try:
                                    async with metrics_lock:
                                        await engine.record_run_output(
                                            run_id,
                                            f"Repairing holdout test for {task_id} per Beyonder finding…",
                                            role="status",
                                            task_id=task_id,
                                            agent="tester",
                                        )
                                except Exception:  # noqa: BLE001, S110
                                    pass
                                rep_snap = await rt.wait(
                                    rep_tid,
                                    timeout_seconds=timeout,
                                    poll_interval=poll_interval,
                                    abort_check=lambda: _is_aborted(run_id),
                                    reason=f"Machina run aborted during holdout repair for {task_id}",
                                    previous_run_id=prev_tester_run_id,
                                )
                                await _set_worker(
                                    run_id,
                                    f"tester-repair:{task_id}",
                                    status=rep_snap.status,
                                )
                                repaired_files = await _read_holdout_files(repo_path, run_id)
                                if rep_snap.is_success and repaired_files:
                                    matched = {
                                        name: content
                                        for name, content in repaired_files.items()
                                        if task_id.lower() in name.lower()
                                    } or dict(repaired_files)
                                    async with metrics_lock:
                                        await engine.submit_holdouts(
                                            run_id, matched, task_id=task_id
                                        )
                                        await engine.record_run_output(
                                            run_id,
                                            f"✓ Updated holdout test for {task_id} ({len(matched)} file(s)).",
                                            role="status",
                                            task_id=task_id,
                                            agent="tester",
                                        )
                                    await _event(
                                        run_id,
                                        "orchestrator_tester_repaired",
                                        {
                                            "thread_id": rep_tid,
                                            "files": sorted(matched),
                                        },
                                        task_id=task_id,
                                    )
                                    if verify_status == TaskStatus.ESCALATED.value or (
                                        max_recorded > 0 and attempts_recorded >= max_recorded
                                    ):
                                        await engine.resume_escalated_task(
                                            run_id,
                                            task_id,
                                            action="grant_retries",
                                            extra_retries=1,
                                        )
                                    verify = await engine.verify_task(run_id, task_id)
                                    if verify.get("passed"):
                                        break
                                    trace = str(verify.get("sanitized_trace") or "")
                                    verify_status = str(verify.get("status") or "")
                                    attempts_recorded = int(verify.get("attempts") or attempt)
                                    max_recorded = int(verify.get("max_retries") or max_retries)
                        elif verdict != "planner" and hint:
                            code_review_hint = hint
                            await _append_beyonder_status(
                                run_id,
                                f"Found the root cause on {task_id} — sending fix guidance to Exec.",
                                task_id=task_id,
                            )
                            await _update_task_status(
                                run_id,
                                task_id,
                                f"Beyonder guidance for Exec: {hint[:140]}",
                            )
                except T3ThreadCancelled as exc:
                    await _set_worker(run_id, task_id, status="cancelled", thread_ids=thread_ids)
                    return {
                        "status": "aborted",
                        "task_results": [
                            {
                                "task_id": task_id,
                                "status": "aborted",
                                "attempts": attempt,
                                "error": str(exc),
                                "thread_ids": thread_ids,
                            }
                        ],
                    }
                except T3ThreadTimeout as exc:
                    await _event(
                        run_id,
                        "orchestrator_code_review_timeout",
                        {"error": str(exc)[:400]},
                        task_id=task_id,
                    )
                except Exception as exc:  # noqa: BLE001
                    await _event(
                        run_id,
                        "orchestrator_code_review_failed",
                        {"error": str(exc)[:400]},
                        task_id=task_id,
                    )

            if verify_status == TaskStatus.ESCALATED.value or (
                max_retries > 0
                and (
                    (max_recorded > 0 and attempts_recorded >= max_recorded)
                    or attempt >= max_retries
                )
            ):
                await _set_worker(run_id, task_id, status="escalated", thread_ids=thread_ids)
                await _event(
                    run_id,
                    "orchestrator_task_escalated",
                    {
                        "thread_id": thread_id,
                        "attempts": attempts_recorded,
                        "max_retries": max_recorded,
                        "trace": trace[:1200],
                    },
                    task_id=task_id,
                )
                return {
                    "escalated_task_ids": [task_id],
                    "task_results": [
                        {
                            "task_id": task_id,
                            "status": "escalated",
                            "attempts": attempt,
                            "dod_attempts": attempts_recorded,
                            "thread_ids": thread_ids,
                            "error": trace[:500],
                        }
                    ],
                }

        await _set_worker(run_id, task_id, status="verified", thread_ids=thread_ids)
        await _event(
            run_id,
            "orchestrator_task_verified",
            {"thread_ids": thread_ids, "attempts": attempt},
            task_id=task_id,
        )

        # Defer PR/video and Beyonder's quality/slop review to `finalize_run_node`
        # so Visual Verification + PR Video runs on the full merged feature first, and
        # Beyonder then reviews every line (including any visual bugfixes) before the PR opens.
        # Infinite Beyonder recovery loop: whatever merge conflict or integration-check error
        # occurs, Beyonder steps in to fix it until merge succeeds or the user aborts.
        conflict_retry_error = ""
        merge: dict[str, Any] = {}
        merge_attempt = 0
        try:
            while True:
                if await _is_aborted(run_id):
                    raise T3ThreadCancelled(f"Machina run aborted before merge for {task_id}")
                merge_attempt += 1
                try:
                    async with merge_gate_lock:
                        current_tasks = await store.list_tasks(run_id)
                        other_unmerged = [
                            t
                            for t in current_tasks
                            if t.id != task_id and t.status != TaskStatus.MERGED
                        ]
                        # Run the Docker integration gate once the final task lands on multi-task
                        # sprints (single-task sprints just passed full DoD + holdouts 1s ago).
                        merge = await engine.merge_task(
                            run_id,
                            task_id,
                            run_integration_check=(len(current_tasks) > 1 and not other_unmerged),
                            defer_finalize=True,
                        )
                    break
                except MergeConflictError as conflict_exc:
                    if await _is_aborted(run_id):
                        raise

                    conflict_list = list(conflict_exc.conflicting_files or [])
                    files_label = ", ".join(conflict_list[:3]) or "conflicting files"
                    if len(conflict_list) > 3:
                        files_label += f" (+{len(conflict_list) - 3} more)"
                    await _update_task_status(
                        run_id,
                        task_id,
                        f"Merge conflict ({files_label}) — Beyonder resolving (pass {merge_attempt})…",
                    )
                    await _append_beyonder_status(
                        run_id,
                        f"Merge conflict on {task_id} ({files_label}) — resolving and re-verifying…",
                        task_id=task_id,
                    )
                    await _event(
                        run_id,
                        "orchestrator_merge_conflict_recovery",
                        {
                            "attempt": merge_attempt,
                            "conflict_files": conflict_list,
                            "integration_branch": run.integration_branch,
                        },
                        task_id=task_id,
                    )

                    wm = WorktreeManager(repo_path)
                    wt_path = Path(worktree_path)
                    prepared_conflicts = await asyncio.to_thread(
                        wm.prepare_conflict_resolution,
                        wt_path,
                        run.integration_branch,
                    )
                    if prepared_conflicts:
                        conflict_prompt = build_merge_conflict_prompt(
                            run_id=run_id,
                            task_id=task_id,
                            worktree_path=worktree_path,
                            integration_branch=run.integration_branch,
                            conflict_files=prepared_conflicts,
                            allowed_files=list(brief.get("allowed_files") or []),
                            contract=str(brief.get("contract") or ""),
                            previous_error=conflict_retry_error,
                        )
                        try:
                            async with beyonder_lock:
                                code_review_thread_id = await _get_beyonder_tid(repo_path, run_id)
                                prev_review_run_id = ""
                                if code_review_thread_id:
                                    with contextlib.suppress(Exception):
                                        prev_rev = await rt.snapshot(code_review_thread_id)
                                        prev_review_run_id = str(
                                            getattr(prev_rev, "latest_run_id", "") or ""
                                        )
                                res_disp = await rt.dispatch(
                                    repo_path=repo_path,
                                    title=f"[beyonder {task_id}] merge conflict",
                                    prompt_text=conflict_prompt,
                                    existing_thread_id=code_review_thread_id or None,
                                    provider=provider,
                                    model=model,
                                    thought_option_id=thought_option_id,
                                    thought_level=thought_level,
                                )
                                res_tid = str(res_disp.thread_id or code_review_thread_id or "")
                                if res_tid:
                                    await _remember_beyonder_tid(run_id, res_tid)
                                    await _set_worker(
                                        run_id,
                                        f"code-review:{task_id}",
                                        role="code_review",
                                        task_id=task_id,
                                        thread_id=res_tid,
                                        status="running",
                                    )
                                    res_snap = await rt.wait(
                                        res_tid,
                                        timeout_seconds=timeout,
                                        poll_interval=poll_interval,
                                        abort_check=lambda: _is_aborted(run_id),
                                        reason=f"Machina run aborted during merge conflict resolution for {task_id}",
                                        previous_run_id=prev_review_run_id,
                                    )
                                    await _set_worker(
                                        run_id,
                                        f"code-review:{task_id}",
                                        status=res_snap.status,
                                    )
                        except Exception:
                            await asyncio.to_thread(wm.abort_merge, wt_path)
                            raise

                        remaining = await asyncio.to_thread(
                            wm.finalize_conflict_resolution,
                            wt_path,
                            f"machina({run_id}): resolve merge conflicts for {task_id}",
                        )
                        if remaining:
                            await asyncio.to_thread(wm.abort_merge, wt_path)
                            conflict_retry_error = (
                                "Unresolved conflict markers remained in: "
                                + ", ".join(remaining)
                            )
                            continue

                    # Re-verify the conflict-resolved worktree in Docker DoD before retrying merge.
                    await _update_task_status(
                        run_id,
                        task_id,
                        "Re-verifying after merge conflict resolution…",
                    )
                    latest_run = await store.get_run(run_id)
                    latest_task = await store.get_task(run_id, task_id)
                    if latest_run is not None and latest_task is not None:
                        cfg_now = load_config(repo_path)
                        merged_ids = {
                            t.id
                            for t in await store.list_tasks(run_id)
                            if t.status == TaskStatus.MERGED
                        } | {task_id}
                        reverify_gate = await asyncio.to_thread(
                            evaluate_dod,
                            run_id=run_id,
                            repo_path=repo_path,
                            profile=latest_run.profile,
                            base_ref=latest_run.base_commit,
                            task=latest_task,
                            worktree_path=wt_path,
                            config=cfg_now,
                            baseline_metrics=latest_run.baseline_metrics,
                            gate_type=GateType.DOD,
                            holdout_task_ids=merged_ids,
                            docker_runner=engine.docker_runner,
                            worktree_manager=wm,
                        )
                        await store.record_gate_run(reverify_gate)
                        if not reverify_gate.passed:
                            trace_snip = str(reverify_gate.sanitized_trace or "")[:1200]
                            conflict_retry_error = (
                                "Docker DoD failed after resolving merge conflict:\n"
                                f"{trace_snip}"
                            )
                            continue
                    await _append_beyonder_status(
                        run_id,
                        f"✓ Resolved merge conflict on {task_id} and re-verified — retrying merge.",
                        task_id=task_id,
                    )
                except T3ThreadCancelled:
                    raise
                except Exception as merge_exc:
                    if await _is_aborted(run_id):
                        raise
                    err_text = str(merge_exc)
                    await _update_task_status(
                        run_id,
                        task_id,
                        f"Merge/integration error — Beyonder fixing (pass {merge_attempt})…",
                    )
                    await _append_beyonder_status(
                        run_id,
                        f"Merge/integration failure on {task_id} — stepping in to fix directly…",
                        task_id=task_id,
                    )
                    await _event(
                        run_id,
                        "orchestrator_integration_recovery",
                        {
                            "attempt": merge_attempt,
                            "error": err_text[:1200],
                            "integration_branch": run.integration_branch,
                        },
                        task_id=task_id,
                    )
                    wm = WorktreeManager(repo_path)
                    wt_path = Path(worktree_path)
                    fix_prompt = (
                        f"You are **Beyonder** (Supreme Orchestrator with elevated fix authority) "
                        f"for Machina run `{run_id}`, task `{task_id}`.\n\n"
                        f"Merging `{task_id}` into `{run.integration_branch}` failed with the "
                        f"following error:\n```\n{err_text[:3000]}\n```\n\n"
                        f"Worktree path: `{wt_path}` (branch `{task_id}`).\n"
                        "Your job:\n"
                        "1. Diagnose the exact root cause of the merge/integration failure.\n"
                        f"2. Fix it directly inside `{wt_path}` (you have elevated authority to "
                        "edit any needed source or test file).\n"
                        "3. Run the failing test/lint check to confirm it passes cleanly.\n"
                        "4. Commit your fix cleanly on the task branch (no untracked temp files) "
                        "and stop — Machina will immediately re-run the merge and integration check."
                    )
                    async with beyonder_lock:
                        code_review_thread_id = await _get_beyonder_tid(repo_path, run_id)
                        prev_review_run_id = ""
                        if code_review_thread_id:
                            with contextlib.suppress(Exception):
                                prev_rev = await rt.snapshot(code_review_thread_id)
                                prev_review_run_id = str(
                                    getattr(prev_rev, "latest_run_id", "") or ""
                                )
                        fix_disp = await rt.dispatch(
                            repo_path=wt_path,
                            title=f"[beyonder {task_id}] integration fix",
                            prompt_text=fix_prompt,
                            existing_thread_id=code_review_thread_id or None,
                            provider=provider,
                            model=model,
                            thought_option_id=thought_option_id,
                            thought_level=thought_level,
                        )
                        fix_tid = str(fix_disp.thread_id or code_review_thread_id or "")
                        if fix_tid:
                            await _remember_beyonder_tid(run_id, fix_tid)
                            await _set_worker(
                                run_id,
                                f"code-review:{task_id}",
                                role="code_review",
                                task_id=task_id,
                                thread_id=fix_tid,
                                status="running",
                            )
                            fix_snap = await rt.wait(
                                fix_tid,
                                timeout_seconds=timeout,
                                poll_interval=poll_interval,
                                abort_check=lambda: _is_aborted(run_id),
                                reason=f"Machina run aborted during Beyonder integration fix for {task_id}",
                                previous_run_id=prev_review_run_id,
                            )
                            await _set_worker(
                                run_id,
                                f"code-review:{task_id}",
                                status=fix_snap.status,
                            )
                    # Commit any leftover tracked fix edits if Beyonder forgot to commit.
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(
                            wm.commit_all,
                            wt_path,
                            f"machina({run_id}): beyonder integration fix for {task_id} (pass {merge_attempt})",
                        )
                    await _append_beyonder_status(
                        run_id,
                        f"✓ Applied integration fix on {task_id} (pass {merge_attempt}) — retrying merge.",
                        task_id=task_id,
                    )
                    continue
        except Exception as exc:  # noqa: BLE001
            if await _is_aborted(run_id):
                await _set_worker(run_id, task_id, status="cancelled", thread_ids=thread_ids)
                return {
                    "status": "aborted",
                    "task_results": [
                        {
                            "task_id": task_id,
                            "status": "aborted",
                            "attempts": attempt,
                            "error": str(exc),
                            "thread_ids": thread_ids,
                        }
                    ],
                }
            await _mark_task_failed(
                run_id,
                task_id,
                reason=f"Merge failed: {exc}",
                event_type="orchestrator_merge_failed",
                extra={"thread_ids": thread_ids, "error": str(exc)[:800]},
            )
            await _set_worker(run_id, task_id, status="merge_failed", thread_ids=thread_ids)
            return {
                "failed_task_ids": [task_id],
                "task_results": [
                    {
                        "task_id": task_id,
                        "status": "failed",
                        "attempts": attempt,
                        "error": f"merge failed: {exc}",
                        "thread_ids": thread_ids,
                    }
                ],
            }

        await _set_worker(
            run_id,
            task_id,
            status="merged",
            merged_sha=merge.get("merged_sha"),
            thread_ids=thread_ids,
        )
        await _event(
            run_id,
            "orchestrator_task_merged",
            {
                "merged_sha": merge.get("merged_sha"),
                "unlocked_tasks": merge.get("unlocked_tasks", []),
                "thread_ids": thread_ids,
            },
            task_id=task_id,
        )
        return {
            "merged_task_ids": [task_id],
            "task_results": [
                {
                    "task_id": task_id,
                    "status": "merged",
                    "attempts": attempt,
                    "thread_ids": thread_ids,
                    "merged_sha": merge.get("merged_sha"),
                }
            ],
        }

    async def schedule_wave_node(state: SprintGraphState) -> SprintGraphState:
        """Continuous parallel DAG scheduler.

        Dispatches newly-unlocked READY tasks immediately as soon as any active
        task merges (up to `max_parallel`), eliminating wave-barrier stalls while
        running `finish_tester` concurrently.
        """
        run_id = state["run_id"]
        if state.get("status") in ("failed", "aborted", "completed"):
            return {}
        run = await store.get_run(run_id)
        if run is None:
            return {"status": "failed", "error": f"Run not found: {run_id}"}
        if engine._is_run_aborted(run):
            return {"status": "aborted"}

        if state.get("failed_task_ids"):
            return {
                "status": "failed",
                "error": f"Task(s) failed: {', '.join(state.get('failed_task_ids') or [])}",
            }

        limit = max(1, int(state.get("max_parallel") or 3))
        wave_index = int(state.get("wave_index") or 0)
        retry_ids = {
            str(tid) for tid in (state.get("retry_task_ids") or []) if str(tid).strip()
        }
        base_args: dict[str, Any] = {
            "run_id": run_id,
            "repo_path": state["repo_path"],
            "provider": state.get("provider", ""),
            "model": state.get("model", ""),
            "thought_option_id": state.get("thought_option_id", "thought_level"),
            "thought_level": state.get("thought_level"),
            "timeout_seconds": state.get("timeout_seconds"),
            "poll_interval": state.get("poll_interval", 0.5),
        }

        active_tasks: dict[asyncio.Task[SprintGraphState], str] = {}
        in_flight_ids: set[str] = set()
        tester_done = bool(state.get("tester_done"))
        tester_ok = bool(state.get("tester_ok"))
        tester_task: asyncio.Task[SprintGraphState] | None = None
        if state.get("tester_thread_id") and not tester_done:
            tester_task = asyncio.create_task(finish_tester_node(state))

        all_results: list[dict[str, Any]] = []
        all_merged: list[str] = []
        all_escalated: list[str] = []
        all_failed: list[str] = []

        async def _drain_tester() -> None:
            nonlocal tester_task, tester_done, tester_ok
            if tester_task is None:
                return
            try:
                t_res = await tester_task
                tester_done = bool(t_res.get("tester_done", True))
                tester_ok = bool(t_res.get("tester_ok", False))
            except Exception:  # noqa: BLE001
                tester_done = True
                tester_ok = False
            finally:
                tester_task = None

        try:
            while True:
                if await _is_aborted(run_id):
                    for t in list(active_tasks):
                        t.cancel()
                    if tester_task is not None and not tester_task.done():
                        tester_task.cancel()
                    with contextlib.suppress(Exception):
                        await asyncio.gather(*active_tasks, return_exceptions=True)
                    with contextlib.suppress(Exception):
                        if tester_task is not None:
                            await tester_task
                    return {
                        "status": "aborted",
                        "wave_index": wave_index,
                        "task_results": all_results,
                        "merged_task_ids": all_merged,
                        "escalated_task_ids": all_escalated,
                        "failed_task_ids": all_failed,
                        "tester_done": tester_done,
                        "tester_ok": tester_ok,
                    }

                tasks = await store.list_tasks(run_id)
                if not active_tasks:
                    escalated_now = sorted(
                        t.id for t in tasks if t.status == TaskStatus.ESCALATED
                    )
                    if escalated_now:
                        await _drain_tester()
                        return {
                            "status": "escalated",
                            "error": f"Task(s) escalated: {', '.join(escalated_now)}",
                            "wave_index": wave_index,
                            "task_results": all_results,
                            "merged_task_ids": all_merged,
                            "escalated_task_ids": all_escalated,
                            "failed_task_ids": all_failed,
                            "tester_done": tester_done,
                            "tester_ok": tester_ok,
                        }
                    failed_now = sorted(
                        t.id for t in tasks if t.status == TaskStatus.FAILED
                    )
                    if failed_now or all_failed:
                        await _drain_tester()
                        f_list = sorted(set(failed_now) | set(all_failed))
                        return {
                            "status": "failed",
                            "error": f"Task(s) failed: {', '.join(f_list)}",
                            "wave_index": wave_index,
                            "task_results": all_results,
                            "merged_task_ids": all_merged,
                            "escalated_task_ids": all_escalated,
                            "failed_task_ids": all_failed,
                            "tester_done": tester_done,
                            "tester_ok": tester_ok,
                        }
                    if is_dag_complete(tasks):
                        await _drain_tester()
                        return {
                            "status": "completed",
                            "wave_index": wave_index,
                            "task_results": all_results,
                            "merged_task_ids": all_merged,
                            "escalated_task_ids": all_escalated,
                            "failed_task_ids": all_failed,
                            "tester_done": tester_done,
                            "tester_ok": tester_ok,
                        }

                # Dispatch any newly-unlocked READY tasks immediately up to `limit`
                if not all_failed and not all_escalated:
                    candidates: list[str] = []
                    for task in sorted(tasks, key=lambda t: t.id):
                        if task.id in in_flight_ids:
                            continue
                        if task.status == TaskStatus.READY or (
                            task.status == TaskStatus.IN_PROGRESS and task.id in retry_ids
                        ):
                            candidates.append(task.id)
                    available_slots = max(0, limit - len(active_tasks))
                    if candidates and available_slots > 0:
                        dispatched = candidates[:available_slots]
                        wave_index += 1
                        await _event(
                            run_id,
                            "orchestrator_wave_scheduled",
                            {
                                "wave": wave_index,
                                "task_ids": dispatched,
                                "queued_ready_task_ids": candidates[available_slots:],
                                "max_parallel_worker_threads": limit,
                            },
                        )
                        for tid in dispatched:
                            retry_ids.discard(tid)
                            in_flight_ids.add(tid)
                            coro = run_task_node({**base_args, "task_id": tid})
                            active_tasks[asyncio.create_task(coro)] = tid

                if not active_tasks:
                    await _drain_tester()
                    pending_or_active = [
                        t.id
                        for t in tasks
                        if t.status
                        in (TaskStatus.PENDING, TaskStatus.IN_PROGRESS, TaskStatus.VERIFIED)
                    ]
                    return {
                        "status": "failed",
                        "error": (
                            "No dispatchable tasks remained; run is stalled with "
                            f"statuses={[(t.id, t.status.value) for t in tasks]} "
                            f"pending_or_active={pending_or_active}"
                        ),
                        "wave_index": wave_index,
                        "task_results": all_results,
                        "merged_task_ids": all_merged,
                        "escalated_task_ids": all_escalated,
                        "failed_task_ids": all_failed,
                        "tester_done": tester_done,
                        "tester_ok": tester_ok,
                    }

                wait_set: set[asyncio.Task[Any]] = set(active_tasks.keys())
                if tester_task is not None and not tester_task.done():
                    wait_set.add(tester_task)
                done, _ = await asyncio.wait(wait_set, return_when=asyncio.FIRST_COMPLETED)

                for finished in done:
                    if finished is tester_task:
                        try:
                            t_res = finished.result()
                            tester_done = bool(t_res.get("tester_done", True))
                            tester_ok = bool(t_res.get("tester_ok", False))
                        except Exception:  # noqa: BLE001
                            tester_done = True
                            tester_ok = False
                        tester_task = None
                        continue

                    tid = active_tasks.pop(finished, "")
                    in_flight_ids.discard(tid)
                    try:
                        res = finished.result()
                    except Exception as exc:  # noqa: BLE001
                        all_failed.append(tid)
                        all_results.append(
                            {"task_id": tid, "status": "failed", "error": str(exc)}
                        )
                        continue
                    all_results.extend(res.get("task_results") or [])
                    all_merged.extend(res.get("merged_task_ids") or [])
                    all_escalated.extend(res.get("escalated_task_ids") or [])
                    all_failed.extend(res.get("failed_task_ids") or [])
        finally:
            for t in list(active_tasks):
                if not t.done():
                    t.cancel()
            if tester_task is not None and not tester_task.done():
                tester_task.cancel()

    def route_after_schedule(state: SprintGraphState) -> str:
        status = str(state.get("status") or "")
        if status == "completed":
            return "finalize_run"
        if status == "escalated":
            return "escalation_gate"
        return "fail_run"

    async def escalation_gate_node(state: SprintGraphState) -> SprintGraphState:
        run_id = state["run_id"]
        if not bool(state.get("human_escalation", False)):
            return {}
        tasks = await store.list_tasks(run_id)
        escalated = [t.id for t in tasks if t.status == TaskStatus.ESCALATED]
        decision = interrupt(
            {
                "type": "task_escalation",
                "run_id": run_id,
                "escalated_tasks": escalated,
                "message": "Tasks exhausted retries; resume with {'action': 'retry'} or {'action': 'abort'}.",
            }
        )
        action = "abort"
        extra_retries = 2
        if isinstance(decision, dict):
            action = str(decision.get("action") or "abort")
            extra_retries = int(decision.get("extra_retries") or 2)
        elif isinstance(decision, str):
            action = decision
        if action in ("retry", "grant_retries"):
            retried: list[str] = []
            for task_id in escalated:
                try:
                    await engine.resume_escalated_task(
                        run_id, task_id, action="grant_retries", extra_retries=extra_retries
                    )
                    retried.append(task_id)
                except Exception as exc:  # noqa: BLE001
                    await _event(
                        run_id,
                        "orchestrator_escalation_resume_failed",
                        {"task_id": task_id, "error": str(exc)},
                        task_id=task_id,
                    )
            if retried:
                return {"retry_task_ids": retried, "status": "", "error": ""}
        return {"status": "failed", "error": "Escalated task(s) were not retried."}

    def route_after_escalation(state: SprintGraphState) -> str:
        if state.get("retry_task_ids") and not state.get("status"):
            return "schedule_wave"
        return "fail_run"

    async def finalize_run_node(state: SprintGraphState) -> SprintGraphState:
        run_id = state["run_id"]
        run = await store.get_run(run_id)
        if run is None:
            return {"status": "failed", "error": f"Run not found: {run_id}"}
        if engine._is_run_aborted(run):
            return {"status": RunStatus.ABORTED.value, "error": "Run aborted by user"}

        repo_path = Path(run.repo_path).resolve()
        cfg = load_config(repo_path)
        tasks = await store.list_tasks(run_id)
        stories = await store.list_stories(run_id)
        report_file = run_dir(repo_path, run_id) / "report.md"

        if run.status != RunStatus.COMPLETED:
            await store.update_run_status(run_id, RunStatus.INTEGRATING)
            wm = WorktreeManager(repo_path)

            # 1. Sync integration branch with base branch before visual verification & PR.
            try:
                synced, synced_sha = await asyncio.to_thread(
                    wm.sync_integration_branch,
                    run_id,
                    run.integration_branch,
                    cfg.defaults.base_branch,
                )
                if synced:
                    await _event(
                        run_id,
                        "pr_branch_synced",
                        {"base_branch": cfg.defaults.base_branch, "head_sha": synced_sha},
                    )
            except MergeConflictError as exc:
                await store.update_run_status(run_id, RunStatus.FAILED)
                await _event(
                    run_id,
                    "pr_sync_conflict",
                    {
                        "base_branch": cfg.defaults.base_branch,
                        "integration_branch": run.integration_branch,
                        "conflicting_files": exc.conflicting_files,
                    },
                )
                return {
                    "status": RunStatus.FAILED.value,
                    "error": f"Merge conflict syncing {run.integration_branch} with {cfg.defaults.base_branch}",
                    "pr_url": None,
                    "report_path": None,
                }

            async def _set_demo_recording(recording: bool) -> None:
                def _apply(m: dict[str, Any]) -> None:
                    if recording:
                        m["demo_recording"] = True
                        m["demo_status"] = "Verifying feature & recording demo…"
                    else:
                        m["demo_recording"] = False
                        m.pop("demo_status", None)

                async with metrics_lock:
                    await engine._mutate_metrics(run_id, _apply)

            async def _set_pr_creating(creating: bool) -> None:
                def _apply(m: dict[str, Any]) -> None:
                    if creating:
                        m["pr_creating"] = True
                        m["pr_status"] = "Preparing PR…"
                    else:
                        m["pr_creating"] = False
                        m.pop("pr_status", None)

                async with metrics_lock:
                    await engine._mutate_metrics(run_id, _apply)

            async def _append_exec_status(msg: str) -> None:
                async with metrics_lock:
                    await engine.record_run_output(
                        run_id, msg, role="status", task_id="", agent="executor"
                    )

            # 2. Stage A: Live Visual Verification + PR Video (Exec launches app, inspects
            #    frames, and fixes any visual/UX bugs directly on `integration_branch`).
            demos = []
            if cfg.demo.enabled and not await _is_aborted(run_id):
                await _set_demo_recording(True)
                await _append_exec_status("Verifying feature visually & recording demo video…")
                await _event(
                    run_id,
                    "pr_video_recording",
                    {"message": "Verifying feature & recording demo…"},
                )
                try:
                    latest_for_demo = await store.get_run(run_id) or run
                    loop = asyncio.get_running_loop()

                    def _demo_abort_check() -> bool:
                        fut = asyncio.run_coroutine_threadsafe(_is_aborted(run_id), loop)
                        try:
                            return bool(fut.result(timeout=5.0))
                        except Exception:  # noqa: BLE001
                            return False

                    demos = await asyncio.to_thread(
                        record_run_demos,
                        repo_path=repo_path,
                        run=latest_for_demo,
                        config=cfg,
                        worktree_manager=wm,
                        abort_check=_demo_abort_check,
                    )
                finally:
                    await _set_demo_recording(False)
                if demos:
                    recorded_ok = any(d.local_path or d.remote_url for d in demos)
                    if recorded_ok:
                        await _append_exec_status("✓ Visual verification & PR demo video ready.")
                    await _event(
                        run_id,
                        "demos_recorded",
                        {"demos": [d.model_dump(mode="json") for d in demos]},
                    )

            # 3. Stage B: Beyonder 2-Pass Code Quality / Slop Review on the complete
            #    `integration_branch` diff (including any visual bugfixes Exec just made!).
            if not await _is_aborted(run_id) and wm.branch_exists(run.integration_branch):
                provider = str(state.get("provider") or "")
                model = str(state.get("model") or "")
                thought_option_id = str(state.get("thought_option_id") or "thought_level")
                thought_level = state.get("thought_level")
                raw_timeout = state.get("timeout_seconds")
                timeout = float(raw_timeout) if raw_timeout is not None else None
                poll_interval = float(state.get("poll_interval") or 0.5)

                slop_wt = worktrees_dir(repo_path, run_id) / "_slop_final"
                slop_wt.parent.mkdir(parents=True, exist_ok=True)
                if slop_wt.exists():
                    await asyncio.to_thread(wm.remove_worktree, slop_wt)
                wt_add = await asyncio.to_thread(
                    wm._git,
                    ["worktree", "add", str(slop_wt), run.integration_branch],
                    check=False,
                )
                if wt_add.returncode == 0 and slop_wt.exists():
                    try:
                        combined_allowed: list[str] = []
                        for t in tasks:
                            for f in t.allowed_files or []:
                                if f not in combined_allowed:
                                    combined_allowed.append(f)
                        # Include any extra files Exec touched during visual bugfixes
                        diff_names = await asyncio.to_thread(
                            subprocess.run,
                            ["git", "diff", "--name-only", f"{run.base_commit}..HEAD"],
                            cwd=str(slop_wt),
                            stdin=subprocess.DEVNULL,
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            check=False,
                        )
                        for ln in (diff_names.stdout or "").splitlines():
                            rel = ln.strip()
                            if rel and rel not in combined_allowed:
                                combined_allowed.append(rel)

                        primary_task = tasks[0] if tasks else None
                        primary_tid = primary_task.id if primary_task else "final"
                        before_slop = await asyncio.to_thread(
                            analyze_worktree_slop,
                            slop_wt,
                            combined_allowed,
                            base_ref=run.base_commit or None,
                        )
                        await _event(
                            run_id,
                            "orchestrator_slop_checked",
                            {
                                "triggered": before_slop.triggered,
                                "score": before_slop.score,
                                "findings": before_slop.findings[:10],
                                "metrics": before_slop.metrics,
                            },
                            task_id=primary_tid,
                        )
                        if before_slop.triggered and not await _is_aborted(run_id):
                            await _append_beyonder_status(
                                run_id,
                                "Reviewing the merged diff for cleanup and anti-slop…",
                            )
                            if primary_task is not None:
                                await _update_task_status(
                                    run_id,
                                    primary_tid,
                                    "Beyonder reviewing code quality…",
                                )

                            def _snapshot_green() -> str:
                                wm.commit_all(
                                    slop_wt,
                                    f"machina({run_id}): pre-slop-cleanup snapshot",
                                )
                                head = subprocess.run(
                                    ["git", "rev-parse", "HEAD"],
                                    cwd=str(slop_wt),
                                    stdin=subprocess.DEVNULL,
                                    capture_output=True,
                                    text=True,
                                    encoding="utf-8",
                                    errors="replace",
                                    check=False,
                                )
                                return (head.stdout or "").strip()

                            current_best_sha = ""

                            def _revert_to(sha: str) -> None:
                                if not sha:
                                    return
                                subprocess.run(
                                    ["git", "reset", "--hard", sha],
                                    cwd=str(slop_wt),
                                    stdin=subprocess.DEVNULL,
                                    capture_output=True,
                                    check=False,
                                )
                                subprocess.run(
                                    ["git", "clean", "-fd"],
                                    cwd=str(slop_wt),
                                    stdin=subprocess.DEVNULL,
                                    capture_output=True,
                                    check=False,
                                )

                            latest_m = ((await store.get_run(run_id)) or run).baseline_metrics or {}
                            exec_tid = (
                                str(latest_m.get("exec_thread_id") or "").strip()
                                or await _resolve_saved_slot(repo_path, run_id, "exec")
                            )
                            workers_m = latest_m.get("orchestrator_workers") or {}
                            code_review_thread_id = await _get_beyonder_tid(repo_path, run_id)
                            if not code_review_thread_id and isinstance(workers_m, dict):
                                for wk, wv in workers_m.items():
                                    if (
                                        str(wk).startswith("code-review:")
                                        and isinstance(wv, dict)
                                        and wv.get("thread_id")
                                    ):
                                        code_review_thread_id = str(wv["thread_id"]).strip()
                                        break
                            contract_path = run_dir(repo_path, run_id) / "contract.md"
                            contract_text = (
                                contract_path.read_text(encoding="utf-8")
                                if contract_path.exists()
                                else ""
                            )

                            try:
                                pre_cleanup_sha = await asyncio.to_thread(_snapshot_green)
                                current_best_sha = pre_cleanup_sha
                                reviewer_prompt = build_slop_reviewer_prompt(
                                    run_id=run_id,
                                    task_id=primary_tid,
                                    worktree_path=str(slop_wt),
                                    allowed_files=combined_allowed,
                                    contract=contract_text,
                                    slop_summary=before_slop.format_summary(),
                                )
                                prev_slop_rev_run_id = ""
                                if code_review_thread_id:
                                    with contextlib.suppress(Exception):
                                        prev_sr = await rt.snapshot(code_review_thread_id)
                                        prev_slop_rev_run_id = str(
                                            getattr(prev_sr, "latest_run_id", "") or ""
                                        )
                                rev_disp = await rt.dispatch(
                                    repo_path=slop_wt,
                                    title=f"[beyonder {primary_tid}] {(run.title or run_id)[:32]}",
                                    prompt_text=reviewer_prompt,
                                    existing_thread_id=code_review_thread_id or None,
                                    provider=provider,
                                    model=model,
                                    thought_option_id=thought_option_id,
                                    thought_level=thought_level,
                                )
                                rev_tid = str(rev_disp.thread_id or code_review_thread_id or "")
                                reviewer_feedback = ""
                                if rev_tid:
                                    code_review_thread_id = rev_tid
                                    await _remember_beyonder_tid(run_id, rev_tid)
                                    await _set_worker(
                                        run_id,
                                        f"code-review:{primary_tid}",
                                        role="code_review",
                                        task_id=primary_tid,
                                        thread_id=rev_tid,
                                        status="running",
                                        before_score=before_slop.score,
                                    )
                                    await _event(
                                        run_id,
                                        "orchestrator_slop_reviewer_dispatched",
                                        {"thread_id": rev_tid, "before_score": before_slop.score},
                                        task_id=primary_tid,
                                    )
                                    rev_snap = await rt.wait(
                                        rev_tid,
                                        timeout_seconds=timeout,
                                        poll_interval=poll_interval,
                                        abort_check=lambda: _is_aborted(run_id),
                                        reason=f"Machina run aborted during slop review for {run_id}",
                                        previous_run_id=prev_slop_rev_run_id,
                                    )
                                    await _set_worker(
                                        run_id,
                                        f"code-review:{primary_tid}",
                                        status=rev_snap.status,
                                    )
                                    if rev_snap.is_success:
                                        reviewer_feedback = _extract_last_assistant_text(
                                            getattr(rev_snap, "raw", None)
                                        )

                                if reviewer_feedback and not await _is_aborted(run_id):
                                    current_best_slop = before_slop
                                    initial_slop = before_slop
                                    active_feedback = reviewer_feedback
                                    any_accepted = False
                                    last_reason = ""

                                    max_slop_passes = get_run_mode_policy(
                                        run, fast_mode=bool(state.get("fast_mode"))
                                    ).max_slop_passes
                                    for slop_attempt in range(1, max_slop_passes + 1):
                                        if await _is_aborted(run_id):
                                            break
                                        await _append_exec_status(
                                            f"Refining code quality (pass {slop_attempt}/{max_slop_passes})…"
                                        )
                                        if primary_task is not None:
                                            await _update_task_status(
                                                run_id,
                                                primary_tid,
                                                f"Refining code quality (pass {slop_attempt}/{max_slop_passes})…",
                                            )
                                        prev_exec_run_id = ""
                                        if exec_tid:
                                            with contextlib.suppress(Exception):
                                                prev_snap = await rt.snapshot(exec_tid)
                                                prev_exec_run_id = str(
                                                    getattr(prev_snap, "latest_run_id", "") or ""
                                                )
                                        cleanup_prompt = build_slop_cleanup_prompt(
                                            run_id=run_id,
                                            task_id=primary_tid,
                                            worktree_path=str(slop_wt),
                                            allowed_files=combined_allowed,
                                            reviewer_feedback=active_feedback,
                                        )
                                        clean_disp = await rt.dispatch(
                                            repo_path=slop_wt,
                                            title=f"[exec {primary_tid}] {(run.title or run_id)[:38]}",
                                            prompt_text=cleanup_prompt,
                                            existing_thread_id=exec_tid or None,
                                            provider=provider,
                                            model=model,
                                            thought_option_id=thought_option_id,
                                            thought_level=thought_level,
                                        )
                                        clean_tid = str(clean_disp.thread_id or exec_tid)
                                        if clean_tid:
                                            exec_tid = clean_tid
                                        clean_snap = await rt.wait(
                                            clean_tid,
                                            timeout_seconds=timeout,
                                            poll_interval=poll_interval,
                                            abort_check=lambda: _is_aborted(run_id),
                                            reason=f"Machina run aborted during slop cleanup for {run_id}",
                                            previous_run_id=prev_exec_run_id,
                                        )

                                        keep_cleanup = False
                                        after_slop = current_best_slop
                                        reverify_passed = False
                                        reverify_trace = ""
                                        if clean_snap.is_success:
                                            await _append_exec_status(
                                                f"Re-checking quality & tests after cleanup (pass {slop_attempt}/{max_slop_passes})…"
                                            )
                                            if primary_task is not None:
                                                await _update_task_status(
                                                    run_id,
                                                    primary_tid,
                                                    f"Re-checking quality & tests after cleanup (pass {slop_attempt}/{max_slop_passes})…",
                                                )
                                            after_slop = await asyncio.to_thread(
                                                analyze_worktree_slop,
                                                slop_wt,
                                                combined_allowed,
                                                base_ref=run.base_commit or None,
                                            )
                                            latest_run = await store.get_run(run_id)
                                            if latest_run is not None and primary_task is not None:
                                                reverify_task = primary_task.model_copy(
                                                    update={"allowed_files": combined_allowed}
                                                )
                                                reverify_gate = await asyncio.to_thread(
                                                    evaluate_dod,
                                                    run_id=run_id,
                                                    repo_path=repo_path,
                                                    profile=latest_run.profile,
                                                    base_ref=latest_run.base_commit,
                                                    task=reverify_task,
                                                    worktree_path=slop_wt,
                                                    config=cfg,
                                                    baseline_metrics=latest_run.baseline_metrics,
                                                    gate_type=GateType.DOD,
                                                    docker_runner=engine.docker_runner,
                                                    worktree_manager=wm,
                                                )
                                                await store.record_gate_run(reverify_gate)
                                                reverify_passed = bool(reverify_gate.passed)
                                                reverify_trace = str(
                                                    reverify_gate.sanitized_trace or ""
                                                )[:600]
                                            keep_cleanup = reverify_passed and (
                                                after_slop.score < current_best_slop.score
                                                or (
                                                    slop_attempt > 1
                                                    and any_accepted
                                                    and after_slop.score <= current_best_slop.score
                                                )
                                            )

                                        if keep_cleanup:
                                            any_accepted = True
                                            current_best_slop = after_slop
                                            current_best_sha = await asyncio.to_thread(
                                                _snapshot_green
                                            )
                                            if slop_attempt < max_slop_passes and not await _is_aborted(run_id):
                                                await _append_beyonder_status(
                                                    run_id,
                                                    f"Re-checking the refactored diff (pass {slop_attempt}/{max_slop_passes})…",
                                                )
                                                prev_rerev_id = ""
                                                if code_review_thread_id:
                                                    with contextlib.suppress(Exception):
                                                        prev_rr = await rt.snapshot(
                                                            code_review_thread_id
                                                        )
                                                        prev_rerev_id = str(
                                                            getattr(prev_rr, "latest_run_id", "")
                                                            or ""
                                                        )
                                                rerev_prompt = (
                                                    f"Pass {slop_attempt}/2 refactoring for run `{run_id}` "
                                                    f"PASSED all Docker DoD & holdout tests "
                                                    f"(slop score: {initial_slop.score} -> {after_slop.score}).\n\n"
                                                    f"Inspect the refactored files in `{slop_wt}` "
                                                    f"(allowed_files={combined_allowed}).\n"
                                                    "If the code is now clean and ready for PR, reply with "
                                                    "ONLY `LGTM`.\n"
                                                    "Otherwise, reply with a concise bulleted list of the final "
                                                    "changes Exec should make in pass 2/2."
                                                )
                                                rerev_feedback = ""
                                                with contextlib.suppress(Exception):
                                                    rerev_disp = await rt.dispatch(
                                                        repo_path=slop_wt,
                                                        title=f"[beyonder {primary_tid}] {(run.title or run_id)[:32]}",
                                                        prompt_text=rerev_prompt,
                                                        existing_thread_id=code_review_thread_id
                                                        or None,
                                                        provider=provider,
                                                        model=model,
                                                        thought_option_id=thought_option_id,
                                                        thought_level=thought_level,
                                                    )
                                                    rerev_tid = str(
                                                        rerev_disp.thread_id
                                                        or code_review_thread_id
                                                        or ""
                                                    )
                                                    if rerev_tid:
                                                        code_review_thread_id = rerev_tid
                                                        rerev_snap = await rt.wait(
                                                            rerev_tid,
                                                            timeout_seconds=timeout,
                                                            poll_interval=poll_interval,
                                                            abort_check=lambda: _is_aborted(run_id),
                                                            reason=f"Machina run aborted during Beyonder re-review for {run_id}",
                                                            previous_run_id=prev_rerev_id,
                                                        )
                                                        if rerev_snap.is_success:
                                                            rerev_feedback = (
                                                                _extract_last_assistant_text(
                                                                    getattr(rerev_snap, "raw", None)
                                                                ).strip()
                                                            )

                                                rerev_low = rerev_feedback.lower().strip(" .!`*")
                                                is_lgtm = (
                                                    not rerev_low
                                                    or rerev_low == "lgtm"
                                                    or rerev_low.startswith("lgtm")
                                                    or "no further changes" in rerev_low
                                                )
                                                if is_lgtm and not after_slop.triggered:
                                                    break
                                                if is_lgtm and after_slop.triggered:
                                                    active_feedback = (
                                                        f"{reviewer_feedback}\n\n"
                                                        f"Attempt {slop_attempt} improved slop score "
                                                        f"({initial_slop.score} -> {after_slop.score}), "
                                                        "but remaining static slop findings must still be resolved:\n"
                                                        f"{after_slop.format_summary()}"
                                                    )
                                                else:
                                                    active_feedback = rerev_feedback
                                            elif not after_slop.triggered:
                                                break
                                        else:
                                            await asyncio.to_thread(_revert_to, current_best_sha)
                                            last_reason = (
                                                "re-verification failed"
                                                if not reverify_passed
                                                else (
                                                    f"slop score did not decrease "
                                                    f"({current_best_slop.score} -> {after_slop.score})"
                                                )
                                            )
                                            if slop_attempt < 2:
                                                trace_note = (
                                                    f"\nFailure trace:\n{reverify_trace}"
                                                    if reverify_trace
                                                    else ""
                                                )
                                                active_feedback = (
                                                    f"{reviewer_feedback}\n\n"
                                                    f"RETRY MANDATORY CLEANUP (attempt 2/2): Previous cleanup "
                                                    f"was reverted because {last_reason}. Finish EVERY item "
                                                    f"completely and ensure all tests pass.{trace_note}"
                                                )

                                    if any_accepted:
                                        await _set_worker(
                                            run_id,
                                            f"slop-reviewer:{primary_tid}",
                                            status="accepted",
                                            before_score=initial_slop.score,
                                            after_score=current_best_slop.score,
                                        )
                                        await _event(
                                            run_id,
                                            "orchestrator_slop_cleaned",
                                            {
                                                "before_score": initial_slop.score,
                                                "after_score": current_best_slop.score,
                                                "before_metrics": initial_slop.metrics,
                                                "after_metrics": current_best_slop.metrics,
                                            },
                                            task_id=primary_tid,
                                        )
                                    else:
                                        await _set_worker(
                                            run_id,
                                            f"slop-reviewer:{primary_tid}",
                                            status="reverted",
                                            before_score=initial_slop.score,
                                            after_score=current_best_slop.score,
                                        )
                                        await _event(
                                            run_id,
                                            "orchestrator_slop_reverted",
                                            {
                                                "reason": last_reason
                                                or "cleanup did not improve slop",
                                                "before_score": initial_slop.score,
                                                "after_score": current_best_slop.score,
                                            },
                                            task_id=primary_tid,
                                        )
                            except T3ThreadCancelled as exc:
                                await asyncio.to_thread(_revert_to, current_best_sha)
                                return {
                                    "status": RunStatus.ABORTED.value,
                                    "error": str(exc),
                                }
                            except T3ThreadTimeout as exc:
                                await asyncio.to_thread(_revert_to, current_best_sha)
                                await _event(
                                    run_id,
                                    "orchestrator_slop_review_timeout",
                                    {"error": str(exc)[:400]},
                                    task_id=primary_tid,
                                )
                            except Exception as exc:  # noqa: BLE001
                                await asyncio.to_thread(_revert_to, current_best_sha)
                                await _event(
                                    run_id,
                                    "orchestrator_slop_review_failed",
                                    {"error": str(exc)[:400]},
                                    task_id=primary_tid,
                                )
                            finally:
                                if primary_task is not None:
                                    await _update_task_status(
                                        run_id,
                                        primary_tid,
                                        "Verified & merged into integration branch",
                                    )
                    finally:
                        await asyncio.to_thread(wm.remove_worktree, slop_wt)

            # 4. Stage C: Write final report & open/update PR, then mark COMPLETED.
            if await _is_aborted(run_id):
                return {"status": RunStatus.ABORTED.value, "error": "Run aborted by user"}

            run_final = await store.get_run(run_id) or run
            tasks_final = await store.list_tasks(run_id)
            gate_runs_final = await store.list_gate_runs(run_id)
            report_file = await asyncio.to_thread(
                write_report,
                repo_path=repo_path,
                run=run_final.model_copy(update={"status": RunStatus.COMPLETED}),
                stories=stories,
                tasks=tasks_final,
                gate_runs=gate_runs_final,
                demos=demos,
            )
            await _set_pr_creating(True)
            await _append_exec_status("Preparing Pull Request…")
            await _event(
                run_id,
                "pr_creating",
                {"message": "Preparing PR…", "report_path": str(report_file)},
            )
            try:
                pr_url = await asyncio.to_thread(
                    open_github_pr,
                    repo_path=repo_path,
                    integration_branch=run_final.integration_branch,
                    base_branch=cfg.defaults.base_branch,
                    title=build_pr_title(run_final, stories),
                    report_path=report_file,
                )
            finally:
                await _set_pr_creating(False)
            if pr_url:
                await store.set_run_pr_url(run_id, pr_url)
                await _append_exec_status(f"✓ Pull Request opened: {pr_url}")
            await store.update_run_status(run_id, RunStatus.COMPLETED)
            await _event(
                run_id,
                "run_completed",
                {"report_path": str(report_file), "pr_url": pr_url},
            )

        run = await store.get_run(run_id) or run
        tasks = await store.list_tasks(run_id)
        status = run.status.value
        if run.status == RunStatus.COMPLETED:
            await _set_metric(run_id, "orchestrator_state", "completed")
            await _event(
                run_id,
                "orchestrator_completed",
                {
                    "status": status,
                    "pr_url": run.pr_url,
                    "merged_tasks": [t.id for t in tasks if t.status == TaskStatus.MERGED],
                    "report_path": str(report_file) if report_file.exists() else None,
                },
            )
        return {
            "status": status,
            "error": "" if run.status == RunStatus.COMPLETED else str(state.get("error") or ""),
            "pr_url": run.pr_url,
            "report_path": str(report_file) if report_file.exists() else None,
        }

    async def fail_run_node(state: SprintGraphState) -> SprintGraphState:
        run_id = state["run_id"]
        run = await store.get_run(run_id)
        if run is None:
            return {"status": "failed", "error": state.get("error") or f"Run not found: {run_id}"}
        if engine._is_run_aborted(run):
            status = RunStatus.ABORTED.value
        elif run.status == RunStatus.COMPLETED:
            status = RunStatus.COMPLETED.value
        else:
            await store.update_run_status(run_id, RunStatus.FAILED)
            status = RunStatus.FAILED.value
        if str(state.get("status") or "") == "aborted" and run.status not in (
            RunStatus.ABORTED,
            RunStatus.COMPLETED,
        ):
            await store.update_run_status(run_id, RunStatus.ABORTED)
            status = RunStatus.ABORTED.value
        tasks = await store.list_tasks(run_id)
        error_text = str(state.get("error") or "")
        await _set_metric(run_id, "orchestrator_state", status)
        await _event(
            run_id,
            "orchestrator_failed",
            {
                "status": status,
                "error": error_text[:800],
                "tasks": [(t.id, t.status.value) for t in tasks],
                "failed_task_ids": state.get("failed_task_ids") or [],
                "escalated_task_ids": state.get("escalated_task_ids") or [],
            },
        )
        # Ensure no stray worker threads survive a terminal failure.
        with contextlib.suppress(Exception):
            await rt.interrupt_active(reason="Machina orchestration failed")
        return {"status": status, "error": error_text, "pr_url": run.pr_url}

    builder = StateGraph(SprintGraphState)
    builder.add_node("prepare_plan", prepare_plan_node)
    builder.add_node("approve_plan", approve_plan_node)
    builder.add_node("start_sprint", start_sprint_node)
    builder.add_node("schedule_wave", schedule_wave_node)
    builder.add_node("escalation_gate", escalation_gate_node)
    builder.add_node("finalize_run", finalize_run_node)
    builder.add_node("fail_run", fail_run_node)

    def route_after_approve(state: SprintGraphState) -> str:
        if state.get("status") in ("failed", "aborted"):
            return "fail_run"
        if state.get("plan_status") == "revise":
            return "prepare_plan"
        return "start_sprint"

    builder.add_edge(START, "prepare_plan")
    builder.add_edge("prepare_plan", "approve_plan")
    builder.add_conditional_edges(
        "approve_plan",
        route_after_approve,
        {
            "prepare_plan": "prepare_plan",
            "start_sprint": "start_sprint",
            "fail_run": "fail_run",
        },
    )
    builder.add_edge("start_sprint", "schedule_wave")
    builder.add_conditional_edges(
        "schedule_wave",
        route_after_schedule,
        {
            "finalize_run": "finalize_run",
            "fail_run": "fail_run",
            "escalation_gate": "escalation_gate",
        },
    )
    builder.add_conditional_edges(
        "escalation_gate",
        route_after_escalation,
        {"schedule_wave": "schedule_wave", "fail_run": "fail_run"},
    )
    builder.add_edge("finalize_run", END)
    builder.add_edge("fail_run", END)

    return builder.compile(checkpointer=checkpointer)


async def resume_sprint_graph(
    graph: Any,
    run_id: str,
    resume_value: Any,
    *,
    iteration: int = 1,
) -> dict[str, Any]:
    """Resume a paused sprint graph interrupt (`approval` / `escalation`)."""
    config = {"configurable": {"thread_id": sprint_thread_id(run_id, iteration)}}
    return await graph.ainvoke(Command(resume=resume_value), config=config)
