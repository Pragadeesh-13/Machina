"""Lifecycle, planning, tester, scheduling, escalation, and failure nodes for `sprint_graph`."""

from __future__ import annotations

import asyncio
import contextlib
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from langgraph.types import interrupt as _default_interrupt

from machina.config import holdouts_dir, load_config, run_dir
from machina.gates.dag import is_dag_complete
from machina.graphs.sprint_context import (
    POST_PLAN_STATUSES,
    SprintContext,
    SprintGraphState,
    _append_plan_revision_turns,
    _parse_plan_approval_decision,
)
from machina.graphs.sprint_task_runner import run_task_node
from machina.models import RunProfile, RunRecord, RunStatus, TaskStatus, get_run_mode_policy
from machina.sandbox.worktree import WorktreeManager
from machina.t3_runtime import T3ThreadCancelled, T3ThreadTimeout
from machina.workers.t3_prompts import (
    build_beyonder_fast_split_prompt,
    build_plan_prompt,
    build_plan_revision_prompt,
    build_tester_prompt,
)


def _call_interrupt(payload: dict[str, Any]) -> Any:
    """Invoke `interrupt` via `machina.graphs.sprint_graph` so test monkeypatches apply."""
    mod = sys.modules.get("machina.graphs.sprint_graph")
    fn = getattr(mod, "interrupt", _default_interrupt) if mod is not None else _default_interrupt
    return fn(payload)


def _derive_run_title(raw_title: str, intent: str, run_id: str) -> str:
    clean = raw_title.strip()
    if clean:
        return clean
    first_line = next(
        (ln.strip().lstrip("#").strip() for ln in intent.splitlines() if ln.strip()),
        "",
    )
    return (first_line or run_id)[:60]


