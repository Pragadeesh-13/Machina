"""Tests for LangGraph human escalation interrupt/resume and autonomous sprint worker."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from langgraph.checkpoint.memory import MemorySaver

from machina.config import DockerConfig, GateCommands, MachinaConfig, save_config
from machina.engine import MachinaEngine
from machina.models import (
    AcceptanceCriterion,
    CheckResult,
    RunProfile,
    Story,
    TaskSpec,
    TaskStatus,
)
from machina.sandbox.docker_runner import DockerRunner
from machina.workers.autonomous import AutonomousWorker, run_autonomous_sprint
from tests.test_mcp_and_workers import InMemoryStore


class _StatefulDockerRunner(DockerRunner):
    """Fake DockerRunner that checks whether `app.py` contains `return a * b`."""

    def __init__(self) -> None:
        super().__init__(DockerConfig())

    def ensure_available(self) -> str:
        return "fake-29.0"

    def run_command(  # type: ignore[override]
        self,
        *,
        name: str,
        command: str,
        worktree_path: Path,
        holdouts_path: Path | None = None,
        setup_commands: list[str] | None = None,
        timeout_seconds: int | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> CheckResult:
        if name in ("baseline_test", "test"):
            return CheckResult(name=name, command=command, exit_code=0, passed=True, duration_ms=5)
        if name == "holdout":
            content = (worktree_path / "app.py").read_text(encoding="utf-8")
            ok = "return a * b" in content
            return CheckResult(
                name=name,
                command=command,
                exit_code=0 if ok else 1,
                passed=ok,
                stdout="" if ok else "AssertionError: expected 42",
                duration_ms=8,
            )
        return CheckResult(name=name, command=command, exit_code=0, passed=True, duration_ms=5)


def _init_repo(repo_path: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@machina.local"], cwd=repo_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_path, check=True)
    (repo_path / "app.py").write_text("def multiply(a, b):\n    return 0\n", encoding="utf-8")
    (repo_path / ".gitignore").write_text(".machina/\n", encoding="utf-8")
    save_config(
        repo_path,
        MachinaConfig(gates=GateCommands(test="pytest", holdout="pytest /holdouts")),
    )
    subprocess.run(["git", "add", "."], cwd=repo_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_path, check=True, capture_output=True)


class _NoAutoRunDockerRunner(DockerRunner):
    """Fails the test if anything tries to touch Docker during manual plan review."""

    def __init__(self) -> None:
        super().__init__(DockerConfig())

    def ensure_available(self, *, force_refresh: bool = False) -> str:  # type: ignore[override]
        raise AssertionError("Docker must not be touched during manual plan review")

    def run_command(self, **kwargs: object) -> CheckResult:  # type: ignore[override]
        raise AssertionError("Docker commands must not run during manual plan review")


@pytest.mark.asyncio
async def test_manual_plan_review_skips_auto_dor_until_confirm(tmp_path: Path) -> None:
    """Normal run: submit plan -> review docs with zero auto checks -> Confirm dispatches wave."""
    _init_repo(tmp_path)
    store = InMemoryStore()
    engine = MachinaEngine(
        store,  # type: ignore[arg-type]
        checkpointer=MemorySaver(),
        docker_runner=_NoAutoRunDockerRunner(),
    )

    submitted = await engine.submit_plan(
        repo_path=tmp_path,
        profile=RunProfile.FEATURE,
        intent="Add greeting helper",
        stories=[
            Story(
                id="S1",
                run_id="r-review",
                title="Greeting",
                story_text="As a user I want a greeting",
                acceptance_criteria=[
                    AcceptanceCriterion(
                        id="AC-1",
                        given="a name",
                        when="greet is called",
                        then="a greeting is returned",
                    )
                ],
            )
        ],
        contract="greet(name) -> str",
        tasks=[
            TaskSpec(id="T1", title="Implement greeting", allowed_files=["app.py"]),
        ],
        holdouts={"test_greet.py": "assert True\n"},
        run_id="r-review",
        definition_of_ready=["greet(name) contract matches AC-1"],
        definition_of_done=["test_greet.py passes inside Docker"],
    )

    # Nothing auto-runs: no DoR gate, no Docker, plan lands awaiting user review.
    assert submitted["run_id"] == "r-review"
    assert submitted["status"] == "awaiting_approval"
    assert submitted["awaiting_approval"] is True
    assert store.gates.get("r-review", []) == []
    run = await store.get_run("r-review")
    assert run is not None
    assert run.status == "awaiting_approval"
    assert "Plan ready" in str(run.baseline_metrics.get("plan_status", ""))
    summary = str(run.baseline_metrics.get("summary", ""))
    assert "Plan is ready" in summary
    assert "automated DoR checks passed" not in summary
    event_types = [ev.event_type for ev in store.events.get("r-review", [])]
    assert "plan_ready_for_review" in event_types
    assert "dor_passed" not in event_types

    # Revising before confirm still runs nothing and keeps the run awaiting review.
    await engine.submit_plan(
        repo_path=tmp_path,
        profile=RunProfile.FEATURE,
        intent="Add greeting helper",
        stories=[
            Story(
                id="S1",
                run_id="r-review",
                title="Greeting (revised)",
                story_text="As a user I want a friendly greeting",
                acceptance_criteria=[
                    AcceptanceCriterion(
                        id="AC-1",
                        given="a name",
                        when="greet is called",
                        then="a friendly greeting is returned",
                    )
                ],
            )
        ],
        contract="greet(name) -> str",
        tasks=[
            TaskSpec(id="T1", title="Implement greeting", allowed_files=["app.py"]),
        ],
        holdouts={"test_greet.py": "assert True\n"},
        run_id="r-review",
        definition_of_ready=["greet(name) contract matches AC-1 (revised)"],
        definition_of_done=["test_greet.py passes inside Docker (revised)"],
    )
    assert store.gates.get("r-review", []) == []
    stories = await store.list_stories("r-review")
    assert stories[0].title == "Greeting (revised)"
    run = await store.get_run("r-review")
    assert run is not None and run.status == "awaiting_approval"

    # Confirm -> plan approved, Wave 0 READY, still no automated DoR gate.
    approved = await engine.approve_run("r-review", approved=True)
    assert approved["status"] == "running"
    assert approved["ready_tasks"] == ["T1"]
    assert store.gates.get("r-review", []) == []
    event_types = [ev.event_type for ev in store.events.get("r-review", [])]
    assert "plan_approved" in event_types

    # Executor can claim the READY task and read the planned contract & ACs.
    brief = await engine.claim_task("r-review", "T1")
    assert brief["contract"] == "greet(name) -> str"
    assert any(
        "AC-1" in ac and "a friendly greeting is returned" in ac
        for ac in brief["acceptance_criteria"]
    )

    # Planner-provided DoR/DoD definitions are stored and appended updates land in turns.
    run = await store.get_run("r-review")
    assert run is not None
    assert run.baseline_metrics.get("definition_of_ready") == [
        "greet(name) contract matches AC-1 (revised)"
    ]
    assert run.baseline_metrics.get("definition_of_done") == [
        "test_greet.py passes inside Docker (revised)"
    ]
    assert (tmp_path / ".machina" / "runs" / "r-review" / "dor.yaml").exists()
    assert (tmp_path / ".machina" / "runs" / "r-review" / "dod.yaml").exists()
    await engine.update_task_status("r-review", "T1", "AC-1 verified: friendly greeting returned")
    await engine.update_task_status("r-review", "T1", "Docker DoD passed — merging T1")
    run = await store.get_run("r-review")
    assert run is not None
    turns = list(run.baseline_metrics.get("turns") or [])
    status_texts = [t.get("text") for t in turns if t.get("role") == "status"]
    assert status_texts == [
        "AC-1 verified: friendly greeting returned",
        "Docker DoD passed — merging T1",
    ]


@pytest.mark.asyncio
async def test_human_escalation_and_manual_fix_resume(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    store = InMemoryStore()
    engine = MachinaEngine(
        store,  # type: ignore[arg-type]
        checkpointer=MemorySaver(),
        docker_runner=_StatefulDockerRunner(),
    )

    await engine.submit_plan(
        repo_path=tmp_path,
        profile=RunProfile.FEATURE,
        intent="Fix multiply",
        stories=[Story(id="S1", run_id="r-esc", title="Mul", story_text="Multiply numbers")],
        contract="def multiply(a, b) -> int",
        tasks=[TaskSpec(id="T1", title="Implement", allowed_files=["app.py"], max_retries=1)],
        holdouts={"test_ac.py": "assert True\n"},
        run_id="r-esc",
    )
    await engine.approve_run("r-esc", approved=True)
    brief = await engine.claim_task("r-esc", "T1")
    wt = Path(brief["worktree_path"])

    # Attempt 1 fails -> max_retries=1 exhausted -> ESCALATED (LangGraph interrupt)
    res1 = await engine.verify_task("r-esc", "T1")
    assert res1["passed"] is False
    assert res1["status"] == TaskStatus.ESCALATED.value

    # Human fixes the file manually in the worktree and resumes with action="manual_fix"
    (wt / "app.py").write_text("def multiply(a, b):\n    return a * b\n", encoding="utf-8")
    resumed = await engine.resume_escalated_task("r-esc", "T1", action="manual_fix")
    assert resumed["dod_passed"] is True
    assert resumed["status"] == TaskStatus.VERIFIED.value


@pytest.mark.asyncio
async def test_autonomous_worker_recovers_on_retry_and_completes_sprint(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    store = InMemoryStore()
    engine = MachinaEngine(
        store,  # type: ignore[arg-type]
        checkpointer=MemorySaver(),
        docker_runner=_StatefulDockerRunner(),
    )

    await engine.submit_plan(
        repo_path=tmp_path,
        profile=RunProfile.FEATURE,
        intent="Implement multiply autonomously",
        stories=[Story(id="S1", run_id="r-auto", title="Mul", story_text="Multiply numbers")],
        contract="def multiply(a, b) -> int",
        tasks=[TaskSpec(id="T1", title="Implement", allowed_files=["app.py"], max_retries=3)],
        holdouts={"test_ac.py": "assert True\n"},
        run_id="r-auto",
    )
    await engine.approve_run("r-auto", approved=True)

    # Mock LLM: attempt 1 returns buggy code, attempt 2 sees trace and returns correct code!
    responses = iter(
        [
            json.dumps(
                {"files": [{"path": "app.py", "content": "def multiply(a, b):\n    return a + b\n"}]}
            ),
            json.dumps(
                {"files": [{"path": "app.py", "content": "def multiply(a, b):\n    return a * b\n"}]}
            ),
        ]
    )

    class _SeqCompletions:
        async def create(self, **kwargs: object) -> object:
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=next(responses)))]
            )

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_SeqCompletions()))
    worker = AutonomousWorker(model="mock-local", client=fake_client)  # type: ignore[arg-type]

    summary = await run_autonomous_sprint(engine, "r-auto", worker)
    assert summary["status"] == "completed"
    assert summary["completed_tasks"] == ["T1"]
    assert summary["pass_at_1"] == 0.0
    assert summary["pass_at_k"] == 1.0
