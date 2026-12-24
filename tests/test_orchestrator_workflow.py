"""Tests for deferred holdout tests, verify wait-gate, and 3-column Orchestrator UI."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from rich.console import Console

from machina.engine import MachinaEngine
from machina.models import (
    RunProfile,
    RunRecord,
    RunStatus,
    TaskRecord,
    TaskStatus,
)
from machina.tui import MachinaTUI


class _FakeStore:
    def __init__(self, run: RunRecord, tasks: list[TaskRecord]) -> None:
        self._run = run
        self._tasks = list(tasks)
        self.events: list[tuple[str, str, dict, str | None]] = []

    def checkpointer(self) -> object:
        return object()

    async def get_run(self, run_id: str) -> RunRecord | None:
        return self._run if self._run.id == run_id else None

    async def list_tasks(self, run_id: str) -> list[TaskRecord]:
        return list(self._tasks)

    async def get_task(self, run_id: str, task_id: str) -> TaskRecord | None:
        return next((t for t in self._tasks if t.id == task_id), None)

    async def update_run_metrics(self, run_id: str, metrics: dict) -> None:
        self._run = self._run.model_copy(update={"baseline_metrics": dict(metrics)})

    async def update_run_title(self, run_id: str, title: str) -> None:
        self._run = self._run.model_copy(update={"title": title})

    async def update_task_status(self, run_id: str, task_id: str, *args, **kwargs) -> None:
        msg = kwargs.get("status_message")
        if msg is not None:
            for i, t in enumerate(self._tasks):
                if t.id == task_id:
                    self._tasks[i] = t.model_copy(update={"status_message": msg})

    async def update_task(self, run_id: str, task_id: str, **kwargs) -> None:
        msg = kwargs.get("status_message")
        if msg is not None:
            for i, t in enumerate(self._tasks):
                if t.id == task_id:
                    self._tasks[i] = t.model_copy(update={"status_message": msg})

    async def update_task_status_message(self, run_id: str, task_id: str, msg: str) -> None:
        for i, t in enumerate(self._tasks):
            if t.id == task_id:
                self._tasks[i] = t.model_copy(update={"status_message": msg})

    async def append_event(
        self, run_id: str, event_type: str, payload: dict, task_id: str | None = None
    ) -> None:
        self.events.append((run_id, event_type, payload, task_id))


def _make_run(status: RunStatus, metrics: dict | None = None, repo: str = "D:/Machina") -> RunRecord:
    now = datetime.now(UTC)
    return RunRecord(
        id="run-orch1",
        title="Streaming Orchestrator Demo",
        repo_path=repo,
        profile=RunProfile.FEATURE,
        base_commit="abc123",
        integration_branch="machina/run-orch1",
        status=status,
        baseline_metrics=metrics or {},
        created_at=now,
        updated_at=now,
    )


def _make_task(task_id: str, title: str, status: TaskStatus, msg: str = "") -> TaskRecord:
    return TaskRecord(
        id=task_id,
        run_id="run-orch1",
        title=title,
        description=title,
        depends_on=[],
        allowed_files=[f"src/{task_id.lower()}.py"],
        status=status,
        status_message=msg,
    )


def _render(renderable, width: int = 120) -> str:
    console = Console(width=width, force_terminal=False, no_color=True)
    with console.capture() as capture:
        console.print(renderable)
    return capture.get()


@pytest.mark.asyncio
async def test_verify_waits_for_holdouts_then_submit_holdouts_unlocks(tmp_path: Path) -> None:
    run = _make_run(
        RunStatus.RUNNING,
        metrics={"holdouts_status": "pending", "holdouts_ready_tasks": []},
        repo=str(tmp_path),
    )
    tasks = [
        _make_task("T1", "Add parser", TaskStatus.IN_PROGRESS),
        _make_task("T2", "Add formatter", TaskStatus.IN_PROGRESS),
    ]
    store = _FakeStore(run, tasks)
    engine = MachinaEngine(store)  # type: ignore[arg-type]
    engine._task_graph = AsyncMock()  # should NOT be called while waiting

    # Before holdouts exist, verify_task returns waiting_for_holdouts cleanly.
    res_wait = await engine.verify_task("run-orch1", "T1")
    assert res_wait["passed"] is False
    assert res_wait["waiting_for_holdouts"] is True
    assert res_wait["status"] == "waiting_for_holdouts"
    engine._task_graph.assert_not_called()
    assert "waiting for holdout" in (tasks[0].status_message or "").lower() or "Waiting for holdout" in (store._tasks[0].status_message or "")

    # Tester submits holdouts for T1 only -> status becomes "writing".
    res_t1 = await engine.submit_holdouts(
        "run-orch1",
        {"test_t1.py": "def test_ok(): assert True\n"},
        task_id="T1",
    )
    assert res_t1["all_ready"] is False
    assert res_t1["holdouts_status"] == "writing"
    assert res_t1["ready_tasks"] == ["T1"]
    assert (tmp_path / ".machina" / "runs" / "run-orch1" / "holdouts" / "test_t1.py").exists()

    # Tester submits holdouts for T2 -> all ready!
    res_t2 = await engine.submit_holdouts(
        "run-orch1",
        {"test_t2.py": "def test_fmt(): assert True\n"},
        task_id="T2",
    )
    assert res_t2["all_ready"] is True
    assert res_t2["holdouts_status"] == "ready"
    assert res_t2["ready_tasks"] == ["T1", "T2"]


@pytest.mark.asyncio
async def test_submit_holdouts_rejects_path_traversal(tmp_path: Path) -> None:
    run = _make_run(RunStatus.RUNNING, repo=str(tmp_path))
    store = _FakeStore(run, [_make_task("T1", "Task 1", TaskStatus.IN_PROGRESS)])
    engine = MachinaEngine(store)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="escapes holdouts directory"):
        await engine.submit_holdouts("run-orch1", {"../escape.py": "x"}, task_id="T1")


def test_orchestrator_grid_renders_planning_and_exec_tester_lanes(tmp_path: Path) -> None:
    app = MachinaTUI(repo_path=tmp_path)

    # Planning 3-column streaming pipeline
    plan_run = _make_run(
        RunStatus.PLANNING,
        metrics={
            "planning_workers": {
                "Story": "Writing Story B",
                "AC": "Writing AC-01 for Story A",
                "DoR/DoD": "Adding DoR checks for AC-01",
            },
            "planned_tasks": [{"id": "T1", "title": "Parser"}],
        },
        repo=str(tmp_path),
    )
    plan_out = _render(app._build_orchestrator_grid(plan_run, 120), width=120)
    assert "Orchestrator" in plan_out
    assert "Story agent" in plan_out
    assert "AC agent" in plan_out
    assert "DoR & DAG agent" in plan_out
    assert "Writing Story B" in plan_out
    assert "Writing AC-01 for Story A" in plan_out
    assert "──►" not in plan_out
    assert "◂──" not in plan_out
    assert "parallel w/ Exec" not in plan_out

    # Post-approval Exec ∥ Tester 3-column lanes
    exec_run = _make_run(
        RunStatus.RUNNING,
        metrics={
            "holdouts_status": "writing",
            "holdouts_ready_tasks": ["T1"],
            "holdouts_workers": {
                "holdouts T1": "✓ 2 holdout file(s) ready",
                "holdouts T2": "Writing AC-3 tests…",
            },
        },
        repo=str(tmp_path),
    )
    app.active_tasks = [
        _make_task("T1", "Add parser", TaskStatus.VERIFIED, "Verified — ready to merge"),
        _make_task("T2", "Add formatter", TaskStatus.IN_PROGRESS, "Waiting for holdout tests (T2)…"),
        _make_task("T3", "Add CLI flag", TaskStatus.IN_PROGRESS, "Editing src/cli.py"),
    ]
    exec_out = _render(app._build_orchestrator_grid(exec_run, 120), width=120)
    assert "Tester Orchestrator" in exec_out
    assert "Exec Orchestrator" in exec_out
    assert "Holdouts T1 agent" in exec_out
    assert "Holdouts T2 agent" in exec_out
    assert "Task T1 agent" in exec_out
    assert "Task T2 agent" in exec_out
    assert "Task T3 agent" in exec_out
    assert "waiting on holdouts" in exec_out
    assert "1/3 holdouts ready" in exec_out


def test_submit_plan_signature_allows_optional_holdouts() -> None:
    import inspect

    sig = inspect.signature(MachinaEngine.submit_plan)
    assert sig.parameters["holdouts"].default is None


@pytest.mark.asyncio
async def test_set_run_title_and_placeholder_behavior(tmp_path: Path) -> None:
    raw_prompt = "add a very long raw user prompt that should stay hidden until planner names it"
    run = _make_run(RunStatus.PLANNING, metrics={}, repo=str(tmp_path)).model_copy(
        update={"title": raw_prompt}
    )
    app = MachinaTUI(repo_path=tmp_path)
    app.active_tasks = []
    app.active_events = []
    pending_out = _render(app._build_overview_tab(run), width=120)
    assert "Generating title" in pending_out
    assert raw_prompt not in pending_out

    store = _FakeStore(run, [])
    engine = MachinaEngine(store)  # type: ignore[arg-type]
    res = await engine.set_run_title("run-orch1", "Sidebar Trash Icon")
    assert res["title"] == "Sidebar Trash Icon"
    assert res["title_generated"] is True

    ready_out = _render(app._build_overview_tab(store._run), width=120)
    assert "Sidebar Trash Icon" in ready_out
    assert "Generating title" not in ready_out


@pytest.mark.asyncio
async def test_deterministic_mode_and_phase_guards(tmp_path: Path) -> None:
    fast_run = _make_run(RunStatus.RUNNING, metrics={"mode": "fast"}, repo=str(tmp_path))
    fast_engine = MachinaEngine(_FakeStore(fast_run, []))  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="disabled for Fast Mode"):
        await fast_engine.approve_run("run-orch1")
    with pytest.raises(ValueError, match="disabled for Fast Mode"):
        await fast_engine.report_plan_task("run-orch1", "T1", "Draft task")
    with pytest.raises(ValueError, match="disabled for Fast Mode"):
        await fast_engine.submit_plan(
            repo_path=tmp_path,
            profile=RunProfile.FEATURE,
            intent="fast",
            stories=[],
            contract="",
            tasks=[],
            run_id="run-orch1",
        )

    plan_run = _make_run(RunStatus.PLANNING, metrics={}, repo=str(tmp_path))
    task = _make_task("T1", "Parser", TaskStatus.READY)
    plan_engine = MachinaEngine(_FakeStore(plan_run, [task]))  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="approve the plan first"):
        await plan_engine.claim_task("run-orch1", "T1")
    with pytest.raises(ValueError, match="approve the plan first"):
        await plan_engine.verify_task("run-orch1", "T1")
    with pytest.raises(ValueError, match="approve the plan first"):
        await plan_engine.merge_task("run-orch1", "T1")
    with pytest.raises(ValueError, match="approve the plan first"):
        await plan_engine.submit_holdouts("run-orch1", {"test_t1.py": "assert True\n"}, task_id="T1")


@pytest.mark.asyncio
async def test_producer_consumer_planning_and_exec_order(tmp_path: Path) -> None:
    # Planning: Story -> AC -> DoR/DoD & Contract/DAG
    plan_run = _make_run(RunStatus.PLANNING, metrics={}, repo=str(tmp_path))
    plan_store = _FakeStore(plan_run, [])
    plan_engine = MachinaEngine(plan_store)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="emit at least one Story"):
        await plan_engine.update_fast_status("run-orch1", "Writing AC-01", worker="AC")
    with pytest.raises(ValueError, match="emit at least one AC"):
        await plan_engine.update_fast_status("run-orch1", "Drafting DoR", worker="DoR/DoD")

    await plan_engine.update_fast_status("run-orch1", "Writing Story A", worker="Story")
    await plan_engine.update_fast_status("run-orch1", "Writing AC-01 for Story A", worker="AC")
    await plan_engine.update_fast_status("run-orch1", "Drafting DoR for AC-01", worker="DoR/DoD")
    await plan_engine.update_fast_status("run-orch1", "Drafting Contract", worker="Contract")

    # Execution: verify_task requires task to be claimed (IN_PROGRESS) first
    exec_run = _make_run(
        RunStatus.RUNNING,
        metrics={"holdouts_status": "ready", "holdouts_ready_tasks": ["T1"]},
        repo=str(tmp_path),
    )
    unclaimed = _make_task("T1", "Parser", TaskStatus.READY)
    exec_engine = MachinaEngine(_FakeStore(exec_run, [unclaimed]))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="must be claimed"):
        await exec_engine.verify_task("run-orch1", "T1")
