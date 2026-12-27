"""FastMCP server exposing Machina's control-plane tools for T3 Code."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastmcp import FastMCP

from machina.config import run_dir
from machina.db.store import MachinaStore
from machina.engine import MachinaEngine
from machina.models import AcceptanceCriterion, GateType, RunProfile, Story, TaskSpec
from machina.planning_docs import load_planning_session, publish_planning_doc

mcp = FastMCP("machina")

_SCHEMA_INIT_LOCK: asyncio.Lock | None = None
_SCHEMA_INITIALIZED: set[str] = set()


async def _ensure_schema_once(store: MachinaStore) -> None:
    global _SCHEMA_INIT_LOCK
    db_key = getattr(store, "database_url", None) if isinstance(store, MachinaStore) else None
    if db_key and db_key in _SCHEMA_INITIALIZED:
        return
    if _SCHEMA_INIT_LOCK is None:
        _SCHEMA_INIT_LOCK = asyncio.Lock()
    async with _SCHEMA_INIT_LOCK:
        if db_key and db_key in _SCHEMA_INITIALIZED:
            return
        await store.setup()
        if db_key:
            _SCHEMA_INITIALIZED.add(db_key)


async def _with_engine(fn: Any) -> Any:
    async with MachinaStore() as store:
        await _ensure_schema_once(store)
        engine = MachinaEngine(store)
        return await fn(engine)


@mcp.tool()
async def machina_submit_plan(
    repo_path: str,
    profile: str,
    intent: str,
    stories: list[dict[str, Any]],
    contract: str,
    tasks: list[dict[str, Any]],
    holdouts: dict[str, str] | None = None,
    title: str | None = None,
    definition_of_ready: list[str] | None = None,
    definition_of_done: list[str] | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Create a Machina run, persist artifacts (and optional holdouts), and present the plan (stories, ACs, request-specific DoR/DoD, tasks) for user review without running any automated checks.

    `holdouts` may be omitted at plan time so the Tester agent can write them in parallel
    with Exec after human approval via `machina_submit_holdouts`.
    `title` should be a short, sweet 3–6 word summary of the request (max ~45 chars).
    `definition_of_ready` and `definition_of_done` must be tailored to this request
    (reference the actual stories, AC IDs, files, behaviors, and verification steps) —
    not a generic boilerplate checklist. Split work into as many DAG tasks as the
    request needs (multiple tasks when it spans areas/verification), not a single catch-all.
    """
    parsed_profile = RunProfile(profile)
    parsed_stories = []
    for idx, s in enumerate(stories, start=1):
        sid = str(s.get("id") or f"US-{idx}")
        story_text = str(
            s.get("story_text")
            or s.get("story")
            or s.get("description")
            or s.get("title")
            or ""
        ).strip()
        story_title = str(
            s.get("title")
            or s.get("name")
            or s.get("summary")
            or (story_text.splitlines()[0][:60] if story_text else f"Story {idx}")
        ).strip()
        parsed_stories.append(
            Story(
                id=sid,
                run_id="pending",
                title=story_title,
                story_text=story_text or story_title,
                acceptance_criteria=[
                    AcceptanceCriterion.model_validate(ac)
                    for ac in (s.get("acceptance_criteria") or [])
                ],
            )
        )

    normalized_tasks: list[dict[str, Any]] = []
    for idx, t in enumerate(tasks, start=1):
        td = dict(t)
        td.setdefault("id", f"T{idx}")
        if not str(td.get("title") or "").strip():
            fallback_t = str(
                td.get("name")
                or td.get("summary")
                or (str(td.get("description") or "").splitlines()[0][:60])
                or td["id"]
            ).strip()
            td["title"] = fallback_t or f"Task {idx}"
        # Never cap retries on agent-submitted plans (0 = unlimited; Beyonder handles failures).
        td["max_retries"] = 0
        normalized_tasks.append(td)
    parsed_tasks = [TaskSpec.model_validate(t) for t in normalized_tasks]

    async def _run(engine: MachinaEngine) -> dict[str, Any]:
        return await engine.submit_plan(
            repo_path=Path(repo_path),
            profile=parsed_profile,
            intent=intent,
            stories=parsed_stories,
            contract=contract,
            tasks=parsed_tasks,
            holdouts=holdouts,
            run_id=run_id,
            title=title,
            definition_of_ready=definition_of_ready,
            definition_of_done=definition_of_done,
        )

    return await _with_engine(_run)


