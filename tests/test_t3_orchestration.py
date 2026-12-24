"""Tests for the deterministic T3-thread runtime and LangGraph sprint orchestrator."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.memory import MemorySaver

from machina.config import DockerConfig, GateCommands, MachinaConfig, holdouts_dir, save_config
from machina.engine import MachinaEngine
from machina.models import (
    AcceptanceCriterion,
    CheckResult,
    RunProfile,
    RunStatus,
    Story,
    TaskSpec,
)
from machina.sandbox.docker_runner import DockerRunner
from machina.t3_runtime import (
    T3ThreadCancelled,
    T3ThreadRuntime,
    T3ThreadSnapshot,
    T3ThreadTimeout,
    parse_thread_show_payload,
)
from machina.workers.planner import T3DispatchResult
from machina.workers.t3_orchestrator import resume_t3_sprint, run_t3_sprint
from tests.test_mcp_and_workers import InMemoryStore


def _init_repo(repo_path: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@machina.local"], cwd=repo_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_path, check=True)
    (repo_path / "app.py").write_text("def multiply(a, b):\n    return 0\n", encoding="utf-8")
    (repo_path / "util.py").write_text("def square(x):\n    return 0\n", encoding="utf-8")
    (repo_path / ".gitignore").write_text(".machina/\n", encoding="utf-8")
    save_config(
        repo_path,
        MachinaConfig(gates=GateCommands(test="pytest", holdout="pytest /holdouts")),
    )
    subprocess.run(["git", "add", "."], cwd=repo_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_path, check=True, capture_output=True)


def _plan_kwargs(repo_path: Path, run_id: str, *, max_retries_t1: int = 2) -> dict[str, Any]:
    return {
        "repo_path": repo_path,
        "profile": RunProfile.FEATURE,
        "intent": "Add multiply and square helpers",
        "stories": [
            Story(
                id="S1",
                run_id=run_id,
                title="Math helpers",
                story_text="As a user I want math helpers",
                acceptance_criteria=[
                    AcceptanceCriterion(
                        id="AC-1",
                        given="two numbers",
                        when="multiply is called",
                        then="their product is returned",
                    )
                ],
            )
        ],
        "contract": "multiply(a, b) -> int; square(x) -> int",
        "tasks": [
            TaskSpec(
                id="T1",
                title="Implement multiply",
                allowed_files=["app.py"],
                max_retries=max_retries_t1,
            ),
            TaskSpec(
                id="T2",
                title="Implement square",
                allowed_files=["util.py"],
                max_retries=2,
            ),
        ],
        "run_id": run_id,
    }


class _TaskAwareDockerRunner(DockerRunner):
    """Offline Docker runner: holdout checks depend on the task's worktree contents."""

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
        if name == "holdout":
            app = (worktree_path / "app.py").read_text(encoding="utf-8")
            util = (worktree_path / "util.py").read_text(encoding="utf-8")
            app_ok = "return a * b" in app
            util_ok = "return x * x" in util
            if "_int_" in worktree_path.name:
                ok = app_ok and util_ok
            elif worktree_path.name == "T1":
                ok = app_ok
            elif worktree_path.name == "T2":
                ok = util_ok
            else:
                ok = app_ok and util_ok
            return CheckResult(
                name=name,
                command=command,
                exit_code=0 if ok else 1,
                passed=ok,
                stdout="" if ok else "AssertionError: expected math result",
                duration_ms=5,
            )
        return CheckResult(name=name, command=command, exit_code=0, passed=True, duration_ms=5)


