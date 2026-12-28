"""Parent LangGraph: Agile Sprint lifecycle (`thread_id = "run:<run_id>"`)."""

from __future__ import annotations

import asyncio
from functools import partial
from pathlib import Path
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from machina.config import MachinaConfig, load_config
from machina.db.store import MachinaStore
from machina.demos import record_run_demos
from machina.gates.dag import get_ready_tasks, is_dag_complete
from machina.graphs.state import RunGraphState
from machina.models import RunRecord, RunStatus, TaskStatus
from machina.reports import build_pr_title, open_github_pr, write_report
from machina.sandbox.docker_runner import DockerRunner
from machina.sandbox.worktree import MergeConflictError, WorktreeManager
from machina.utils import mutate_store_metrics


def run_thread_id(run_id: str, iteration: int = 1) -> str:
    return f"run:{run_id}:r{iteration}" if iteration > 1 else f"run:{run_id}"


async def _set_status_flag(
    store: MachinaStore,
    run_id: str,
    *,
    flag_key: str,
    status_key: str,
    active: bool,
    status_text: str,
) -> None:
    def _apply(metrics: dict[str, Any]) -> None:
        metrics[flag_key] = active
        if active:
            metrics[status_key] = status_text
        else:
            metrics.pop(status_key, None)

    await mutate_store_metrics(store, run_id, _apply)


async def _append_exec_status(store: MachinaStore, run_id: str, message: str) -> None:
    def _apply(metrics: dict[str, Any]) -> None:
        turns = list(metrics.get("turns") or [])
        turns.append({"role": "status", "agent": "executor", "task_id": "", "text": message})
        metrics["turns"] = turns[-120:]

    await mutate_store_metrics(store, run_id, _apply)


async def _sync_run_branch(
    store: MachinaStore,
    wm: WorktreeManager,
    run: RunRecord,
    base_branch: str,
) -> RunGraphState | None:
    try:
        synced, synced_sha = await asyncio.to_thread(
            wm.sync_integration_branch, run.id, run.integration_branch, base_branch
        )
        if synced:
            await store.append_event(
                run.id, "pr_branch_synced", {"base_branch": base_branch, "head_sha": synced_sha}
            )
        return None
    except MergeConflictError as exc:
        await store.update_run_status(run.id, RunStatus.FAILED)
        await store.append_event(
            run.id,
            "pr_sync_conflict",
            {
                "base_branch": base_branch,
                "integration_branch": run.integration_branch,
                "conflicting_files": exc.conflicting_files,
            },
        )
        return {"report_path": None, "pr_url": None, "status": RunStatus.FAILED.value}


async def _record_demos_for_run(
    store: MachinaStore,
    wm: WorktreeManager,
    repo_path: Path,
    run: RunRecord,
    cfg: MachinaConfig,
) -> list[Any]:
    if cfg.demo.enabled:
        await _set_status_flag(
            store, run.id, flag_key="demo_recording", status_key="demo_status",
            active=True, status_text="Verifying feature & recording demo…",
        )
        await _append_exec_status(store, run.id, "Verifying feature visually & recording demo video…")
        await store.append_event(
            run.id, "pr_video_recording", {"message": "Verifying feature & recording demo…"}
        )
    try:
        demos = await asyncio.to_thread(
            record_run_demos, repo_path=repo_path, run=run, config=cfg, worktree_manager=wm
        )
    finally:
        if cfg.demo.enabled:
            await _set_status_flag(
                store, run.id, flag_key="demo_recording", status_key="demo_status",
                active=False, status_text="",
            )
    if demos:
        if any(d.local_path or d.remote_url for d in demos):
            await _append_exec_status(store, run.id, "✓ Visual verification & PR demo video ready.")
        await store.append_event(
            run.id, "demos_recorded", {"demos": [d.model_dump(mode="json") for d in demos]}
        )
    return demos


