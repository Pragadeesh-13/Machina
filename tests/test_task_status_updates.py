"""Unit tests for task lifecycle status_message updates in MachinaEngine."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from machina.engine import MachinaEngine
from machina.models import (
    RunProfile,
    RunRecord,
    RunStatus,
    TaskRecord,
    TaskStatus,
)


class _FakeStore:
    """Minimal async store capturing status_message transitions."""

    def __init__(self, run: RunRecord, task: TaskRecord) -> None:
        self.run = run
        self.task = task
        self.status_history: list[str] = []
        self.run_status_history: list[RunStatus] = []
        self.events: list[tuple[str, str, dict[str, object], str | None]] = []

    def checkpointer(self) -> MagicMock:
        return MagicMock()

    async def get_run(self, run_id: str) -> RunRecord | None:
        return self.run if run_id == self.run.id else None

    async def get_task(self, run_id: str, task_id: str) -> TaskRecord | None:
        return self.task if run_id == self.run.id and task_id == self.task.id else None

    async def list_tasks(self, run_id: str) -> list[TaskRecord]:
        return [self.task] if run_id == self.run.id else []

    async def list_stories(self, run_id: str) -> list[object]:
        return []

    async def update_run_status(self, run_id: str, status: RunStatus) -> RunRecord:
        self.run_status_history.append(status)
        self.run = self.run.model_copy(update={"status": status})
        return self.run

    async def update_run_metrics(
        self, run_id: str, metrics: dict[str, object]
    ) -> RunRecord:
        self.run = self.run.model_copy(update={"baseline_metrics": dict(metrics)})
        return self.run

    async def update_task(self, run_id: str, task_id: str, **kwargs: object) -> TaskRecord:
        if "status_message" in kwargs and kwargs["status_message"] is not None:
            self.status_history.append(str(kwargs["status_message"]))
        self.task = self.task.model_copy(update=kwargs)
        return self.task

    async def append_event(
        self,
        run_id: str,
        event_type: str,
        payload: dict[str, object],
        task_id: str | None = None,
    ) -> None:
        self.events.append((run_id, event_type, payload, task_id))


def _make_run_and_task(
    tmp_path: Path,
    *,
    status: TaskStatus = TaskStatus.READY,
    branch_name: str | None = None,
    worktree_path: str | None = None,
) -> tuple[RunRecord, TaskRecord]:
    run = RunRecord(
        id="run-test1234",
        title="Test run",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc123",
        integration_branch="machina/run-test1234/integration",
        status=RunStatus.RUNNING,
    )
    task = TaskRecord(
        run_id=run.id,
        id="T1",
        title="Update status messages",
        description="Test description",
        allowed_files=["src/machina/engine.py"],
        status=status,
        branch_name=branch_name,
        worktree_path=worktree_path,
    )
    return run, task


@pytest.mark.asyncio
async def test_claim_task_sets_starting_status_message(tmp_path: Path) -> None:
    run, task = _make_run_and_task(tmp_path, status=TaskStatus.READY)
    store = _FakeStore(run, task)
    engine = MachinaEngine(store)  # type: ignore[arg-type]

    seen_before_graph: list[str] = []

    class _FakeTaskGraph:
        async def ainvoke(self, *_args: object, **_kwargs: object) -> dict[str, object]:
            seen_before_graph.append(store.task.status_message or "")
            return {}

    with patch.object(engine, "_task_graph", return_value=_FakeTaskGraph()):
        await engine.claim_task(run.id, task.id)

    assert seen_before_graph == ["Starting task…"]
    assert store.task.status_message == "Starting task…"


@pytest.mark.asyncio
async def test_verify_task_passed_status_messages(tmp_path: Path) -> None:
    run, task = _make_run_and_task(tmp_path, status=TaskStatus.IN_PROGRESS)
    store = _FakeStore(run, task)
    engine = MachinaEngine(store)  # type: ignore[arg-type]

    seen_during_verify: list[str] = []

    class _FakeTaskGraph:
        async def ainvoke(self, *_args: object, **_kwargs: object) -> dict[str, object]:
            seen_during_verify.append(store.task.status_message or "")
            return {"dod_passed": True, "status": TaskStatus.VERIFIED.value}

    with patch.object(engine, "_task_graph", return_value=_FakeTaskGraph()):
        result = await engine.verify_task(run.id, task.id)

    assert result["passed"] is True
    assert seen_during_verify == ["Checking quality & acceptance tests…"]
    assert store.status_history == [
        "Checking quality & acceptance tests…",
        "Verified — ready to merge",
    ]
    assert store.task.status_message == "Verified — ready to merge"


@pytest.mark.asyncio
async def test_verify_task_failed_status_messages(tmp_path: Path) -> None:
    run, task = _make_run_and_task(tmp_path, status=TaskStatus.IN_PROGRESS)
    store = _FakeStore(run, task)
    engine = MachinaEngine(store)  # type: ignore[arg-type]

    seen_during_verify: list[str] = []

    class _FakeTaskGraph:
        async def ainvoke(self, *_args: object, **_kwargs: object) -> dict[str, object]:
            seen_during_verify.append(store.task.status_message or "")
            return {"dod_passed": False, "status": TaskStatus.IN_PROGRESS.value}

    with patch.object(engine, "_task_graph", return_value=_FakeTaskGraph()):
        result = await engine.verify_task(run.id, task.id)

    assert result["passed"] is False
    assert seen_during_verify == ["Checking quality & acceptance tests…"]
    assert store.status_history == [
        "Checking quality & acceptance tests…",
        "Verification failed on attempt 1/3 — fixing issues & retrying…",
    ]
    assert store.task.status_message == (
        "Verification failed on attempt 1/3 — fixing issues & retrying…"
    )


@pytest.mark.asyncio
async def test_verify_task_retry_attempt_and_pass_status_messages(tmp_path: Path) -> None:
    run, task = _make_run_and_task(tmp_path, status=TaskStatus.IN_PROGRESS)
    task = task.model_copy(update={"attempts": 1, "max_retries": 3})
    store = _FakeStore(run, task)
    engine = MachinaEngine(store)  # type: ignore[arg-type]

    seen_during_verify: list[str] = []

    class _FakeTaskGraph:
        async def ainvoke(self, *_args: object, **_kwargs: object) -> dict[str, object]:
            seen_during_verify.append(store.task.status_message or "")
            return {"dod_passed": True, "status": TaskStatus.VERIFIED.value, "attempts": 2}

    with patch.object(engine, "_task_graph", return_value=_FakeTaskGraph()):
        result = await engine.verify_task(run.id, task.id)

    assert result["passed"] is True
    assert seen_during_verify == ["Retrying quality & acceptance checks (attempt 2/3)…"]
    assert store.status_history == [
        "Retrying quality & acceptance checks (attempt 2/3)…",
        "Verified — ready to merge",
    ]


@pytest.mark.asyncio
async def test_update_fast_status_appends_planner_updates_to_conversation(
    tmp_path: Path,
) -> None:
    run, task = _make_run_and_task(tmp_path, status=TaskStatus.READY)
    store = _FakeStore(run, task)
    engine = MachinaEngine(store)  # type: ignore[arg-type]

    await engine.update_fast_status(run.id, "Drafting user stories…")
    await engine.update_fast_status(run.id, "Drafting user stories…")
    await engine.update_fast_status(run.id, "Drafting acceptance criteria…")
    turns = store.run.baseline_metrics.get("turns") or []
    assert [(t["role"], t["agent"], t["text"]) for t in turns] == [
        ("status", "planner", "Drafting user stories…"),
        ("status", "planner", "Drafting acceptance criteria…"),
    ]
    assert store.run.baseline_metrics["status_message"] == "Drafting acceptance criteria…"

    fast_run = run.model_copy(update={"integration_branch": "fast"})
    fast_store = _FakeStore(fast_run, task)
    fast_engine = MachinaEngine(fast_store)  # type: ignore[arg-type]
    await fast_engine.update_fast_status(fast_run.id, "Editing sidebar")
    fast_turns = list(fast_store.run.baseline_metrics.get("turns") or [])
    assert [(t["role"], t["agent"], t["text"]) for t in fast_turns] == [
        ("status", "executor", "Editing sidebar"),
    ]
    assert fast_store.run.baseline_metrics["mode"] == "fast"


@pytest.mark.asyncio
async def test_report_plan_task_tracks_drafted_tasks_and_planner_update(
    tmp_path: Path,
) -> None:
    run, task = _make_run_and_task(tmp_path, status=TaskStatus.READY)
    run = run.model_copy(update={"status": RunStatus.PLANNING, "baseline_metrics": {}})
    store = _FakeStore(run, task)
    engine = MachinaEngine(store)  # type: ignore[arg-type]

    first = await engine.report_plan_task(
        run.id,
        "T1",
        "Create setup helper",
        description="Implement helper",
        depends_on=[],
        allowed_files=["src/machina/setup.py"],
        message="Planning T1: Create setup helper",
    )
    assert first["planned_tasks"] == 1
    await engine.report_plan_task(
        run.id,
        "T2",
        "Add tests",
        depends_on=["T1"],
        allowed_files=["tests/test_setup.py"],
    )
    metrics = store.run.baseline_metrics
    planned = metrics["planned_tasks"]
    assert [item["id"] for item in planned] == ["T1", "T2"]
    assert planned[1]["depends_on"] == ["T1"]
    assert planned[1]["allowed_files"] == ["tests/test_setup.py"]
    turns = metrics["turns"]
    assert [(t["agent"], t["text"]) for t in turns] == [
        ("planner", "Planning T1: Create setup helper"),
        ("planner", "Drafted task T2: Add tests"),
    ]
    assert any(ev[1] == "plan_task_drafted" for ev in store.events)


@pytest.mark.asyncio
async def test_merge_task_sets_completed_and_merged_status_message(tmp_path: Path) -> None:
    run, task = _make_run_and_task(
        tmp_path,
        status=TaskStatus.VERIFIED,
        branch_name="machina/run-test1234/task/T1",
        worktree_path=str(tmp_path / "wt"),
    )
    store = _FakeStore(run, task)
    engine = MachinaEngine(store)  # type: ignore[arg-type]

    seen_during_merge: list[tuple[RunStatus, str]] = []
    fake_wm = MagicMock()

    def _fake_merge_branch(*_args: object, **_kwargs: object) -> str:
        seen_during_merge.append((store.run.status, store.task.status_message or ""))
        return "deadbeef"

    fake_wm.merge_task_branch.side_effect = _fake_merge_branch

    class _FakeRunGraph:
        async def ainvoke(self, *_args: object, **_kwargs: object) -> dict[str, object]:
            return {}

    with (
        patch("machina.engine.WorktreeManager", return_value=fake_wm),
        patch.object(engine, "_run_graph", return_value=_FakeRunGraph()),
    ):
        result = await engine.merge_task(run.id, task.id, run_integration_check=False)

    assert result["merged_sha"] == "deadbeef"
    assert seen_during_merge == [(RunStatus.INTEGRATING, "Merging into integration branch…")]
    assert store.run_status_history == [RunStatus.INTEGRATING]
    assert store.task.status == TaskStatus.MERGED
    assert store.task.status_message == "Verified & merged into integration branch"
    assert store.status_history == [
        "Merging into integration branch…",
        "Verified & merged into integration branch",
    ]


def test_skill_md_documents_report_status_in_coder_session() -> None:
    skill_path = Path(__file__).resolve().parents[1] / "skills" / "SKILL.md"
    content = skill_path.read_text(encoding="utf-8")
    _, coder_section = content.split("## 4. Full Mode: Coder Phase", maxsplit=1)
    assert "machina_report_status(run_id, task_id, message)" in coder_section

@pytest.mark.asyncio
async def test_merge_task_holds_per_run_merge_lock(tmp_path: Path) -> None:
    from contextlib import asynccontextmanager

    run, task = _make_run_and_task(
        tmp_path,
        status=TaskStatus.VERIFIED,
        branch_name="machina/run-test1234/task/T1",
        worktree_path=str(tmp_path / "wt"),
    )
    lock_events: list[tuple[str, str]] = []

    class _LockStore(_FakeStore):
        @asynccontextmanager
        async def run_merge_lock(self, run_id: str):
            lock_events.append(("enter", run_id))
            try:
                yield
            finally:
                lock_events.append(("exit", run_id))

    store = _LockStore(run, task)
    engine = MachinaEngine(store)  # type: ignore[arg-type]
    seen_during_merge: list[list[tuple[str, str]]] = []
    fake_wm = MagicMock()

    def _fake_merge_branch(*_args: object, **_kwargs: object) -> str:
        seen_during_merge.append(list(lock_events))
        return "deadbeef"

    fake_wm.merge_task_branch.side_effect = _fake_merge_branch

    class _FakeRunGraph:
        async def ainvoke(self, *_args: object, **_kwargs: object) -> dict[str, object]:
            return {}

    with (
        patch("machina.engine.WorktreeManager", return_value=fake_wm),
        patch.object(engine, "_run_graph", return_value=_FakeRunGraph()),
    ):
        await engine.merge_task(run.id, task.id, run_integration_check=False)

    assert seen_during_merge == [[("enter", run.id)]]
    assert lock_events == [("enter", run.id), ("exit", run.id)]


@pytest.mark.asyncio
async def test_update_task_status_empty_task_id_records_parent_wave_update(tmp_path: Path) -> None:
    run, task = _make_run_and_task(tmp_path, status=TaskStatus.READY)
    store = _FakeStore(run, task)
    engine = MachinaEngine(store)  # type: ignore[arg-type]

    res = await engine.update_task_status(
        run.id,
        "",
        "Wave 0: starting parallel subagents T1, T2…",
    )
    assert res["task_id"] == ""
    turns = store.run.baseline_metrics.get("turns") or []
    assert turns[-1]["role"] == "status"
    assert turns[-1]["task_id"] == ""
    assert turns[-1]["text"].startswith("Wave 0: starting parallel subagents")
    assert store.task.status_message == ""

@pytest.mark.asyncio
async def test_update_fast_status_worker_tracks_planning_subagents(tmp_path: Path) -> None:
    run, task = _make_run_and_task(tmp_path, status=TaskStatus.READY)
    run = run.model_copy(update={"status": RunStatus.PLANNING})
    store = _FakeStore(run, task)
    engine = MachinaEngine(store)  # type: ignore[arg-type]

    await engine.update_fast_status(
        run.id, "Drafting story + ACs…", worker="story S1"
    )
    await engine.update_fast_status(
        run.id, "Writing AC-01 for Story S1", worker="AC"
    )
    await engine.update_fast_status(
        run.id, "Drafting interface contract…", worker="contract"
    )
    metrics = store.run.baseline_metrics
    assert metrics["planning_workers"] == {
        "story S1": "Drafting story + ACs…",
        "AC": "Writing AC-01 for Story S1",
        "contract": "Drafting interface contract…",
    }
    assert metrics["status_message"] == "[contract] Drafting interface contract…"
    turns = metrics.get("turns") or []
    assert turns[-1]["role"] == "status"
    assert turns[-1]["agent"] == "planner"
    assert turns[-1]["text"] == "[contract] Drafting interface contract…"

