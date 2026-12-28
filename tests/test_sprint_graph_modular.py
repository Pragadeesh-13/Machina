"""Unit tests for the modular LangGraph orchestrators and `t3_orchestrator` optimizations."""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from machina.config import DefaultsConfig, MachinaConfig, save_config
from machina.graphs import (
    fast_graph,
    run_graph,
    sprint_context,
    sprint_finalize,
    sprint_graph,
    sprint_nodes,
    sprint_task_runner,
    task_graph,
)
from machina.models import RunProfile, RunRecord, RunStatus
from machina.t3_runtime import T3ThreadCancelled, T3ThreadSnapshot, T3ThreadTimeout
from machina.workers import t3_orchestrator


class _MemStore:
    """Minimal in-memory store without `mutate_run_metrics` to verify fallback paths."""

    def __init__(self, run: RunRecord | None = None) -> None:
        self._runs: dict[str, RunRecord] = {run.id: run} if run is not None else {}
        self.events: list[tuple[str, str, dict[str, Any], str | None]] = []
        self.get_run_calls = 0

    async def get_run(self, run_id: str) -> RunRecord | None:
        self.get_run_calls += 1
        return self._runs.get(run_id)

    async def create_run(self, run: RunRecord) -> None:
        self._runs[run.id] = run

    async def update_run_metrics(self, run_id: str, metrics: dict[str, Any]) -> None:
        if run_id in self._runs:
            self._runs[run_id] = self._runs[run_id].model_copy(
                update={"baseline_metrics": dict(metrics)}
            )

    async def update_run_status(self, run_id: str, status: RunStatus) -> None:
        if run_id in self._runs:
            self._runs[run_id] = self._runs[run_id].model_copy(update={"status": status})

    async def list_tasks(self, run_id: str) -> list[Any]:
        return []

    async def append_event(
        self,
        run_id: str,
        event_type: str,
        payload: dict[str, Any],
        *,
        task_id: str | None = None,
    ) -> None:
        self.events.append((run_id, event_type, dict(payload), task_id))


class _FakeRuntime:
    def __init__(
        self,
        *,
        dispatch_tid: str = "mcp:t-new",
        prev_run_id: str = "prev-r1",
        wait_result: Any = None,
        wait_exc: Exception | None = None,
    ) -> None:
        self.dispatch_tid = dispatch_tid
        self.prev_run_id = prev_run_id
        self.wait_result = wait_result or T3ThreadSnapshot(
            thread_id=dispatch_tid, status="completed", latest_run_id="r2"
        )
        self.wait_exc = wait_exc
        self.snapshot_calls: list[str] = []
        self.dispatch_calls: list[dict[str, Any]] = []
        self.wait_calls: list[dict[str, Any]] = []

    async def snapshot(self, thread_id: str) -> T3ThreadSnapshot:
        self.snapshot_calls.append(thread_id)
        return T3ThreadSnapshot(
            thread_id=thread_id, status="completed", latest_run_id=self.prev_run_id
        )

    async def dispatch(self, **kwargs: Any) -> SimpleNamespace:
        self.dispatch_calls.append(kwargs)
        return SimpleNamespace(thread_id=self.dispatch_tid)

    async def wait(self, thread_id: str, **kwargs: Any) -> Any:
        self.wait_calls.append({"thread_id": thread_id, **kwargs})
        if self.wait_exc is not None:
            raise self.wait_exc
        return self.wait_result


def _make_run(repo_path: Path, *, iteration: int = 1) -> RunRecord:
    return RunRecord(
        id="run-mod-t6",
        title="Modular graphs",
        repo_path=str(repo_path),
        profile=RunProfile.FEATURE,
        base_commit="abc123",
        integration_branch="feat/mod-graphs",
        status=RunStatus.RUNNING,
        baseline_metrics={"iteration": iteration},
    )


