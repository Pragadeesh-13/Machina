"""Finalization node for `sprint_graph`: branch sync, demo recording, slop review, and PR creation."""

from __future__ import annotations

import asyncio
import contextlib
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from machina.config import MachinaConfig, load_config, run_dir, worktrees_dir
from machina.demos import record_run_demos
from machina.gates.dod import evaluate_dod
from machina.gates.slop import SlopReport, analyze_worktree_slop
from machina.graphs.sprint_context import (
    SprintContext,
    SprintGraphState,
    _extract_last_assistant_text,
)
from machina.models import GateType, RunRecord, RunStatus, TaskStatus, get_run_mode_policy
from machina.reports import build_pr_title, open_github_pr, write_report
from machina.sandbox.worktree import MergeConflictError, WorktreeManager
from machina.t3_runtime import T3ThreadCancelled, T3ThreadTimeout
from machina.workers.t3_prompts import (
    build_slop_cleanup_prompt,
    build_slop_rereview_prompt,
    build_slop_reviewer_prompt,
)


@dataclass
class _SlopContext:
    run: RunRecord
    repo_path: Path
    slop_wt: Path
    cfg: MachinaConfig
    wm: WorktreeManager
    primary_task: Any
    primary_tid: str
    combined_allowed: list[str]
    provider: str
    model: str
    thought_option_id: str
    thought_level: str | None
    timeout: float | None
    poll_interval: float
    fast_mode: bool
    exec_tid: str = ""
    review_tid: str = ""

    def dispatch_kwargs(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "thought_option_id": self.thought_option_id,
            "thought_level": self.thought_level,
            "timeout_seconds": self.timeout,
            "poll_interval": self.poll_interval,
        }