class ScriptedT3Runtime:
    """Fake T3 runtime that executes deterministic worker effects per dispatch."""

    def __init__(
        self,
        engine: MachinaEngine,
        *,
        repo_path: Path,
        run_id: str,
        on_exec: Callable[[str, Path, int], None] | None = None,
    ) -> None:
        self.engine = engine
        self.repo_path = repo_path
        self.run_id = run_id
        self.on_exec = on_exec
        self.dispatches: list[dict[str, Any]] = []
        self.interrupted: list[tuple[list[str], str]] = []
        self.active: set[str] = set()
        self.counters: dict[str, int] = {}
        self.exec_attempts: dict[str, int] = {}
        self.thread_run_seq = 0

    async def dispatch(
        self,
        *,
        repo_path: Any,
        title: str,
        prompt_text: str,
        existing_thread_id: str | None = None,
        provider: str = "",
        model: str = "",
        thought_option_id: str = "thought_level",
        thought_level: str | None = None,
        timeout: int = 30,
    ) -> T3DispatchResult:
        self.thread_run_seq += 1
        self.dispatches.append(
            {
                "title": title,
                "prompt": prompt_text,
                "existing_thread_id": existing_thread_id,
                "provider": provider,
                "model": model,
            }
        )
        if existing_thread_id:
            tid = existing_thread_id
        else:
            role = (
                "plan"
                if "[plan" in title
                else ("tester" if "[tester" in title else title)
            )
            n = self.counters.get(role, 0) + 1
            self.counters[role] = n
            tid = f"thr-{role}-{n}"
        self.active.add(tid)

        if "[plan" in title:
            await self.engine.submit_plan(**_plan_kwargs(self.repo_path, self.run_id))
        elif "[tester" in title:
            hdir = holdouts_dir(self.repo_path, self.run_id)
            hdir.mkdir(parents=True, exist_ok=True)
            (hdir / "test_t1_acceptance.py").write_text(
                "def test_multiply():\n    assert True\n", encoding="utf-8"
            )
            (hdir / "test_t2_acceptance.py").write_text(
                "def test_square():\n    assert True\n", encoding="utf-8"
            )
        elif "[exec" in title:
            match = re.search(r"\[exec (T\d+)\]", title)
            assert match is not None
            task_id = match.group(1)
            task = await self.engine.store.get_task(self.run_id, task_id)
            assert task is not None and task.worktree_path
            attempt = self.exec_attempts.get(task_id, 0) + 1
            self.exec_attempts[task_id] = attempt
            wt = Path(task.worktree_path)
            if self.on_exec is not None:
                self.on_exec(task_id, wt, attempt)
            else:
                if task_id == "T1":
                    if attempt == 1:
                        (wt / "app.py").write_text(
                            "def multiply(a, b):\n    return a + b\n", encoding="utf-8"
                        )
                    else:
                        (wt / "app.py").write_text(
                            "def multiply(a, b):\n    return a * b\n", encoding="utf-8"
                        )
                else:
                    (wt / "util.py").write_text(
                        "def square(x):\n    return x * x\n", encoding="utf-8"
                    )
        return T3DispatchResult(thread_id=tid)

    async def snapshot(self, thread_id: str) -> T3ThreadSnapshot:
        return T3ThreadSnapshot(
            thread_id=thread_id,
            status="completed",
            latest_run_id=f"run-seq-{self.thread_run_seq}",
        )

    async def wait(
        self,
        thread_id: str,
        *,
        timeout_seconds: float = 10.0,
        poll_interval: float = 0.01,
        abort_check: Any = None,
        **_: Any,
    ) -> T3ThreadSnapshot:
        del timeout_seconds, poll_interval, abort_check
        self.active.discard(thread_id)
        return T3ThreadSnapshot(
            thread_id=thread_id,
            status="completed",
            latest_run_id=f"run-seq-{self.thread_run_seq}",
        )

    async def interrupt(
        self, thread_ids: list[str] | tuple[str, ...] | set[str], *, reason: str = ""
    ) -> dict[str, bool]:
        ids = [str(tid) for tid in thread_ids]
        self.interrupted.append((ids, reason))
        for tid in ids:
            self.active.discard(tid)
        return {tid: True for tid in ids}

    async def interrupt_active(self, *, reason: str = "") -> dict[str, bool]:
        ids = sorted(self.active)
        if ids:
            self.interrupted.append((ids, reason))
        self.active.clear()
        return {tid: True for tid in ids}


# ---------------------------------------------------------------------------
# Runtime tests
# ---------------------------------------------------------------------------


def test_parse_thread_show_payload() -> None:
    snap = parse_thread_show_payload(
        "t1",
        {
            "thread": {
                "threadId": "t1",
                "status": "running",
                "activeRunId": "run-1",
                "latestRunId": "run-1",
                "waitingForInput": False,
                "title": "Exec T1",
            },
            "messages": [],
            "error": None,
        },
    )
    assert snap.status == "running"
    assert snap.is_active is True
    assert snap.is_terminal is False

    done = parse_thread_show_payload(
        "t1", {"thread": {"threadId": "t1", "status": "completed", "activeRunId": None}}
    )
    assert done.is_terminal is True
    assert done.is_success is True

    waiting = parse_thread_show_payload(
        "t1",
        {"thread": {"threadId": "t1", "status": "completed", "waitingForInput": True}},
    )
    assert waiting.is_terminal is True
    assert waiting.is_success is False