@mcp.tool()
async def machina_get_dor_status(run_id: str) -> dict[str, Any]:
    """Return plan-review status, whether confirmation is pending, and any on-demand DoR gate results."""

    async def _run(engine: MachinaEngine) -> dict[str, Any]:
        run = await engine.store.get_run(run_id)
        if run is None:
            raise ValueError(f"Run not found: {run_id}")
        gates = await engine.store.list_gate_runs(run_id)
        dor_gates = [g for g in gates if g.gate_type == GateType.DOR]
        latest = dor_gates[0] if dor_gates else None
        return {
            "run_id": run.id,
            "status": run.status.value,
            "awaiting_approval": run.status.value == "awaiting_approval",
            "baseline_metrics": run.baseline_metrics,
            "latest_dor": latest.model_dump(mode="json") if latest else None,
        }

    return await _with_engine(_run)


@mcp.tool()
async def machina_status(run_id: str) -> dict[str, Any]:
    """Return run state, the confirmed plan docs (stories/ACs/contract), Task DAG, and READY tasks."""

    async def _run(engine: MachinaEngine) -> dict[str, Any]:
        run = await engine.store.get_run(run_id)
        if run is None:
            raise ValueError(f"Run not found: {run_id}")
        tasks = await engine.store.list_tasks(run_id)
        stories = await engine.store.list_stories(run_id)
        contract_text = ""
        contract_path = run_dir(Path(run.repo_path), run_id) / "contract.md"
        if contract_path.exists():
            contract_text = contract_path.read_text(encoding="utf-8")
        return {
            "run": run.model_dump(mode="json"),
            "stories": [s.model_dump(mode="json") for s in stories],
            "contract": contract_text,
            "ready_tasks": [t.id for t in tasks if t.status.value == "ready"],
            "tasks": [t.model_dump(mode="json") for t in tasks],
        }

    return await _with_engine(_run)


@mcp.tool()
async def machina_claim_task(
    run_id: str,
    task_id: str | None = None,
    claimed_by: str = "t3-mcp",
    model_name: str | None = None,
    platform: str = "t3-code",
) -> dict[str, Any]:
    """Claim a READY task, create its isolated git worktree, and return its brief (never holdouts)."""

    async def _run(engine: MachinaEngine) -> dict[str, Any]:
        return await engine.claim_task(
            run_id,
            task_id=task_id,
            claimed_by=claimed_by,
            model_name=model_name,
            platform=platform,
        )

    return await _with_engine(_run)


@mcp.tool()
async def machina_report_status(
    run_id: str,
    task_id: str,
    message: str,
) -> dict[str, Any]:
    """Stream a concise milestone update for a task/subagent (shown in Machina Activity and appended directly to Conversation). Pass the task's id so parallel subagent progress is tracked per task; pass `task_id=""` for parent/executor wave-level updates."""

    async def _run(engine: MachinaEngine) -> dict[str, Any]:
        return await engine.update_task_status(run_id, task_id, message)

    return await _with_engine(_run)


@mcp.tool()
async def machina_complete_fast_run(
    run_id: str,
    summary: str,
    status: str = "completed",
    files_changed: list[str] | None = None,
    pr_url: str | None = None,
) -> dict[str, Any]:
    """Mark a Fast Mode burst completed (or failed/aborted) and send its summary to Machina TUI."""

    async def _run(engine: MachinaEngine) -> dict[str, Any]:
        return await engine.complete_fast_run(
            run_id,
            summary,
            status=status,
            files_changed=files_changed,
            pr_url=pr_url,
        )

    return await _with_engine(_run)


@mcp.tool()
async def machina_fast_status(run_id: str, message: str, worker: str = "") -> dict[str, Any]:
    """Stream a concise live status update for an active planning run or Fast Mode burst (shown in Machina Activity and appended to Conversation). Optional `worker` labels a parallel planning subagent so per-subagent progress stays separate."""

    async def _run(engine: MachinaEngine) -> dict[str, Any]:
        return await engine.update_fast_status(run_id, message, worker=worker)

    return await _with_engine(_run)


