"""Parent LangGraph: Agile Sprint lifecycle (`thread_id = "run:<run_id>"`)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from machina.config import load_config
from machina.db.store import MachinaStore
from machina.demos import record_run_demos
from machina.gates.dag import get_ready_tasks, is_dag_complete
from machina.gates.dor import evaluate_dor
from machina.graphs.state import RunGraphState
from machina.models import RunProfile, RunStatus, TaskStatus
from machina.reports import build_pr_title, open_github_pr, write_report
from machina.sandbox.docker_runner import DockerRunner
from machina.sandbox.worktree import MergeConflictError, WorktreeManager


def run_thread_id(run_id: str) -> str:
    return f"run:{run_id}"


def build_run_graph(
    store: MachinaStore,
    checkpointer: BaseCheckpointSaver[Any],
    *,
    docker_runner: DockerRunner | None = None,
) -> Any:
    """Compile the parent `run_graph` backed by a LangGraph checkpointer."""

    async def dor_gate_node(state: RunGraphState) -> RunGraphState:
        run_id = state["run_id"]
        repo_path = Path(state["repo_path"])
        profile = RunProfile(state["profile"])
        base_commit = state["base_commit"]

        await store.update_run_status(run_id, RunStatus.DOR_PENDING)
        cfg = load_config(repo_path)
        tasks = await store.list_tasks(run_id)

        gate, baseline_metrics = evaluate_dor(
            run_id=run_id,
            repo_path=repo_path,
            profile=profile,
            base_commit=base_commit,
            tasks=tasks,
            config=cfg,
            docker_runner=docker_runner,
        )
        await store.record_gate_run(gate)
        if baseline_metrics:
            await store.update_run_metrics(run_id, baseline_metrics)

        if gate.passed:
            await store.update_run_status(run_id, RunStatus.AWAITING_APPROVAL)
            await store.append_event(run_id, "dor_passed", {"gate_id": gate.id})
        else:
            await store.update_run_status(run_id, RunStatus.DOR_FAILED)
            await store.append_event(
                run_id,
                "dor_failed",
                {"gate_id": gate.id, "trace": gate.sanitized_trace},
            )

        return {
            "dor_passed": gate.passed,
            "dor_gate_id": gate.id,
            "dor_trace": gate.sanitized_trace,
            "status": RunStatus.AWAITING_APPROVAL.value if gate.passed else RunStatus.DOR_FAILED.value,
        }

    def route_after_dor(state: RunGraphState) -> str:
        return "dor_human_approval" if state.get("dor_passed") else END

    async def dor_human_approval_node(state: RunGraphState) -> RunGraphState:
        run_id = state["run_id"]
        decision = interrupt(
            {
                "type": "dor_approval",
                "run_id": run_id,
                "dor_gate_id": state.get("dor_gate_id"),
                "message": f"DoR passed for run {run_id}. Approve with `machina approve {run_id}`.",
            }
        )
        approved = bool(
            decision.get("approved", True) if isinstance(decision, dict) else decision
        )
        if not approved:
            await store.update_run_status(run_id, RunStatus.ABORTED)
            await store.append_event(run_id, "dor_rejected", {})
            return {"approved": False, "status": RunStatus.ABORTED.value}

        await store.update_run_status(run_id, RunStatus.RUNNING)
        await store.append_event(run_id, "dor_approved", {})
        return {"approved": True, "status": RunStatus.RUNNING.value}

    def route_after_approval(state: RunGraphState) -> str:
        return "dispatch_ready_wave" if state.get("approved") else END

    async def dispatch_ready_wave_node(state: RunGraphState) -> RunGraphState:
        run_id = state["run_id"]
        tasks = await store.list_tasks(run_id)

        if is_dag_complete(tasks):
            return {"all_merged": True, "ready_task_ids": []}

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
        # Re-evaluate completion on resume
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

        # Pre-PR sync with latest base branch to prevent conflicting PRs
        wm = WorktreeManager(repo_path)
        try:
            synced, synced_sha = wm.sync_integration_branch(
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

        demos = record_run_demos(
            repo_path=repo_path,
            run=run,
            config=cfg,
            worktree_manager=wm,
        )
        if demos:
            await store.append_event(
                run_id,
                "demos_recorded",
                {"demos": [d.model_dump(mode="json") for d in demos]},
            )

        report_file = write_report(
            repo_path=repo_path,
            run=run,
            stories=stories,
            tasks=tasks,
            gate_runs=gate_runs,
            demos=demos,
        )
        pr_url = open_github_pr(
            repo_path=repo_path,
            integration_branch=run.integration_branch,
            base_branch=cfg.defaults.base_branch,
            title=build_pr_title(run, stories),
            report_path=report_file,
        )
        if pr_url:
            await store.set_run_pr_url(run_id, pr_url)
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
    builder.add_node("dor_gate", dor_gate_node)
    builder.add_node("dor_human_approval", dor_human_approval_node)
    builder.add_node("dispatch_ready_wave", dispatch_ready_wave_node)
    builder.add_node("open_pr_and_report", open_pr_and_report_node)

    builder.add_edge(START, "dor_gate")
    builder.add_conditional_edges(
        "dor_gate",
        route_after_dor,
        {"dor_human_approval": "dor_human_approval", END: END},
    )
    builder.add_conditional_edges(
        "dor_human_approval",
        route_after_approval,
        {"dispatch_ready_wave": "dispatch_ready_wave", END: END},
    )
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