@pytest.mark.asyncio
async def test_runtime_wait_polls_to_completion_and_interrupts_on_timeout_cancel() -> None:
    class Clock:
        def __init__(self) -> None:
            self.now = 0.0

        def monotonic(self) -> float:
            return self.now

        async def sleep(self, seconds: float) -> None:
            self.now += max(0.001, seconds)

    snapshots: list[T3ThreadSnapshot] = [
        T3ThreadSnapshot("thr", status="running", active_run_id="run-1"),
        T3ThreadSnapshot("thr", status="running", active_run_id="run-1"),
        T3ThreadSnapshot("thr", status="completed", active_run_id=None),
    ]

    async def snap_fn(_thread_id: str) -> T3ThreadSnapshot:
        return snapshots.pop(0)

    interrupts: list[tuple[list[str], str]] = []

    async def interrupt_fn(ids: Any, *, reason: str = "") -> dict[str, bool]:
        interrupts.append((list(ids), reason))
        return {tid: True for tid in ids}

    clock = Clock()
    rt = T3ThreadRuntime(
        snapshot_fn=snap_fn,
        interrupt_fn=interrupt_fn,
        sleep_fn=clock.sleep,
        monotonic=clock.monotonic,
    )
    ok = await rt.wait("thr", timeout_seconds=5, poll_interval=1)
    assert ok.is_success is True
    assert interrupts == []

    async def always_running(_thread_id: str) -> T3ThreadSnapshot:
        return T3ThreadSnapshot("thr", status="running", active_run_id="run-1")

    clock = Clock()
    rt_timeout = T3ThreadRuntime(
        snapshot_fn=always_running,
        interrupt_fn=interrupt_fn,
        sleep_fn=clock.sleep,
        monotonic=clock.monotonic,
    )
    with pytest.raises(T3ThreadTimeout):
        await rt_timeout.wait("thr", timeout_seconds=2, poll_interval=0.5)
    assert interrupts and interrupts[-1][0] == ["thr"]

    clock = Clock()
    rt_cancel = T3ThreadRuntime(
        snapshot_fn=always_running,
        interrupt_fn=interrupt_fn,
        sleep_fn=clock.sleep,
        monotonic=clock.monotonic,
    )

    async def abort_check() -> bool:
        return True

    with pytest.raises(T3ThreadCancelled):
        await rt_cancel.wait(
            "thr",
            timeout_seconds=5,
            poll_interval=0.5,
            abort_check=abort_check,
            reason="user aborted",
        )
    assert interrupts[-1] == (["thr"], "user aborted")


@pytest.mark.asyncio
async def test_runtime_ignores_stale_reused_thread_snapshot() -> None:
    seen = 0

    async def snap_fn(_thread_id: str) -> T3ThreadSnapshot:
        nonlocal seen
        seen += 1
        if seen == 1:
            return T3ThreadSnapshot(
                "thr", status="completed", latest_run_id="run-old"
            )
        if seen == 2:
            return T3ThreadSnapshot("thr", status="running", active_run_id="run-new", latest_run_id="run-new")
        return T3ThreadSnapshot("thr", status="completed", latest_run_id="run-new")

    async def noop_sleep(_seconds: float) -> None:
        return None

    rt = T3ThreadRuntime(snapshot_fn=snap_fn, sleep_fn=noop_sleep)
    snap = await rt.wait(
        "thr", timeout_seconds=5, poll_interval=0.1, previous_run_id="run-old"
    )
    assert snap.is_success is True
    assert snap.latest_run_id == "run-new"
    assert seen == 3


