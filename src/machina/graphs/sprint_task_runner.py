"""Per-task execution, Docker DoD verification, Beyonder review, and merge recovery."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from machina.config import holdouts_dir, load_config
from machina.gates.dod import evaluate_dod
from machina.graphs.sprint_context import (
    SprintContext,
    SprintGraphState,
    _extract_last_assistant_text,
    _parse_code_review_verdict,
)
from machina.models import GateType, RunRecord, TaskStatus
from machina.sandbox.worktree import MergeConflictError, WorktreeManager
from machina.t3_runtime import T3ThreadCancelled, T3ThreadTimeout
from machina.workers.t3_prompts import (
    build_code_review_prompt,
    build_integration_fix_prompt,
    build_merge_conflict_prompt,
    build_plan_clarification_prompt,
    build_task_prompt,
    build_tester_repair_prompt,
)


@dataclass
class _TaskRunParams:
    run_id: str
    task_id: str
    repo_path: Path
    run: RunRecord
    brief: dict[str, Any]
    worktree_path: str
    provider: str
    model: str
    thought_option_id: str
    thought_level: str | None
    timeout: float | None
    poll_interval: float
    max_retries: int
    thread_id: str = ""
    thread_ids: list[str] = field(default_factory=list)

    def dispatch_kwargs(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "thought_option_id": self.thought_option_id,
            "thought_level": self.thought_level,
            "timeout_seconds": self.timeout,
            "poll_interval": self.poll_interval,
        }


def _task_result(
    task_id: str,
    status: str,
    *,
    error: str = "",
    attempts: int | None = None,
    thread_ids: list[str] | None = None,
    extra_state: dict[str, Any] | None = None,
    extra_result: dict[str, Any] | None = None,
) -> SprintGraphState:
    entry: dict[str, Any] = {"task_id": task_id, "status": status}
    if attempts is not None:
        entry["attempts"] = attempts
    if error:
        entry["error"] = error
    if thread_ids is not None:
        entry["thread_ids"] = thread_ids
    if extra_result:
        entry.update(extra_result)
    out: SprintGraphState = {"task_results": [entry]}
    if status == "failed":
        out["failed_task_ids"] = [task_id]
    elif status == "escalated":
        out["escalated_task_ids"] = [task_id]
    elif status == "merged":
        out["merged_task_ids"] = [task_id]
    if extra_state:
        out.update(extra_state)  # type: ignore[typeddict-item]
    return out


async def _record_claimed_task(
    ctx: SprintContext,
    run_id: str,
    task_id: str,
    brief: dict[str, Any],
    max_retries: int,
) -> str:
    worktree_path = str(brief.get("worktree_path") or "")
    await ctx.set_worker(
        run_id,
        task_id,
        role="exec",
        task_id=task_id,
        status="claimed",
        worktree_path=worktree_path,
        attempts=0,
        thread_ids=[],
    )
    await ctx.update_task_status(
        run_id, task_id, "Orchestrator claimed task and prepared isolated worktree."
    )
    await ctx.emit_event(
        run_id,
        "orchestrator_task_claimed",
        {
            "thread_status": "claimed",
            "worktree_path": worktree_path,
            "branch_name": brief.get("branch_name"),
            "max_retries": max_retries,
        },
        task_id=task_id,
    )
    return worktree_path


async def _claim_and_prepare(
    ctx: SprintContext,
    state: dict[str, Any],
    leased_exec_tid: str,
) -> tuple[_TaskRunParams | None, SprintGraphState | None]:
    run_id = str(state["run_id"])
    task_id = str(state["task_id"])
    repo_path = Path(str(state["repo_path"])).resolve()
    run = await ctx.store.get_run(run_id)
    if run is None:
        return None, _task_result(task_id, "failed", error="run missing")
    if await ctx.is_aborted(run_id):
        return None, _task_result(task_id, "aborted", error="run aborted")
    task = await ctx.store.get_task(run_id, task_id)
    if task is None:
        return None, _task_result(task_id, "failed", error="task missing")

    model = str(state.get("model") or "")
    try:
        brief = await ctx.engine.claim_task(
            run_id, task_id, claimed_by="orchestrator", model_name=model or None, platform="t3-code"
        )
    except Exception as exc:  # noqa: BLE001
        await ctx.mark_task_failed(
            run_id, task_id, reason=f"Claim failed: {exc}", event_type="orchestrator_claim_failed"
        )
        return None, _task_result(task_id, "failed", error=f"claim failed: {exc}")

    worktree_path = await _record_claimed_task(ctx, run_id, task_id, brief, task.max_retries)
    raw_timeout = state.get("timeout_seconds")
    params = _TaskRunParams(
        run_id=run_id,
        task_id=task_id,
        repo_path=repo_path,
        run=run,
        brief=brief,
        worktree_path=worktree_path,
        provider=str(state.get("provider") or ""),
        model=model,
        thought_option_id=str(state.get("thought_option_id") or "thought_level"),
        thought_level=state.get("thought_level"),
        timeout=float(raw_timeout) if raw_timeout is not None else None,
        poll_interval=float(state.get("poll_interval") or 0.5),
        max_retries=max(0, int(task.max_retries or 0)),
        thread_id=leased_exec_tid,
    )
    return params, None


async def _handle_exec_dispatch_error(
    ctx: SprintContext,
    p: _TaskRunParams,
    attempt: int,
    exc: Exception,
) -> SprintGraphState:
    if isinstance(exc, T3ThreadCancelled):
        await ctx.set_worker(p.run_id, p.task_id, status="cancelled", thread_ids=p.thread_ids)
        await ctx.emit_event(
            p.run_id, "orchestrator_worker_cancelled", {"thread_id": p.thread_id, "attempt": attempt}, task_id=p.task_id
        )
        return _task_result(p.task_id, "aborted", attempts=attempt, error=str(exc), thread_ids=p.thread_ids)
    if isinstance(exc, T3ThreadTimeout):
        await ctx.mark_task_failed(
            p.run_id, p.task_id, reason=str(exc), event_type="orchestrator_worker_timeout",
            extra={"thread_id": p.thread_id, "attempt": attempt},
        )
        await ctx.set_worker(p.run_id, p.task_id, status="timeout", thread_ids=p.thread_ids)
        return _task_result(p.task_id, "failed", attempts=attempt, error=str(exc), thread_ids=p.thread_ids)
    await ctx.mark_task_failed(
        p.run_id, p.task_id, reason=f"Exec worker dispatch failed: {exc}",
        event_type="orchestrator_worker_dispatch_failed",
        extra={"attempt": attempt, "thread_ids": p.thread_ids},
    )
    await ctx.set_worker(p.run_id, p.task_id, status="failed", thread_ids=p.thread_ids)
    return _task_result(p.task_id, "failed", attempts=attempt, error=f"dispatch failed: {exc}", thread_ids=p.thread_ids)


async def _record_exec_snapshot(
    ctx: SprintContext,
    p: _TaskRunParams,
    tid: str,
    snapshot: Any,
    attempt: int,
) -> SprintGraphState | None:
    await ctx.set_worker(p.run_id, p.task_id, status=snapshot.status, thread_ids=p.thread_ids, attempts=attempt)
    await ctx.emit_event(
        p.run_id,
        "orchestrator_worker_finished",
        {
            "thread_id": tid,
            "status": snapshot.status,
            "waiting_for_input": snapshot.waiting_for_input,
            "error": snapshot.error,
            "attempt": attempt,
        },
        task_id=p.task_id,
    )
    if snapshot.is_success:
        return None
    reason = (
        f"Exec worker thread {tid} ended with status={snapshot.status}"
        + (" (waiting for input)" if snapshot.waiting_for_input else "")
        + (f": {snapshot.error}" if snapshot.error else "")
    )
    await ctx.mark_task_failed(
        p.run_id, p.task_id, reason=reason, event_type="orchestrator_worker_failed",
        extra={"thread_id": tid, "status": snapshot.status, "attempt": attempt},
    )
    await ctx.set_worker(p.run_id, p.task_id, status="failed", thread_ids=p.thread_ids)
    return _task_result(p.task_id, "failed", attempts=attempt, error=reason, thread_ids=p.thread_ids)


async def _run_exec_attempt(
    ctx: SprintContext,
    p: _TaskRunParams,
    *,
    attempt: int,
    trace: str,
    code_review_hint: str,
) -> SprintGraphState | None:
    """Run one Exec worker turn; returns terminal `SprintGraphState` on failure/abort else None."""
    prompt = build_task_prompt(
        run_id=p.run_id,
        brief=p.brief,
        attempt=attempt,
        max_retries=p.max_retries,
        sanitized_trace=trace,
        code_review_hint=code_review_hint,
    )

    async def _on_tid(tid: str) -> None:
        p.thread_id = tid
        if tid not in p.thread_ids:
            p.thread_ids.append(tid)
        await ctx.set_worker(
            p.run_id, p.task_id, thread_id=tid, thread_ids=p.thread_ids, attempts=attempt
        )
        await ctx.set_metric(p.run_id, "exec_thread_id", p.thread_ids[0])
        msg = "Implementing task…" if attempt == 1 else f"Fixing verification issues (attempt {attempt})…"
        await ctx.update_task_status(p.run_id, p.task_id, msg)
        await ctx.emit_event(
            p.run_id,
            "orchestrator_worker_dispatched",
            {"thread_id": tid, "attempt": attempt, "max_retries": p.max_retries, "task_status": "running"},
            task_id=p.task_id,
        )

    try:
        tid, snapshot = await ctx.dispatch_and_wait(
            run_id=p.run_id,
            repo_path=p.repo_path,
            title=f"[exec {p.task_id}] {(p.run.title or p.run_id)[:38]}",
            prompt_text=prompt,
            worker_key=p.task_id,
            worker_role="exec",
            task_id=p.task_id,
            existing_thread_id=p.thread_id or None,
            abort_reason=f"Machina run aborted during {p.task_id}",
            on_thread_id=_on_tid,
            **p.dispatch_kwargs(),
        )
    except Exception as exc:  # noqa: BLE001
        return await _handle_exec_dispatch_error(ctx, p, attempt, exc)

    return await _record_exec_snapshot(ctx, p, tid, snapshot, attempt)


async def _handle_holdouts_missing(
    ctx: SprintContext,
    p: _TaskRunParams,
    attempt: int,
) -> SprintGraphState:
    if await ctx.is_aborted(p.run_id):
        await ctx.set_worker(p.run_id, p.task_id, status="cancelled", thread_ids=p.thread_ids)
        return _task_result(
            p.task_id, "aborted", attempts=attempt, error="Run aborted while waiting for holdouts",
            thread_ids=p.thread_ids, extra_state={"status": "aborted"},
        )
    reason = f"Holdout tests for {p.task_id} were not ready before verification."
    await ctx.mark_task_failed(
        p.run_id, p.task_id, reason=reason, event_type="orchestrator_holdouts_missing",
        extra={"thread_id": p.thread_id, "attempt": attempt},
    )
    await ctx.set_worker(p.run_id, p.task_id, status="holdouts_missing", thread_ids=p.thread_ids)
    return _task_result(p.task_id, "failed", attempts=attempt, error=reason, thread_ids=p.thread_ids)


async def _verify_task_with_holdouts(
    ctx: SprintContext,
    p: _TaskRunParams,
    attempt: int,
) -> tuple[dict[str, Any] | None, SprintGraphState | None]:
    if not await ctx.wait_for_holdouts_ready(
        p.run_id, p.task_id, timeout_seconds=p.timeout, poll_interval=p.poll_interval
    ):
        return None, await _handle_holdouts_missing(ctx, p, attempt)
    try:
        verify = await ctx.engine.verify_task(p.run_id, p.task_id)
        while verify.get("waiting_for_holdouts"):
            if not await ctx.wait_for_holdouts_ready(
                p.run_id, p.task_id, timeout_seconds=p.timeout, poll_interval=p.poll_interval
            ):
                return None, await _handle_holdouts_missing(ctx, p, attempt)
            verify = await ctx.engine.verify_task(p.run_id, p.task_id)
        return verify, None
    except ValueError as exc:
        if await ctx.is_aborted(p.run_id):
            await ctx.set_worker(p.run_id, p.task_id, status="cancelled", thread_ids=p.thread_ids)
            return None, _task_result(
                p.task_id, "aborted", attempts=attempt, error=str(exc),
                thread_ids=p.thread_ids, extra_state={"status": "aborted"},
            )
        await ctx.mark_task_failed(
            p.run_id, p.task_id, reason=f"Verification error: {exc}",
            event_type="orchestrator_verification_error",
            extra={"thread_id": p.thread_id, "attempt": attempt},
        )
        return None, _task_result(p.task_id, "failed", attempts=attempt, error=str(exc), thread_ids=p.thread_ids)


async def _route_planner_clarification(
    ctx: SprintContext,
    p: _TaskRunParams,
    planner_hint: str,
) -> str:
    await ctx.append_beyonder_status(
        p.run_id, f"Spotted a contract ambiguity on {p.task_id} — clarifying with Planner.", task_id=p.task_id
    )
    await ctx.update_task_status(
        p.run_id, p.task_id, f"Beyonder routed plan/contract issue to Planner: {planner_hint[:120]}"
    )
    existing_plan_tid = await ctx.resolve_saved_slot(p.repo_path, p.run_id, "plan")
    if not existing_plan_tid:
        return planner_hint
    prompt = build_plan_clarification_prompt(run_id=p.run_id, task_id=p.task_id, question=planner_hint)
    _, plan_snap = await ctx.dispatch_and_wait(
        run_id=p.run_id,
        repo_path=p.repo_path,
        title=f"[plan:{p.run.profile.value}] {(p.run.title or p.run_id)[:38]}",
        prompt_text=prompt,
        worker_key="planner",
        worker_role="planner",
        existing_thread_id=existing_plan_tid,
        abort_reason=f"Machina run aborted during plan clarification for {p.task_id}",
        **p.dispatch_kwargs(),
    )
    return _extract_last_assistant_text(getattr(plan_snap, "raw", None)) or planner_hint


async def _route_tester_repair(
    ctx: SprintContext,
    p: _TaskRunParams,
    hint: str,
    verify: dict[str, Any],
    attempt: int,
) -> tuple[dict[str, Any], bool]:
    """Ask Tester to repair holdouts and re-verify; returns `(latest_verify, now_passed)`."""
    repair_prompt = build_tester_repair_prompt(
        run_id=p.run_id,
        task_id=p.task_id,
        holdouts_dir=str(holdouts_dir(p.repo_path, p.run_id)),
        contract=str(p.brief.get("contract") or ""),
        code_review_hint=hint,
    )
    existing_tester_tid = await ctx.resolve_saved_slot(p.repo_path, p.run_id, "tester")

    async def _on_rep_tid(tid: str) -> None:
        await ctx.append_beyonder_status(
            p.run_id, f"Looks like a holdout test mismatch on {p.task_id} — asking Tester to adjust.", task_id=p.task_id
        )
        await ctx.append_agent_status(
            p.run_id, f"Repairing holdout test for {p.task_id} per Beyonder finding…", agent="tester", task_id=p.task_id
        )

    rep_tid, rep_snap = await ctx.dispatch_and_wait(
        run_id=p.run_id,
        repo_path=p.repo_path,
        title=f"[tester-repair {p.task_id}] {(p.run.title or p.run_id)[:30]}",
        prompt_text=repair_prompt,
        worker_key=f"tester-repair:{p.task_id}",
        worker_role="tester",
        task_id=p.task_id,
        existing_thread_id=existing_tester_tid or None,
        abort_reason=f"Machina run aborted during holdout repair for {p.task_id}",
        on_thread_id=_on_rep_tid,
        **p.dispatch_kwargs(),
    )
    repaired_files = await ctx.read_holdout_files(p.repo_path, p.run_id)
    if not (rep_snap.is_success and repaired_files):
        return verify, False
    matched = {n: c for n, c in repaired_files.items() if p.task_id.lower() in n.lower()} or dict(repaired_files)
    async with ctx.metrics_lock:
        await ctx.engine.submit_holdouts(p.run_id, matched, task_id=p.task_id)
    await ctx.append_agent_status(
        p.run_id, f"✓ Updated holdout test for {p.task_id} ({len(matched)} file(s)).", agent="tester", task_id=p.task_id
    )
    await ctx.emit_event(
        p.run_id, "orchestrator_tester_repaired", {"thread_id": rep_tid, "files": sorted(matched)}, task_id=p.task_id
    )
    return await _reverify_after_intervention(ctx, p, verify, attempt)


async def _reverify_after_intervention(
    ctx: SprintContext,
    p: _TaskRunParams,
    verify: dict[str, Any],
    attempt: int,
) -> tuple[dict[str, Any], bool]:
    verify_status = str(verify.get("status") or "")
    attempts_rec = int(verify.get("attempts") or attempt)
    raw_max = verify.get("max_retries")
    max_rec = int(raw_max if raw_max is not None else p.max_retries)
    if verify_status == TaskStatus.ESCALATED.value or (max_rec > 0 and attempts_rec >= max_rec):
        await ctx.engine.resume_escalated_task(p.run_id, p.task_id, action="grant_retries", extra_retries=1)
    updated = await ctx.engine.verify_task(p.run_id, p.task_id)
    return updated, bool(updated.get("passed"))


async def _dispatch_beyonder_review(
    ctx: SprintContext,
    p: _TaskRunParams,
    prompt: str,
    attempt: int,
) -> tuple[str, str, str]:
    async with ctx.beyonder_lock:
        existing_tid = await ctx.get_beyonder_tid(p.repo_path, p.run_id)

        async def _on_rev_tid(tid: str) -> None:
            await ctx.remember_beyonder_tid(p.run_id, tid)
            await ctx.emit_event(
                p.run_id,
                "orchestrator_code_review_dispatched",
                {"thread_id": tid, "attempt": attempt},
                task_id=p.task_id,
            )

        review_tid, review_snap = await ctx.dispatch_and_wait(
            run_id=p.run_id,
            repo_path=p.repo_path,
            title=f"[beyonder {p.task_id}] {(p.run.title or p.run_id)[:32]}",
            prompt_text=prompt,
            worker_key=f"code-review:{p.task_id}",
            worker_role="code_review",
            task_id=p.task_id,
            existing_thread_id=existing_tid or None,
            abort_reason=f"Machina run aborted during code review for {p.task_id}",
            on_thread_id=_on_rev_tid,
            **p.dispatch_kwargs(),
        )
        verdict, hint = _parse_code_review_verdict(review_snap)
        await ctx.set_worker(
            p.run_id,
            f"code-review:{p.task_id}",
            status=review_snap.status,
            verdict=verdict,
            hint=hint[:400],
        )
        return review_tid, verdict, hint


async def _run_beyonder_code_review(
    ctx: SprintContext,
    p: _TaskRunParams,
    *,
    attempt: int,
    verify: dict[str, Any],
) -> tuple[dict[str, Any], str, bool, SprintGraphState | None]:
    """Run Beyonder code review and follow-up routing; returns `(verify, hint, passed, abort_state)`."""
    if await ctx.is_aborted(p.run_id):
        return verify, "", False, None
    trace = str(verify.get("sanitized_trace") or "")
    await ctx.update_task_status(p.run_id, p.task_id, "Beyonder reviewing failure…")
    await ctx.append_beyonder_status(
        p.run_id, f"Checking why {p.task_id} failed verification…", task_id=p.task_id
    )
    prompt = build_code_review_prompt(
        run_id=p.run_id,
        task_id=p.task_id,
        worktree_path=p.worktree_path,
        holdouts_dir=str(holdouts_dir(p.repo_path, p.run_id)),
        allowed_files=list(p.brief.get("allowed_files") or []),
        contract=str(p.brief.get("contract") or ""),
        sanitized_trace=trace,
    )
    try:
        review_tid, verdict, hint = await _dispatch_beyonder_review(ctx, p, prompt, attempt)
        await ctx.emit_event(
            p.run_id,
            "orchestrator_code_review_verdict",
            {"thread_id": review_tid, "verdict": verdict, "hint": hint[:400]},
            task_id=p.task_id,
        )
        return await _apply_review_verdict(ctx, p, verdict, hint, verify, attempt, trace)
    except T3ThreadCancelled as exc:
        await ctx.set_worker(p.run_id, p.task_id, status="cancelled", thread_ids=p.thread_ids)
        return verify, "", False, _task_result(
            p.task_id, "aborted", attempts=attempt, error=str(exc), thread_ids=p.thread_ids, extra_state={"status": "aborted"}
        )
    except T3ThreadTimeout as exc:
        await ctx.emit_event(p.run_id, "orchestrator_code_review_timeout", {"error": str(exc)[:400]}, task_id=p.task_id)
        return verify, "", False, None
    except Exception as exc:  # noqa: BLE001
        await ctx.emit_event(p.run_id, "orchestrator_code_review_failed", {"error": str(exc)[:400]}, task_id=p.task_id)
        return verify, "", False, None


async def _apply_review_verdict(
    ctx: SprintContext,
    p: _TaskRunParams,
    verdict: str,
    hint: str,
    verify: dict[str, Any],
    attempt: int,
    trace: str,
) -> tuple[dict[str, Any], str, bool, SprintGraphState | None]:
    code_review_hint = ""
    if verdict == "fixed":
        fix_msg = hint or "Applied out-of-scope fix directly in task worktree."
        await ctx.append_beyonder_status(
            p.run_id, f"Fixed the out-of-scope issue on {p.task_id} directly — re-running checks.", task_id=p.task_id
        )
        await ctx.update_task_status(
            p.run_id, p.task_id, f"Beyonder stepped in & fixed out-of-scope issue: {fix_msg[:130]}"
        )
        verify, passed = await _reverify_after_intervention(ctx, p, verify, attempt)
        return verify, "", passed, None

    if verdict == "planner":
        planner_hint = hint or "Clarify contract/plan scope for failing verification."
        code_review_hint = await _route_planner_clarification(ctx, p, planner_hint)
        if "=== holdout" in trace and code_review_hint:
            hint = code_review_hint

    if verdict == "holdout" or (verdict == "planner" and "=== holdout" in trace and hint):
        verify, passed = await _route_tester_repair(ctx, p, hint, verify, attempt)
        return verify, code_review_hint, passed, None

    if verdict != "planner" and hint:
        code_review_hint = hint
        await ctx.append_beyonder_status(
            p.run_id, f"Found the root cause on {p.task_id} — sending fix guidance to Exec.", task_id=p.task_id
        )
        await ctx.update_task_status(p.run_id, p.task_id, f"Beyonder guidance for Exec: {hint[:140]}")
    return verify, code_review_hint, False, None


async def _dispatch_conflict_resolver(
    ctx: SprintContext,
    p: _TaskRunParams,
    wm: WorktreeManager,
    wt_path: Path,
    prepared: list[str],
    previous_error: str,
) -> str:
    prompt = build_merge_conflict_prompt(
        run_id=p.run_id,
        task_id=p.task_id,
        worktree_path=p.worktree_path,
        integration_branch=p.run.integration_branch,
        conflict_files=prepared,
        allowed_files=list(p.brief.get("allowed_files") or []),
        contract=str(p.brief.get("contract") or ""),
        previous_error=previous_error,
    )
    try:
        async with ctx.beyonder_lock:
            existing_tid = await ctx.get_beyonder_tid(p.repo_path, p.run_id)
            await ctx.dispatch_and_wait(
                run_id=p.run_id,
                repo_path=p.repo_path,
                title=f"[beyonder {p.task_id}] merge conflict",
                prompt_text=prompt,
                worker_key=f"code-review:{p.task_id}",
                worker_role="code_review",
                task_id=p.task_id,
                existing_thread_id=existing_tid or None,
                abort_reason=f"Machina run aborted during merge conflict resolution for {p.task_id}",
                on_thread_id=lambda tid: ctx.remember_beyonder_tid(p.run_id, tid),
                **p.dispatch_kwargs(),
            )
    except Exception:
        await asyncio.to_thread(wm.abort_merge, wt_path)
        raise

    remaining = await asyncio.to_thread(
        wm.finalize_conflict_resolution,
        wt_path,
        f"machina({p.run_id}): resolve merge conflicts for {p.task_id}",
    )
    if remaining:
        await asyncio.to_thread(wm.abort_merge, wt_path)
        return "Unresolved conflict markers remained in: " + ", ".join(remaining)
    return ""


async def _recover_merge_conflict(
    ctx: SprintContext,
    p: _TaskRunParams,
    conflict_exc: MergeConflictError,
    merge_attempt: int,
    previous_error: str,
) -> str:
    """Resolve merge conflicts via Beyonder and re-verify in Docker; returns error text or ''."""
    conflict_list = list(conflict_exc.conflicting_files or [])
    files_label = ", ".join(conflict_list[:3]) or "conflicting files"
    if len(conflict_list) > 3:
        files_label += f" (+{len(conflict_list) - 3} more)"
    await ctx.update_task_status(
        p.run_id, p.task_id, f"Merge conflict ({files_label}) — Beyonder resolving (pass {merge_attempt})…"
    )
    await ctx.append_beyonder_status(
        p.run_id, f"Merge conflict on {p.task_id} ({files_label}) — resolving and re-verifying…", task_id=p.task_id
    )
    await ctx.emit_event(
        p.run_id,
        "orchestrator_merge_conflict_recovery",
        {"attempt": merge_attempt, "conflict_files": conflict_list, "integration_branch": p.run.integration_branch},
        task_id=p.task_id,
    )

    wm = WorktreeManager(p.repo_path)
    wt_path = Path(p.worktree_path)
    prepared = await asyncio.to_thread(wm.prepare_conflict_resolution, wt_path, p.run.integration_branch)
    if prepared:
        marker_err = await _dispatch_conflict_resolver(ctx, p, wm, wt_path, prepared, previous_error)
        if marker_err:
            return marker_err
    return await _reverify_conflict_worktree(ctx, p, wm, wt_path)


async def _reverify_conflict_worktree(
    ctx: SprintContext,
    p: _TaskRunParams,
    wm: WorktreeManager,
    wt_path: Path,
) -> str:
    await ctx.update_task_status(p.run_id, p.task_id, "Re-verifying after merge conflict resolution…")
    latest_run = await ctx.store.get_run(p.run_id)
    latest_task = await ctx.store.get_task(p.run_id, p.task_id)
    if latest_run is not None and latest_task is not None:
        cfg_now = load_config(p.repo_path)
        merged_ids = {t.id for t in await ctx.store.list_tasks(p.run_id) if t.status == TaskStatus.MERGED} | {p.task_id}
        gate = await asyncio.to_thread(
            evaluate_dod,
            run_id=p.run_id,
            repo_path=p.repo_path,
            profile=latest_run.profile,
            base_ref=latest_run.base_commit,
            task=latest_task,
            worktree_path=wt_path,
            config=cfg_now,
            baseline_metrics=latest_run.baseline_metrics,
            gate_type=GateType.DOD,
            holdout_task_ids=merged_ids,
            docker_runner=ctx.engine.docker_runner,
            worktree_manager=wm,
        )
        await ctx.store.record_gate_run(gate)
        if not gate.passed:
            return f"Docker DoD failed after resolving merge conflict:\n{str(gate.sanitized_trace or '')[:1200]}"
    await ctx.append_beyonder_status(
        p.run_id, f"✓ Resolved merge conflict on {p.task_id} and re-verified — retrying merge.", task_id=p.task_id
    )
    return ""


async def _recover_integration_error(
    ctx: SprintContext,
    p: _TaskRunParams,
    err_text: str,
    merge_attempt: int,
) -> None:
    await ctx.update_task_status(
        p.run_id, p.task_id, f"Merge/integration error — Beyonder fixing (pass {merge_attempt})…"
    )
    await ctx.append_beyonder_status(
        p.run_id, f"Merge/integration failure on {p.task_id} — stepping in to fix directly…", task_id=p.task_id
    )
    await ctx.emit_event(
        p.run_id,
        "orchestrator_integration_recovery",
        {"attempt": merge_attempt, "error": err_text[:1200], "integration_branch": p.run.integration_branch},
        task_id=p.task_id,
    )
    wm = WorktreeManager(p.repo_path)
    wt_path = Path(p.worktree_path)
    prompt = build_integration_fix_prompt(
        run_id=p.run_id,
        task_id=p.task_id,
        worktree_path=str(wt_path),
        integration_branch=p.run.integration_branch,
        error_text=err_text,
    )
    async with ctx.beyonder_lock:
        existing_tid = await ctx.get_beyonder_tid(p.repo_path, p.run_id)
        await ctx.dispatch_and_wait(
            run_id=p.run_id,
            repo_path=wt_path,
            title=f"[beyonder {p.task_id}] integration fix",
            prompt_text=prompt,
            worker_key=f"code-review:{p.task_id}",
            worker_role="code_review",
            task_id=p.task_id,
            existing_thread_id=existing_tid or None,
            abort_reason=f"Machina run aborted during Beyonder integration fix for {p.task_id}",
            on_thread_id=lambda tid: ctx.remember_beyonder_tid(p.run_id, tid),
            **p.dispatch_kwargs(),
        )
    with contextlib.suppress(Exception):
        await asyncio.to_thread(
            wm.commit_all,
            wt_path,
            f"machina({p.run_id}): beyonder integration fix for {p.task_id} (pass {merge_attempt})",
        )
    await ctx.append_beyonder_status(
        p.run_id, f"✓ Applied integration fix on {p.task_id} (pass {merge_attempt}) — retrying merge.", task_id=p.task_id
    )


async def _attempt_locked_merge(ctx: SprintContext, p: _TaskRunParams) -> dict[str, Any]:
    async with ctx.merge_lock:
        current_tasks = await ctx.store.list_tasks(p.run_id)
        other_unmerged = [
            t for t in current_tasks if t.id != p.task_id and t.status != TaskStatus.MERGED
        ]
        return await ctx.engine.merge_task(
            p.run_id,
            p.task_id,
            run_integration_check=(len(current_tasks) > 1 and not other_unmerged),
            defer_finalize=True,
        )


async def _handle_merge_failure(
    ctx: SprintContext,
    p: _TaskRunParams,
    attempt: int,
    exc: Exception,
) -> SprintGraphState:
    if await ctx.is_aborted(p.run_id):
        await ctx.set_worker(p.run_id, p.task_id, status="cancelled", thread_ids=p.thread_ids)
        return _task_result(
            p.task_id,
            "aborted",
            attempts=attempt,
            error=str(exc),
            thread_ids=p.thread_ids,
            extra_state={"status": "aborted"},
        )
    await ctx.mark_task_failed(
        p.run_id,
        p.task_id,
        reason=f"Merge failed: {exc}",
        event_type="orchestrator_merge_failed",
        extra={"thread_ids": p.thread_ids, "error": str(exc)[:800]},
    )
    await ctx.set_worker(p.run_id, p.task_id, status="merge_failed", thread_ids=p.thread_ids)
    return _task_result(
        p.task_id, "failed", attempts=attempt, error=f"merge failed: {exc}", thread_ids=p.thread_ids
    )


async def _merge_task_with_recovery(
    ctx: SprintContext,
    p: _TaskRunParams,
    attempt: int,
) -> SprintGraphState:
    conflict_retry_error = ""
    merge: dict[str, Any] = {}
    merge_attempt = 0
    try:
        while True:
            if await ctx.is_aborted(p.run_id):
                raise T3ThreadCancelled(p.thread_id, f"Machina run aborted before merge for {p.task_id}")
            merge_attempt += 1
            try:
                merge = await _attempt_locked_merge(ctx, p)
                break
            except MergeConflictError as conflict_exc:
                if await ctx.is_aborted(p.run_id):
                    raise
                conflict_retry_error = await _recover_merge_conflict(
                    ctx, p, conflict_exc, merge_attempt, conflict_retry_error
                )
            except T3ThreadCancelled:
                raise
            except Exception as merge_exc:
                if await ctx.is_aborted(p.run_id):
                    raise
                await _recover_integration_error(ctx, p, str(merge_exc), merge_attempt)
    except Exception as exc:  # noqa: BLE001
        return await _handle_merge_failure(ctx, p, attempt, exc)

    await ctx.set_worker(
        p.run_id, p.task_id, status="merged", merged_sha=merge.get("merged_sha"), thread_ids=p.thread_ids
    )
    await ctx.emit_event(
        p.run_id,
        "orchestrator_task_merged",
        {
            "merged_sha": merge.get("merged_sha"),
            "unlocked_tasks": merge.get("unlocked_tasks", []),
            "thread_ids": p.thread_ids,
        },
        task_id=p.task_id,
    )
    return _task_result(
        p.task_id,
        "merged",
        attempts=attempt,
        thread_ids=p.thread_ids,
        extra_result={"merged_sha": merge.get("merged_sha")},
    )


async def _abort_task_body(ctx: SprintContext, params: _TaskRunParams) -> SprintGraphState:
    if params.thread_id:
        await ctx.runtime.interrupt([params.thread_id], reason="Machina run aborted")
    await ctx.set_worker(params.run_id, params.task_id, status="cancelled", thread_ids=params.thread_ids)
    await ctx.emit_event(
        params.run_id,
        "orchestrator_task_cancelled",
        {"thread_ids": params.thread_ids, "reason": "run aborted"},
        task_id=params.task_id,
    )
    return _task_result(params.task_id, "aborted", thread_ids=params.thread_ids)


async def _record_verification_failure(
    ctx: SprintContext,
    params: _TaskRunParams,
    attempt: int,
    verify: dict[str, Any],
) -> str:
    trace = str(verify.get("sanitized_trace") or "")
    attempts_rec = int(verify.get("attempts") or attempt)
    raw_max = verify.get("max_retries")
    max_rec = int(raw_max if raw_max is not None else params.max_retries)
    await ctx.set_worker(
        params.run_id,
        params.task_id,
        status="verification_failed",
        attempts=attempt,
        dod_attempts=attempts_rec,
        last_gate_id=verify.get("gate_id"),
        thread_ids=params.thread_ids,
    )
    await ctx.emit_event(
        params.run_id,
        "orchestrator_verification_failed",
        {
            "thread_id": params.thread_id,
            "worker_attempt": attempt,
            "dod_attempt": attempts_rec,
            "max_retries": max_rec,
            "trace": trace[:1200],
            "task_status": str(verify.get("status") or ""),
        },
        task_id=params.task_id,
    )
    return trace


async def _maybe_escalate_task(
    ctx: SprintContext,
    params: _TaskRunParams,
    attempt: int,
    verify: dict[str, Any],
) -> SprintGraphState | None:
    trace = str(verify.get("sanitized_trace") or "")
    verify_status = str(verify.get("status") or "")
    attempts_rec = int(verify.get("attempts") or attempt)
    raw_max = verify.get("max_retries")
    max_rec = int(raw_max if raw_max is not None else params.max_retries)
    exhausted = params.max_retries > 0 and (
        (max_rec > 0 and attempts_rec >= max_rec) or attempt >= params.max_retries
    )
    if verify_status != TaskStatus.ESCALATED.value and not exhausted:
        return None
    await ctx.set_worker(params.run_id, params.task_id, status="escalated", thread_ids=params.thread_ids)
    await ctx.emit_event(
        params.run_id,
        "orchestrator_task_escalated",
        {
            "thread_id": params.thread_id,
            "attempts": attempts_rec,
            "max_retries": max_rec,
            "trace": trace[:1200],
        },
        task_id=params.task_id,
    )
    return _task_result(
        params.task_id,
        "escalated",
        attempts=attempt,
        error=trace[:500],
        thread_ids=params.thread_ids,
        extra_result={"dod_attempts": attempts_rec},
    )


async def _run_task_body(ctx: SprintContext, state: dict[str, Any], leased_exec_tid: str) -> SprintGraphState:
    params, early = await _claim_and_prepare(ctx, state, leased_exec_tid)
    if early is not None:
        return early
    assert params is not None

    trace = ""
    code_review_hint = ""
    attempt = 0
    while True:
        if await ctx.is_aborted(params.run_id):
            return await _abort_task_body(ctx, params)

        attempt += 1
        exec_fail = await _run_exec_attempt(
            ctx, params, attempt=attempt, trace=trace, code_review_hint=code_review_hint
        )
        code_review_hint = ""
        if exec_fail is not None:
            return exec_fail

        verify, verify_err = await _verify_task_with_holdouts(ctx, params, attempt)
        if verify_err is not None:
            return verify_err
        assert verify is not None
        if verify.get("passed"):
            break

        await _record_verification_failure(ctx, params, attempt, verify)
        verify, code_review_hint, passed, abort_state = await _run_beyonder_code_review(
            ctx, params, attempt=attempt, verify=verify
        )
        if abort_state is not None:
            return abort_state
        if passed:
            break

        trace = str(verify.get("sanitized_trace") or "")
        escalated = await _maybe_escalate_task(ctx, params, attempt, verify)
        if escalated is not None:
            return escalated

    await ctx.set_worker(params.run_id, params.task_id, status="verified", thread_ids=params.thread_ids)
    await ctx.emit_event(
        params.run_id,
        "orchestrator_task_verified",
        {"thread_ids": params.thread_ids, "attempts": attempt},
        task_id=params.task_id,
    )
    return await _merge_task_with_recovery(ctx, params, attempt)


async def run_task_node(ctx: SprintContext, state: SprintGraphState | dict[str, Any]) -> SprintGraphState:
    """Execute one claimed task end-to-end with bounded retries, Beyonder review, and merge."""
    run_id = str(state["run_id"])
    repo_path = Path(str(state["repo_path"])).resolve()
    leased_tid, owned = await ctx.lease_exec_slot(repo_path, run_id)
    try:
        return await _run_task_body(ctx, dict(state), leased_tid)
    finally:
        await ctx.release_exec_slot(run_id, owned)
