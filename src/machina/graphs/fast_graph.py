"""Deterministic LangGraph Fast Mode burst runner backed by T3 Code threads.

Skips planning, DoR, human approval, and Docker DoD gates while keeping:
- Postgres run & worker tracking (`orchestrator_mode = "t3_langgraph_fast"`)
- Deterministic T3 thread dispatch, polling, timeout, and abort cancellation
- Clean terminal status transitions (`completed` / `failed` / `aborted`)
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph

from machina.db.store import MachinaStore
from machina.engine import MachinaEngine
from machina.models import RunProfile, RunRecord, RunStatus
from machina.t3_runtime import T3ThreadCancelled, T3ThreadRuntime, T3ThreadTimeout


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
    timeout_seconds: float
    poll_interval: float
    thread_id: str
    status: str
    error: str


def fast_thread_id(run_id: str, iteration: int = 1) -> str:
    return f"fast:{run_id}" if iteration <= 1 else f"fast:{run_id}:r{iteration}"


def build_fast_graph(
    store: MachinaStore,
    checkpointer: BaseCheckpointSaver[Any],
    *,
    runtime: T3ThreadRuntime | Any | None = None,
    event_callback: Any | None = None,
) -> Any:
    """Compile the deterministic LangGraph Fast Mode burst graph."""
    rt = runtime or T3ThreadRuntime()
    engine = MachinaEngine(store, checkpointer=checkpointer)

    async def _event(run_id: str, event_type: str, payload: dict[str, Any]) -> None:
        await store.append_event(run_id, event_type, payload)
        if event_callback is not None:
            with contextlib.suppress(Exception):
                event_callback(event_type, payload, None)

    async def _is_aborted(run_id: str) -> bool:
        run = await store.get_run(run_id)
        return engine._is_run_aborted(run)

    async def prepare_fast_node(state: FastGraphState) -> FastGraphState:
        run_id = state["run_id"]
        repo_path = str(Path(state["repo_path"]).resolve())
        run = await store.get_run(run_id)
        if run is None:
            intent = str(state.get("intent") or "").strip()
            title = str(state.get("title") or "").strip() or (intent.splitlines()[0][:60] if intent else run_id)
            profile = RunProfile(state.get("profile") or RunProfile.FEATURE.value)
            await store.create_run(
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
            await _event(run_id, "fast_burst_created", {"profile": profile.value})
        elif engine._is_run_aborted(run):
            return {"status": "aborted"}
        return {"repo_path": repo_path}

    async def run_fast_worker_node(state: FastGraphState) -> FastGraphState:
        if state.get("status") in ("failed", "aborted"):
            return {}
        run_id = state["run_id"]
        repo_path = Path(state["repo_path"]).resolve()
        run = await store.get_run(run_id)
        if run is None:
            return {"status": "failed", "error": f"Run not found: {run_id}"}
        if engine._is_run_aborted(run):
            return {"status": "aborted"}

        prompt_text = str(state.get("prompt_text") or "").strip() or (
            f"FAST MODE ({run.profile.value}) in `{repo_path}`.\n\n"
            f"Request: {state.get('intent', '')}\n\n"
            "Implement the change directly, run relevant local tests, and report a concise summary."
        )
        title = f"[fast:{run.profile.value}] {(run.title or run_id)[:38]}"
        existing_tid = state.get("existing_thread_id") or None
        previous_run_id = ""
        if existing_tid:
            with contextlib.suppress(Exception):
                prev = await rt.snapshot(existing_tid)
                previous_run_id = str(getattr(prev, "latest_run_id", "") or "")

        try:
            disp = await rt.dispatch(
                repo_path=repo_path,
                title=title,
                prompt_text=prompt_text,
                existing_thread_id=existing_tid,
                provider=str(state.get("provider") or ""),
                model=str(state.get("model") or ""),
                thought_option_id=str(state.get("thought_option_id") or "thought_level"),
                thought_level=state.get("thought_level"),
            )
        except Exception as exc:  # noqa: BLE001
            await _event(run_id, "fast_burst_dispatch_failed", {"error": str(exc)})
            return {"status": "failed", "error": f"Fast worker dispatch failed: {exc}"}

        tid = str(disp.thread_id or existing_tid or "")

        def _apply_dispatched(metrics: dict[str, Any]) -> None:
            metrics["mode"] = "fast"
            metrics["orchestrator_mode"] = "t3_langgraph_fast"
            if tid:
                metrics["t3_thread_id"] = tid
                metrics["exec_thread_id"] = tid
            workers = dict(metrics.get("orchestrator_workers") or {})
            workers["fast"] = {"role": "fast", "thread_id": tid, "status": "running"}
            metrics["orchestrator_workers"] = workers

        await engine._mutate_metrics(run_id, _apply_dispatched)
        await _event(run_id, "fast_burst_dispatched", {"thread_id": tid})

        if not tid:
            return {"status": "failed", "error": "Fast worker dispatch returned no thread id."}

        try:
            snap = await rt.wait(
                tid,
                timeout_seconds=(
                    float(state["timeout_seconds"])
                    if state.get("timeout_seconds") is not None
                    else None
                ),
                poll_interval=float(state.get("poll_interval") or 0.5),
                abort_check=lambda: _is_aborted(run_id),
                reason="Fast Mode burst aborted by user",
                previous_run_id=previous_run_id,
            )
        except T3ThreadCancelled as exc:
            await _event(run_id, "fast_burst_cancelled", {"thread_id": tid})
            return {"thread_id": tid, "status": "aborted", "error": str(exc)}
        except T3ThreadTimeout as exc:
            await _event(run_id, "fast_burst_timeout", {"thread_id": tid, "error": str(exc)})
            return {"thread_id": tid, "status": "failed", "error": str(exc)}

        return {
            "thread_id": tid,
            "status": "completed" if snap.is_success else "failed",
            "error": "" if snap.is_success else (snap.error or f"Fast thread ended with status={snap.status}"),
        }

    async def finalize_fast_node(state: FastGraphState) -> FastGraphState:
        run_id = state["run_id"]
        status = str(state.get("status") or "completed")
        run = await store.get_run(run_id)
        if run is None:
            return {"status": "failed", "error": f"Run not found: {run_id}"}
        if engine._is_run_aborted(run) or status == "aborted":
            await store.update_run_status(run_id, RunStatus.ABORTED)
            final_status = "aborted"
        elif status == "completed":
            await store.update_run_status(run_id, RunStatus.COMPLETED)
            final_status = "completed"
        else:
            await store.update_run_status(run_id, RunStatus.FAILED)
            final_status = "failed"

        def _apply_final(metrics: dict[str, Any]) -> None:
            workers = dict(metrics.get("orchestrator_workers") or {})
            fast_w = dict(workers.get("fast") or {})
            fast_w["status"] = final_status
            workers["fast"] = fast_w
            metrics["orchestrator_workers"] = workers
            metrics["orchestrator_state"] = final_status

        await engine._mutate_metrics(run_id, _apply_final)
        await _event(
            run_id,
            "fast_burst_completed" if final_status == "completed" else "fast_burst_failed",
            {"status": final_status, "thread_id": state.get("thread_id", ""), "error": state.get("error", "")},
        )
        return {"status": final_status, "error": "" if final_status == "completed" else str(state.get("error") or "")}

    builder = StateGraph(FastGraphState)
    builder.add_node("prepare_fast", prepare_fast_node)
    builder.add_node("run_fast_worker", run_fast_worker_node)
    builder.add_node("finalize_fast", finalize_fast_node)
    builder.add_edge(START, "prepare_fast")
    builder.add_edge("prepare_fast", "run_fast_worker")
    builder.add_edge("run_fast_worker", "finalize_fast")
    builder.add_edge("finalize_fast", END)
    return builder.compile(checkpointer=checkpointer)