def _run_git_capture(cwd: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


async def _set_demo_recording(ctx: SprintContext, run_id: str, recording: bool) -> None:
    def _apply(m: dict[str, Any]) -> None:
        m["demo_recording"] = recording
        if recording:
            m["demo_status"] = "Verifying feature & recording demo…"
        else:
            m.pop("demo_status", None)

    await ctx.mutate_metrics(run_id, _apply)


async def _set_pr_creating(ctx: SprintContext, run_id: str, creating: bool) -> None:
    def _apply(m: dict[str, Any]) -> None:
        m["pr_creating"] = creating
        if creating:
            m["pr_status"] = "Preparing PR…"
        else:
            m.pop("pr_status", None)

    await ctx.mutate_metrics(run_id, _apply)


async def _sync_branch_for_pr(
    ctx: SprintContext,
    wm: WorktreeManager,
    run: RunRecord,
    base_branch: str,
) -> SprintGraphState | None:
    try:
        synced, synced_sha = await asyncio.to_thread(
            wm.sync_integration_branch, run.id, run.integration_branch, base_branch
        )
        if synced:
            await ctx.emit_event(
                run.id, "pr_branch_synced", {"base_branch": base_branch, "head_sha": synced_sha}
            )
        return None
    except MergeConflictError as exc:
        await ctx.store.update_run_status(run.id, RunStatus.FAILED)
        await ctx.emit_event(
            run.id,
            "pr_sync_conflict",
            {
                "base_branch": base_branch,
                "integration_branch": run.integration_branch,
                "conflicting_files": exc.conflicting_files,
            },
        )
        return {
            "status": RunStatus.FAILED.value,
            "error": f"Merge conflict syncing {run.integration_branch} with {base_branch}",
            "pr_url": None,
            "report_path": None,
        }


async def _record_demos_stage(
    ctx: SprintContext,
    wm: WorktreeManager,
    repo_path: Path,
    run: RunRecord,
    cfg: MachinaConfig,
) -> list[Any]:
    if not cfg.demo.enabled or await ctx.is_aborted(run.id):
        return []
    await _set_demo_recording(ctx, run.id, True)
    await ctx.append_agent_status(
        run.id, "Verifying feature visually & recording demo video…", agent="executor", task_id=""
    )
    await ctx.emit_event(
        run.id, "pr_video_recording", {"message": "Verifying feature & recording demo…"}
    )
    try:
        latest_for_demo = await ctx.store.get_run(run.id) or run
        loop = asyncio.get_running_loop()

        def _demo_abort_check() -> bool:
            fut = asyncio.run_coroutine_threadsafe(ctx.is_aborted(run.id), loop)
            with contextlib.suppress(Exception):
                return bool(fut.result(timeout=5.0))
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
        await _set_demo_recording(ctx, run.id, False)

    if demos:
        if any(d.local_path or d.remote_url for d in demos):
            await ctx.append_agent_status(
                run.id, "✓ Visual verification & PR demo video ready.", agent="executor", task_id=""
            )
        await ctx.emit_event(
            run.id, "demos_recorded", {"demos": [d.model_dump(mode="json") for d in demos]}
        )
    return demos


def _snapshot_worktree_head(wm: WorktreeManager, slop_wt: Path, run_id: str) -> str:
    wm.commit_all(slop_wt, f"machina({run_id}): pre-slop-cleanup snapshot")
    return (_run_git_capture(slop_wt, ["rev-parse", "HEAD"]).stdout or "").strip()


def _revert_worktree_head(slop_wt: Path, sha: str) -> None:
    if not sha:
        return
    _run_git_capture(slop_wt, ["reset", "--hard", sha])
    _run_git_capture(slop_wt, ["clean", "-fd"])


async def _collect_combined_allowed(slop_wt: Path, run: RunRecord, tasks: list[Any]) -> list[str]:
    combined: list[str] = []
    for t in tasks:
        for f in t.allowed_files or []:
            if f not in combined:
                combined.append(f)
    diff_names = await asyncio.to_thread(
        _run_git_capture, slop_wt, ["diff", "--name-only", f"{run.base_commit}..HEAD"]
    )
    for ln in (diff_names.stdout or "").splitlines():
        rel = ln.strip()
        if rel and rel not in combined:
            combined.append(rel)
    return combined


async def _resolve_slop_threads(ctx: SprintContext, sc: _SlopContext) -> None:
    latest_m = ((await ctx.store.get_run(sc.run.id)) or sc.run).baseline_metrics or {}
    sc.exec_tid = (
        str(latest_m.get("exec_thread_id") or "").strip()
        or await ctx.resolve_saved_slot(sc.repo_path, sc.run.id, "exec")
    )
    sc.review_tid = await ctx.get_beyonder_tid(sc.repo_path, sc.run.id)
    workers_m = latest_m.get("orchestrator_workers") or {}
    if not sc.review_tid and isinstance(workers_m, dict):
        for wk, wv in workers_m.items():
            if str(wk).startswith("code-review:") and isinstance(wv, dict) and wv.get("thread_id"):
                sc.review_tid = str(wv["thread_id"]).strip()
                break


async def _dispatch_initial_slop_review(
    ctx: SprintContext,
    sc: _SlopContext,
    before_slop: SlopReport,
) -> str:
    contract_path = run_dir(sc.repo_path, sc.run.id) / "contract.md"
    contract_text = contract_path.read_text(encoding="utf-8") if contract_path.exists() else ""
    prompt = build_slop_reviewer_prompt(
        run_id=sc.run.id,
        task_id=sc.primary_tid,
        worktree_path=str(sc.slop_wt),
        allowed_files=sc.combined_allowed,
        contract=contract_text,
        slop_summary=before_slop.format_summary(),
    )

    async def _on_rev(tid: str) -> None:
        sc.review_tid = tid
        await ctx.remember_beyonder_tid(sc.run.id, tid)
        await ctx.set_worker(
            sc.run.id, f"code-review:{sc.primary_tid}", before_score=before_slop.score
        )
        await ctx.emit_event(
            sc.run.id,
            "orchestrator_slop_reviewer_dispatched",
            {"thread_id": tid, "before_score": before_slop.score},
            task_id=sc.primary_tid,
        )

    _, rev_snap = await ctx.dispatch_and_wait(
        run_id=sc.run.id,
        repo_path=sc.slop_wt,
        title=f"[beyonder {sc.primary_tid}] {(sc.run.title or sc.run.id)[:32]}",
        prompt_text=prompt,
        worker_key=f"code-review:{sc.primary_tid}",
        worker_role="code_review",
        task_id=sc.primary_tid,
        existing_thread_id=sc.review_tid or None,
        abort_reason=f"Machina run aborted during slop review for {sc.run.id}",
        on_thread_id=_on_rev,
        **sc.dispatch_kwargs(),
    )
    return _extract_last_assistant_text(getattr(rev_snap, "raw", None)) if rev_snap.is_success else ""


def _interpret_rereview_verdict(
    rerev_feedback: str,
    slop_attempt: int,
    initial_score: int,
    after_slop: SlopReport,
    reviewer_feedback: str,
) -> tuple[bool, str]:
    low = rerev_feedback.lower().strip(" .!`*")
    is_lgtm = not low or low == "lgtm" or low.startswith("lgtm") or "no further changes" in low
    if is_lgtm and not after_slop.triggered:
        return True, ""
    if is_lgtm and after_slop.triggered:
        next_fb = (
            f"{reviewer_feedback}\n\n"
            f"Attempt {slop_attempt} improved slop score ({initial_score} -> {after_slop.score}), "
            "but remaining static slop findings must still be resolved:\n"
            f"{after_slop.format_summary()}"
        )
        return False, next_fb
    return False, rerev_feedback


async def _rereview_after_slop_pass(
    ctx: SprintContext,
    sc: _SlopContext,
    *,
    slop_attempt: int,
    max_passes: int,
    initial_score: int,
    after_slop: SlopReport,
    reviewer_feedback: str,
) -> tuple[bool, str]:
    """Return `(stop_loop, next_feedback)` from Beyonder re-review."""
    await ctx.append_beyonder_status(
        sc.run.id, f"Re-checking the refactored diff (pass {slop_attempt}/{max_passes})…"
    )
    summary = (
        f"Pass {slop_attempt}/{max_passes} slop score: {initial_score} -> {after_slop.score}\n"
        f"{after_slop.format_summary()}"
    )
    prompt = build_slop_rereview_prompt(
        run_id=sc.run.id,
        task_id=sc.primary_tid,
        worktree_path=str(sc.slop_wt),
        allowed_files=sc.combined_allowed,
        slop_summary=summary,
    )
    rerev_feedback = ""
    with contextlib.suppress(Exception):
        tid, snap = await ctx.dispatch_and_wait(
            run_id=sc.run.id,
            repo_path=sc.slop_wt,
            title=f"[beyonder {sc.primary_tid}] {(sc.run.title or sc.run.id)[:32]}",
            prompt_text=prompt,
            worker_key=f"code-review:{sc.primary_tid}",
            worker_role="code_review",
            task_id=sc.primary_tid,
            existing_thread_id=sc.review_tid or None,
            abort_reason=f"Machina run aborted during Beyonder re-review for {sc.run.id}",
            **sc.dispatch_kwargs(),
        )
        sc.review_tid = tid
        if snap.is_success:
            rerev_feedback = _extract_last_assistant_text(getattr(snap, "raw", None)).strip()

    return _interpret_rereview_verdict(
        rerev_feedback, slop_attempt, initial_score, after_slop, reviewer_feedback
    )


async def _evaluate_slop_pass_result(
    ctx: SprintContext,
    sc: _SlopContext,
    slop_attempt: int,
    max_passes: int,
) -> tuple[SlopReport, bool, str]:
    msg = f"Re-checking quality & tests after cleanup (pass {slop_attempt}/{max_passes})…"
    await ctx.append_agent_status(sc.run.id, msg, agent="executor", task_id="")
    if sc.primary_task is not None:
        await ctx.update_task_status(sc.run.id, sc.primary_tid, msg)
    after_slop = await asyncio.to_thread(
        analyze_worktree_slop, sc.slop_wt, sc.combined_allowed, base_ref=sc.run.base_commit or None
    )
    latest_run = await ctx.store.get_run(sc.run.id)
    if latest_run is None or sc.primary_task is None:
        return after_slop, False, ""
    reverify_task = sc.primary_task.model_copy(update={"allowed_files": sc.combined_allowed})
    gate = await asyncio.to_thread(
        evaluate_dod,
        run_id=sc.run.id,
        repo_path=sc.repo_path,
        profile=latest_run.profile,
        base_ref=latest_run.base_commit,
        task=reverify_task,
        worktree_path=sc.slop_wt,
        config=sc.cfg,
        baseline_metrics=latest_run.baseline_metrics,
        gate_type=GateType.DOD,
        docker_runner=ctx.engine.docker_runner,
        worktree_manager=sc.wm,
    )
    await ctx.store.record_gate_run(gate)
    return after_slop, bool(gate.passed), str(gate.sanitized_trace or "")[:600]


async def _dispatch_slop_cleanup_attempt(
    ctx: SprintContext,
    sc: _SlopContext,
    attempt: int,
    max_passes: int,
    active_feedback: str,
) -> Any:
    status_msg = f"Refining code quality (pass {attempt}/{max_passes})…"
    await ctx.append_agent_status(sc.run.id, status_msg, agent="executor", task_id="")
    if sc.primary_task is not None:
        await ctx.update_task_status(sc.run.id, sc.primary_tid, status_msg)
    cleanup_prompt = build_slop_cleanup_prompt(
        run_id=sc.run.id,
        task_id=sc.primary_tid,
        worktree_path=str(sc.slop_wt),
        allowed_files=sc.combined_allowed,
        reviewer_feedback=active_feedback,
    )
    clean_tid, clean_snap = await ctx.dispatch_and_wait(
        run_id=sc.run.id,
        repo_path=sc.slop_wt,
        title=f"[exec {sc.primary_tid}] {(sc.run.title or sc.run.id)[:38]}",
        prompt_text=cleanup_prompt,
        worker_key=f"exec-slop:{sc.primary_tid}",
        worker_role="exec",
        task_id=sc.primary_tid,
        existing_thread_id=sc.exec_tid or None,
        abort_reason=f"Machina run aborted during slop cleanup for {sc.run.id}",
        **sc.dispatch_kwargs(),
    )
    sc.exec_tid = clean_tid
    return clean_snap


def _build_slop_retry_feedback(reviewer_feedback: str, last_reason: str, reverify_trace: str) -> str:
    trace_note = f"\nFailure trace:\n{reverify_trace}" if reverify_trace else ""
    return (
        f"{reviewer_feedback}\n\n"
        f"RETRY MANDATORY CLEANUP (attempt 2/2): Previous cleanup was reverted because "
        f"{last_reason}. Finish EVERY item completely and ensure all tests pass.{trace_note}"
    )


async def _run_slop_cleanup_passes(
    ctx: SprintContext,
    sc: _SlopContext,
    initial_slop: SlopReport,
    reviewer_feedback: str,
    current_best_sha: str,
) -> tuple[bool, SlopReport, str, str]:
    """Run bounded Exec cleanup + Beyonder re-review passes."""
    current_best = initial_slop
    active_feedback = reviewer_feedback
    any_accepted = False
    last_reason = ""
    max_passes = get_run_mode_policy(sc.run, fast_mode=sc.fast_mode).max_slop_passes

    for attempt in range(1, max_passes + 1):
        if await ctx.is_aborted(sc.run.id):
            break
        clean_snap = await _dispatch_slop_cleanup_attempt(ctx, sc, attempt, max_passes, active_feedback)
        after_slop, reverify_passed, reverify_trace = (
            await _evaluate_slop_pass_result(ctx, sc, attempt, max_passes)
            if clean_snap.is_success
            else (current_best, False, "")
        )
        improved = after_slop.score < current_best.score or (
            attempt > 1 and any_accepted and after_slop.score <= current_best.score
        )
        if reverify_passed and improved:
            any_accepted = True
            current_best = after_slop
            current_best_sha = await asyncio.to_thread(_snapshot_worktree_head, sc.wm, sc.slop_wt, sc.run.id)
            if attempt < max_passes and not await ctx.is_aborted(sc.run.id):
                stop, active_feedback = await _rereview_after_slop_pass(
                    ctx, sc, slop_attempt=attempt, max_passes=max_passes,
                    initial_score=initial_slop.score, after_slop=after_slop, reviewer_feedback=reviewer_feedback,
                )
                if stop:
                    break
            elif not after_slop.triggered:
                break
            continue

        await asyncio.to_thread(_revert_worktree_head, sc.slop_wt, current_best_sha)
        last_reason = (
            "re-verification failed"
            if not reverify_passed
            else f"slop score did not decrease ({current_best.score} -> {after_slop.score})"
        )
        if attempt < 2:
            active_feedback = _build_slop_retry_feedback(reviewer_feedback, last_reason, reverify_trace)
    return any_accepted, current_best, last_reason, current_best_sha


def _build_slop_context(
    state: SprintGraphState,
    wm: WorktreeManager,
    repo_path: Path,
    slop_wt: Path,
    run: RunRecord,
    cfg: MachinaConfig,
    primary_task: Any,
    primary_tid: str,
    combined_allowed: list[str],
) -> _SlopContext:
    raw_timeout = state.get("timeout_seconds")
    return _SlopContext(
        run=run,
        repo_path=repo_path,
        slop_wt=slop_wt,
        cfg=cfg,
        wm=wm,
        primary_task=primary_task,
        primary_tid=primary_tid,
        combined_allowed=combined_allowed,
        provider=str(state.get("provider") or ""),
        model=str(state.get("model") or ""),
        thought_option_id=str(state.get("thought_option_id") or "thought_level"),
        thought_level=state.get("thought_level"),
        timeout=float(raw_timeout) if raw_timeout is not None else None,
        poll_interval=float(state.get("poll_interval") or 0.5),
        fast_mode=bool(state.get("fast_mode")),
    )


async def _run_final_slop_stage(
    ctx: SprintContext,
    state: SprintGraphState,
    wm: WorktreeManager,
    repo_path: Path,
    run: RunRecord,
    cfg: MachinaConfig,
    tasks: list[Any],
) -> SprintGraphState | None:
    if await ctx.is_aborted(run.id) or not wm.branch_exists(run.integration_branch):
        return None
    slop_wt = worktrees_dir(repo_path, run.id) / "_slop_final"
    slop_wt.parent.mkdir(parents=True, exist_ok=True)
    if slop_wt.exists():
        await asyncio.to_thread(wm.remove_worktree, slop_wt)
    wt_add = await asyncio.to_thread(wm._git, ["worktree", "add", str(slop_wt), run.integration_branch], check=False)
    if wt_add.returncode != 0 or not slop_wt.exists():
        return None

    try:
        combined_allowed = await _collect_combined_allowed(slop_wt, run, tasks)
        primary_task = tasks[0] if tasks else None
        primary_tid = primary_task.id if primary_task else "final"
        before_slop = await asyncio.to_thread(
            analyze_worktree_slop, slop_wt, combined_allowed, base_ref=run.base_commit or None
        )
        await ctx.emit_event(
            run.id,
            "orchestrator_slop_checked",
            {
                "triggered": before_slop.triggered,
                "score": before_slop.score,
                "findings": before_slop.findings[:10],
                "metrics": before_slop.metrics,
            },
            task_id=primary_tid,
        )
        if not before_slop.triggered or await ctx.is_aborted(run.id):
            return None

        sc = _build_slop_context(
            state, wm, repo_path, slop_wt, run, cfg, primary_task, primary_tid, combined_allowed
        )
        await _resolve_slop_threads(ctx, sc)
        return await _execute_slop_workflow(ctx, sc, before_slop)
    finally:
        await asyncio.to_thread(wm.remove_worktree, slop_wt)


async def _execute_slop_workflow(
    ctx: SprintContext,
    sc: _SlopContext,
    before_slop: SlopReport,
) -> SprintGraphState | None:
    await ctx.append_beyonder_status(sc.run.id, "Reviewing the merged diff for cleanup and anti-slop…")
    if sc.primary_task is not None:
        await ctx.update_task_status(sc.run.id, sc.primary_tid, "Beyonder reviewing code quality…")

    current_best_sha = ""
    try:
        current_best_sha = await asyncio.to_thread(_snapshot_worktree_head, sc.wm, sc.slop_wt, sc.run.id)
        feedback = await _dispatch_initial_slop_review(ctx, sc, before_slop)
        if feedback and not await ctx.is_aborted(sc.run.id):
            accepted, best_slop, last_reason, current_best_sha = await _run_slop_cleanup_passes(
                ctx, sc, before_slop, feedback, current_best_sha
            )
            await _record_slop_outcome(ctx, sc, before_slop, best_slop, accepted, last_reason)
    except T3ThreadCancelled as exc:
        await asyncio.to_thread(_revert_worktree_head, sc.slop_wt, current_best_sha)
        return {"status": RunStatus.ABORTED.value, "error": str(exc)}
    except T3ThreadTimeout as exc:
        await asyncio.to_thread(_revert_worktree_head, sc.slop_wt, current_best_sha)
        await ctx.emit_event(
            sc.run.id, "orchestrator_slop_review_timeout", {"error": str(exc)[:400]}, task_id=sc.primary_tid
        )
    except Exception as exc:  # noqa: BLE001
        await asyncio.to_thread(_revert_worktree_head, sc.slop_wt, current_best_sha)
        await ctx.emit_event(
            sc.run.id, "orchestrator_slop_review_failed", {"error": str(exc)[:400]}, task_id=sc.primary_tid
        )
    finally:
        if sc.primary_task is not None:
            await ctx.update_task_status(
                sc.run.id, sc.primary_tid, "Verified & merged into integration branch"
            )
    return None


async def _record_slop_outcome(
    ctx: SprintContext,
    sc: _SlopContext,
    initial: SlopReport,
    final: SlopReport,
    accepted: bool,
    last_reason: str,
) -> None:
    if accepted:
        await ctx.set_worker(
            sc.run.id, f"slop-reviewer:{sc.primary_tid}",
            status="accepted", before_score=initial.score, after_score=final.score,
        )
        await ctx.emit_event(
            sc.run.id, "orchestrator_slop_cleaned",
            {
                "before_score": initial.score, "after_score": final.score,
                "before_metrics": initial.metrics, "after_metrics": final.metrics,
            },
            task_id=sc.primary_tid,
        )
    else:
        await ctx.set_worker(
            sc.run.id, f"slop-reviewer:{sc.primary_tid}",
            status="reverted", before_score=initial.score, after_score=final.score,
        )
        await ctx.emit_event(
            sc.run.id, "orchestrator_slop_reverted",
            {
                "reason": last_reason or "cleanup did not improve slop",
                "before_score": initial.score, "after_score": final.score,
            },
            task_id=sc.primary_tid,
        )


async def _open_pr_and_complete(
    ctx: SprintContext,
    repo_path: Path,
    run: RunRecord,
    cfg: MachinaConfig,
    stories: list[Any],
    demos: list[Any],
) -> Path:
    run_final = await ctx.store.get_run(run.id) or run
    tasks_final = await ctx.store.list_tasks(run.id)
    gate_runs_final = await ctx.store.list_gate_runs(run.id)
    report_file = await asyncio.to_thread(
        write_report,
        repo_path=repo_path,
        run=run_final.model_copy(update={"status": RunStatus.COMPLETED}),
        stories=stories,
        tasks=tasks_final,
        gate_runs=gate_runs_final,
        demos=demos,
    )
    await _set_pr_creating(ctx, run.id, True)
    await ctx.append_agent_status(run.id, "Preparing Pull Request…", agent="executor", task_id="")
    await ctx.emit_event(
        run.id, "pr_creating", {"message": "Preparing PR…", "report_path": str(report_file)}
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
        await _set_pr_creating(ctx, run.id, False)
    if pr_url:
        await ctx.store.set_run_pr_url(run.id, pr_url)
        await ctx.append_agent_status(
            run.id, f"✓ Pull Request opened: {pr_url}", agent="executor", task_id=""
        )
    await ctx.store.update_run_status(run.id, RunStatus.COMPLETED)
    await ctx.emit_event(run.id, "run_completed", {"report_path": str(report_file), "pr_url": pr_url})
    return report_file


async def finalize_run_node(ctx: SprintContext, state: SprintGraphState) -> SprintGraphState:
    """Sync integration branch, record PR demos, run Beyonder slop review, and open the PR."""
    run, err = await ctx.load_run_or_fail(state)
    if err is not None:
        return err
    assert run is not None
    run_id = run.id
    if await ctx.is_aborted(run_id):
        return {"status": RunStatus.ABORTED.value, "error": "Run aborted by user"}

    repo_path = Path(run.repo_path).resolve()
    cfg = load_config(repo_path)
    tasks = await ctx.store.list_tasks(run_id)
    stories = await ctx.store.list_stories(run_id)
    report_file = run_dir(repo_path, run_id) / "report.md"

    if run.status != RunStatus.COMPLETED:
        await ctx.store.update_run_status(run_id, RunStatus.INTEGRATING)
        wm = WorktreeManager(repo_path)
        sync_err = await _sync_branch_for_pr(ctx, wm, run, cfg.defaults.base_branch)
        if sync_err is not None:
            return sync_err

        demos = await _record_demos_stage(ctx, wm, repo_path, run, cfg)
        slop_abort = await _run_final_slop_stage(ctx, state, wm, repo_path, run, cfg, tasks)
        if slop_abort is not None:
            return slop_abort
        if await ctx.is_aborted(run_id):
            return {"status": RunStatus.ABORTED.value, "error": "Run aborted by user"}
        report_file = await _open_pr_and_complete(ctx, repo_path, run, cfg, stories, demos)

    run = await ctx.store.get_run(run_id) or run
    tasks = await ctx.store.list_tasks(run_id)
    status = run.status.value
    if run.status == RunStatus.COMPLETED:
        await ctx.set_metric(run_id, "orchestrator_state", "completed")
        await ctx.emit_event(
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