@mcp.tool()
async def machina_plan_task(
    run_id: str,
    task_id: str,
    title: str,
    description: str = "",
    depends_on: list[str] | None = None,
    allowed_files: list[str] | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    """Report each task to the TUI AS SOON AS it is drafted during planning, before submit_plan.

    This lets the Tasks section show T1, T2, ... progressively instead of all at once.
    Optionally pass a concise live `message` (e.g. "Planning T1: ...") for the Planner Conversation.
    """

    async def _run(engine: MachinaEngine) -> dict[str, Any]:
        return await engine.report_plan_task(
            run_id,
            task_id,
            title,
            description=description,
            depends_on=depends_on,
            allowed_files=allowed_files,
            message=message,
        )

    return await _with_engine(_run)


@mcp.tool()
async def machina_log_output(
    run_id: str,
    summary: str,
    task_id: str | None = None,
    files_changed: list[str] | None = None,
    model: str | None = None,
    agent: str | None = None,
) -> dict[str, Any]:
    """Append a model output summary to a run's Conversation log in Machina TUI."""

    async def _run(engine: MachinaEngine) -> dict[str, Any]:
        return await engine.record_run_output(
            run_id,
            summary,
            role="assistant",
            task_id=task_id,
            files_changed=files_changed,
            model=model,
            agent=agent,
        )

    return await _with_engine(_run)


@mcp.tool()
async def machina_set_title(run_id: str, title: str) -> dict[str, Any]:
    """Set the short, sweet 3–6 word title for a run immediately at the start of planning.

    Call this FIRST before drafting stories so Machina replaces its loading placeholder right away.
    """

    async def _run(engine: MachinaEngine) -> dict[str, Any]:
        return await engine.set_run_title(run_id, title)

    return await _with_engine(_run)


@mcp.tool()
async def machina_submit_holdouts(
    run_id: str,
    holdouts: dict[str, str],
    task_id: str | None = None,
) -> dict[str, Any]:
    """Persist hidden holdout tests (optionally for one task) and mark them ready for Docker verification.

    Called by the Tester agent on the warm Plan thread in parallel with Exec after approval.
    """

    async def _run(engine: MachinaEngine) -> dict[str, Any]:
        return await engine.submit_holdouts(run_id, holdouts, task_id=task_id)

    return await _with_engine(_run)


@mcp.tool()
async def machina_verify_task(run_id: str, task_id: str) -> dict[str, Any]:
    """Run the Docker-only DoD gate for a claimed task; returns pass/fail and sanitized trace."""

    async def _run(engine: MachinaEngine) -> dict[str, Any]:
        return await engine.verify_task(run_id, task_id)

    return await _with_engine(_run)


@mcp.tool()
async def machina_merge_task(run_id: str, task_id: str) -> dict[str, Any]:
    """Merge a VERIFIED task into the topological merge queue and unlock downstream tasks."""

    async def _run(engine: MachinaEngine) -> dict[str, Any]:
        return await engine.merge_task(run_id, task_id)

    return await _with_engine(_run)


@mcp.tool()
async def machina_get_trace(run_id: str, task_id: str) -> dict[str, Any]:
    """Fetch the latest gate output, sanitized failure trace, and scope warnings for a task."""

    async def _run(engine: MachinaEngine) -> dict[str, Any]:
        gate = await engine.store.get_latest_gate_run(run_id, task_id=task_id)
        if gate is None:
            return {"run_id": run_id, "task_id": task_id, "gate": None}
        return {
            "run_id": run_id,
            "task_id": task_id,
            "gate_id": gate.id,
            "passed": gate.passed,
            "scope_warnings": gate.scope_warnings,
            "sanitized_trace": gate.sanitized_trace,
            "duration_ms": gate.duration_ms,
        }

    return await _with_engine(_run)


@mcp.tool()
async def machina_release_task(
    run_id: str,
    task_id: str,
    reason: str = "released by agent",
) -> dict[str, Any]:
    """Cleanly release a claimed task back to READY."""

    async def _run(engine: MachinaEngine) -> dict[str, Any]:
        return await engine.release_task(run_id, task_id, reason=reason)

    return await _with_engine(_run)


@mcp.tool()
async def machina_get_planning_session(
    repo_path: str,
    draft_id: str,
) -> dict[str, Any]:
    """Load and return a persisted interactive planning session for T3 Code."""
    session = load_planning_session(Path(repo_path), draft_id)
    if session is None:
        raise ValueError(f"Planning session not found: {draft_id}")
    return session.model_dump(mode="json")


@mcp.tool()
async def machina_publish_planning_doc(
    repo_path: str,
    draft_id: str,
    kind: str,
    items: list[str],
    user_stories: list[str] | None = None,
    acceptance_criteria: list[str] | None = None,
    scope: list[str] | None = None,
    risks_and_dependencies: list[str] | None = None,
    change_note: str | None = None,
) -> dict[str, Any]:
    """Publish a tailored DoR or DoD document version for an interactive planning session."""
    if kind not in ("dor", "dod"):
        raise ValueError(f"Invalid planning doc kind: {kind!r}; expected 'dor' or 'dod'")
    updated = publish_planning_doc(
        Path(repo_path),
        draft_id,
        kind,  # type: ignore[arg-type]
        items=items,
        user_stories=user_stories,
        acceptance_criteria=acceptance_criteria,
        scope=scope,
        risks_and_dependencies=risks_and_dependencies,
        change_note=change_note,
    )
    return updated.model_dump(mode="json")


def run_mcp_server() -> None:
    """Start the FastMCP stdio server for T3 Code."""
    mcp.run()