# ---------------------------------------------------------------------------
# SprintContext & dispatch_and_wait
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sprint_context_attributes_and_dispatch_and_wait_lifecycle(tmp_path: Path) -> None:
    sig = inspect.signature(sprint_context.SprintContext.dispatch_and_wait)
    assert sig.parameters["timeout_seconds"].default is None

    run = _make_run(tmp_path)
    store = _MemStore(run)
    rt = _FakeRuntime(dispatch_tid="mcp:t-42", prev_run_id="prev-99")
    ctx = sprint_context.SprintContext(store=store, engine=SimpleNamespace(), runtime=rt)

    assert isinstance(ctx.beyonder_lock, asyncio.Lock)
    assert isinstance(ctx.merge_lock, asyncio.Lock)
    assert isinstance(ctx.tester_tasks, dict)

    seen_tids: list[str] = []

    async def _on_tid(tid: str) -> None:
        seen_tids.append(tid)
        latest = await store.get_run(run.id)
        assert latest is not None
        assert latest.baseline_metrics["orchestrator_workers"]["T1"]["status"] == "running"

    tid, snap = await ctx.dispatch_and_wait(
        run_id=run.id,
        repo_path=tmp_path,
        title="[exec T1] test",
        prompt_text="implement T1",
        worker_key="T1",
        worker_role="exec",
        task_id="T1",
        existing_thread_id="mcp:existing-1",
        provider="antigravity",
        model="gemini",
        on_thread_id=_on_tid,
    )
    assert tid == "mcp:t-42"
    assert snap.status == "completed"
    assert seen_tids == ["mcp:t-42"]
    assert rt.snapshot_calls == ["mcp:existing-1"]
    assert rt.wait_calls[0]["previous_run_id"] == "prev-99"
    assert rt.wait_calls[0]["timeout_seconds"] is None
    latest = await store.get_run(run.id)
    assert latest is not None
    assert latest.baseline_metrics["orchestrator_workers"]["T1"]["status"] == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "expected_status"),
    [
        (T3ThreadCancelled("mcp:t-err", "aborted"), "cancelled"),
        (T3ThreadTimeout("mcp:t-err", "timed out"), "timeout"),
    ],
)
async def test_sprint_context_dispatch_and_wait_propagates_cancel_and_timeout(
    tmp_path: Path,
    exc: Exception,
    expected_status: str,
) -> None:
    run = _make_run(tmp_path)
    store = _MemStore(run)
    rt = _FakeRuntime(dispatch_tid="mcp:t-err", wait_exc=exc)
    ctx = sprint_context.SprintContext(store=store, engine=SimpleNamespace(), runtime=rt)

    with pytest.raises(type(exc)):
        await ctx.dispatch_and_wait(
            run_id=run.id,
            repo_path=tmp_path,
            title="worker",
            prompt_text="go",
            worker_key="planner",
            worker_role="planner",
        )
    latest = await store.get_run(run.id)
    assert latest is not None
    assert latest.baseline_metrics["orchestrator_workers"]["planner"]["status"] == expected_status


# ---------------------------------------------------------------------------
# Module exports, routes, and helper invariants
# ---------------------------------------------------------------------------


def test_sprint_module_exports_and_routes() -> None:
    for name in (
        "prepare_plan_node",
        "approve_plan_node",
        "start_sprint_node",
        "finish_tester_node",
        "schedule_wave_node",
        "escalation_gate_node",
        "fail_run_node",
        "route_after_approve",
        "route_after_schedule",
        "route_after_escalation",
    ):
        assert hasattr(sprint_nodes, name), f"sprint_nodes missing {name}"

    assert hasattr(sprint_task_runner, "run_task_node")
    assert hasattr(sprint_finalize, "finalize_run_node")

    for name in (
        "SprintGraphState",
        "sprint_thread_id",
        "build_sprint_graph",
        "resume_sprint_graph",
        "_is_holdout_only_failure",
        "_extract_last_assistant_text",
        "_normalize_review_verdict",
        "_parse_code_review_verdict",
        "_parse_plan_approval_decision",
        "_append_plan_revision_turns",
        "_maybe_sleep",
    ):
        assert hasattr(sprint_graph, name), f"sprint_graph missing {name}"

    assert sprint_nodes.route_after_approve({"status": "failed"}) == "fail_run"
    assert sprint_nodes.route_after_approve({"plan_status": "revise"}) == "prepare_plan"
    assert sprint_nodes.route_after_approve({"plan_status": "approved"}) == "start_sprint"

    assert sprint_nodes.route_after_schedule({"status": "completed"}) == "finalize_run"
    assert sprint_nodes.route_after_schedule({"status": "escalated"}) == "escalation_gate"
    assert sprint_nodes.route_after_schedule({"status": "failed"}) == "fail_run"

    assert sprint_nodes.route_after_escalation({"retry_task_ids": ["T1"]}) == "schedule_wave"
    assert sprint_nodes.route_after_escalation({"status": "failed"}) == "fail_run"


def test_run_task_fast_graph_exports_and_timeout_defaults() -> None:
    assert run_graph.run_thread_id("r1") == "run:r1"
    assert run_graph.run_thread_id("r1", 2) == "run:r1:r2"
    assert task_graph.task_thread_id("r1", "T1") == "task:r1:T1"
    assert task_graph.task_thread_id("r1", "T1", 2) == "task:r1:T1:r2"
    assert fast_graph.fast_thread_id("r1") == "fast:r1"
    assert fast_graph.fast_thread_id("r1", 3) == "fast:r1:r3"

    for fn in (
        t3_orchestrator.run_t3_sprint,
        t3_orchestrator.resume_t3_sprint,
        t3_orchestrator.run_t3_fast,
    ):
        assert inspect.signature(fn).parameters["timeout_seconds"].default is None