# ---------------------------------------------------------------------------
# LangGraph orchestrator tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_t3_sprint_graph_plans_tests_executes_retries_and_merges(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    store = InMemoryStore()
    checkpointer = MemorySaver()
    runner = _TaskAwareDockerRunner()
    engine = MachinaEngine(store, checkpointer=checkpointer, docker_runner=runner)  # type: ignore[arg-type]
    run_id = "run-t3-sprint"
    runtime = ScriptedT3Runtime(engine, repo_path=tmp_path, run_id=run_id)

    summary = await run_t3_sprint(
        engine,
        run_id,
        runtime=runtime,
        repo_path=tmp_path,
        profile="feature",
        intent="Add multiply and square helpers",
        auto_approve=True,
        timeout_seconds=10,
        poll_interval=0.01,
    )

    assert summary["status"] == "completed"
    assert summary["run_status"] == "completed"
    assert summary["interrupted"] is False
    assert sorted(summary["merged_tasks"]) == ["T1", "T2"]
    assert summary["failed_tasks"] == []
    assert summary["escalated_tasks"] == []
    assert summary["plan_thread_id"] == "thr-plan-1"
    assert summary["tester_thread_id"] == "thr-tester-1"

    titles = [d["title"] for d in runtime.dispatches]
    assert any(t.startswith("[plan:feature]") for t in titles)
    assert any(t.startswith("[tester]") for t in titles)
    t1_dispatches = [d for d in runtime.dispatches if d["title"].startswith("[exec T1]")]
    t2_dispatches = [d for d in runtime.dispatches if d["title"].startswith("[exec T2]")]
    # T1 fails its first Docker gate (a + b) and is retried by the deterministic loop.
    assert len(t1_dispatches) == 2
    assert "Previous Docker DoD verification" in t1_dispatches[1]["prompt"]
    assert "AssertionError" in t1_dispatches[1]["prompt"]
    # Retry reuses the same T3 thread so context stays warm across attempts.
    t1_threads = {d["existing_thread_id"] or "" for d in t1_dispatches}
    assert t1_dispatches[0]["existing_thread_id"] is None
    assert t1_dispatches[1]["existing_thread_id"] is not None
    assert len(t1_threads) == 2
    assert t2_dispatches and len(t2_dispatches) == 1

    run = await store.get_run(run_id)
    assert run is not None
    metrics = run.baseline_metrics
    assert metrics["orchestrator_mode"] == "t3_langgraph"
    workers = metrics["orchestrator_workers"]
    assert workers["planner"]["thread_id"] == "thr-plan-1"
    assert workers["tester"]["thread_id"] == "thr-tester-1"
    assert workers["T1"]["status"] == "merged"
    assert len(workers["T1"]["thread_ids"]) == 1
    assert workers["T2"]["status"] == "merged"

    event_types = [ev.event_type for ev in store.events.get(run_id, [])]
    for expected in (
        "orchestrator_run_created",
        "orchestrator_plan_dispatched",
        "orchestrator_plan_completed",
        "orchestrator_plan_approved",
        "orchestrator_tester_dispatched",
        "orchestrator_tester_completed",
        "orchestrator_wave_scheduled",
        "orchestrator_worker_dispatched",
        "orchestrator_verification_failed",
        "orchestrator_task_verified",
        "orchestrator_task_merged",
        "orchestrator_completed",
    ):
        assert expected in event_types, expected


@pytest.mark.asyncio
async def test_t3_sprint_graph_respects_max_parallel_and_rejects_aborted_runs(
    tmp_path: Path,
) -> None:
    _init_repo(tmp_path)
    store = InMemoryStore()
    checkpointer = MemorySaver()
    engine = MachinaEngine(store, checkpointer=checkpointer, docker_runner=_TaskAwareDockerRunner())  # type: ignore[arg-type]
    run_id = "run-t3-serial"
    runtime = ScriptedT3Runtime(engine, repo_path=tmp_path, run_id=run_id)

    summary = await run_t3_sprint(
        engine,
        run_id,
        runtime=runtime,
        repo_path=tmp_path,
        profile="feature",
        intent="Add multiply and square helpers",
        auto_approve=True,
        timeout_seconds=10,
        poll_interval=0.01,
        max_parallel=1,
    )
    assert summary["status"] == "completed"
    assert summary["wave_index"] >= 2
    # With max_parallel=1 each wave starts only one exec thread.
    wave_events = [
        ev for ev in store.events.get(run_id, []) if ev.event_type == "orchestrator_wave_scheduled"
    ]
    first_wave = next(ev for ev in wave_events if ev.payload["wave"] == 1)
    assert len(first_wave.payload["task_ids"]) == 1
    assert sum(1 for d in runtime.dispatches if d["title"].startswith("[tester]")) == 1


def test_cli_exposes_orchestrate_and_t3_engine() -> None:
    from typer.testing import CliRunner

    from machina.cli import app

    runner = CliRunner()
    orchestrate = runner.invoke(app, ["orchestrate", "--help"])
    assert orchestrate.exit_code == 0
    assert "--auto-approve" in orchestrate.stdout
    assert "--resume" in orchestrate.stdout
    run_help = runner.invoke(app, ["run", "--help"])
    assert run_help.exit_code == 0
    assert "--engine" in run_help.stdout