async def _ensure_sprint_run(
    ctx: SprintContext,
    state: SprintGraphState,
    repo_path: Path,
) -> tuple[RunRecord | None, SprintGraphState | None]:
    run_id = state["run_id"]
    run = await ctx.store.get_run(run_id)
    if run is not None:
        return run, None

    intent = str(state.get("intent") or "").strip()
    if not intent:
        return None, {
            "status": "failed",
            "error": f"Run {run_id} does not exist and no intent was provided.",
        }
    config = load_config(repo_path)
    profile = RunProfile(state.get("profile") or RunProfile.FEATURE.value)
    wm = WorktreeManager(repo_path)
    base_commit = await asyncio.to_thread(wm.resolve_base_commit, config.defaults.base_branch)
    title = _derive_run_title(str(state.get("title") or ""), intent, run_id)
    await ctx.store.create_run(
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
    await ctx.emit_event(
        run_id,
        "orchestrator_run_created",
        {"profile": profile.value, "intent_preview": intent[:200]},
    )
    return await ctx.store.get_run(run_id), None


def _plan_already_ready(
    run: RunRecord,
    tasks: list[Any],
    intent_text: str,
    require_approval: bool,
) -> bool:
    if require_approval:
        return run.status in (RunStatus.AWAITING_APPROVAL, *POST_PLAN_STATUSES) or (
            bool(tasks) and not intent_text
        )
    return bool(tasks) and not intent_text


def _plan_branch_hint(run: RunRecord) -> str:
    if run.integration_branch and run.integration_branch not in ("pending", "fast"):
        return run.integration_branch
    return ""


async def _build_standard_plan_prompt(
    ctx: SprintContext,
    state: SprintGraphState,
    run: RunRecord,
    repo_path: Path,
    intent: str,
    existing_branch: str,
) -> tuple[str, str]:
    run_metrics = dict(run.baseline_metrics or {})
    existing_tid = (
        str(state.get("plan_thread_id") or run_metrics.get("plan_thread_id") or "").strip()
        or await ctx.resolve_saved_slot(repo_path, run.id, "plan")
    )
    is_revision = str(state.get("plan_status") or "") == "revise"
    revision_feedback = str(state.get("revision_feedback") or "").strip()
    if is_revision and existing_tid and revision_feedback:
        prompt = build_plan_revision_prompt(
            run_id=run.id,
            repo_path=str(repo_path),
            profile=run.profile.value,
            feedback=revision_feedback,
        )
    else:
        prompt = build_plan_prompt(
            run_id=run.id,
            repo_path=str(repo_path),
            profile=run.profile.value,
            intent=intent,
            title=run.title,
            iteration=run.iteration,
            existing_branch=existing_branch,
        )
    return existing_tid, prompt


async def _build_plan_dispatch_inputs(
    ctx: SprintContext,
    state: SprintGraphState,
    run: RunRecord,
    repo_path: Path,
    intent: str,
    policy: Any,
) -> tuple[str, str, str]:
    existing_branch = _plan_branch_hint(run)
    if policy.is_fast:
        title_prefix = f"[beyonder:fast-split] {(run.title or run.id)[:30]}"
        existing_tid = await ctx.get_beyonder_tid(repo_path, run.id)
        prompt = build_beyonder_fast_split_prompt(
            run_id=run.id,
            repo_path=str(repo_path),
            profile=run.profile.value,
            intent=intent,
            title=run.title,
            iteration=run.iteration,
            existing_branch=existing_branch,
        )
        return title_prefix, existing_tid, prompt

    title_prefix = f"[plan:{run.profile.value}] {(run.title or run.id)[:38]}"
    existing_tid, prompt = await _build_standard_plan_prompt(
        ctx, state, run, repo_path, intent, existing_branch
    )
    return title_prefix, existing_tid, prompt


async def _record_plan_dispatched(
    ctx: SprintContext,
    state: SprintGraphState,
    run_id: str,
    tid: str,
    policy: Any,
) -> None:
    await ctx.set_metric(run_id, "plan_thread_id", tid)
    await ctx.set_metric(run_id, "orchestrator_state", policy.lead_orchestrator_state)
    if policy.is_fast:
        await ctx.remember_beyonder_tid(run_id, tid)
        await ctx.emit_event(
            run_id,
            "orchestrator_code_review_dispatched",
            {"thread_id": tid, "role": "beyonder_fast_split"},
        )
        await ctx.append_beyonder_status(
            run_id, "Reading the repo and splitting this into parallel tasks…"
        )
    await ctx.emit_event(
        run_id,
        "orchestrator_plan_dispatched",
        {
            "thread_id": tid,
            "provider": state.get("provider", ""),
            "model": state.get("model", ""),
        },
    )


async def _run_plan_dispatch_and_finalize(
    ctx: SprintContext,
    state: SprintGraphState,
    run: RunRecord,
    repo_path: Path,
    intent_text: str,
    policy: Any,
) -> SprintGraphState:
    run_id = run.id
    title_prefix, existing_tid, prompt = await _build_plan_dispatch_inputs(
        ctx, state, run, repo_path, intent_text, policy
    )
    dispatched_tid = ""

    async def _on_plan_tid(tid: str) -> None:
        nonlocal dispatched_tid
        dispatched_tid = tid
        await _record_plan_dispatched(ctx, state, run_id, tid, policy)

    raw_timeout = state.get("timeout_seconds")
    timeout = float(raw_timeout) if raw_timeout is not None else None
    try:
        plan_tid, snapshot = await ctx.dispatch_and_wait(
            run_id=run_id,
            repo_path=repo_path,
            title=title_prefix,
            prompt_text=prompt,
            worker_key=policy.lead_worker_key,
            worker_role=policy.lead_agent,
            existing_thread_id=existing_tid or None,
            provider=str(state.get("provider") or ""),
            model=str(state.get("model") or ""),
            thought_option_id=str(state.get("thought_option_id") or "thought_level"),
            thought_level=state.get("thought_level"),
            timeout_seconds=timeout,
            poll_interval=float(state.get("poll_interval") or 0.5),
            abort_reason="Machina run aborted during planning",
            on_thread_id=_on_plan_tid,
        )
    except T3ThreadCancelled as exc:
        await ctx.set_worker(run_id, "planner", status="cancelled")
        await ctx.emit_event(run_id, "orchestrator_plan_cancelled", {"thread_id": dispatched_tid})
        return {"status": "aborted", "error": str(exc)}
    except T3ThreadTimeout as exc:
        await ctx.set_worker(run_id, "planner", status="timeout")
        await ctx.emit_event(
            run_id, "orchestrator_plan_timeout", {"thread_id": dispatched_tid, "error": str(exc)}
        )
        return {"status": "failed", "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        await ctx.emit_event(run_id, "orchestrator_plan_dispatch_failed", {"error": str(exc)})
        return {"status": "failed", "error": f"Planner dispatch failed: {exc}"}

    return await _verify_plan_submitted(ctx, run_id, plan_tid, snapshot, policy)


async def prepare_plan_node(ctx: SprintContext, state: SprintGraphState) -> SprintGraphState:
    """Create run if missing and run the Planner / Beyonder fast-split thread when needed."""
    run_id = state["run_id"]
    repo_path = Path(state["repo_path"]).resolve()
    from machina.repo_setup import ensure_repo_config

    await asyncio.to_thread(ensure_repo_config, repo_path)
    run, early_err = await _ensure_sprint_run(ctx, state, repo_path)
    if early_err is not None:
        return early_err
    assert run is not None
    if await ctx.is_aborted(run_id):
        return {"status": "aborted"}

    tasks = await ctx.store.list_tasks(run_id)
    intent_text = str(state.get("intent") or "").strip()
    policy = get_run_mode_policy(run, fast_mode=bool(state.get("fast_mode")))
    if _plan_already_ready(run, tasks, intent_text, policy.require_approval):
        return {
            "repo_path": str(repo_path),
            "profile": run.profile.value,
            "plan_status": run.status.value,
        }
    if not intent_text:
        return {
            "status": "failed",
            "error": (
                f"Run {run_id} is still in planning with no tasks; pass an intent "
                "or submit a plan before orchestrating."
            ),
        }
    return await _run_plan_dispatch_and_finalize(ctx, state, run, repo_path, intent_text, policy)


async def _verify_plan_submitted(
    ctx: SprintContext,
    run_id: str,
    plan_tid: str,
    snapshot: Any,
    policy: Any,
) -> SprintGraphState:
    refreshed = await ctx.store.get_run(run_id)
    tasks = await ctx.store.list_tasks(run_id)
    planned = bool(tasks) and refreshed is not None and refreshed.status in (
        RunStatus.AWAITING_APPROVAL,
        *POST_PLAN_STATUSES,
    )
    if not planned:
        detail = snapshot.error or (
            f"planner thread finished with status={snapshot.status} "
            "without submitting a plan via machina_submit_plan"
        )
        await ctx.emit_event(
            run_id,
            "orchestrator_plan_failed",
            {"thread_id": plan_tid, "status": snapshot.status, "detail": detail},
        )
        return {"status": "failed", "error": detail, "plan_thread_id": plan_tid}

    await ctx.emit_event(
        run_id,
        "orchestrator_plan_completed",
        {"thread_id": plan_tid, "task_ids": [t.id for t in tasks]},
    )
    if policy.is_fast:
        t_labels = ", ".join(t.id for t in tasks)
        await ctx.append_beyonder_status(
            run_id, f"Split into {len(tasks)} task(s) ({t_labels}) — handing off to Tester & Exec."
        )
    return {
        "plan_thread_id": plan_tid,
        "plan_status": refreshed.status.value if refreshed else "awaiting_approval",
    }


async def _request_human_plan_approval(
    ctx: SprintContext,
    state: SprintGraphState,
    run: RunRecord,
    tasks: list[Any],
) -> SprintGraphState | None:
    decision = _call_interrupt(
        {
            "type": "await_plan_approval",
            "run_id": run.id,
            "status": run.status.value,
            "tasks": [{"id": t.id, "title": t.title} for t in tasks],
        }
    )
    approved, action, feedback = _parse_plan_approval_decision(decision)
    if not approved and (action == "revise" or feedback):
        return await _handle_plan_revision(ctx, state, run, feedback)
    if not approved:
        await ctx.store.update_run_status(run.id, RunStatus.ABORTED)
        await ctx.emit_event(run.id, "orchestrator_plan_rejected", {})
        return {"status": "aborted"}
    return None


async def approve_plan_node(ctx: SprintContext, state: SprintGraphState) -> SprintGraphState:
    """Pause for human plan approval (or auto-approve) and handle plan revision feedback."""
    if state.get("status") in ("failed", "aborted"):
        return {}
    run, err = await ctx.load_run_or_fail(state)
    if err is not None:
        return err
    assert run is not None
    if run.status in POST_PLAN_STATUSES:
        return {}
    if await ctx.is_aborted(run.id):
        return {"status": "aborted"}

    tasks = await ctx.store.list_tasks(run.id)
    if not tasks:
        return {"status": "failed", "error": "Cannot execute a run with no tasks."}

    policy = get_run_mode_policy(run, fast_mode=bool(state.get("fast_mode")))
    user_approved = (
        bool((run.baseline_metrics or {}).get("user_approved")) or not policy.require_approval
    )
    if not bool(state.get("auto_approve", False)) and not user_approved:
        outcome = await _request_human_plan_approval(ctx, state, run, tasks)
        if outcome is not None:
            return outcome

    if run.is_pre_execution:
        result = await ctx.engine.approve_run(run.id, approved=True)
        await ctx.emit_event(
            run.id,
            "orchestrator_plan_approved",
            {"ready_tasks": result.get("ready_tasks", []), "status": result.get("status")},
        )
    return {"plan_status": "approved"}


async def _handle_plan_revision(
    ctx: SprintContext,
    state: SprintGraphState,
    run: RunRecord,
    feedback: str,
) -> SprintGraphState:
    run_id = run.id
    updated_metrics = _append_plan_revision_turns(run.baseline_metrics, feedback)
    if updated_metrics is not None:
        await ctx.store.update_run_metrics(run_id, updated_metrics)
    base_intent = str(state.get("intent") or "").strip()
    revised_intent = (
        f"{base_intent}\n\nRequested plan changes:\n{feedback}"
        if base_intent and feedback
        else (feedback or base_intent)
    )
    await ctx.store.update_run_status(run_id, RunStatus.PLANNING)
    await ctx.emit_event(
        run_id, "orchestrator_plan_revision_requested", {"feedback": feedback[:500]}
    )
    return {
        "intent": revised_intent,
        "plan_status": "revise",
        "revision_feedback": feedback,
    }


def route_after_approve(state: SprintGraphState) -> str:
    if state.get("status") in ("failed", "aborted"):
        return "fail_run"
    if state.get("plan_status") == "revise":
        return "prepare_plan"
    return "start_sprint"


async def start_sprint_node(ctx: SprintContext, state: SprintGraphState) -> SprintGraphState:
    """Launch the background Tester holdout-authoring thread unless holdouts are already ready."""
    if state.get("status") in ("failed", "aborted"):
        return {}
    run, err = await ctx.load_run_or_fail(state)
    if err is not None:
        return err
    assert run is not None
    if await ctx.is_aborted(run.id):
        return {"status": "aborted"}
    if run.status == RunStatus.COMPLETED:
        return {"status": "completed"}

    tasks = await ctx.store.list_tasks(run.id)
    metrics = dict(run.baseline_metrics or {})
    ready_set = {str(t) for t in (metrics.get("holdouts_ready_tasks") or []) if str(t)}
    all_ids = {t.id for t in tasks}
    if tasks and (
        str(metrics.get("holdouts_status") or "").strip().lower() == "ready"
        or all_ids.issubset(ready_set)
    ):
        await ctx.set_metric(run.id, "orchestrator_tester_done", True)
        await ctx.set_metric(run.id, "orchestrator_tester_ok", True)
        return {"tester_done": True, "tester_ok": True, "tester_thread_id": ""}

    return await _dispatch_tester_thread(ctx, state, run, tasks, all_ids)


async def _mark_tester_failed_dispatch(ctx: SprintContext, run_id: str) -> SprintGraphState:
    await ctx.set_metric(run_id, "orchestrator_tester_done", True)
    await ctx.set_metric(run_id, "orchestrator_tester_ok", False)
    return {"tester_done": True, "tester_ok": False, "tester_thread_id": ""}


async def _build_tester_prompt_for_run(
    ctx: SprintContext,
    repo_path: Path,
    run_id: str,
    tasks: list[Any],
) -> str:
    contract_file = run_dir(repo_path, run_id) / "contract.md"
    contract = contract_file.read_text(encoding="utf-8") if contract_file.exists() else ""
    stories = await ctx.store.list_stories(run_id)
    return build_tester_prompt(
        run_id=run_id,
        repo_path=str(repo_path),
        holdouts_dir=str(holdouts_dir(repo_path, run_id)),
        tasks=[
            {
                "id": t.id,
                "title": t.title,
                "allowed_files": t.allowed_files,
                "depends_on": t.depends_on,
            }
            for t in tasks
        ],
        contract=contract,
        stories=[f"{s.id}: {s.title} — {s.story_text}" for s in stories],
        acceptance_criteria=[
            f"{ac.id}: Given {ac.given}, When {ac.when}, Then {ac.then}"
            for s in stories
            for ac in s.acceptance_criteria
        ],
    )


async def _record_tester_dispatched(
    ctx: SprintContext,
    state: SprintGraphState,
    run_id: str,
    tester_tid: str,
    prev_run_id: str,
    all_ids: set[str],
) -> SprintGraphState:
    await ctx.set_metric(run_id, "tester_thread_id", tester_tid)
    ctx.tester_prev_run_ids[run_id] = prev_run_id
    await ctx.set_worker(
        run_id,
        "tester",
        role="tester",
        thread_id=tester_tid,
        status="running",
        provider=str(state.get("provider") or ""),
        model=str(state.get("model") or ""),
    )
    await ctx.emit_event(
        run_id, "orchestrator_tester_dispatched", {"thread_id": tester_tid, "task_ids": sorted(all_ids)}
    )
    task_lbl = ", ".join(sorted(all_ids)) if all_ids else "sprint tasks"
    await ctx.append_agent_status(
        run_id, f"Writing hidden acceptance holdout tests for {task_lbl}…", agent="tester"
    )
    return {"tester_thread_id": tester_tid, "tester_done": False, "tester_ok": False}


async def _dispatch_tester_thread(
    ctx: SprintContext,
    state: SprintGraphState,
    run: RunRecord,
    tasks: list[Any],
    all_ids: set[str],
) -> SprintGraphState:
    run_id = run.id
    repo_path = Path(state.get("repo_path") or run.repo_path).resolve()
    prompt = await _build_tester_prompt_for_run(ctx, repo_path, run_id, tasks)
    existing_tid = (
        str(state.get("tester_thread_id") or "").strip()
        or await ctx.resolve_saved_slot(repo_path, run_id, "tester")
    )
    prev_run_id = await ctx._capture_previous_run_id(existing_tid)
    try:
        dispatch = await ctx.runtime.dispatch(
            repo_path=repo_path,
            title=f"[tester] {(run.title or run_id)[:44]}",
            prompt_text=prompt,
            existing_thread_id=existing_tid or None,
            provider=str(state.get("provider") or ""),
            model=str(state.get("model") or ""),
            thought_option_id=str(state.get("thought_option_id") or "thought_level"),
            thought_level=state.get("thought_level"),
        )
        tester_tid = str(dispatch.thread_id or existing_tid or "")
    except Exception as exc:  # noqa: BLE001
        await ctx.emit_event(run_id, "orchestrator_tester_dispatch_failed", {"error": str(exc)})
        return await _mark_tester_failed_dispatch(ctx, run_id)

    if not tester_tid:
        return await _mark_tester_failed_dispatch(ctx, run_id)
    return await _record_tester_dispatched(ctx, state, run_id, tester_tid, prev_run_id, all_ids)


async def _submit_discovered_holdouts(
    ctx: SprintContext,
    run_id: str,
    run: RunRecord,
    files: dict[str, str],
) -> list[str]:
    submitted: list[str] = []
    tasks = await ctx.store.list_tasks(run_id)
    ready_set = {str(t) for t in ((run.baseline_metrics or {}).get("holdouts_ready_tasks") or []) if str(t)}
    for task in tasks:
        if task.id in ready_set:
            continue
        matched = {n: c for n, c in files.items() if task.id.lower() in n.lower()} or dict(files)
        try:
            async with ctx.metrics_lock:
                res = await ctx.engine.submit_holdouts(run_id, matched, task_id=task.id)
            if task.id in (res.get("ready_tasks") or []):
                submitted.append(task.id)
        except Exception as exc:  # noqa: BLE001
            await ctx.emit_event(
                run_id,
                "orchestrator_holdouts_submit_failed",
                {"task_id": task.id, "error": str(exc)},
                task_id=task.id,
            )
    return submitted


async def _record_tester_settlement(
    ctx: SprintContext,
    run_id: str,
    tester_tid: str,
    snapshot: Any,
    files: dict[str, str],
    submitted: list[str],
) -> SprintGraphState:
    refreshed = await ctx.store.get_run(run_id)
    ready_set = {
        str(t)
        for t in (((refreshed.baseline_metrics or {}) if refreshed else {}).get("holdouts_ready_tasks") or [])
        if str(t)
    }
    tasks = await ctx.store.list_tasks(run_id)
    all_ready = bool(tasks) and all(t.id in ready_set for t in tasks)
    ok = bool(snapshot.is_success and files and all_ready)
    await ctx.set_metric(run_id, "orchestrator_tester_done", True)
    await ctx.set_metric(run_id, "orchestrator_tester_ok", ok)
    await ctx.emit_event(
        run_id,
        "orchestrator_tester_completed" if ok else "orchestrator_tester_failed",
        {
            "thread_id": tester_tid,
            "status": snapshot.status,
            "files": sorted(files),
            "submitted_tasks": submitted,
            "all_holdouts_ready": all_ready,
        },
    )
    ready_lbl = ", ".join(sorted(ready_set)) if ready_set else "all tasks"
    msg = (
        f"✓ Submitted {len(files)} hidden holdout file(s) for {ready_lbl} — ready for Docker verification."
        if ok
        else f"✗ Holdout authoring finished without ready holdouts (status: {snapshot.status})."
    )
    await ctx.append_agent_status(run_id, msg, agent="tester")
    return {"tester_done": True, "tester_ok": ok}


async def finish_tester_node(ctx: SprintContext, state: SprintGraphState) -> SprintGraphState:
    """Await the Tester thread and register discovered holdout files per task."""
    run_id = state["run_id"]
    tester_tid = str(state.get("tester_thread_id") or "")
    if not tester_tid:
        return {}
    raw_timeout = state.get("timeout_seconds")
    timeout = float(raw_timeout) if raw_timeout is not None else None
    try:
        snapshot = await ctx.runtime.wait(
            tester_tid,
            timeout_seconds=timeout,
            poll_interval=float(state.get("poll_interval") or 0.5),
            abort_check=lambda: ctx.is_aborted(run_id),
            reason="Machina run aborted during holdout authoring",
            previous_run_id=ctx.tester_prev_run_ids.pop(run_id, ""),
        )
    except T3ThreadCancelled as exc:
        return await _handle_tester_abort(ctx, run_id, tester_tid, "cancelled", "Holdout authoring cancelled.", exc)
    except T3ThreadTimeout as exc:
        return await _handle_tester_abort(ctx, run_id, tester_tid, "timeout", "✗ Holdout authoring timed out.", exc)

    await ctx.set_worker(run_id, "tester", status=snapshot.status)
    run = await ctx.store.get_run(run_id)
    if run is None:
        return {"tester_done": True, "tester_ok": False}

    repo_path = Path(state.get("repo_path") or run.repo_path).resolve()
    files = await ctx.read_holdout_files(repo_path, run_id)
    submitted = await _submit_discovered_holdouts(ctx, run_id, run, files) if snapshot.is_success and files else []
    return await _record_tester_settlement(ctx, run_id, tester_tid, snapshot, files, submitted)


async def _handle_tester_abort(
    ctx: SprintContext,
    run_id: str,
    tester_tid: str,
    status: str,
    message: str,
    exc: Exception,
) -> SprintGraphState:
    await ctx.set_worker(run_id, "tester", status=status)
    await ctx.set_metric(run_id, "orchestrator_tester_done", True)
    await ctx.set_metric(run_id, "orchestrator_tester_ok", False)
    payload: dict[str, Any] = {"thread_id": tester_tid}
    if status == "timeout":
        payload["error"] = str(exc)
    await ctx.emit_event(run_id, f"orchestrator_tester_{status}", payload)
    await ctx.append_agent_status(run_id, message, agent="tester")
    return {"tester_done": True, "tester_ok": False, "error": str(exc)}


@dataclass
class _WaveLoopState:
    run_id: str
    limit: int
    wave_index: int
    retry_ids: set[str]
    base_args: dict[str, Any]
    tester_done: bool
    tester_ok: bool
    tester_task: asyncio.Task[SprintGraphState] | None = None
    active_tasks: dict[asyncio.Task[SprintGraphState], str] = field(default_factory=dict)
    in_flight_ids: set[str] = field(default_factory=set)
    all_results: list[dict[str, Any]] = field(default_factory=list)
    all_merged: list[str] = field(default_factory=list)
    all_escalated: list[str] = field(default_factory=list)
    all_failed: list[str] = field(default_factory=list)

    def to_state(self, status: str, error: str = "") -> SprintGraphState:
        out: SprintGraphState = {
            "status": status,
            "wave_index": self.wave_index,
            "task_results": self.all_results,
            "merged_task_ids": self.all_merged,
            "escalated_task_ids": self.all_escalated,
            "failed_task_ids": self.all_failed,
            "tester_done": self.tester_done,
            "tester_ok": self.tester_ok,
        }
        if error:
            out["error"] = error
        return out


def _init_wave_loop_state(ctx: SprintContext, state: SprintGraphState) -> _WaveLoopState:
    run_id = state["run_id"]
    tester_done = bool(state.get("tester_done"))
    tester_task: asyncio.Task[SprintGraphState] | None = None
    if state.get("tester_thread_id") and not tester_done:
        tester_task = asyncio.create_task(finish_tester_node(ctx, state))
        ctx.tester_tasks[run_id] = tester_task
    return _WaveLoopState(
        run_id=run_id,
        limit=max(1, int(state.get("max_parallel") or 3)),
        wave_index=int(state.get("wave_index") or 0),
        retry_ids={str(tid) for tid in (state.get("retry_task_ids") or []) if str(tid).strip()},
        base_args={
            "run_id": run_id,
            "repo_path": state["repo_path"],
            "provider": state.get("provider", ""),
            "model": state.get("model", ""),
            "thought_option_id": state.get("thought_option_id", "thought_level"),
            "thought_level": state.get("thought_level"),
            "timeout_seconds": state.get("timeout_seconds"),
            "poll_interval": state.get("poll_interval", 0.5),
        },
        tester_done=tester_done,
        tester_ok=bool(state.get("tester_ok")),
        tester_task=tester_task,
    )


async def _drain_tester(ctx: SprintContext, loop: _WaveLoopState) -> None:
    if loop.tester_task is None:
        return
    try:
        t_res = await loop.tester_task
        loop.tester_done = bool(t_res.get("tester_done", True))
        loop.tester_ok = bool(t_res.get("tester_ok", False))
    except Exception:  # noqa: BLE001
        loop.tester_done, loop.tester_ok = True, False
    finally:
        ctx.tester_tasks.pop(loop.run_id, None)
        loop.tester_task = None


def _stalled_wave_state(loop: _WaveLoopState, tasks: list[Any]) -> SprintGraphState:
    pending = [
        t.id
        for t in tasks
        if t.status in (TaskStatus.PENDING, TaskStatus.IN_PROGRESS, TaskStatus.VERIFIED)
    ]
    err = (
        "No dispatchable tasks remained; run is stalled with "
        f"statuses={[(t.id, t.status.value) for t in tasks]} pending_or_active={pending}"
    )
    return loop.to_state("failed", err)


async def _wait_and_consume_wave(ctx: SprintContext, loop: _WaveLoopState) -> None:
    wait_set: set[asyncio.Task[Any]] = set(loop.active_tasks)
    if loop.tester_task is not None and not loop.tester_task.done():
        wait_set.add(loop.tester_task)
    done, _ = await asyncio.wait(wait_set, return_when=asyncio.FIRST_COMPLETED)
    for finished in done:
        if finished is loop.tester_task:
            loop.tester_done, loop.tester_ok = _consume_tester_future(finished)
            ctx.tester_tasks.pop(loop.run_id, None)
            loop.tester_task = None
        else:
            _consume_task_future(
                finished,
                loop.active_tasks,
                loop.in_flight_ids,
                loop.all_results,
                loop.all_merged,
                loop.all_escalated,
                loop.all_failed,
            )


async def _step_wave_iteration(
    ctx: SprintContext,
    loop: _WaveLoopState,
) -> SprintGraphState | None:
    if await ctx.is_aborted(loop.run_id):
        await _cancel_active_tasks(loop.active_tasks, loop.tester_task)
        return loop.to_state("aborted")

    tasks = await ctx.store.list_tasks(loop.run_id)
    if not loop.active_tasks:
        term = _check_idle_wave_termination(tasks, loop.all_failed)
        if term is not None:
            await _drain_tester(ctx, loop)
            return loop.to_state(term[0], term[1])

    if not loop.all_failed and not loop.all_escalated:
        loop.wave_index = await _dispatch_ready_wave(
            ctx=ctx,
            run_id=loop.run_id,
            tasks=tasks,
            in_flight_ids=loop.in_flight_ids,
            retry_ids=loop.retry_ids,
            active_tasks=loop.active_tasks,
            limit=loop.limit,
            wave_index=loop.wave_index,
            base_args=loop.base_args,
        )

    if not loop.active_tasks:
        await _drain_tester(ctx, loop)
        return _stalled_wave_state(loop, tasks)

    await _wait_and_consume_wave(ctx, loop)
    return None


def _cleanup_wave_tasks(ctx: SprintContext, loop: _WaveLoopState) -> None:
    for t in list(loop.active_tasks):
        if not t.done():
            t.cancel()
    if loop.tester_task is not None and not loop.tester_task.done():
        loop.tester_task.cancel()
    ctx.tester_tasks.pop(loop.run_id, None)


def _check_idle_wave_termination(
    tasks: list[Any],
    all_failed: list[str],
) -> tuple[str, str] | None:
    escalated_now = sorted(t.id for t in tasks if t.status == TaskStatus.ESCALATED)
    if escalated_now:
        return "escalated", f"Task(s) escalated: {', '.join(escalated_now)}"
    failed_now = sorted(t.id for t in tasks if t.status == TaskStatus.FAILED)
    if failed_now or all_failed:
        f_list = sorted(set(failed_now) | set(all_failed))
        return "failed", f"Task(s) failed: {', '.join(f_list)}"
    if is_dag_complete(tasks):
        return "completed", ""
    return None


async def schedule_wave_node(ctx: SprintContext, state: SprintGraphState) -> SprintGraphState:
    """Continuous parallel DAG scheduler running tasks up to `max_parallel` alongside Tester."""
    if state.get("status") in ("failed", "aborted", "completed"):
        return {}
    run, err = await ctx.load_run_or_fail(state)
    if err is not None:
        return err
    assert run is not None
    if await ctx.is_aborted(run.id):
        return {"status": "aborted"}
    if state.get("failed_task_ids"):
        return {
            "status": "failed",
            "error": f"Task(s) failed: {', '.join(state.get('failed_task_ids') or [])}",
        }

    loop = _init_wave_loop_state(ctx, state)
    try:
        while True:
            result = await _step_wave_iteration(ctx, loop)
            if result is not None:
                return result
    finally:
        _cleanup_wave_tasks(ctx, loop)


async def _cancel_active_tasks(
    active_tasks: dict[asyncio.Task[SprintGraphState], str],
    tester_task: asyncio.Task[SprintGraphState] | None,
) -> None:
    for t in list(active_tasks):
        t.cancel()
    if tester_task is not None and not tester_task.done():
        tester_task.cancel()
    with contextlib.suppress(Exception):
        await asyncio.gather(*active_tasks, return_exceptions=True)
    with contextlib.suppress(Exception):
        if tester_task is not None:
            await tester_task


async def _dispatch_ready_wave(
    *,
    ctx: SprintContext,
    run_id: str,
    tasks: list[Any],
    in_flight_ids: set[str],
    retry_ids: set[str],
    active_tasks: dict[asyncio.Task[SprintGraphState], str],
    limit: int,
    wave_index: int,
    base_args: dict[str, Any],
) -> int:
    candidates = [
        task.id
        for task in sorted(tasks, key=lambda t: t.id)
        if task.id not in in_flight_ids
        and (
            task.status == TaskStatus.READY
            or (task.status == TaskStatus.IN_PROGRESS and task.id in retry_ids)
        )
    ]
    available = max(0, limit - len(active_tasks))
    if not candidates or available <= 0:
        return wave_index
    dispatched = candidates[:available]
    wave_index += 1
    await ctx.emit_event(
        run_id,
        "orchestrator_wave_scheduled",
        {
            "wave": wave_index,
            "task_ids": dispatched,
            "queued_ready_task_ids": candidates[available:],
            "max_parallel_worker_threads": limit,
        },
    )
    for tid in dispatched:
        retry_ids.discard(tid)
        in_flight_ids.add(tid)
        coro = run_task_node(ctx, {**base_args, "task_id": tid})
        active_tasks[asyncio.create_task(coro)] = tid
    return wave_index


def _consume_tester_future(finished: asyncio.Task[Any]) -> tuple[bool, bool]:
    try:
        t_res = finished.result()
        return bool(t_res.get("tester_done", True)), bool(t_res.get("tester_ok", False))
    except Exception:  # noqa: BLE001
        return True, False


def _consume_task_future(
    finished: asyncio.Task[Any],
    active_tasks: dict[asyncio.Task[SprintGraphState], str],
    in_flight_ids: set[str],
    all_results: list[dict[str, Any]],
    all_merged: list[str],
    all_escalated: list[str],
    all_failed: list[str],
) -> None:
    tid = active_tasks.pop(finished, "")
    in_flight_ids.discard(tid)
    try:
        res = finished.result()
    except Exception as exc:  # noqa: BLE001
        all_failed.append(tid)
        all_results.append({"task_id": tid, "status": "failed", "error": str(exc)})
        return
    all_results.extend(res.get("task_results") or [])
    all_merged.extend(res.get("merged_task_ids") or [])
    all_escalated.extend(res.get("escalated_task_ids") or [])
    all_failed.extend(res.get("failed_task_ids") or [])


def route_after_schedule(state: SprintGraphState) -> str:
    status = str(state.get("status") or "")
    if status == "completed":
        return "finalize_run"
    if status == "escalated":
        return "escalation_gate"
    return "fail_run"


async def escalation_gate_node(ctx: SprintContext, state: SprintGraphState) -> SprintGraphState:
    """Pause for human escalation decision when `human_escalation` is enabled."""
    run_id = state["run_id"]
    if not bool(state.get("human_escalation", False)):
        return {}
    tasks = await ctx.store.list_tasks(run_id)
    escalated = [t.id for t in tasks if t.status == TaskStatus.ESCALATED]
    decision = _call_interrupt(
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
                await ctx.engine.resume_escalated_task(
                    run_id, task_id, action="grant_retries", extra_retries=extra_retries
                )
                retried.append(task_id)
            except Exception as exc:  # noqa: BLE001
                await ctx.emit_event(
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


async def fail_run_node(ctx: SprintContext, state: SprintGraphState) -> SprintGraphState:
    """Persist terminal failure/abort state and interrupt any stray active threads."""
    run_id = state["run_id"]
    run = await ctx.store.get_run(run_id)
    if run is None:
        return {"status": "failed", "error": state.get("error") or f"Run not found: {run_id}"}
    if await ctx.is_aborted(run_id):
        status = RunStatus.ABORTED.value
    elif run.status == RunStatus.COMPLETED:
        status = RunStatus.COMPLETED.value
    else:
        await ctx.store.update_run_status(run_id, RunStatus.FAILED)
        status = RunStatus.FAILED.value
    if str(state.get("status") or "") == "aborted" and run.status not in (
        RunStatus.ABORTED,
        RunStatus.COMPLETED,
    ):
        await ctx.store.update_run_status(run_id, RunStatus.ABORTED)
        status = RunStatus.ABORTED.value

    tasks = await ctx.store.list_tasks(run_id)
    error_text = str(state.get("error") or "")
    await ctx.set_metric(run_id, "orchestrator_state", status)
    await ctx.emit_event(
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
    with contextlib.suppress(Exception):
        await ctx.runtime.interrupt_active(reason="Machina orchestration failed")
    return {"status": status, "error": error_text, "pr_url": run.pr_url}