@pytest.mark.asyncio
async def test_run_graph_and_fast_graph_use_mutate_store_metrics_fallback(tmp_path: Path) -> None:
    run = _make_run(tmp_path)
    store = _MemStore(run)

    await run_graph._set_status_flag(
        store, run.id, flag_key="demo_recording", status_key="demo_status", active=True, status_text="Recording…"
    )
    await run_graph._append_exec_status(store, run.id, "Step complete")
    latest = await store.get_run(run.id)
    assert latest is not None
    assert latest.baseline_metrics["demo_recording"] is True
    assert latest.baseline_metrics["demo_status"] == "Recording…"
    assert latest.baseline_metrics["turns"][-1]["text"] == "Step complete"

    await fast_graph._record_fast_dispatched(store, run.id, "mcp:fast-1")
    await fast_graph._record_fast_final(store, run.id, "completed")
    latest2 = await store.get_run(run.id)
    assert latest2 is not None
    assert latest2.baseline_metrics["exec_thread_id"] == "mcp:fast-1"
    assert latest2.baseline_metrics["orchestrator_workers"]["fast"]["status"] == "completed"


# ---------------------------------------------------------------------------
# t3_orchestrator single-pass defaults & zero redundant DB/config queries
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_sprint_defaults_returns_max_parallel_and_iteration_without_redundant_lookups(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    save_config(
        tmp_path,
        MachinaConfig(
            defaults=DefaultsConfig(
                t3_provider="antigravity",
                t3_model="gemini-neon",
                t3_thought_level="high",
                max_parallel_tasks=5,
            )
        ),
    )
    run = _make_run(tmp_path, iteration=3)
    store = _MemStore(run)
    engine = SimpleNamespace(store=store, checkpointer=None, docker_runner=None)

    load_calls = {"n": 0}
    real_load = t3_orchestrator.load_config

    def _spy_load(repo: Path) -> MachinaConfig:
        load_calls["n"] += 1
        return real_load(repo)

    monkeypatch.setattr(t3_orchestrator, "load_config", _spy_load)

    defaults = await t3_orchestrator.resolve_sprint_defaults(engine, run.id)
    assert defaults["max_parallel"] == 5
    assert defaults["iteration"] == 3
    assert defaults["provider"] == "antigravity"
    assert defaults["model"] == "gemini-neon"
    assert defaults["thought_level"] == "high"
    assert store.get_run_calls == 1
    assert load_calls["n"] == 1

    # Verify run_t3_sprint uses defaults directly without a second get_run or load_config before ainvoke
    store.get_run_calls = 0
    load_calls["n"] = 0
    captured_invokes: list[tuple[dict[str, Any], dict[str, Any]]] = []

    class _FakeGraph:
        async def ainvoke(self, initial: dict[str, Any], *, config: dict[str, Any]) -> dict[str, Any]:
            captured_invokes.append((initial, config))
            return {"status": "completed"}

    monkeypatch.setattr(t3_orchestrator, "build_sprint_graph", lambda *a, **kw: _FakeGraph())

    async def _fake_summarize(eng: Any, rid: str, st: Any, *, graph: Any = None) -> dict[str, Any]:
        return {"run_id": rid, "status": st["status"]}

    monkeypatch.setattr(t3_orchestrator, "summarize_sprint_state", _fake_summarize)

    res = await t3_orchestrator.run_t3_sprint(engine, run.id, runtime=_FakeRuntime())
    assert res["status"] == "completed"
    assert store.get_run_calls == 1
    assert load_calls["n"] == 1
    assert captured_invokes[0][0]["max_parallel"] == 5
    assert captured_invokes[0][1]["configurable"]["thread_id"] == "sprint:run-mod-t6:r3"

    # Verify run_t3_fast also avoids a second get_run or load_config
    store.get_run_calls = 0
    load_calls["n"] = 0
    captured_invokes.clear()
    monkeypatch.setattr(t3_orchestrator, "build_fast_graph", lambda *a, **kw: _FakeGraph())

    fast_res = await t3_orchestrator.run_t3_fast(engine, run.id, runtime=_FakeRuntime())
    assert fast_res["status"] == "completed"
    assert store.get_run_calls == 1
    assert load_calls["n"] == 1
    assert captured_invokes[0][1]["configurable"]["thread_id"] == "fast:run-mod-t6:r3"
