"""Child LangGraph: Per-task Worktree + DoD retry + Human Escalation (`task:<run_id>:<task_id>`)."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from machina.config import load_config
from machina.db.store import MachinaStore
from machina.gates.dod import evaluate_dod
from machina.graphs.state import TaskGraphState
from machina.models import RunProfile, TaskStatus
from machina.sandbox.docker_runner import DockerRunner
from machina.sandbox.worktree import WorktreeManager

ImplementerFn = Callable[[TaskGraphState], Awaitable[None]]

_CHECK_STATUS_LABELS = {
    "lint": "Running Docker lint check…",
    "typecheck": "Running Docker typecheck…",
    "test": "Running Docker unit tests…",
    "holdout": "Running hidden acceptance holdouts…",
    "benchmark": "Running performance benchmark…",
}


def task_thread_id(run_id: str, task_id: str, iteration: int = 1) -> str:
    return (
        f"task:{run_id}:{task_id}:r{iteration}"
        if iteration > 1
        else f"task:{run_id}:{task_id}"
    )


def _make_check_progress_callback(
    store: MachinaStore,
    run_id: str,
    task_id: str,
    loop: asyncio.AbstractEventLoop,
) -> Callable[[str, str, Any], None]:
    def _on_check(phase: str, name: str, _res: Any) -> None:
        if phase != "start":
            return
        label = _CHECK_STATUS_LABELS.get(name)
        if not label:
            return
        with contextlib.suppress(RuntimeError):
            asyncio.run_coroutine_threadsafe(
                store.update_task(run_id, task_id, status_message=label),
                loop,
            )

    return _on_check


async def _apply_escalation_decision(
    store: MachinaStore,
    state: TaskGraphState,
    decision: Any,
) -> TaskGraphState:
    run_id, task_id = state["run_id"], state["task_id"]
    action = decision.get("action", "abort") if isinstance(decision, dict) else str(decision)
    if action == "grant_retries":
        extra = int(decision.get("extra_retries", 2)) if isinstance(decision, dict) else 2
        new_max = state.get("max_retries", 3) + extra
        await store.update_task(
            run_id, task_id, status=TaskStatus.IN_PROGRESS, max_retries=new_max
        )
        return {
            "escalation_action": "grant_retries",
            "max_retries": new_max,
            "status": TaskStatus.IN_PROGRESS.value,
        }
    if action == "manual_fix":
        await store.update_task(run_id, task_id, status=TaskStatus.IN_PROGRESS)
        return {"escalation_action": "manual_fix", "status": TaskStatus.IN_PROGRESS.value}
    return {"escalation_action": "abort"}


async def _create_worktree_node(store: MachinaStore, state: TaskGraphState) -> TaskGraphState:
    run_id, task_id = state["run_id"], state["task_id"]
    wm = WorktreeManager(Path(state["repo_path"]))
    branch_name, wt_path = await asyncio.to_thread(
        wm.create_worktree, run_id, task_id, state["integration_branch"]
    )
    await store.update_task(
        run_id, task_id, status=TaskStatus.IN_PROGRESS, branch_name=branch_name, worktree_path=str(wt_path)
    )
    await store.append_event(
        run_id, "worktree_created", {"branch_name": branch_name, "worktree_path": str(wt_path)}, task_id=task_id
    )
    return {
        "branch_name": branch_name,
        "worktree_path": str(wt_path),
        "attempts": state.get("attempts", 0),
        "status": TaskStatus.IN_PROGRESS.value,
    }


async def _implement_node(
    store: MachinaStore,
    autonomous_implementer: ImplementerFn | None,
    state: TaskGraphState,
) -> TaskGraphState:
    if state.get("mode", "interactive") == "autonomous" and autonomous_implementer is not None:
        await autonomous_implementer(state)
        return {"released": False}

    payload = interrupt(
        {
            "type": "await_implementation",
            "run_id": state["run_id"],
            "task_id": state["task_id"],
            "worktree_path": state["worktree_path"],
            "attempt": state.get("attempts", 0) + 1,
            "max_retries": state.get("max_retries", 3),
            "sanitized_trace": state.get("sanitized_trace", ""),
        }
    )
    if isinstance(payload, dict) and payload.get("action") == "release":
        await store.update_task(state["run_id"], state["task_id"], status=TaskStatus.READY, claimed_by="")
        await store.append_event(
            state["run_id"], "task_released", {"reason": payload.get("reason", "")}, task_id=state["task_id"]
        )
        return {"released": True, "status": TaskStatus.READY.value}
    return {"released": False}


async def _dod_gate_node(
    store: MachinaStore,
    docker_runner: DockerRunner | None,
    state: TaskGraphState,
) -> TaskGraphState:
    run_id, task_id = state["run_id"], state["task_id"]
    repo_path, wt_path = Path(state["repo_path"]), Path(state["worktree_path"])
    cfg = load_config(repo_path)
    run = await store.get_run(run_id)
    task = await store.get_task(run_id, task_id)
    assert run is not None and task is not None

    attempts = state.get("attempts", 0) + 1
    on_check = _make_check_progress_callback(store, run_id, task_id, asyncio.get_running_loop())
    gate = await asyncio.to_thread(
        evaluate_dod,
        run_id=run_id,
        repo_path=repo_path,
        profile=RunProfile(state["profile"]),
        base_ref=state["integration_branch"],
        task=task,
        worktree_path=wt_path,
        config=cfg,
        baseline_metrics=run.baseline_metrics,
        docker_runner=docker_runner,
        on_check=on_check,
    )
    await store.record_gate_run(gate)
    await store.update_task(run_id, task_id, attempts=attempts)
    await store.append_event(
        run_id,
        "dod_passed" if gate.passed else "dod_failed",
        {"gate_id": gate.id, "attempt": attempts, "scope_warnings": gate.scope_warnings},
        task_id=task_id,
    )
    return {
        "attempts": attempts,
        "dod_passed": gate.passed,
        "last_gate_id": gate.id,
        "sanitized_trace": gate.sanitized_trace,
        "scope_warnings": gate.scope_warnings,
    }


async def _human_escalation_node(store: MachinaStore, state: TaskGraphState) -> TaskGraphState:
    run_id, task_id = state["run_id"], state["task_id"]
    existing_task = await store.get_task(run_id, task_id)
    if existing_task is None or existing_task.status != TaskStatus.ESCALATED:
        await store.update_task(run_id, task_id, status=TaskStatus.ESCALATED)
        await store.append_event(
            run_id,
            "task_escalated",
            {"attempts": state.get("attempts", 0), "trace": state.get("sanitized_trace", "")},
            task_id=task_id,
        )
    decision = interrupt(
        {
            "type": "human_escalation",
            "run_id": run_id,
            "task_id": task_id,
            "worktree_path": state["worktree_path"],
            "attempts": state.get("attempts", 0),
            "max_retries": state.get("max_retries", 3),
            "sanitized_trace": state.get("sanitized_trace", ""),
        }
    )
    return await _apply_escalation_decision(store, state, decision)


async def _mark_verified_node(store: MachinaStore, state: TaskGraphState) -> TaskGraphState:
    await store.update_task(state["run_id"], state["task_id"], status=TaskStatus.VERIFIED)
    await store.append_event(
        state["run_id"], "task_verified", {"gate_id": state.get("last_gate_id")}, task_id=state["task_id"]
    )
    return {"status": TaskStatus.VERIFIED.value}


async def _mark_failed_node(store: MachinaStore, state: TaskGraphState) -> TaskGraphState:
    await store.update_task(state["run_id"], state["task_id"], status=TaskStatus.FAILED)
    await store.append_event(
        state["run_id"], "task_failed", {"attempts": state.get("attempts", 0)}, task_id=state["task_id"]
    )
    return {"status": TaskStatus.FAILED.value}


def _route_after_implement(state: TaskGraphState) -> str:
    return END if state.get("released") else "dod_gate"


def _route_after_dod(state: TaskGraphState) -> str:
    if state.get("dod_passed"):
        return "mark_verified"
    max_r = int(state.get("max_retries") or 0)
    if max_r <= 0 or state.get("attempts", 0) < max_r:
        return "implement"
    return "human_escalation"


def _route_after_escalation(state: TaskGraphState) -> str:
    action = state.get("escalation_action", "abort")
    if action == "grant_retries":
        return "implement"
    if action == "manual_fix":
        return "dod_gate"
    return "mark_failed"


def build_task_graph(
    store: MachinaStore,
    checkpointer: BaseCheckpointSaver[Any],
    *,
    docker_runner: DockerRunner | None = None,
    autonomous_implementer: ImplementerFn | None = None,
) -> Any:
    """Compile the per-task child graph backed by a LangGraph checkpointer."""
    builder = StateGraph(TaskGraphState)
    builder.add_node("create_worktree", partial(_create_worktree_node, store))
    builder.add_node("implement", partial(_implement_node, store, autonomous_implementer))
    builder.add_node("dod_gate", partial(_dod_gate_node, store, docker_runner))
    builder.add_node("human_escalation", partial(_human_escalation_node, store))
    builder.add_node("mark_verified", partial(_mark_verified_node, store))
    builder.add_node("mark_failed", partial(_mark_failed_node, store))

    builder.add_edge(START, "create_worktree")
    builder.add_edge("create_worktree", "implement")
    builder.add_conditional_edges(
        "implement", _route_after_implement, {"dod_gate": "dod_gate", END: END}
    )
    builder.add_conditional_edges(
        "dod_gate",
        _route_after_dod,
        {
            "mark_verified": "mark_verified",
            "implement": "implement",
            "human_escalation": "human_escalation",
        },
    )
    builder.add_conditional_edges(
        "human_escalation",
        _route_after_escalation,
        {"implement": "implement", "dod_gate": "dod_gate", "mark_failed": "mark_failed"},
    )
    builder.add_edge("mark_verified", END)
    builder.add_edge("mark_failed", END)
    return builder.compile(checkpointer=checkpointer)