async def _open_pr_for_run(
    store: MachinaStore,
    repo_path: Path,
    run: RunRecord,
    cfg: MachinaConfig,
    stories: list[Any],
    tasks: list[Any],
    gate_runs: list[Any],
    demos: list[Any],
) -> RunGraphState:
    report_file = await asyncio.to_thread(
        write_report,
        repo_path=repo_path,
        run=run.model_copy(update={"status": RunStatus.COMPLETED}),
        stories=stories,
        tasks=tasks,
        gate_runs=gate_runs,
        demos=demos,
    )
    await _set_status_flag(
        store, run.id, flag_key="pr_creating", status_key="pr_status",
        active=True, status_text="Preparing PR…",
    )
    await _append_exec_status(store, run.id, "Preparing Pull Request…")
    await store.append_event(
        run.id, "pr_creating", {"message": "Preparing PR…", "report_path": str(report_file)}
    )
    try:
        pr_url = await asyncio.to_thread(
            open_github_pr,
            repo_path=repo_path,
            integration_branch=run.integration_branch,
            base_branch=cfg.defaults.base_branch,
            title=build_pr_title(run, stories),
            report_path=report_file,
        )
    finally:
        await _set_status_flag(
            store, run.id, flag_key="pr_creating", status_key="pr_status",
            active=False, status_text="",
        )
    if pr_url:
        await store.set_run_pr_url(run.id, pr_url)
        await _append_exec_status(store, run.id, f"✓ Pull Request opened: {pr_url}")
    await store.update_run_status(run.id, RunStatus.COMPLETED)
    await store.append_event(run.id, "run_completed", {"report_path": str(report_file), "pr_url": pr_url})
    return {"report_path": str(report_file), "pr_url": pr_url, "status": RunStatus.COMPLETED.value}


async def _dispatch_ready_wave_node(store: MachinaStore, state: RunGraphState) -> RunGraphState:
    run_id = state["run_id"]
    run_rec = await store.get_run(run_id)
    if run_rec is not None and run_rec.status in (
        RunStatus.PLANNING, RunStatus.DOR_PENDING, RunStatus.AWAITING_APPROVAL
    ):
        await store.update_run_status(run_id, RunStatus.RUNNING)
        await store.append_event(run_id, "plan_approved", {})
    tasks = await store.list_tasks(run_id)
    if is_dag_complete(tasks):
        return {"all_merged": True, "ready_task_ids": []}
    if run_rec is not None and run_rec.status == RunStatus.INTEGRATING:
        await store.update_run_status(run_id, RunStatus.RUNNING)

    ready_ids: list[str] = []
    for task in get_ready_tasks(tasks):
        await store.update_task(run_id, task.id, status=TaskStatus.READY)
        ready_ids.append(task.id)
    if ready_ids:
        await store.append_event(run_id, "wave_dispatched", {"ready_tasks": ready_ids})

    interrupt({"type": "await_wave_completion", "run_id": run_id, "ready_task_ids": ready_ids})
    refreshed = await store.list_tasks(run_id)
    return {
        "all_merged": is_dag_complete(refreshed),
        "ready_task_ids": [t.id for t in refreshed if t.status == TaskStatus.READY],
    }


async def _open_pr_and_report_node(store: MachinaStore, state: RunGraphState) -> RunGraphState:
    run_id = state["run_id"]
    repo_path = Path(state["repo_path"])
    cfg = load_config(repo_path)

    await store.update_run_status(run_id, RunStatus.INTEGRATING)
    run = await store.get_run(run_id)
    assert run is not None
    stories = await store.list_stories(run_id)
    tasks = await store.list_tasks(run_id)
    gate_runs = await store.list_gate_runs(run_id)

    wm = WorktreeManager(repo_path)
    sync_err = await _sync_run_branch(store, wm, run, cfg.defaults.base_branch)
    if sync_err is not None:
        return sync_err
    demos = await _record_demos_for_run(store, wm, repo_path, run, cfg)
    return await _open_pr_for_run(store, repo_path, run, cfg, stories, tasks, gate_runs, demos)


def _route_after_wave(state: RunGraphState) -> str:
    return "open_pr_and_report" if state.get("all_merged") else "dispatch_ready_wave"


def build_run_graph(
    store: MachinaStore,
    checkpointer: BaseCheckpointSaver[Any],
    *,
    docker_runner: DockerRunner | None = None,
) -> Any:
    """Compile the parent `run_graph` backed by a LangGraph checkpointer."""
    del docker_runner
    builder = StateGraph(RunGraphState)
    builder.add_node("dispatch_ready_wave", partial(_dispatch_ready_wave_node, store))
    builder.add_node("open_pr_and_report", partial(_open_pr_and_report_node, store))
    builder.add_edge(START, "dispatch_ready_wave")
    builder.add_conditional_edges(
        "dispatch_ready_wave",
        _route_after_wave,
        {
            "open_pr_and_report": "open_pr_and_report",
            "dispatch_ready_wave": "dispatch_ready_wave",
        },
    )
    builder.add_edge("open_pr_and_report", END)
    return builder.compile(checkpointer=checkpointer)
