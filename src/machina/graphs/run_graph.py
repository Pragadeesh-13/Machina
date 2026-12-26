"""Parent LangGraph: Agile Sprint lifecycle (`thread_id = "run:<run_id>"`)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from machina.config import load_config
from machina.db.store import MachinaStore
from machina.demos import record_run_demos
from machina.gates.dag import get_ready_tasks, is_dag_complete
from machina.graphs.state import RunGraphState
from machina.models import RunStatus, TaskStatus
from machina.reports import build_pr_title, open_github_pr, write_report
from machina.sandbox.docker_runner import DockerRunner
from machina.sandbox.worktree import MergeConflictError, WorktreeManager


def run_thread_id(run_id: str, iteration: int = 1) -> str:
    return f"run:{run_id}:r{iteration}" if iteration > 1 else f"run:{run_id}"


def build_run_graph(
    store: MachinaStore,
    checkpointer: BaseCheckpointSaver[Any],
    *,
    docker_runner: DockerRunner | None = None,
) -> Any:
    """Compile the parent `run_graph` backed by a LangGraph checkpointer."""

    async def dispatch_ready_wave_node(state: RunGraphState) -> RunGraphState:
        run_id = state["run_id"]
        run_rec = await store.get_run(run_id)
        if run_rec is not None and run_rec.status in (
            RunStatus.PLANNING,
            RunStatus.DOR_PENDING,
            RunStatus.AWAITING_APPROVAL,
        ):
            await store.update_run_status(run_id, RunStatus.RUNNING)
            await store.append_event(run_id, "plan_approved", {})
        tasks = await store.list_tasks(run_id)

        if is_dag_complete(tasks):
            return {"all_merged": True, "ready_task_ids": []}

        if run_rec is not None and run_rec.status == RunStatus.INTEGRATING:
            await store.update_run_status(run_id, RunStatus.RUNNING)

        ready = get_ready_tasks(tasks)
        ready_ids: list[str] = []
        for task in ready:
            await store.update_task(run_id, task.id, status=TaskStatus.READY)
            ready_ids.append(task.id)

        if ready_ids:
            await store.append_event(run_id, "wave_dispatched", {"ready_tasks": ready_ids})

        # Pause until tasks in the current wave merge and signal the run graph to re-check.
        interrupt(
            {
                "type": "await_wave_completion",
                "run_id": run_id,
                "ready_task_ids": ready_ids,
            }
        )
        refreshed = await store.list_tasks(run_id)
        return {
            "all_merged": is_dag_complete(refreshed),
            "ready_task_ids": [t.id for t in refreshed if t.status == TaskStatus.READY],
        }

    def route_after_wave(state: RunGraphState) -> str:
        return "open_pr_and_report" if state.get("all_merged") else "dispatch_ready_wave"

    async def open_pr_and_report_node(state: RunGraphState) -> RunGraphState:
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
        try:
            synced, synced_sha = await asyncio.to_thread(
                wm.sync_integration_branch,
                run_id,
                run.integration_branch,
                cfg.defaults.base_branch,
            )
            if synced:
                await store.append_event(
                    run_id,
                    "pr_branch_synced",
                    {"base_branch": cfg.defaults.base_branch, "head_sha": synced_sha},
                )
        except MergeConflictError as exc:
            await store.update_run_status(run_id, RunStatus.FAILED)
            await store.append_event(
                run_id,
                "pr_sync_conflict",
                {
                    "base_branch": cfg.defaults.base_branch,
                    "integration_branch": run.integration_branch,
                    "conflicting_files": exc.conflicting_files,
                },
            )
            return {
                "report_path": None,
                "pr_url": None,
                "status": RunStatus.FAILED.value,
            }

        async def _set_demo_recording(recording: bool) -> None:
            def _apply(updated_metrics: dict[str, Any]) -> None:
                if recording:
                    updated_metrics["demo_recording"] = True
                    updated_metrics["demo_status"] = "Verifying feature & recording demo…"
                else:
                    updated_metrics["demo_recording"] = False
                    updated_metrics.pop("demo_status", None)

            if hasattr(store, "mutate_run_metrics"):
                await store.mutate_run_metrics(run_id, _apply)
            else:
                latest = await store.get_run(run_id)
                if latest is None:
                    return
                updated_metrics = dict(latest.baseline_metrics or {})
                _apply(updated_metrics)
                await store.update_run_metrics(run_id, updated_metrics)

        async def _append_exec_status(msg: str) -> None:
            def _apply(m: dict[str, Any]) -> None:
                turns = list(m.get("turns") or [])
                turns.append({"role": "status", "agent": "executor", "task_id": "", "text": msg})
                m["turns"] = turns[-120:]

            if hasattr(store, "mutate_run_metrics"):
                await store.mutate_run_metrics(run_id, _apply)
            else:
                latest = await store.get_run(run_id)
                if latest is not None:
                    upd = dict(latest.baseline_metrics or {})
                    _apply(upd)
                    await store.update_run_metrics(run_id, upd)

        demos = []
        if cfg.demo.enabled:
            await _set_demo_recording(True)
            await _append_exec_status("Verifying feature visually & recording demo video…")
            await store.append_event(
                run_id,
                "pr_video_recording",
                {"message": "Verifying feature & recording demo…"},
            )
        try:
            demos = await asyncio.to_thread(
                record_run_demos,
                repo_path=repo_path,
                run=run,
                config=cfg,
                worktree_manager=wm,
            )
        finally:
            if cfg.demo.enabled:
                await _set_demo_recording(False)
        if demos:
            recorded_ok = any(d.local_path or d.remote_url for d in demos)
            if recorded_ok:
                await _append_exec_status("✓ Visual verification & PR demo video ready.")
            await store.append_event(
                run_id,
                "demos_recorded",
                {"demos": [d.model_dump(mode="json") for d in demos]},
            )

        async def _set_pr_creating(creating: bool) -> None:
            def _apply(updated_metrics: dict[str, Any]) -> None:
                if creating:
                    updated_metrics["pr_creating"] = True
                    updated_metrics["pr_status"] = "Preparing PR…"
                else:
                    updated_metrics["pr_creating"] = False
                    updated_metrics.pop("pr_status", None)

            if hasattr(store, "mutate_run_metrics"):
                await store.mutate_run_metrics(run_id, _apply)
            else:
                latest = await store.get_run(run_id)
                if latest is None:
                    return
                updated_metrics = dict(latest.baseline_metrics or {})
                _apply(updated_metrics)
                await store.update_run_metrics(run_id, updated_metrics)

        report_file = await asyncio.to_thread(
            write_report,
            repo_path=repo_path,
            run=run.model_copy(update={"status": RunStatus.COMPLETED}),
            stories=stories,
            tasks=tasks,
            gate_runs=gate_runs,
            demos=demos,
        )
        await _set_pr_creating(True)
        await _append_exec_status("Preparing Pull Request…")
        await store.append_event(
            run_id,
            "pr_creating",
            {"message": "Preparing PR…", "report_path": str(report_file)},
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
            await _set_pr_creating(False)
        if pr_url:
            await store.set_run_pr_url(run_id, pr_url)
            await _append_exec_status(f"✓ Pull Request opened: {pr_url}")
        await store.update_run_status(run_id, RunStatus.COMPLETED)
        await store.append_event(
            run_id,
            "run_completed",
            {"report_path": str(report_file), "pr_url": pr_url},
        )
        return {
            "report_path": str(report_file),
            "pr_url": pr_url,
            "status": RunStatus.COMPLETED.value,
        }

    builder = StateGraph(RunGraphState)
    builder.add_node("dispatch_ready_wave", dispatch_ready_wave_node)
    builder.add_node("open_pr_and_report", open_pr_and_report_node)

    builder.add_edge(START, "dispatch_ready_wave")
    builder.add_conditional_edges(
        "dispatch_ready_wave",
        route_after_wave,
        {
            "open_pr_and_report": "open_pr_and_report",
            "dispatch_ready_wave": "dispatch_ready_wave",
        },
    )
    builder.add_edge("open_pr_and_report", END)

    return builder.compile(checkpointer=checkpointer)
