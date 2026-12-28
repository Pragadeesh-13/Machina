"""Unit tests for streamlined MachinaEngine, gates, worktree, and reports (Task T5)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from machina.config import (
    DockerConfig,
    GateCommands,
    MachinaConfig,
    holdouts_dir,
    run_dir,
    save_config,
)
from machina.demos import DemoArtifact
from machina.engine import MachinaEngine
from machina.gates.dag import find_parallel_file_overlaps
from machina.gates.dod import _prepare_holdout_mount, _select_scoped_holdout_files, evaluate_dod
from machina.gates.slop import _resolve_target_python_files, analyze_worktree_slop
from machina.models import (
    AcceptanceCriterion,
    CheckResult,
    GateRunRecord,
    GateType,
    RunProfile,
    RunRecord,
    RunStatus,
    Story,
    TaskRecord,
    TaskSpec,
    TaskStatus,
)
from machina.reports import _resolve_ac_proofs, open_github_pr, render_report, write_report
from machina.sandbox.docker_runner import DockerRunner
from machina.sandbox.worktree import WorktreeManager, _matches_scope, is_transient_cache_path


class _SpyStore:
    """In-memory async store that tracks `get_run` and `mutate_run_metrics` calls."""

    def __init__(self, *, atomic: bool = False) -> None:
        self.runs: dict[str, RunRecord] = {}
        self.stories: dict[str, list[Story]] = {}
        self.tasks: dict[str, dict[str, TaskRecord]] = {}
        self.events: list[tuple[str, str, dict[str, object], str | None]] = []
        self.get_run_calls: list[str] = []
        self.mutate_calls: int = 0
        self.pr_urls: list[tuple[str, str]] = []
        self.titles: list[tuple[str, str]] = []
        if atomic:
            self.mutate_run_metrics = self._atomic_mutate_run_metrics  # type: ignore[method-assign]

    async def _atomic_mutate_run_metrics(self, run_id: str, mutator):
        self.mutate_calls += 1
        run = self.runs.get(run_id)
        if run is None:
            raise ValueError(f"Run not found: {run_id}")
        current = dict(run.baseline_metrics or {})
        updated = mutator(current)
        final = current if updated is None else dict(updated)
        self.runs[run_id] = run.model_copy(update={"baseline_metrics": final})
        return final

    async def create_run(self, run: RunRecord) -> RunRecord:
        self.runs[run.id] = run
        return run

    async def get_run(self, run_id: str) -> RunRecord | None:
        self.get_run_calls.append(run_id)
        return self.runs.get(run_id)

    async def update_run_status(self, run_id: str, status: RunStatus) -> None:
        self.runs[run_id] = self.runs[run_id].model_copy(update={"status": status})

    async def update_run_metrics(self, run_id: str, metrics: dict[str, object]) -> None:
        self.runs[run_id] = self.runs[run_id].model_copy(update={"baseline_metrics": dict(metrics)})

    async def update_run_title(self, run_id: str, title: str) -> None:
        self.titles.append((run_id, title))
        self.runs[run_id] = self.runs[run_id].model_copy(update={"title": title})

    async def set_run_pr_url(self, run_id: str, pr_url: str) -> None:
        self.pr_urls.append((run_id, pr_url))
        self.runs[run_id] = self.runs[run_id].model_copy(update={"pr_url": pr_url})

    async def upsert_stories(self, run_id: str, stories: list[Story]) -> None:
        self.stories[run_id] = list(stories)

    async def list_stories(self, run_id: str) -> list[Story]:
        return self.stories.get(run_id, [])

    async def create_tasks(self, run_id: str, tasks: list[TaskSpec]) -> list[TaskRecord]:
        created = [TaskRecord(run_id=run_id, **t.model_dump()) for t in tasks]
        self.tasks[run_id] = {t.id: t for t in created}
        return created

    async def list_tasks(self, run_id: str) -> list[TaskRecord]:
        return list(self.tasks.get(run_id, {}).values())

    async def get_task(self, run_id: str, task_id: str) -> TaskRecord | None:
        return self.tasks.get(run_id, {}).get(task_id)

    async def update_task(self, run_id: str, task_id: str, **kwargs: object) -> TaskRecord:
        t = self.tasks[run_id][task_id]
        updated = t.model_copy(update={k: v for k, v in kwargs.items() if v is not None})
        self.tasks[run_id][task_id] = updated
        return updated

    async def append_event(
        self,
        run_id: str,
        event_type: str,
        payload: dict[str, object],
        task_id: str | None = None,
    ) -> None:
        self.events.append((run_id, event_type, payload, task_id))


def _init_git_repo(repo_path: Path) -> str:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@machina.local"], cwd=repo_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_path, check=True)
    (repo_path / "app.py").write_text("def hello():\n    return 'hi'\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_path, check=True, capture_output=True)
    save_config(repo_path, MachinaConfig())
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_path, check=True, capture_output=True, text=True
    ).stdout.strip()


def _sample_story(run_id: str = "run-1") -> Story:
    return Story(
        id="S1",
        run_id=run_id,
        title="Modularize gates",
        story_text="As a maintainer, I want clean modular gates.",
        acceptance_criteria=[
            AcceptanceCriterion(id="AC-1", given="a plan", when="submitted", then="saved cleanly")
        ],
    )


def _sample_tasks() -> list[TaskSpec]:
    return [TaskSpec(id="T1", title="Refactor module", allowed_files=["app.py"])]


@pytest.mark.asyncio
async def test_submit_plan_queries_get_run_at_most_once_fallback_and_atomic(tmp_path: Path) -> None:
    base = _init_git_repo(tmp_path)

    for atomic in (False, True):
        store = _SpyStore(atomic=atomic)
        rid = f"run-{'atomic' if atomic else 'fallback'}"
        store.runs[rid] = RunRecord(
            id=rid,
            title="Initial",
            repo_path=str(tmp_path),
            profile=RunProfile.FEATURE,
            base_commit=base,
            integration_branch="pending",
            status=RunStatus.PLANNING,
            baseline_metrics={"existing_key": "keep", "user_approved": True, "planned_tasks": [{"id": "old"}]},
        )
        # Seed stale holdout file to verify cleanup when holdouts are deferred
        stale_dir = holdouts_dir(tmp_path, rid)
        stale_dir.mkdir(parents=True, exist_ok=True)
        (stale_dir / "test_stale.py").write_text("assert False\n", encoding="utf-8")

        engine = MachinaEngine(store)  # type: ignore[arg-type]
        result = await engine.submit_plan(
            repo_path=tmp_path,
            profile=RunProfile.FEATURE,
            intent="Modularize engine",
            stories=[_sample_story(rid)],
            contract="# Contract\n",
            tasks=_sample_tasks(),
            holdouts=None,
            run_id=rid,
            title="Modularize Engine",
            definition_of_ready=["Clean baseline"],
            definition_of_done=["Tests pass"],
        )

        assert len(store.get_run_calls) <= 1
        assert store.get_run_calls == [rid]
        if atomic:
            assert store.mutate_calls == 1
        assert result["status"] == RunStatus.AWAITING_APPROVAL.value
        assert result["awaiting_approval"] is True
        saved = store.runs[rid]
        assert saved.baseline_metrics["existing_key"] == "keep"
        assert "user_approved" not in saved.baseline_metrics
        assert "planned_tasks" not in saved.baseline_metrics
        assert saved.baseline_metrics["holdouts_status"] == "pending"
        assert saved.baseline_metrics["definition_of_ready"] == ["Clean baseline"]
        assert saved.baseline_metrics["definition_of_done"] == ["Tests pass"]
        assert saved.baseline_metrics["turns"][-1]["role"] == "assistant"
        assert not (stale_dir / "test_stale.py").exists()
        assert (run_dir(tmp_path, rid) / "contract.md").exists()


@pytest.mark.asyncio
async def test_submit_plan_zero_get_run_when_run_id_omitted_and_rejects_aborted(
    tmp_path: Path,
) -> None:
    base = _init_git_repo(tmp_path)
    store = _SpyStore(atomic=False)
    engine = MachinaEngine(store)  # type: ignore[arg-type]

    res = await engine.submit_plan(
        repo_path=tmp_path,
        profile=RunProfile.FEATURE,
        intent="# Fresh feature\nDetails",
        stories=[_sample_story()],
        contract="# Contract\n",
        tasks=_sample_tasks(),
    )
    assert store.get_run_calls == []
    assert res["run_id"].startswith("run-")

    aborted_id = "run-aborted1"
    store.runs[aborted_id] = RunRecord(
        id=aborted_id,
        title="Aborted",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit=base,
        integration_branch="pending",
        status=RunStatus.ABORTED,
    )
    with pytest.raises(ValueError, match="aborted"):
        await engine.submit_plan(
            repo_path=tmp_path,
            profile=RunProfile.FEATURE,
            intent="Retry",
            stories=[_sample_story(aborted_id)],
            contract="# Contract\n",
            tasks=_sample_tasks(),
            run_id=aborted_id,
        )
    assert store.get_run_calls == [aborted_id]


@pytest.mark.asyncio
async def test_submit_plan_reuses_branch_and_rotates_after_pr_merged(tmp_path: Path) -> None:
    base = _init_git_repo(tmp_path)
    wm = WorktreeManager(tmp_path)
    existing_branch = wm.ensure_integration_branch("run-reuse", base, title="Reuse me", profile="feature")

    store = _SpyStore(atomic=True)
    store.runs["run-reuse"] = RunRecord(
        id="run-reuse",
        title="Reuse me",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit=base,
        integration_branch=existing_branch,
        status=RunStatus.AWAITING_APPROVAL,
    )
    engine = MachinaEngine(store)  # type: ignore[arg-type]
    r1 = await engine.submit_plan(
        repo_path=tmp_path,
        profile=RunProfile.FEATURE,
        intent="Round 1",
        stories=[_sample_story("run-reuse")],
        contract="# C",
        tasks=_sample_tasks(),
        run_id="run-reuse",
    )
    assert r1["integration_branch"] == existing_branch

    # Simulate merged PR on Round 2 -> new branch and cleared pr_url
    store.runs["run-reuse"] = store.runs["run-reuse"].model_copy(
        update={"baseline_metrics": {"pr_merged": True}, "pr_url": "https://github.com/o/r/pull/1"}
    )
    store.get_run_calls.clear()
    r2 = await engine.submit_plan(
        repo_path=tmp_path,
        profile=RunProfile.FEATURE,
        intent="Round 2",
        stories=[_sample_story("run-reuse")],
        contract="# C2",
        tasks=_sample_tasks(),
        run_id="run-reuse",
        title="Reuse me",
    )
    assert store.get_run_calls == ["run-reuse"]
    assert r2["integration_branch"] != existing_branch
    assert ("run-reuse", "") in store.pr_urls
    assert "pr_merged" not in store.runs["run-reuse"].baseline_metrics


@pytest.mark.asyncio
async def test_engine_helpers_use_atomic_mutate_store_metrics(tmp_path: Path) -> None:
    base = _init_git_repo(tmp_path)
    store = _SpyStore(atomic=True)
    run = RunRecord(
        id="run-mut",
        title="Mutate",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit=base,
        integration_branch="fast",
        status=RunStatus.RUNNING,
        baseline_metrics={"mode": "fast"},
    )
    store.runs[run.id] = run
    engine = MachinaEngine(store)  # type: ignore[arg-type]

    # Fast mode orchestrator lane + inferred task + handoff worker completion
    await engine.update_fast_status(run.id, "Coordinating wave", worker="orchestrator")
    assert store.runs[run.id].baseline_metrics["orchestrator_status"]["exec"] == "Coordinating wave"

    await engine.update_fast_status(run.id, "Editing module", worker="exec T1")
    assert any(t["id"] == "T1" for t in store.runs[run.id].baseline_metrics["planned_tasks"])

    await engine.update_fast_status(run.id, "Recording PR video")
    assert store.runs[run.id].baseline_metrics["planning_workers"]["exec T1"].startswith("✓ ")

    # Silent title worker must not mutate metrics
    before = store.mutate_calls
    await engine.update_fast_status(run.id, "Drafting title", worker="title agent")
    assert store.mutate_calls == before

    await engine.report_plan_task(run.id, "T2", "Add tests", depends_on=["T1"])
    await engine.complete_fast_run(run.id, "All done", files_changed=["app.py"])
    assert store.mutate_calls >= 5
    assert store.runs[run.id].status == RunStatus.COMPLETED


@pytest.mark.asyncio
async def test_update_fast_status_enforces_planning_producer_consumer_order(tmp_path: Path) -> None:
    store = _SpyStore(atomic=False)
    run = RunRecord(
        id="run-order",
        title="Order",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc",
        integration_branch="pending",
        status=RunStatus.PLANNING,
    )
    store.runs[run.id] = run
    engine = MachinaEngine(store)  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="emit at least one Story"):
        await engine.update_fast_status(run.id, "Drafting AC", worker="AC agent")

    await engine.update_fast_status(run.id, "Drafting story", worker="story S1")
    with pytest.raises(ValueError, match="emit at least one AC"):
        await engine.update_fast_status(run.id, "Drafting contract", worker="contract")


def test_normalized_relative_paths_across_dag_dod_slop_and_worktree(tmp_path: Path) -> None:
    # DAG overlap detection with Windows/dot-slash/leading-slash prefixes
    tasks = [
        TaskSpec(id="T1", title="A", allowed_files=["./src\\machina/cli.py"]),
        TaskSpec(id="T2", title="B", allowed_files=["/src/machina/cli.py"]),
    ]
    overlaps = find_parallel_file_overlaps(tasks)
    assert len(overlaps) == 1
    assert overlaps[0][:2] == ("T1", "T2")

    # Worktree path normalization
    assert is_transient_cache_path("./src\\__pycache__\\mod.pyc") is True
    assert is_transient_cache_path("/.pytest_cache/v/cache") is True
    assert is_transient_cache_path("./src/machina/cli.py") is False
    assert _matches_scope("./src\\machina/cli.py", "/src/machina/") is True
    assert _matches_scope("src/machina/cli.py", "./src\\machina/cli.py") is True
    assert _matches_scope("", "./") is False

    # Slop target file resolution with mixed separators
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    mod_file = tmp_path / "src" / "pkg" / "mod.py"
    mod_file.write_text("def ok():\n    return 1\n", encoding="utf-8")
    resolved = _resolve_target_python_files(tmp_path, ["./src\\pkg/mod.py"])
    assert resolved == [mod_file.resolve()]
    slop_rep = analyze_worktree_slop(tmp_path, ["./src\\pkg/mod.py"], run_ruff=False)
    assert slop_rep.triggered is False
    assert slop_rep.score == 0


def test_dod_scoped_holdout_mount_skips_empty_and_preserves_support_only(tmp_path: Path) -> None:
    base = _init_git_repo(tmp_path)
    h_dir = holdouts_dir(tmp_path, "run-scope")
    h_dir.mkdir(parents=True)
    # Only T2 has a test file; T1 has neither matching test nor support files
    (h_dir / "test_t2.py").write_text("def test_t2(): assert True\n", encoding="utf-8")

    selected_empty = _select_scoped_holdout_files(
        h_dir, {"T1"}, baseline_metrics={"holdouts_by_task": {"T2": ["./test_t2.py"]}}
    )
    assert selected_empty == []

    has_h, eff_dir, tmp_dir = _prepare_holdout_mount(
        h_dir,
        "T1",
        GateType.DOD,
        {"T1"},
        {"holdouts_by_task": {"T2": ["./test_t2.py"]}},
    )
    assert (has_h, eff_dir, tmp_dir) == (False, None, None)

    # Verify evaluate_dod skips the holdout command when selected is empty
    calls: list[str] = []

    class _StubRunner(DockerRunner):
        def __init__(self) -> None:
            super().__init__(DockerConfig())

        def run_command(self, *, name: str, command: str, **_kwargs):  # type: ignore[override]
            calls.append(name)
            return CheckResult(name=name, command=command, exit_code=0, passed=True)

    cfg = MachinaConfig(gates=GateCommands(test="pytest", holdout="pytest /holdouts"))
    task = TaskRecord(run_id="run-scope", id="T1", title="T1", allowed_files=["app.py"])
    gate = evaluate_dod(
        run_id="run-scope",
        repo_path=tmp_path,
        profile=RunProfile.FEATURE,
        base_ref=base,
        task=task,
        worktree_path=tmp_path,
        config=cfg,
        baseline_metrics={"holdouts_by_task": {"T2": ["./test_t2.py"]}},
        docker_runner=_StubRunner(),
    )
    assert gate.passed is True
    assert calls == ["test"]

    # Now add a shared support file (conftest.py) with no T1 test file -> preserved scoped mount
    (h_dir / "conftest.py").write_text("# shared fixture\n", encoding="utf-8")
    has_h2, eff_dir2, tmp_dir2 = _prepare_holdout_mount(
        h_dir,
        "T1",
        GateType.DOD,
        {"T1"},
        {"holdouts_by_task": {"T2": ["./test_t2.py"]}},
    )
    try:
        assert has_h2 is True
        assert eff_dir2 is not None and tmp_dir2 == eff_dir2
        assert (eff_dir2 / "conftest.py").exists()
        assert not (eff_dir2 / "test_t2.py").exists()
    finally:
        if tmp_dir2 is not None:
            import shutil

            shutil.rmtree(tmp_dir2, ignore_errors=True)


def test_reports_ac_proofs_render_write_and_open_pr(tmp_path: Path) -> None:
    run = RunRecord(
        id="run-rep123",
        title="Modular Reports",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc",
        integration_branch="feat/modular-reports",
        status=RunStatus.RUNNING,
        baseline_metrics={
            "turns": [
                {"role": "status", "text": "AC-2 verifying edge cases"},
                {"role": "status", "text": "AC-3 failed assertion"},
            ]
        },
    )
    story = Story(
        id="S1",
        run_id=run.id,
        title="Report proofs",
        story_text="As a reviewer, I want clear proofs.",
        acceptance_criteria=[
            AcceptanceCriterion(id="AC-1", given="g1", when="w1", then="t1"),
            AcceptanceCriterion(id="AC-2", given="g2", when="w2", then="t2"),
            AcceptanceCriterion(id="AC-3", given="g3", when="w3", then="t3"),
        ],
    )
    gates = [
        # Superseded failed DoD attempt should be ignored in favor of latest passed attempt
        GateRunRecord(
            id="g-old",
            run_id=run.id,
            task_id="T1",
            gate_type=GateType.DOD,
            passed=False,
            checks=[CheckResult(name="holdout", command="pytest", exit_code=1, passed=False, stdout="AC-1 FAILED")],
        ),
        GateRunRecord(
            id="g-new",
            run_id=run.id,
            task_id="T1",
            gate_type=GateType.DOD,
            passed=True,
            checks=[CheckResult(name="holdout", command="pytest", exit_code=0, passed=True, stdout="test_ac_1 [AC-1] PASSED")],
        ),
    ]
    proofs = _resolve_ac_proofs(run, [story], gates)
    assert proofs["AC-1"][0] == "passed"
    assert proofs["AC-2"][0] == "verifying"
    assert proofs["AC-3"][0] == "failed"

    demos = [
        DemoArtifact(stage="before", title="Before GIF", recorder="stub", remote_url="https://ex.com/a.gif"),
        DemoArtifact(stage="after", title="After MP4", recorder="stub", remote_url="https://ex.com/b.mp4"),
        DemoArtifact(stage="before", title="Local Clip", recorder="stub", local_path="/tmp/c.mp4"),
        DemoArtifact(stage="after", title="Skipped", recorder="stub", notes="No display"),
    ]
    md = render_report(run=run, stories=[story], tasks=[], gate_runs=gates, demos=demos)
    assert "![Before GIF](https://ex.com/a.gif)" in md
    assert "https://ex.com/b.mp4" in md
    assert "_No display_" in md
    written = write_report(
        repo_path=tmp_path, run=run, stories=[story], tasks=[], gate_runs=gates, demos=demos
    )
    assert written.exists()

    # open_github_pr updates existing OPEN PR rather than creating a duplicate
    calls: list[list[str]] = []

    def _fake_run(args, **_kwargs):
        calls.append(list(args))
        if args[:2] == ["git", "remote"]:
            return SimpleNamespace(returncode=0, stdout="origin\n", stderr="")
        if args[:2] == ["git", "push"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[:3] == ["gh", "pr", "view"]:
            return SimpleNamespace(
                returncode=0,
                stdout='{"url": "https://github.com/org/repo/pull/42", "state": "OPEN"}',
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with (
        patch("machina.reports.shutil.which", return_value="/usr/bin/gh"),
        patch("machina.reports.subprocess.run", side_effect=_fake_run),
    ):
        url = open_github_pr(
            repo_path=tmp_path,
            integration_branch="feat/modular-reports",
            base_branch="main",
            title="Modular Reports",
            report_path=written,
        )
    assert url == "https://github.com/org/repo/pull/42"
    assert any(c[:3] == ["gh", "pr", "edit"] for c in calls)


@pytest.mark.asyncio
async def test_engine_merge_task_respects_worktree_manager_patch(tmp_path: Path) -> None:
    store = _SpyStore(atomic=True)
    run = RunRecord(
        id="run-m1",
        title="Merge patch",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc",
        integration_branch="feat/m1",
        status=RunStatus.RUNNING,
    )
    task = TaskRecord(
        run_id=run.id,
        id="T1",
        title="T1",
        status=TaskStatus.VERIFIED,
        branch_name="machina/run-m1/task/T1",
        worktree_path=str(tmp_path / "wt"),
    )
    store.runs[run.id] = run
    store.tasks[run.id] = {task.id: task}
    engine = MachinaEngine(store)  # type: ignore[arg-type]

    fake_wm = MagicMock()
    fake_wm.branch_head_sha.return_value = "base111"
    fake_wm.merge_task_branch.return_value = "merged222"

    class _NoopGraph:
        async def ainvoke(self, *_args, **_kwargs):
            return {}

    with (
        patch("machina.engine.WorktreeManager", return_value=fake_wm),
        patch.object(engine, "_run_graph", return_value=_NoopGraph()),
    ):
        res = await engine.merge_task(run.id, task.id, run_integration_check=False)

    assert res["merged_sha"] == "merged222"
    fake_wm.merge_task_branch.assert_called_once()
