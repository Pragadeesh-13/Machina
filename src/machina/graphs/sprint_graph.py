"""LangGraph sprint orchestration driven by T3 Code worker threads.

Thin graph assembler delegating shared state/dispatch to `sprint_context`,
lifecycle nodes to `sprint_nodes`, task execution to `sprint_task_runner`,
and PR/slop/demo finalization to `sprint_finalize`.
"""

from __future__ import annotations

from functools import partial
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from machina.db.store import MachinaStore
from machina.engine import MachinaEngine
from machina.graphs.sprint_context import (
    SprintContext,
    SprintGraphState,
    _append_plan_revision_turns,
    _extract_last_assistant_text,
    _is_holdout_only_failure,
    _maybe_sleep,
    _normalize_review_verdict,
    _parse_code_review_verdict,
    _parse_plan_approval_decision,
)
from machina.graphs.sprint_finalize import finalize_run_node
from machina.graphs.sprint_nodes import (
    approve_plan_node,
    escalation_gate_node,
    fail_run_node,
    prepare_plan_node,
    route_after_approve,
    route_after_escalation,
    route_after_schedule,
    schedule_wave_node,
    start_sprint_node,
)
from machina.sandbox.docker_runner import DockerRunner
from machina.t3_runtime import T3ThreadRuntime


def sprint_thread_id(run_id: str, iteration: int = 1) -> str:
    return f"sprint:{run_id}:r{iteration}" if iteration > 1 else f"sprint:{run_id}"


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
    ctx = SprintContext(
        store=store,
        engine=engine,
        runtime=rt,
        event_callback=event_callback,
    )

    builder = StateGraph(SprintGraphState)
    builder.add_node("prepare_plan", partial(prepare_plan_node, ctx))
    builder.add_node("approve_plan", partial(approve_plan_node, ctx))
    builder.add_node("start_sprint", partial(start_sprint_node, ctx))
    builder.add_node("schedule_wave", partial(schedule_wave_node, ctx))
    builder.add_node("escalation_gate", partial(escalation_gate_node, ctx))
    builder.add_node("finalize_run", partial(finalize_run_node, ctx))
    builder.add_node("fail_run", partial(fail_run_node, ctx))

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


__all__ = [
    "SprintContext",
    "SprintGraphState",
    "_append_plan_revision_turns",
    "_extract_last_assistant_text",
    "_is_holdout_only_failure",
    "_maybe_sleep",
    "_normalize_review_verdict",
    "_parse_code_review_verdict",
    "_parse_plan_approval_decision",
    "build_sprint_graph",
    "interrupt",
    "resume_sprint_graph",
    "sprint_thread_id",
]
