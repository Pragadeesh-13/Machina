"""Deterministic LangGraph Fast Mode burst runner backed by T3 Code threads.

Skips planning, DoR, human approval, and Docker DoD gates while keeping:
- Postgres run & worker tracking (`orchestrator_mode = "t3_langgraph_fast"`)
- Deterministic T3 thread dispatch, polling, timeout, and abort cancellation
- Clean terminal status transitions (`completed` / `failed` / `aborted`)
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph

from machina.db.store import MachinaStore
from machina.engine import MachinaEngine
from machina.models import RunProfile, RunRecord, RunStatus
from machina.t3_runtime import T3ThreadCancelled, T3ThreadRuntime, T3ThreadTimeout
from machina.utils import mutate_store_metrics


class FastGraphState(TypedDict, total=False):
    run_id: str
    repo_path: str
    profile: str
    intent: str
    title: str
    prompt_text: str
    existing_thread_id: str | None
    provider: str
    model: str
    thought_option_id: str
    thought_level: str | None
    timeout_seconds: float | None
    poll_interval: float
    thread_id: str
    status: str
    error: str


@dataclass(frozen=True)
class _FastCtx:
    store: MachinaStore
    engine: MachinaEngine
    runtime: Any
    event_callback: Any | None = None

    async def emit(self, run_id: str, event_type: str, payload: dict[str, Any]) -> None:
        await self.store.append_event(run_id, event_type, payload)
        if self.event_callback is not None:
            with contextlib.suppress(Exception):
                self.event_callback(event_type, payload, None)

    async def is_aborted(self, run_id: str) -> bool:
        return self.engine._is_run_aborted(await self.store.get_run(run_id))


def fast_thread_id(run_id: str, iteration: int = 1) -> str:
    return f"fast:{run_id}" if iteration <= 1 else f"fast:{run_id}:r{iteration}"


async def _capture_prev_run_id(runtime: Any, existing_tid: str | None) -> str:
    if not existing_tid:
        return ""
    with contextlib.suppress(Exception):
        prev = await runtime.snapshot(existing_tid)
        return str(getattr(prev, "latest_run_id", "") or "")
    return ""


async def _record_fast_dispatched(store: MachinaStore, run_id: str, tid: str) -> None:
    def _apply(metrics: dict[str, Any]) -> None:
        metrics["mode"] = "fast"
        metrics["orchestrator_mode"] = "t3_langgraph_fast"
        if tid:
            metrics["t3_thread_id"] = tid
            metrics["exec_thread_id"] = tid
        workers = dict(metrics.get("orchestrator_workers") or {})
        workers["fast"] = {"role": "fast", "thread_id": tid, "status": "running"}
        metrics["orchestrator_workers"] = workers

    await mutate_store_metrics(store, run_id, _apply)


async def _record_fast_final(store: MachinaStore, run_id: str, final_status: str) -> None:
    def _apply(metrics: dict[str, Any]) -> None:
        workers = dict(metrics.get("orchestrator_workers") or {})
        fast_w = dict(workers.get("fast") or {})
        fast_w["status"] = final_status
        workers["fast"] = fast_w
        metrics["orchestrator_workers"] = workers
        metrics["orchestrator_state"] = final_status

    await mutate_store_metrics(store, run_id, _apply)


def _default_fast_prompt(run: RunRecord, repo_path: Path, state: FastGraphState) -> str:
    custom = str(state.get("prompt_text") or "").strip()
    if custom:
        return custom
    return (
        f"FAST MODE ({run.profile.value}) in `{repo_path}`.\n\n"
        f"Request: {state.get('intent', '')}\n\n"
        "Implement the change directly, run relevant local tests, and report a concise summary."
    )


async def _prepare_fast_node(ctx: _FastCtx, state: FastGraphState) -> FastGraphState:
    run_id = state["run_id"]
    repo_path = str(Path(state["repo_path"]).resolve())
    run = await ctx.store.get_run(run_id)
    if run is None:
        intent = str(state.get("intent") or "").strip()
        title = str(state.get("title") or "").strip() or (
            intent.splitlines()[0][:60] if intent else run_id
        )
        profile = RunProfile(state.get("profile") or RunProfile.FEATURE.value)
        await ctx.store.create_run(
            RunRecord(
                id=run_id,
                title=title,
                repo_path=repo_path,
                profile=profile,
                base_commit="HEAD",
                integration_branch="fast",
                status=RunStatus.RUNNING,
                baseline_metrics={
                    "mode": "fast",
                    "orchestrator_mode": "t3_langgraph_fast",
                    "turns": [{"role": "user", "text": intent}] if intent else [],
                },
            )
        )
        await ctx.emit(run_id, "fast_burst_created", {"profile": profile.value})
    elif ctx.engine._is_run_aborted(run):
        return {"status": "aborted"}
    return {"repo_path": repo_path}


async def _wait_fast_thread(
    ctx: _FastCtx,
    run_id: str,
    tid: str,
    state: FastGraphState,
    previous_run_id: str,
) -> FastGraphState:
    raw_timeout = state.get("timeout_seconds")
    try:
        snap = await ctx.runtime.wait(
            tid,
            timeout_seconds=float(raw_timeout) if raw_timeout is not None else None,
            poll_interval=float(state.get("poll_interval") or 0.5),
            abort_check=lambda: ctx.is_aborted(run_id),
            reason="Fast Mode burst aborted by user",
            previous_run_id=previous_run_id,
        )
    except T3ThreadCancelled as exc:
        await ctx.emit(run_id, "fast_burst_cancelled", {"thread_id": tid})
        return {"thread_id": tid, "status": "aborted", "error": str(exc)}
    except T3ThreadTimeout as exc:
        await ctx.emit(run_id, "fast_burst_timeout", {"thread_id": tid, "error": str(exc)})
        return {"thread_id": tid, "status": "failed", "error": str(exc)}
    return {
        "thread_id": tid,
        "status": "completed" if snap.is_success else "failed",
        "error": ""
        if snap.is_success
        else (snap.error or f"Fast thread ended with status={snap.status}"),
    }


async def _run_fast_worker_node(ctx: _FastCtx, state: FastGraphState) -> FastGraphState:
    if state.get("status") in ("failed", "aborted"):
        return {}
    run_id = state["run_id"]
    repo_path = Path(state["repo_path"]).resolve()
    run = await ctx.store.get_run(run_id)
    if run is None:
        return {"status": "failed", "error": f"Run not found: {run_id}"}
    if ctx.engine._is_run_aborted(run):
        return {"status": "aborted"}

    existing_tid = state.get("existing_thread_id") or None
    previous_run_id = await _capture_prev_run_id(ctx.runtime, existing_tid)
    try:
        disp = await ctx.runtime.dispatch(
            repo_path=repo_path,
            title=f"[fast:{run.profile.value}] {(run.title or run_id)[:38]}",
            prompt_text=_default_fast_prompt(run, repo_path, state),
            existing_thread_id=existing_tid,
            provider=str(state.get("provider") or ""),
            model=str(state.get("model") or ""),
            thought_option_id=str(state.get("thought_option_id") or "thought_level"),
            thought_level=state.get("thought_level"),
        )
    except Exception as exc:  # noqa: BLE001
        await ctx.emit(run_id, "fast_burst_dispatch_failed", {"error": str(exc)})
        return {"status": "failed", "error": f"Fast worker dispatch failed: {exc}"}

    tid = str(disp.thread_id or existing_tid or "")
    await _record_fast_dispatched(ctx.store, run_id, tid)
    await ctx.emit(run_id, "fast_burst_dispatched", {"thread_id": tid})
    if not tid:
        return {"status": "failed", "error": "Fast worker dispatch returned no thread id."}
    return await _wait_fast_thread(ctx, run_id, tid, state, previous_run_id)


async def _finalize_fast_node(ctx: _FastCtx, state: FastGraphState) -> FastGraphState:
    run_id = state["run_id"]
    status = str(state.get("status") or "completed")
    run = await ctx.store.get_run(run_id)
    if run is None:
        return {"status": "failed", "error": f"Run not found: {run_id}"}
    if ctx.engine._is_run_aborted(run) or status == "aborted":
        await ctx.store.update_run_status(run_id, RunStatus.ABORTED)
        final_status = "aborted"
    elif status == "completed":
        await ctx.store.update_run_status(run_id, RunStatus.COMPLETED)
        final_status = "completed"
    else:
        await ctx.store.update_run_status(run_id, RunStatus.FAILED)
        final_status = "failed"

    await _record_fast_final(ctx.store, run_id, final_status)
    await ctx.emit(
        run_id,
        "fast_burst_completed" if final_status == "completed" else "fast_burst_failed",
        {
            "status": final_status,
            "thread_id": state.get("thread_id", ""),
            "error": state.get("error", ""),
        },
    )
    return {
        "status": final_status,
        "error": "" if final_status == "completed" else str(state.get("error") or ""),
    }


def build_fast_graph(
    store: MachinaStore,
    checkpointer: BaseCheckpointSaver[Any],
    *,
    runtime: T3ThreadRuntime | Any | None = None,
    event_callback: Any | None = None,
) -> Any:
    """Compile the deterministic LangGraph Fast Mode burst graph."""
    ctx = _FastCtx(
        store=store,
        engine=MachinaEngine(store, checkpointer=checkpointer),
        runtime=runtime or T3ThreadRuntime(),
        event_callback=event_callback,
    )
    builder = StateGraph(FastGraphState)
    builder.add_node("prepare_fast", partial(_prepare_fast_node, ctx))
    builder.add_node("run_fast_worker", partial(_run_fast_worker_node, ctx))
    builder.add_node("finalize_fast", partial(_finalize_fast_node, ctx))
    builder.add_edge(START, "prepare_fast")
    builder.add_edge("prepare_fast", "run_fast_worker")
    builder.add_edge("run_fast_worker", "finalize_fast")
    builder.add_edge("finalize_fast", END)
    return builder.compile(checkpointer=checkpointer)
