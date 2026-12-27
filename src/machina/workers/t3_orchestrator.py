"""Safe driver for the T3-driven LangGraph sprint orchestrator."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

from langgraph.types import Command

from machina.config import load_config, run_dir
from machina.engine import MachinaEngine
from machina.graphs.fast_graph import build_fast_graph, fast_thread_id
from machina.graphs.sprint_graph import build_sprint_graph, resume_sprint_graph, sprint_thread_id
from machina.t3_runtime import T3ThreadRuntime


def _interrupt_payloads(state: dict[str, Any]) -> list[Any]:
    raw = state.get("__interrupt__") if isinstance(state, dict) else None
    payloads: list[Any] = []
    if not raw:
        return payloads
    for item in raw if isinstance(raw, list) else [raw]:
        value = getattr(item, "value", item)
        if hasattr(value, "model_dump"):
            value = value.model_dump(mode="json")
        payloads.append(value)
    return payloads


async def resolve_sprint_defaults(
    engine: MachinaEngine,
    run_id: str,
    *,
    repo_path: str | Path | None = None,
    profile: str | None = None,
    intent: str = "",
    title: str = "",
    provider: str = "",
    model: str = "",
    thought_level: str | None = None,
) -> dict[str, Any]:
    """Fill repo/profile/provider/model defaults for a new or existing run."""
    run = await engine.store.get_run(run_id)
    if run is not None:
        repo = Path(run.repo_path).resolve()
        resolved_profile = run.profile.value
        resolved_title = title or run.title
        if not intent:
            intent_file = run_dir(repo, run_id) / "intent.md"
            if intent_file.exists():
                intent = intent_file.read_text(encoding="utf-8")
            if not intent:
                for turn in (run.baseline_metrics or {}).get("turns") or []:
                    if isinstance(turn, dict) and turn.get("role") == "user" and turn.get("text"):
                        intent = str(turn["text"])
                        break
    else:
        repo = Path(repo_path or Path.cwd()).resolve()
        resolved_profile = str(profile or "feature")
        resolved_title = title

    try:
        cfg = load_config(repo)
        resolved_provider = provider.strip() or (cfg.defaults.t3_provider or "").strip()
        resolved_model = model.strip() or (cfg.defaults.t3_model or "").strip()
        resolved_thought = (
            thought_level if thought_level is not None else cfg.defaults.t3_thought_level
        )
    except Exception:  # noqa: BLE001 - config may be created by the planner graph node
        resolved_provider = provider.strip()
        resolved_model = model.strip()
        resolved_thought = thought_level

    return {
        "run_id": run_id,
        "repo_path": str(repo),
        "profile": resolved_profile,
        "title": resolved_title or "",
        "intent": intent,
        "provider": resolved_provider,
        "model": resolved_model,
        "thought_level": resolved_thought,
    }


async def run_t3_sprint(
    engine: MachinaEngine,
    run_id: str,
    *,
    runtime: T3ThreadRuntime | Any | None = None,
    repo_path: str | Path | None = None,
    profile: str | None = None,
    intent: str = "",
    title: str = "",
    provider: str = "",
    model: str = "",
    thought_option_id: str = "thought_level",
    thought_level: str | None = None,
    fast_mode: bool = False,
    auto_approve: bool = False,
    human_escalation: bool = False,
    timeout_seconds: float | None = None,
    poll_interval: float = 0.5,
    max_parallel: int | None = None,
    event_callback: Any | None = None,
) -> dict[str, Any]:
    """Run the deterministic LangGraph orchestration for `run_id` using T3 threads."""
    rt = runtime or T3ThreadRuntime()
    defaults = await resolve_sprint_defaults(
        engine,
        run_id,
        repo_path=repo_path,
        profile=profile,
        intent=intent,
        title=title,
        provider=provider,
        model=model,
        thought_level=thought_level,
    )
    graph = build_sprint_graph(
        engine.store,
        engine.checkpointer,
        runtime=rt,
        docker_runner=engine.docker_runner,
        event_callback=event_callback,
    )
    if max_parallel is None:
        try:
            max_parallel = load_config(Path(defaults["repo_path"])).defaults.max_parallel_tasks
        except Exception:  # noqa: BLE001
            max_parallel = 3
    max_parallel = max(1, min(int(max_parallel or 3), 20))
    initial: dict[str, Any] = {
        "run_id": run_id,
        "repo_path": defaults["repo_path"],
        "profile": defaults["profile"],
        "intent": defaults["intent"],
        "title": defaults["title"],
        "provider": defaults["provider"],
        "model": defaults["model"],
        "thought_option_id": thought_option_id,
        "thought_level": defaults["thought_level"],
        "fast_mode": bool(fast_mode),
        "auto_approve": bool(auto_approve or fast_mode),
        "human_escalation": bool(human_escalation),
        "timeout_seconds": float(timeout_seconds) if timeout_seconds is not None else None,
        "poll_interval": float(poll_interval),
        "max_parallel": max_parallel,
    }
    run_now = await engine.store.get_run(run_id)
    iteration = run_now.iteration if run_now is not None else 1
    config = {"configurable": {"thread_id": sprint_thread_id(run_id, iteration)}}
    try:
        state = await graph.ainvoke(initial, config=config)
    except BaseException:
        if hasattr(rt, "interrupt_active"):
            with contextlib.suppress(Exception):
                await rt.interrupt_active(reason="Machina orchestrator cancelled")
        raise
    return await summarize_sprint_state(engine, run_id, state, graph=graph)


async def resume_t3_sprint(
    engine: MachinaEngine,
    run_id: str,
    resume_value: Any,
    *,
    runtime: T3ThreadRuntime | Any | None = None,
    timeout_seconds: float | None = None,
    poll_interval: float = 0.5,
    event_callback: Any | None = None,
) -> dict[str, Any]:
    """Resume a sprint graph paused at approval/escalation `interrupt()`."""
    rt = runtime or T3ThreadRuntime()
    graph = build_sprint_graph(
        engine.store,
        engine.checkpointer,
        runtime=rt,
        docker_runner=engine.docker_runner,
        event_callback=event_callback,
    )
    # Only fill timing defaults on resume; persistent checkpoint state keeps the rest.
    del timeout_seconds, poll_interval
    run_now = await engine.store.get_run(run_id)
    iteration = run_now.iteration if run_now is not None else 1
    try:
        state = await graph.ainvoke(
            Command(resume=resume_value),
            config={"configurable": {"thread_id": sprint_thread_id(run_id, iteration)}},
        )
    except BaseException:
        if hasattr(rt, "interrupt_active"):
            with contextlib.suppress(Exception):
                await rt.interrupt_active(reason="Machina orchestrator cancelled")
        raise
    return await summarize_sprint_state(engine, run_id, state, graph=graph)


async def summarize_sprint_state(
    engine: MachinaEngine,
    run_id: str,
    state: dict[str, Any] | Any,
    *,
    graph: Any | None = None,
) -> dict[str, Any]:
    """Return a compact, JSON-friendly orchestration summary from graph state + DB."""
    del graph
    data: dict[str, Any] = dict(state) if isinstance(state, dict) else {}
    run = await engine.store.get_run(run_id)
    tasks = await engine.store.list_tasks(run_id)
    metrics = dict((run.baseline_metrics or {}) if run else {})
    workers = metrics.get("orchestrator_workers") or {}
    interrupts = _interrupt_payloads(data)
    status = str(data.get("status") or (run.status.value if run else "unknown"))
    if interrupts and status not in ("failed", "aborted", "completed"):
        status = "interrupted"
    if tasks:
        merged_tasks = [t.id for t in tasks if t.status.value == "merged"]
        escalated_tasks = [t.id for t in tasks if t.status.value == "escalated"]
        failed_tasks = [t.id for t in tasks if t.status.value == "failed"]
    else:
        merged_tasks = [str(t) for t in (data.get("merged_task_ids") or []) if str(t)]
        escalated_tasks = [str(t) for t in (data.get("escalated_task_ids") or []) if str(t)]
        failed_tasks = [str(t) for t in (data.get("failed_task_ids") or []) if str(t)]

    summary = {
        "run_id": run_id,
        "status": status,
        "run_status": run.status.value if run else "unknown",
        "interrupted": bool(interrupts),
        "interrupt_payloads": interrupts,
        "plan_thread_id": str(data.get("plan_thread_id") or metrics.get("plan_thread_id") or ""),
        "tester_thread_id": str(
            data.get("tester_thread_id") or metrics.get("tester_thread_id") or ""
        ),
        "orchestrator_workers": workers if isinstance(workers, dict) else {},
        "task_results": list(data.get("task_results") or []),
        "merged_tasks": merged_tasks,
        "escalated_tasks": escalated_tasks,
        "failed_tasks": failed_tasks,
        "pr_url": (run.pr_url if run else None) or data.get("pr_url"),
        "report_path": data.get("report_path"),
        "error": "" if status == "completed" else str(data.get("error") or ""),
        "wave_index": int(data.get("wave_index") or 0),
    }
    return summary


async def run_t3_fast(
    engine: MachinaEngine,
    run_id: str,
    *,
    runtime: T3ThreadRuntime | Any | None = None,
    repo_path: str | Path | None = None,
    profile: str | None = None,
    intent: str = "",
    title: str = "",
    prompt_text: str = "",
    existing_thread_id: str | None = None,
    provider: str = "",
    model: str = "",
    thought_option_id: str = "thought_level",
    thought_level: str | None = None,
    timeout_seconds: float | None = None,
    poll_interval: float = 0.5,
    event_callback: Any | None = None,
) -> dict[str, Any]:
    """Run a deterministic LangGraph Fast Mode burst via a T3 Code thread."""
    rt = runtime or T3ThreadRuntime()
    defaults = await resolve_sprint_defaults(
        engine,
        run_id,
        repo_path=repo_path,
        profile=profile,
        intent=intent,
        title=title,
        provider=provider,
        model=model,
        thought_level=thought_level,
    )
    graph = build_fast_graph(
        engine.store,
        engine.checkpointer,
        runtime=rt,
        event_callback=event_callback,
    )
    initial: dict[str, Any] = {
        "run_id": run_id,
        "repo_path": defaults["repo_path"],
        "profile": defaults["profile"],
        "intent": defaults["intent"],
        "title": defaults["title"],
        "prompt_text": prompt_text,
        "existing_thread_id": existing_thread_id,
        "provider": defaults["provider"],
        "model": defaults["model"],
        "thought_option_id": thought_option_id,
        "thought_level": defaults["thought_level"],
        "timeout_seconds": float(timeout_seconds) if timeout_seconds is not None else None,
        "poll_interval": float(poll_interval),
    }
    existing_run = await engine.store.get_run(run_id)
    iteration = max(
        1,
        int(((existing_run.baseline_metrics or {}).get("iteration") or 1) if existing_run else 1),
    )
    try:
        state = await graph.ainvoke(
            initial,
            config={"configurable": {"thread_id": fast_thread_id(run_id, iteration)}},
        )
    except BaseException:
        if hasattr(rt, "interrupt_active"):
            with contextlib.suppress(Exception):
                await rt.interrupt_active(reason="Machina fast burst cancelled")
        raise
    return {
        "run_id": run_id,
        "status": str(state.get("status") or "unknown"),
        "thread_id": str(state.get("thread_id") or ""),
        "error": str(state.get("error") or ""),
    }


# Re-export for callers that only need the resume helper.
__all__ = [
    "T3ThreadRuntime",
    "fast_thread_id",
    "resolve_sprint_defaults",
    "resume_sprint_graph",
    "resume_t3_sprint",
    "run_t3_fast",
    "run_t3_sprint",
    "sprint_thread_id",
    "summarize_sprint_state",
]
