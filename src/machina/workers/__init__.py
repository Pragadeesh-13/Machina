"""Provider-agnostic planner, autonomous coding worker, and T3 LangGraph orchestrator."""

from __future__ import annotations

from typing import Any

from machina.workers.autonomous import AutonomousWorker, run_autonomous_sprint
from machina.workers.planner import LLMPlanner, PlanBundle

__all__ = [
    "AutonomousWorker",
    "LLMPlanner",
    "PlanBundle",
    "resume_t3_sprint",
    "run_autonomous_sprint",
    "run_t3_sprint",
    "sprint_thread_id",
]


def __getattr__(name: str) -> Any:
    # Lazy re-export avoids an import cycle: sprint_graph -> t3_prompts ->
    # workers package -> t3_orchestrator -> sprint_graph.
    if name in {"resume_t3_sprint", "run_t3_sprint", "sprint_thread_id"}:
        from machina.workers import t3_orchestrator

        return getattr(t3_orchestrator, name)
    raise AttributeError(name)