@pytest.mark.asyncio
async def test_t3_sprint_pauses_at_approval_interrupt_and_resumes(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    store = InMemoryStore()
    checkpointer = MemorySaver()
    engine = MachinaEngine(store, checkpointer=checkpointer, docker_runner=_TaskAwareDockerRunner())  # type: ignore[arg-type]
    run_id = "run-t3-approval"
    runtime = ScriptedT3Runtime(engine, repo_path=tmp_path, run_id=run_id)

    first = await run_t3_sprint(
        engine,
        run_id,
        runtime=runtime,
        repo_path=tmp_path,
        profile="feature",
        intent="Add multiply and square helpers",
        auto_approve=False,
        timeout_seconds=10,
        poll_interval=0.01,
    )
    assert first["interrupted"] is True
    assert first["status"] == "interrupted"
    assert first["interrupt_payloads"][0]["type"] == "await_plan_approval"
    run = await store.get_run(run_id)
    assert run is not None and run.status.value == "awaiting_approval"

    resumed = await resume_t3_sprint(engine, run_id, {"approved": True}, runtime=runtime)
    assert resumed["status"] == "completed"
    assert sorted(resumed["merged_tasks"]) == ["T1", "T2"]


@pytest.mark.asyncio
async def test_t3_sprint_escalates_after_exhausted_retries(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    store = InMemoryStore()
    checkpointer = MemorySaver()
    engine = MachinaEngine(store, checkpointer=checkpointer, docker_runner=_TaskAwareDockerRunner())  # type: ignore[arg-type]
    run_id = "run-t3-escalate"

    def always_wrong(task_id: str, worktree: Path, attempt: int) -> None:
        if task_id == "T1":
            (worktree / "app.py").write_text(
                "def multiply(a, b):\n    return a + b + 1\n", encoding="utf-8"
            )
        else:
            (worktree / "util.py").write_text(
                "def square(x):\n    return x * x\n", encoding="utf-8"
            )

    runtime = ScriptedT3Runtime(
        engine, repo_path=tmp_path, run_id=run_id, on_exec=always_wrong
    )
    await engine.submit_plan(**_plan_kwargs(tmp_path, run_id, max_retries_t1=2))
    await engine.approve_run(run_id, approved=True)
    # Pre-seed holdouts so the graph does not need a Tester worker for this failure test.
    await engine.submit_holdouts(
        run_id,
        {"test_t1.py": "assert True\n", "test_t2.py": "assert True\n"},
    )

    summary = await run_t3_sprint(
        engine,
        run_id,
        runtime=runtime,
        repo_path=tmp_path,
        profile="feature",
        auto_approve=True,
        timeout_seconds=10,
        poll_interval=0.01,
        max_parallel=2,
    )
    assert summary["status"] == "failed"
    assert summary["run_status"] == "failed"
    assert "T1" in summary["escalated_tasks"]
    t1_dispatches = [d for d in runtime.dispatches if d["title"].startswith("[exec T1]")]
    assert len(t1_dispatches) == 2
    task = await store.get_task(run_id, "T1")
    assert task is not None and task.status.value == "escalated"


@pytest.mark.asyncio
async def test_t3_sprint_aborted_run_interrupts_and_does_not_dispatch(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    store = InMemoryStore()
    checkpointer = MemorySaver()
    engine = MachinaEngine(store, checkpointer=checkpointer, docker_runner=_TaskAwareDockerRunner())  # type: ignore[arg-type]
    run_id = "run-t3-aborted"
    await engine.submit_plan(**_plan_kwargs(tmp_path, run_id))
    await store.update_run_status(run_id, RunStatus.ABORTED)
    runtime = ScriptedT3Runtime(engine, repo_path=tmp_path, run_id=run_id)

    summary = await run_t3_sprint(
        engine,
        run_id,
        runtime=runtime,
        repo_path=tmp_path,
        profile="feature",
        auto_approve=True,
    )
    assert summary["status"] == "aborted"
    assert runtime.dispatches == []


@pytest.mark.asyncio
async def test_t3_runtime_fake_approval_run_with_holdouts_ready(tmp_path: Path) -> None:
    """Prefilled holdouts skip the Tester worker and still execute T3 exec workers."""
    _init_repo(tmp_path)
    store = InMemoryStore()
    checkpointer = MemorySaver()
    engine = MachinaEngine(store, checkpointer=checkpointer, docker_runner=_TaskAwareDockerRunner())  # type: ignore[arg-type]
    run_id = "run-t3-prefilled"

    plan = _plan_kwargs(tmp_path, run_id)
    await engine.submit_plan(**plan, holdouts={"test_t1.py": "assert True\n"})
    await engine.approve_run(run_id, approved=True)
    runtime = ScriptedT3Runtime(engine, repo_path=tmp_path, run_id=run_id)
    # Scripted exec expects T1 attempt 1 to fail -> succeeds on attempt 2.
    summary = await run_t3_sprint(
        engine,
        run_id,
        runtime=runtime,
        repo_path=tmp_path,
        profile="feature",
        auto_approve=True,
        timeout_seconds=10,
        poll_interval=0.01,
    )
    assert summary["status"] == "completed"
    assert summary["tester_thread_id"] == ""
    assert not any(d["title"].startswith("[tester]") for d in runtime.dispatches)
