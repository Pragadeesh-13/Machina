"""Live end-to-end integration test with real PostgreSQL, LangGraph AsyncPostgresSaver, and Docker."""

from __future__ import annotations

import subprocess
import uuid
from pathlib import Path

import pytest

from machina.config import DockerConfig, GateCommands, MachinaConfig, save_config
from machina.db.store import MachinaStore
from machina.engine import MachinaEngine
from machina.models import AcceptanceCriterion, RunProfile, Story, TaskSpec, TaskStatus
from machina.sandbox.docker_runner import DockerRunner, DockerUnavailableError


def _docker_is_up() -> bool:
    try:
        DockerRunner(DockerConfig()).ensure_available()
        return True
    except DockerUnavailableError:
        return False


def _init_python_fixture_repo(repo_path: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@machina.local"], cwd=repo_path, check=True)
    subprocess.run(["git", "config", "user.name", "Machina E2E"], cwd=repo_path, check=True)

    (repo_path / "mathlib.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (repo_path / "test_mathlib.py").write_text(
        "import unittest\n"
        "from mathlib import add\n\n"
        "class TestMathLib(unittest.TestCase):\n"
        "    def test_add(self):\n"
        "        self.assertEqual(add(2, 3), 5)\n",
        encoding="utf-8",
    )
    # Use stdlib unittest inside python:3.12-slim so container runs with --network none!
    cfg = MachinaConfig(
        docker=DockerConfig(
            image="python:3.12-slim",
            network="none",
            cpus=1.0,
            memory="512m",
            timeout_seconds=60,
            env={"PYTHONPATH": "/workspace"},
        ),
        gates=GateCommands(
            test="python -m unittest discover -s /workspace -p 'test_*.py'",
            holdout="python -m unittest discover -s /holdouts -p 'test_*.py'",
        ),
    )
    save_config(repo_path, cfg)

    # Ensure .machina is gitignored inside the fixture repo
    (repo_path / ".gitignore").write_text(".machina/\n__pycache__/\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_path, check=True)
    subprocess.run(["git", "commit", "-m", "initial fixture"], cwd=repo_path, check=True, capture_output=True)


@pytest.mark.asyncio
@pytest.mark.skipif(not _docker_is_up(), reason="Docker daemon is not running")
async def test_full_end_to_end_factory_with_real_postgres_and_docker(tmp_path: Path) -> None:
    """Proves all 5 Machina invariants end-to-end against real Postgres & Docker:
    1. Submit plan with hidden holdout test outside worktrees.
    2. DoR passes in Docker and pauses at `dor_human_approval` (LangGraph interrupt in Postgres).
    3. `approve_run` resumes the checkpoint and unlocks Wave 0 (`T1`).
    4. Claim `T1` -> isolated worktree created; first DoD attempt fails (bounded retry) and
       returns sanitized trace without leaking holdout source.
    5. Fix code in worktree + touch out-of-scope file -> DoD passes in Docker with `:ro`
       holdout mount + warn-only scope warning recorded.
    6. Merge `T1` -> topological merge unlocks `T2`; complete `T2` -> run completes and
       generates `report.md`.
    """
    _init_python_fixture_repo(tmp_path)
    run_id = f"e2e-{uuid.uuid4().hex[:8]}"

    holdout_code = (
        "import pathlib, unittest\n"
        "from mathlib import multiply\n\n"
        "class TestHoldoutAC(unittest.TestCase):\n"
        "    def test_multiply_works(self):\n"
        "        self.assertEqual(multiply(6, 7), 42)\n\n"
        "    def test_holdout_mount_is_read_only(self):\n"
        "        with self.assertRaises(OSError):\n"
        "            pathlib.Path('/holdouts/tamper.txt').write_text('hacked')\n"
    )

    async with MachinaStore() as store:
        await store.setup()
        engine = MachinaEngine(store)

        # 1 & 2. Submit plan -> automated DoR in Docker -> pauses at dor_human_approval
        submitted = await engine.submit_plan(
            repo_path=tmp_path,
            profile=RunProfile.FEATURE,
            intent="Add multiply(a, b) and document it in README.md",
            stories=[
                Story(
                    id="S1",
                    run_id=run_id,
                    title="Multiply operation",
                    story_text="As a user, I want multiply(a, b), so that I can multiply integers.",
                    acceptance_criteria=[
                        AcceptanceCriterion(
                            id="AC-01",
                            given="two integers 6 and 7",
                            when="multiply(6, 7) is called",
                            then="it returns 42",
                        )
                    ],
                )
            ],
            contract="```python\ndef multiply(a: int, b: int) -> int: ...\n```",
            tasks=[
                TaskSpec(
                    id="T1",
                    title="Implement multiply()",
                    description="Add multiply(a, b) to mathlib.py",
                    depends_on=[],
                    allowed_files=["mathlib.py"],
                    max_retries=2,
                ),
                TaskSpec(
                    id="T2",
                    title="Add unit test for multiply()",
                    description="Cover multiply() in test_mathlib.py",
                    depends_on=["T1"],
                    allowed_files=["test_mathlib.py"],
                    max_retries=2,
                ),
            ],
            holdouts={"test_ac_01.py": holdout_code},
            run_id=run_id,
            run_dor=True,
        )
        assert submitted["dor_passed"] is True
        assert submitted["awaiting_approval"] is True

        # 3. Approve DoR -> unlocks T1 only (T2 depends on T1)
        approved = await engine.approve_run(run_id, approved=True)
        assert approved["status"] == "running"
        assert approved["ready_tasks"] == ["T1"]

        # 4. Claim T1 -> worktree created
        brief_t1 = await engine.claim_task(run_id, "T1", claimed_by="e2e-test")
        wt1 = Path(brief_t1["worktree_path"])
        assert wt1.exists()
        assert not (wt1 / "test_ac_01.py").exists()  # holdout is NEVER in worktree

        # First attempt: buggy implementation -> DoD fails inside Docker
        (wt1 / "mathlib.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def multiply(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )
        fail_res = await engine.verify_task(run_id, "T1")
        assert fail_res["passed"] is False
        assert fail_res["attempts"] == 1
        assert "/holdouts/test_ac_01.py" not in fail_res["sanitized_trace"]

        # Second attempt: correct implementation + out-of-scope edit (warn-only!)
        (wt1 / "mathlib.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n"
            "def multiply(a: int, b: int) -> int:\n    return a * b\n",
            encoding="utf-8",
        )
        (wt1 / "NOTES.txt").write_text("out-of-scope note\n", encoding="utf-8")
        pass_res = await engine.verify_task(run_id, "T1")
        assert pass_res["passed"] is True
        assert pass_res["status"] == TaskStatus.VERIFIED.value
        assert pass_res["scope_warnings"] == ["NOTES.txt"]

        # 5. Merge T1 -> unlocks T2
        merge_t1 = await engine.merge_task(run_id, "T1")
        assert merge_t1["unlocked_tasks"] == ["T2"]
        assert not wt1.exists()

        # 6. Claim, implement, verify, and merge T2 -> run completes!
        brief_t2 = await engine.claim_task(run_id, "T2", claimed_by="e2e-test")
        wt2 = Path(brief_t2["worktree_path"])
        (wt2 / "test_mathlib.py").write_text(
            "import unittest\n"
            "from mathlib import add, multiply\n\n"
            "class TestMathLib(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n"
            "    def test_multiply(self):\n"
            "        self.assertEqual(multiply(3, 4), 12)\n",
            encoding="utf-8",
        )
        verify_t2 = await engine.verify_task(run_id, "T2")
        assert verify_t2["passed"] is True

        merge_t2 = await engine.merge_task(run_id, "T2")
        assert merge_t2["run_status"] == "completed"
        assert (tmp_path / ".machina" / "runs" / run_id / "report.md").exists()
