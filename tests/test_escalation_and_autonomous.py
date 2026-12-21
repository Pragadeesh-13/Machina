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
from machina.models import CheckResult, RunProfile, Story, TaskSpec, TaskStatus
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
        run_dor=True,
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
        run_dor=True,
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
