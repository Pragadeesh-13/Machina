"""Tests for the deterministic T3-thread runtime and LangGraph sprint orchestrator."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any, Self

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
            wt_candidate = Path(repo_path) if repo_path else None
            if (
                wt_candidate is not None
                and wt_candidate.exists()
                and wt_candidate.resolve() != self.repo_path.resolve()
            ):
                wt = wt_candidate
            else:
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

    assert summary["status"] == "completed", summary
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
    assert summary["status"] == "completed", summary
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
    assert summary["status"] == "completed", summary
    assert summary["tester_thread_id"] == ""
    assert not any(d["title"].startswith("[tester]") for d in runtime.dispatches)


@pytest.mark.asyncio
async def test_t3_sprint_escalation_retry_clears_stale_escalated_and_error(
    tmp_path: Path,
) -> None:
    """Resuming an escalated task with retry clears stale escalated_tasks and error on success."""
    _init_repo(tmp_path)
    store = InMemoryStore()
    checkpointer = MemorySaver()
    engine = MachinaEngine(store, checkpointer=checkpointer, docker_runner=_TaskAwareDockerRunner())  # type: ignore[arg-type]
    run_id = "run-t3-esc-retry"

    def fail_twice_then_pass(task_id: str, worktree: Path, attempt: int) -> None:
        if task_id == "T1":
            code = (
                "def multiply(a, b):\n    return 0\n"
                if attempt <= 2
                else "def multiply(a, b):\n    return a * b\n"
            )
            (worktree / "app.py").write_text(code, encoding="utf-8")
        else:
            (worktree / "util.py").write_text(
                "def square(x):\n    return x * x\n", encoding="utf-8"
            )

    runtime = ScriptedT3Runtime(
        engine, repo_path=tmp_path, run_id=run_id, on_exec=fail_twice_then_pass
    )
    await engine.submit_plan(**_plan_kwargs(tmp_path, run_id, max_retries_t1=2))
    await engine.approve_run(run_id, approved=True)
    await engine.submit_holdouts(
        run_id,
        {"test_t1.py": "assert True\n", "test_t2.py": "assert True\n"},
    )

    paused = await run_t3_sprint(
        engine,
        run_id,
        runtime=runtime,
        repo_path=tmp_path,
        profile="feature",
        auto_approve=True,
        human_escalation=True,
        timeout_seconds=10,
        poll_interval=0.01,
    )
    assert paused["interrupted"] is True
    assert paused["interrupt_payloads"][0]["type"] == "task_escalation"

    resumed = await resume_t3_sprint(
        engine, run_id, {"action": "retry"}, runtime=runtime
    )
    assert resumed["status"] == "completed"
    assert resumed["run_status"] == "completed"
    assert sorted(resumed["merged_tasks"]) == ["T1", "T2"]
    assert resumed["escalated_tasks"] == []
    assert resumed["failed_tasks"] == []
    assert resumed["error"] == ""


@pytest.mark.asyncio
async def test_t3_sprint_serializes_concurrent_metrics_updates(tmp_path: Path) -> None:
    """Parallel run_task + finish_tester waves do not clobber baseline_metrics."""
    import asyncio

    class _YieldingStore(InMemoryStore):
        async def get_run(self, run_id: str) -> Any:
            await asyncio.sleep(0.005)
            return await super().get_run(run_id)

        async def update_run_metrics(self, run_id: str, metrics: dict[str, Any]) -> None:
            await asyncio.sleep(0.005)
            await super().update_run_metrics(run_id, metrics)

    _init_repo(tmp_path)
    store = _YieldingStore()
    checkpointer = MemorySaver()
    engine = MachinaEngine(store, checkpointer=checkpointer, docker_runner=_TaskAwareDockerRunner())  # type: ignore[arg-type]
    run_id = "run-t3-metrics-lock"
    runtime = ScriptedT3Runtime(engine, repo_path=tmp_path, run_id=run_id)

    summary = await run_t3_sprint(
        engine,
        run_id,
        runtime=runtime,
        repo_path=tmp_path,
        profile="feature",
        intent="Add multiply and square helpers",
        auto_approve=True,
        timeout_seconds=30,
        poll_interval=0.01,
        max_parallel=2,
    )
    assert summary["status"] == "completed", summary.get("error") or summary
    run = await store.get_run(run_id)
    assert run is not None
    metrics = run.baseline_metrics
    assert set(metrics.get("holdouts_ready_tasks") or []) == {"T1", "T2"}
    assert metrics.get("orchestrator_tester_done") is True
    assert metrics.get("orchestrator_tester_ok") is True
    workers = metrics.get("orchestrator_workers") or {}
    assert workers["T1"]["status"] == "merged"
    assert workers["T2"]["status"] == "merged"
    assert workers["tester"]["status"] == "completed"


def test_cli_run_t3_engine_calls_setup_and_exits_nonzero_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typer.testing import CliRunner

    import machina.cli as cli_mod

    setup_called = False

    class _FakeStoreCtx:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def setup(self) -> None:
            nonlocal setup_called
            setup_called = True

        def checkpointer(self) -> MemorySaver:
            return MemorySaver()

    async def _fake_run_t3_sprint(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "status": "failed",
            "error": "worker timed out",
            "orchestrator_workers": {},
            "task_results": [],
            "pr_url": None,
        }

    monkeypatch.setattr(cli_mod, "MachinaStore", _FakeStoreCtx)
    monkeypatch.setattr(cli_mod, "run_t3_sprint", _fake_run_t3_sprint)

    runner = CliRunner()
    result = runner.invoke(cli_mod.app, ["run", "run-fail-1", "--engine", "t3"])
    assert setup_called is True
    assert result.exit_code == 1
    assert "worker timed out" in result.stdout


def test_dod_scopes_holdouts_per_task_and_runs_all_on_final_integration(tmp_path: Path) -> None:
    from machina.gates.dod import evaluate_dod
    from machina.models import GateType, TaskRecord

    _init_repo(tmp_path)
    run_id = "run-scoped-h"
    hdir = holdouts_dir(tmp_path, run_id)
    hdir.mkdir(parents=True, exist_ok=True)
    (hdir / "conftest.py").write_text("# shared fixture\n", encoding="utf-8")
    (hdir / "test_t1_acceptance.py").write_text("def test_t1(): assert True\n", encoding="utf-8")
    (hdir / "test_t2_acceptance.py").write_text("def test_t2(): assert True\n", encoding="utf-8")

    seen_files: list[list[str]] = []

    class _CapturingDocker(DockerRunner):
        def __init__(self) -> None:
            super().__init__(DockerConfig())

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
            if name == "holdout" and holdouts_path is not None:
                seen_files.append(sorted(p.name for p in holdouts_path.rglob("*") if p.is_file()))
            return CheckResult(name=name, command=command, exit_code=0, passed=True, duration_ms=1)

    t1 = TaskRecord(id="T1", run_id=run_id, title="Task 1", allowed_files=["app.py"])
    cfg = MachinaConfig(gates=GateCommands(test="pytest", holdout="pytest /holdouts"))
    metrics = {"holdouts_by_task": {"T1": ["test_t1_acceptance.py"], "T2": ["test_t2_acceptance.py"]}}

    # Per-task DoD mounts only conftest.py + T1's holdouts
    gate_dod = evaluate_dod(
        run_id=run_id,
        repo_path=tmp_path,
        profile=RunProfile.FEATURE,
        base_ref="HEAD",
        task=t1,
        worktree_path=tmp_path,
        config=cfg,
        baseline_metrics=metrics,
        gate_type=GateType.DOD,
        docker_runner=_CapturingDocker(),
    )
    assert gate_dod.passed is True
    assert seen_files[-1] == ["conftest.py", "test_t1_acceptance.py"]
    # Ephemeral scoped dir is cleaned up
    assert not list(hdir.parent.glob(".holdouts_scope_*"))

    # Final integration mounts ALL holdouts
    gate_int = evaluate_dod(
        run_id=run_id,
        repo_path=tmp_path,
        profile=RunProfile.FEATURE,
        base_ref="HEAD",
        task=t1,
        worktree_path=tmp_path,
        config=cfg,
        baseline_metrics=metrics,
        gate_type=GateType.INTEGRATION,
        docker_runner=_CapturingDocker(),
    )
    assert gate_int.passed is True
    assert seen_files[-1] == ["conftest.py", "test_t1_acceptance.py", "test_t2_acceptance.py"]


@pytest.mark.asyncio
async def test_tui_terminal_buttons_drive_langgraph_approve_and_reject(tmp_path: Path) -> None:
    """TUI Confirm (`act-approve`) and Reject (`act-reject`) buttons drive LangGraph sprints."""
    from machina.tui import MachinaTUI

    _init_repo(tmp_path)
    store = InMemoryStore()
    checkpointer = MemorySaver()
    store.checkpointer = lambda: checkpointer  # type: ignore[method-assign]
    runner = _TaskAwareDockerRunner()
    engine = MachinaEngine(store, checkpointer=checkpointer, docker_runner=runner)  # type: ignore[arg-type]

    # 1. Plan -> pause at approval -> click Confirm (`act-approve`) -> completes green
    run_ok = "run-tui-approve"
    rt_ok = ScriptedT3Runtime(engine, repo_path=tmp_path, run_id=run_ok)
    orig_init = MachinaEngine.__init__

    def _patched_engine_init(self: Any, s: Any, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("docker_runner", runner)
        orig_init(self, s, *args, **kwargs)

    MachinaEngine.__init__ = _patched_engine_init  # type: ignore[method-assign]
    try:
        app = MachinaTUI(repo_path=tmp_path, store=store, t3_runtime=rt_ok)  # type: ignore[arg-type]
        async with app.run_test() as pilot:
            plan_task = app._launch_langgraph_sprint(
                run_ok,
                repo_path=tmp_path,
                profile="feature",
                intent="Add multiply and square helpers",
                title="Math helpers",
                auto_approve=False,
            )
            paused = await plan_task
            assert paused["interrupted"] is True
            assert paused["interrupt_payloads"][0]["type"] == "await_plan_approval"

            app._new_run_page = False
            app.active_run_id = run_ok
            await app._refresh_state(force=True)
            await pilot.pause()

            # Trigger the Confirm terminal button handler
            handled = await app._run_contextual_action("act-approve")
            assert handled is True
            exec_task = app._orchestrator_tasks.get(run_ok)
            assert exec_task is not None
            res = await exec_task
            assert res["status"] == "completed"
            assert sorted(res["merged_tasks"]) == ["T1", "T2"]

            # 2. Plan -> pause at approval -> click Reject (`act-reject`) with empty box -> prompts user,
            #    empty submit warns, typing feedback + Enter sends proposed changes back to Planner.
            run_rej = "run-tui-reject"
            rt_rej = ScriptedT3Runtime(engine, repo_path=tmp_path, run_id=run_rej)
            app._injected_t3_runtime = rt_rej
            rej_plan = await app._launch_langgraph_sprint(
                run_rej,
                repo_path=tmp_path,
                profile="feature",
                intent="Add multiply and square helpers",
                title="Revise me",
                auto_approve=False,
            )
            assert rej_plan["interrupted"] is True
            app._new_run_page = False
            app.active_run_id = run_rej
            await app._refresh_state(force=True)
            await pilot.pause()

            from textual.widgets import Static

            prompt = app.query_one("#prompt-input")
            prompt.value = ""
            handled_rej = await app._run_contextual_action("act-reject")
            assert handled_rej is True
            assert app._pending_plan_revision_run_id == run_rej
            assert "type the changes" in str(app.query_one("#command-log", Static).render()).lower()

            # Empty submit shows warning and stays in revision mode
            await prompt.action_submit()
            await pilot.pause()
            assert "empty" in str(app.query_one("#command-log", Static).render()).lower()
            assert app._pending_plan_revision_run_id == run_rej

            # Non-empty feedback sends proposed changes back to Planner
            prompt.value = "Include negative number edge cases"
            await prompt.action_submit()
            await pilot.pause()
            rev_task = app._orchestrator_tasks.get(run_rej)
            if rev_task is not None:
                await rev_task
            plan_calls = [d for d in rt_rej.dispatches if d["title"].startswith("[plan:")]
            assert len(plan_calls) == 2
            assert "Include negative number edge cases" in plan_calls[1]["prompt"]
    finally:
        MachinaEngine.__init__ = orig_init  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_tui_escalation_grant_retries_button_resumes_langgraph(tmp_path: Path) -> None:
    """Clicking `act-grant-retries` in TUI resumes LangGraph escalation_gate and merges."""
    from machina.tui import MachinaTUI

    _init_repo(tmp_path)
    store = InMemoryStore()
    checkpointer = MemorySaver()
    store.checkpointer = lambda: checkpointer  # type: ignore[method-assign]
    runner = _TaskAwareDockerRunner()
    engine = MachinaEngine(store, checkpointer=checkpointer, docker_runner=runner)  # type: ignore[arg-type]
    run_id = "run-tui-esc"

    def fail_twice_then_pass(task_id: str, worktree: Path, attempt: int) -> None:
        if task_id == "T1":
            code = (
                "def multiply(a, b):\n    return 0\n"
                if attempt <= 2
                else "def multiply(a, b):\n    return a * b\n"
            )
            (worktree / "app.py").write_text(code, encoding="utf-8")
        else:
            (worktree / "util.py").write_text(
                "def square(x):\n    return x * x\n", encoding="utf-8"
            )

    rt = ScriptedT3Runtime(engine, repo_path=tmp_path, run_id=run_id, on_exec=fail_twice_then_pass)
    await engine.submit_plan(**_plan_kwargs(tmp_path, run_id, max_retries_t1=2))
    await engine.approve_run(run_id, approved=True)
    await engine.submit_holdouts(
        run_id,
        {"test_t1.py": "assert True\n", "test_t2.py": "assert True\n"},
    )

    orig_init = MachinaEngine.__init__

    def _patched_engine_init(self: Any, s: Any, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("docker_runner", runner)
        orig_init(self, s, *args, **kwargs)

    MachinaEngine.__init__ = _patched_engine_init  # type: ignore[method-assign]
    try:
        app = MachinaTUI(repo_path=tmp_path, store=store, t3_runtime=rt)  # type: ignore[arg-type]
        async with app.run_test() as pilot:
            paused = await app._launch_langgraph_sprint(
                run_id,
                repo_path=tmp_path,
                profile="feature",
                auto_approve=True,
            )
            assert paused["interrupted"] is True
            assert paused["interrupt_payloads"][0]["type"] == "task_escalation"

            app._new_run_page = False
            app.active_run_id = run_id
            await app._refresh_state(force=True)
            await pilot.pause()

            handled = await app._run_contextual_action("act-grant-retries")
            assert handled is True
            resumed_task = app._orchestrator_tasks.get(run_id)
            assert resumed_task is not None
            res = await resumed_task
            assert res["status"] == "completed"
            assert sorted(res["merged_tasks"]) == ["T1", "T2"]
            assert res["escalated_tasks"] == []
            assert res["error"] == ""
    finally:
        MachinaEngine.__init__ = orig_init  # type: ignore[method-assign]


def test_prompts_enforce_tighter_contract_and_code_review_guidance() -> None:
    from machina.workers.t3_prompts import (
        build_code_review_prompt,
        build_plan_prompt,
        build_task_prompt,
        build_tester_prompt,
    )

    plan = build_plan_prompt(
        run_id="run-1", repo_path="/repo", profile="feature", intent="Add helper"
    )
    assert "Edge-case & boundary table" in plan
    assert "Error types & conditions" in plan
    assert "Exact signature" in plan

    tester = build_tester_prompt(
        run_id="run-1", repo_path="/repo", holdouts_dir="/h", tasks=[{"id": "T1", "title": "x"}]
    )
    assert "single source of truth" in tester
    assert "Do NOT invent stricter assertions outside the contract" in tester

    exec_prompt = build_task_prompt(
        run_id="run-1",
        brief={"task_id": "T1", "title": "x", "worktree_path": "/wt", "allowed_files": ["a.py"]},
        attempt=3,
        max_retries=3,
        sanitized_trace="=== holdout (exit 1) ===\nAssertionError",
        code_review_hint="Return product a * b for negative inputs too.",
    )
    assert "Beyonder hint:" in exec_prompt
    assert "Return product a * b" in exec_prompt

    review = build_code_review_prompt(
        run_id="run-1",
        task_id="T1",
        worktree_path="/wt",
        holdouts_dir="/h",
        allowed_files=["a.py"],
        contract="multiply(a, b) -> int",
        sanitized_trace="=== holdout (exit 1) ===",
    )
    assert "Beyonder" in review
    assert "READ-ONLY" in review
    assert '"verdict": "code" | "holdout"' in review


@pytest.mark.asyncio
async def test_code_review_agent_code_verdict_injects_hint_into_exec_retry(
    tmp_path: Path,
) -> None:
    """After a verification failure, Code Review agent verdict='code' injects a hint for retry."""
    _init_repo(tmp_path)
    store = InMemoryStore()
    checkpointer = MemorySaver()
    engine = MachinaEngine(store, checkpointer=checkpointer, docker_runner=_TaskAwareDockerRunner())  # type: ignore[arg-type]
    run_id = "run-review-code"

    class _CodeReviewCodeRuntime(ScriptedT3Runtime):
        async def wait(self, thread_id: str, **kwargs: Any) -> T3ThreadSnapshot:
            snap = await super().wait(thread_id, **kwargs)
            if "beyonder" in thread_id:
                return T3ThreadSnapshot(
                    thread_id=thread_id,
                    status="completed",
                    raw={
                        "messages": [
                            {
                                "role": "assistant",
                                "text": '{"verdict": "code", "hint": "multiply must return a * b per contract"}',
                            }
                        ]
                    },
                )
            return snap

    def fail_twice_then_fix(task_id: str, worktree: Path, attempt: int) -> None:
        if task_id == "T1":
            code = (
                "def multiply(a, b):\n    return a + b\n"
                if attempt <= 2
                else "def multiply(a, b):\n    return a * b\n"
            )
            (worktree / "app.py").write_text(code, encoding="utf-8")
        else:
            (worktree / "util.py").write_text(
                "def square(x):\n    return x * x\n", encoding="utf-8"
            )

    plan = _plan_kwargs(tmp_path, run_id, max_retries_t1=3)
    await engine.submit_plan(**plan)
    await engine.approve_run(run_id, approved=True)
    await engine.submit_holdouts(
        run_id,
        {"test_t1.py": "assert True\n", "test_t2.py": "assert True\n"},
    )
    rt = _CodeReviewCodeRuntime(
        engine, repo_path=tmp_path, run_id=run_id, on_exec=fail_twice_then_fix
    )
    summary = await run_t3_sprint(
        engine,
        run_id,
        runtime=rt,
        repo_path=tmp_path,
        profile="feature",
        auto_approve=True,
        timeout_seconds=10,
        poll_interval=0.01,
    )
    assert summary["status"] == "completed", summary
    assert sorted(summary["merged_tasks"]) == ["T1", "T2"]
    assert any(d["title"].startswith("[beyonder T1]") for d in rt.dispatches)
    t1_execs = [d for d in rt.dispatches if d["title"].startswith("[exec T1]")]
    assert len(t1_execs) >= 2
    assert "Beyonder hint:" in t1_execs[1]["prompt"]
    assert "multiply must return a * b per contract" in t1_execs[1]["prompt"]
    events = [ev.event_type for ev in store.events.get(run_id, [])]
    assert "orchestrator_code_review_verdict" in events


@pytest.mark.asyncio
async def test_code_review_agent_runs_on_non_holdout_test_failure(
    tmp_path: Path,
) -> None:
    """Any Exec verification failure (including regular `test` gate) triggers Code Review agent."""
    _init_repo(tmp_path)
    store = InMemoryStore()
    checkpointer = MemorySaver()
    run_id = "run-review-test-fail"

    class _TestFailOnceDocker(DockerRunner):
        def __init__(self) -> None:
            super().__init__(DockerConfig())
            self.t1_calls = 0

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
            if name == "test" and "T1" in str(worktree_path):
                self.t1_calls += 1
                ok = self.t1_calls >= 2
                return CheckResult(
                    name=name,
                    command=command,
                    exit_code=0 if ok else 1,
                    passed=ok,
                    stdout="" if ok else "FAILED test_app.py::test_mul - AssertionError",
                    duration_ms=5,
                )
            return CheckResult(name=name, command=command, exit_code=0, passed=True, duration_ms=5)

    engine = MachinaEngine(store, checkpointer=checkpointer, docker_runner=_TestFailOnceDocker())  # type: ignore[arg-type]

    class _ReviewRuntime(ScriptedT3Runtime):
        async def wait(self, thread_id: str, **kwargs: Any) -> T3ThreadSnapshot:
            snap = await super().wait(thread_id, **kwargs)
            if "beyonder" in thread_id:
                return T3ThreadSnapshot(
                    thread_id=thread_id,
                    status="completed",
                    raw={
                        "messages": [
                            {
                                "role": "assistant",
                                "text": '{"verdict": "code", "hint": "Fix assertion in multiply implementation"}',
                            }
                        ]
                    },
                )
            return snap

    plan = _plan_kwargs(tmp_path, run_id, max_retries_t1=3)
    await engine.submit_plan(**plan)
    await engine.approve_run(run_id, approved=True)
    await engine.submit_holdouts(
        run_id,
        {"test_t1.py": "assert True\n", "test_t2.py": "assert True\n"},
    )
    rt = _ReviewRuntime(engine, repo_path=tmp_path, run_id=run_id)
    summary = await run_t3_sprint(
        engine,
        run_id,
        runtime=rt,
        repo_path=tmp_path,
        profile="feature",
        auto_approve=True,
        timeout_seconds=10,
        poll_interval=0.01,
    )
    assert summary["status"] == "completed", summary
    assert sorted(summary["merged_tasks"]) == ["T1", "T2"]
    assert any(d["title"].startswith("[beyonder T1]") for d in rt.dispatches)
    t1_execs = [d for d in rt.dispatches if d["title"].startswith("[exec T1]")]
    assert len(t1_execs) == 2
    assert "Beyonder hint:" in t1_execs[1]["prompt"]
    assert "Fix assertion in multiply implementation" in t1_execs[1]["prompt"]


@pytest.mark.asyncio
async def test_code_review_agent_holdout_verdict_routes_to_tester_repair_and_passes(
    tmp_path: Path,
) -> None:
    """When Code Review agent rules verdict='holdout', Tester repairs the holdout and T1 merges without another Exec retry."""
    _init_repo(tmp_path)
    store = InMemoryStore()
    checkpointer = MemorySaver()
    run_id = "run-review-holdout"

    class _HoldoutAwareDocker(DockerRunner):
        def __init__(self) -> None:
            super().__init__(DockerConfig())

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
            if name == "holdout" and holdouts_path is not None:
                h_text = "\n".join(
                    p.read_text(encoding="utf-8")
                    for p in holdouts_path.rglob("*.py")
                )
                ok = "BUGGY_HOLDOUT" not in h_text
                return CheckResult(
                    name=name,
                    command=command,
                    exit_code=0 if ok else 1,
                    passed=ok,
                    stdout="" if ok else "AssertionError: buggy holdout expectation",
                    duration_ms=5,
                )
            return CheckResult(name=name, command=command, exit_code=0, passed=True, duration_ms=5)

    engine = MachinaEngine(store, checkpointer=checkpointer, docker_runner=_HoldoutAwareDocker())  # type: ignore[arg-type]

    class _CodeReviewHoldoutRuntime(ScriptedT3Runtime):
        async def dispatch(self, *, title: str, **kwargs: Any) -> T3DispatchResult:
            res = await super().dispatch(title=title, **kwargs)
            if title.startswith("[tester-repair T1]"):
                hdir = holdouts_dir(self.repo_path, self.run_id)
                (hdir / "test_t1_acceptance.py").write_text(
                    "def test_multiply():\n    assert True  # REPAIRED\n",
                    encoding="utf-8",
                )
            return res

        async def wait(self, thread_id: str, **kwargs: Any) -> T3ThreadSnapshot:
            snap = await super().wait(thread_id, **kwargs)
            if "beyonder" in thread_id:
                return T3ThreadSnapshot(
                    thread_id=thread_id,
                    status="completed",
                    raw={
                        "messages": [
                            {
                                "role": "assistant",
                                "text": '{"verdict": "holdout", "hint": "Holdout contradicts contract"}',
                            }
                        ]
                    },
                )
            return snap

    plan = _plan_kwargs(tmp_path, run_id, max_retries_t1=3)
    await engine.submit_plan(**plan)
    await engine.approve_run(run_id, approved=True)
    await engine.submit_holdouts(
        run_id,
        {"test_t1_acceptance.py": "BUGGY_HOLDOUT = True\n"},
        task_id="T1",
    )
    await engine.submit_holdouts(
        run_id,
        {"test_t2_acceptance.py": "def test_sq(): assert True\n"},
        task_id="T2",
    )

    rt = _CodeReviewHoldoutRuntime(engine, repo_path=tmp_path, run_id=run_id)
    summary = await run_t3_sprint(
        engine,
        run_id,
        runtime=rt,
        repo_path=tmp_path,
        profile="feature",
        auto_approve=True,
        timeout_seconds=10,
        poll_interval=0.01,
    )
    assert summary["status"] == "completed", summary
    assert sorted(summary["merged_tasks"]) == ["T1", "T2"]
    assert any(d["title"].startswith("[beyonder T1]") for d in rt.dispatches)
    assert any(d["title"].startswith("[tester-repair T1]") for d in rt.dispatches)
    # T1 did NOT need a 2nd Exec attempt because repairing the holdout made verification pass immediately.
    t1_execs = [d for d in rt.dispatches if d["title"].startswith("[exec T1]")]
    assert len(t1_execs) == 1
    events = [ev.event_type for ev in store.events.get(run_id, [])]
    assert "orchestrator_tester_repaired" in events


def test_slop_gate_detects_deep_nesting_zombies_and_clones(tmp_path: Path) -> None:
    from machina.gates.slop import analyze_worktree_slop

    sloppy = (
        "def _unused_zombie(x):\n"
        "    return x + 1\n\n"
        "def process(a, b, c, d, e):\n"
        "    if a:\n"
        "        if b:\n"
        "            if c:\n"
        "                if d:\n"
        "                    if e:\n"
        "                        return a * b\n"
        "    return 0\n"
    )
    (tmp_path / "mod.py").write_text(sloppy, encoding="utf-8")
    rep = analyze_worktree_slop(tmp_path, ["mod.py"], run_ruff=False)
    assert rep.triggered is True
    assert rep.score > 0
    assert rep.metrics["max_nesting"] == 5
    assert rep.metrics["zombie_count"] == 1

    clean = "def process(a: int, b: int) -> int:\n    return a * b\n"
    (tmp_path / "mod.py").write_text(clean, encoding="utf-8")
    rep_clean = analyze_worktree_slop(tmp_path, ["mod.py"], run_ruff=False)
    assert rep_clean.triggered is False
    assert rep_clean.score == 0


@pytest.mark.asyncio
async def test_slop_reviewer_cleans_up_and_reverts_when_broken(tmp_path: Path) -> None:
    """Slop Gate accepts cleanup when tests pass & slop drops, and reverts if cleanup breaks tests."""
    # Case 1: Slop Reviewer -> Exec refactors -> stays green & score drops -> accepted
    repo1 = tmp_path / "r1"
    repo1.mkdir()
    _init_repo(repo1)
    store1 = InMemoryStore()
    cp1 = MemorySaver()
    engine1 = MachinaEngine(store1, checkpointer=cp1, docker_runner=_TaskAwareDockerRunner())  # type: ignore[arg-type]
    run1 = "run-slop-accept"

    sloppy_app = (
        "def _dead_helper():\n    return 1\n\n"
        "def multiply(a, b):\n"
        "    if True:\n"
        "        if True:\n"
        "            if True:\n"
        "                if True:\n"
        "                    if True:\n"
        "                        return a * b\n"
        "    return 0\n"
    )
    clean_app = "def multiply(a, b):\n    return a * b\n"

    class _SlopRuntime(ScriptedT3Runtime):
        def __init__(self, *args: Any, break_on_cleanup: bool = False, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.break_on_cleanup = break_on_cleanup

        async def wait(self, thread_id: str, **kwargs: Any) -> T3ThreadSnapshot:
            snap = await super().wait(thread_id, **kwargs)
            if "beyonder" in thread_id:
                return T3ThreadSnapshot(
                    thread_id=thread_id,
                    status="completed",
                    raw={
                        "messages": [
                            {
                                "role": "assistant",
                                "text": "- Remove `_dead_helper` and flatten nested `if` blocks in `multiply`.",
                            }
                        ]
                    },
                )
            return snap

    def exec_accept(tid: str, wt: Path, attempt: int) -> None:
        if tid == "T1":
            (wt / "app.py").write_text(sloppy_app if attempt == 1 else clean_app, encoding="utf-8")
        else:
            (wt / "util.py").write_text("def square(x):\n    return x * x\n", encoding="utf-8")

    await engine1.submit_plan(**_plan_kwargs(repo1, run1))
    await engine1.approve_run(run1, approved=True)
    await engine1.submit_holdouts(run1, {"test_t1.py": "assert True\n", "test_t2.py": "assert True\n"})
    rt1 = _SlopRuntime(engine1, repo_path=repo1, run_id=run1, on_exec=exec_accept)
    res1 = await run_t3_sprint(
        engine1, run1, runtime=rt1, repo_path=repo1, auto_approve=True, timeout_seconds=10, poll_interval=0.01
    )
    assert res1["status"] == "completed"
    ev1 = [ev.event_type for ev in store1.events.get(run1, [])]
    assert "orchestrator_slop_reviewer_dispatched" in ev1
    assert "orchestrator_slop_cleaned" in ev1
    # Verify stories were inlined into Exec brief
    t1_first_prompt = next(d["prompt"] for d in rt1.dispatches if d["title"].startswith("[exec T1]"))
    assert "User stories:" in t1_first_prompt
    assert "S1: Math helpers" in t1_first_prompt

    # Case 2: Slop cleanup breaks tests -> deterministic rollback to green snapshot & still merges!
    repo2 = tmp_path / "r2"
    repo2.mkdir()
    _init_repo(repo2)
    store2 = InMemoryStore()
    cp2 = MemorySaver()
    engine2 = MachinaEngine(store2, checkpointer=cp2, docker_runner=_TaskAwareDockerRunner())  # type: ignore[arg-type]
    run2 = "run-slop-revert"

    def exec_break(tid: str, wt: Path, attempt: int) -> None:
        if tid == "T1":
            broken = "def multiply(a, b):\n    return 999\n"
            (wt / "app.py").write_text(sloppy_app if attempt == 1 else broken, encoding="utf-8")
        else:
            (wt / "util.py").write_text("def square(x):\n    return x * x\n", encoding="utf-8")

    await engine2.submit_plan(**_plan_kwargs(repo2, run2))
    await engine2.approve_run(run2, approved=True)
    await engine2.submit_holdouts(run2, {"test_t1.py": "assert True\n", "test_t2.py": "assert True\n"})
    rt2 = _SlopRuntime(engine2, repo_path=repo2, run_id=run2, on_exec=exec_break)
    res2 = await run_t3_sprint(
        engine2, run2, runtime=rt2, repo_path=repo2, auto_approve=True, timeout_seconds=10, poll_interval=0.01
    )
    assert res2["status"] == "completed"
    assert sorted(res2["merged_tasks"]) == ["T1", "T2"]
    ev2 = [ev.event_type for ev in store2.events.get(run2, [])]
    assert "orchestrator_slop_reverted" in ev2


@pytest.mark.asyncio
async def test_fast_graph_runs_and_completes_deterministically(tmp_path: Path) -> None:
    from machina.workers.t3_orchestrator import run_t3_fast

    _init_repo(tmp_path)
    store = InMemoryStore()
    cp = MemorySaver()
    engine = MachinaEngine(store, checkpointer=cp)  # type: ignore[arg-type]
    run_id = "run-fast-lg"
    dispatched: list[str] = []

    async def _disp(*, title: str, **_: Any) -> str:
        dispatched.append(title)
        return "thr-fast-1"

    async def _snap(tid: str) -> T3ThreadSnapshot:
        return T3ThreadSnapshot(thread_id=tid, status="completed")

    rt = T3ThreadRuntime(dispatch_fn=_disp, snapshot_fn=_snap)
    res = await run_t3_fast(
        engine,
        run_id,
        runtime=rt,
        repo_path=tmp_path,
        profile="feature",
        intent="Quick UI polish",
        poll_interval=0.01,
    )
    assert res["status"] == "completed"
    assert res["thread_id"] == "thr-fast-1"
    assert dispatched and dispatched[0].startswith("[fast:feature]")
    run = await store.get_run(run_id)
    assert run is not None and run.status == RunStatus.COMPLETED
    assert run.baseline_metrics["orchestrator_mode"] == "t3_langgraph_fast"


@pytest.mark.asyncio
async def test_plan_approval_propose_changes_loops_back_to_planner(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    store = InMemoryStore()
    cp = MemorySaver()
    engine = MachinaEngine(store, checkpointer=cp, docker_runner=_TaskAwareDockerRunner())  # type: ignore[arg-type]
    run_id = "run-plan-revise-loop"
    rt = ScriptedT3Runtime(engine, repo_path=tmp_path, run_id=run_id)

    first = await run_t3_sprint(
        engine,
        run_id,
        runtime=rt,
        repo_path=tmp_path,
        profile="feature",
        intent="Add multiply and square helpers",
        auto_approve=False,
        timeout_seconds=10,
        poll_interval=0.01,
    )
    assert first["interrupted"] is True
    assert sum(1 for d in rt.dispatches if d["title"].startswith("[plan:")) == 1

    revised = await resume_t3_sprint(
        engine,
        run_id,
        {"action": "revise", "feedback": "Also handle negative numbers explicitly"},
        runtime=rt,
    )
    assert revised["interrupted"] is True
    plan_dispatches = [d for d in rt.dispatches if d["title"].startswith("[plan:")]
    assert len(plan_dispatches) == 2
    assert "Also handle negative numbers explicitly" in plan_dispatches[1]["prompt"]

    final = await resume_t3_sprint(engine, run_id, {"approved": True}, runtime=rt)
    assert final["status"] == "completed"
    assert sorted(final["merged_tasks"]) == ["T1", "T2"]


@pytest.mark.asyncio
async def test_continue_completed_run_round_2_replans_confirms_and_completes(
    tmp_path: Path,
) -> None:
    """Continuing a COMPLETED run into Round 2 uses :r2 thread IDs, resets tasks, pauses for Confirm, and completes."""
    _init_repo(tmp_path)
    store = InMemoryStore()
    cp = MemorySaver()
    engine = MachinaEngine(store, checkpointer=cp, docker_runner=_TaskAwareDockerRunner())  # type: ignore[arg-type]
    run_id = "run-continue-r2"
    rt = ScriptedT3Runtime(engine, repo_path=tmp_path, run_id=run_id)

    # Round 1: plan -> confirm -> execute -> COMPLETED
    r1_plan = await run_t3_sprint(
        engine,
        run_id,
        runtime=rt,
        repo_path=tmp_path,
        profile="feature",
        intent="Add multiply and square helpers",
        auto_approve=False,
        timeout_seconds=10,
        poll_interval=0.01,
    )
    assert r1_plan["interrupted"] is True
    r1_done = await resume_t3_sprint(engine, run_id, {"approved": True}, runtime=rt)
    assert r1_done["status"] == "completed"
    assert sorted(r1_done["merged_tasks"]) == ["T1", "T2"]

    run_after_r1 = await store.get_run(run_id)
    assert run_after_r1 is not None
    assert run_after_r1.status == RunStatus.COMPLETED
    r1_branch = run_after_r1.integration_branch

    # Simulate Round 2 continuation (same mutations TUI._continue_active_run performs)
    m = dict(run_after_r1.baseline_metrics or {})
    m["iteration"] = 2
    m["user_approved"] = True  # Even if stale, submit_plan must clear it so Round 2 pauses
    await store.update_run_metrics(run_id, m)
    await store.update_run_status(run_id, RunStatus.PLANNING)

    # Round 2: must re-plan with continuation prompt, reset tasks, and pause for human Confirm
    r2_plan = await run_t3_sprint(
        engine,
        run_id,
        runtime=rt,
        repo_path=tmp_path,
        profile="feature",
        intent="Add docstrings to multiply and square",
        auto_approve=False,
        timeout_seconds=10,
        poll_interval=0.01,
    )
    assert r2_plan["interrupted"] is True
    plan_dispatches = [d for d in rt.dispatches if d["title"].startswith("[plan:")]
    assert len(plan_dispatches) == 2
    assert "CONTINUATION (Round 2)" in plan_dispatches[1]["prompt"]
    assert r1_branch in plan_dispatches[1]["prompt"]

    # Confirm Round 2 -> must execute and complete on the same integration branch
    r2_done = await resume_t3_sprint(engine, run_id, {"approved": True}, runtime=rt)
    assert r2_done["status"] == "completed"
    assert sorted(r2_done["merged_tasks"]) == ["T1", "T2"]
    run_after_r2 = await store.get_run(run_id)
    assert run_after_r2 is not None
    assert run_after_r2.status == RunStatus.COMPLETED
    assert run_after_r2.integration_branch == r1_branch


@pytest.mark.asyncio
async def test_fast_graph_continue_round_2_uses_iteration_thread_id(tmp_path: Path) -> None:
    from machina.workers.t3_orchestrator import run_t3_fast

    _init_repo(tmp_path)
    store = InMemoryStore()
    cp = MemorySaver()
    engine = MachinaEngine(store, checkpointer=cp)  # type: ignore[arg-type]
    run_id = "run-fast-cont-r2"
    dispatches: list[dict[str, Any]] = []

    async def _disp(*, title: str, existing_thread_id: str | None = None, **_: Any) -> str:
        dispatches.append({"title": title, "existing_thread_id": existing_thread_id})
        return existing_thread_id or "thr-fast-r1"

    async def _snap(tid: str) -> T3ThreadSnapshot:
        return T3ThreadSnapshot(thread_id=tid, status="completed")

    rt = T3ThreadRuntime(dispatch_fn=_disp, snapshot_fn=_snap)
    r1 = await run_t3_fast(
        engine,
        run_id,
        runtime=rt,
        repo_path=tmp_path,
        profile="feature",
        intent="Initial fast burst",
        poll_interval=0.01,
    )
    assert r1["status"] == "completed"

    run = await store.get_run(run_id)
    assert run is not None
    m = dict(run.baseline_metrics or {})
    m["iteration"] = 2
    await store.update_run_metrics(run_id, m)
    await store.update_run_status(run_id, RunStatus.RUNNING)

    r2 = await run_t3_fast(
        engine,
        run_id,
        runtime=rt,
        repo_path=tmp_path,
        profile="feature",
        intent="Follow-up fast polish",
        existing_thread_id=r1["thread_id"],
        poll_interval=0.01,
    )
    assert r2["status"] == "completed"
    assert len(dispatches) == 2
    assert dispatches[1]["existing_thread_id"] == "thr-fast-r1"
    run2 = await store.get_run(run_id)
    assert run2 is not None and run2.status == RunStatus.COMPLETED


@pytest.mark.asyncio
async def test_code_review_steps_in_to_fix_out_of_scope_failure(tmp_path: Path) -> None:
    """When a failure is beyond Exec/Tester/Planner permissions, Code Review fixes it directly (`verdict='fixed'`) and re-verifies."""
    _init_repo(tmp_path)
    store = InMemoryStore()
    cp = MemorySaver()
    engine = MachinaEngine(store, checkpointer=cp, docker_runner=_TaskAwareDockerRunner())  # type: ignore[arg-type]
    run_id = "run-review-fixed"

    class _CodeReviewFixRuntime(ScriptedT3Runtime):
        async def wait(self, thread_id: str, **kwargs: Any) -> T3ThreadSnapshot:
            snap = await super().wait(thread_id, **kwargs)
            if "beyonder" in thread_id:
                wt = tmp_path / ".machina" / "runs" / run_id / "worktrees" / "T1"
                (wt / "app.py").write_text("def multiply(a, b):\n    return a * b\n", encoding="utf-8")
                return T3ThreadSnapshot(
                    thread_id=thread_id,
                    status="completed",
                    raw={
                        "messages": [
                            {
                                "role": "assistant",
                                "text": '{"verdict": "fixed", "hint": "Fixed out-of-scope mismatch directly in worktree."}',
                            }
                        ]
                    },
                )
            return snap

    def bad_impl(task_id: str, worktree: Path, attempt: int) -> None:
        del attempt
        if task_id == "T1":
            (worktree / "app.py").write_text("def multiply(a, b):\n    return a + b\n", encoding="utf-8")
        else:
            (worktree / "util.py").write_text("def square(x):\n    return x * x\n", encoding="utf-8")

    plan = _plan_kwargs(tmp_path, run_id, max_retries_t1=3)
    await engine.submit_plan(**plan)
    await engine.approve_run(run_id, approved=True)
    await engine.submit_holdouts(
        run_id,
        {"test_t1.py": "assert True\n", "test_t2.py": "assert True\n"},
    )
    rt = _CodeReviewFixRuntime(engine, repo_path=tmp_path, run_id=run_id, on_exec=bad_impl)
    summary = await run_t3_sprint(
        engine,
        run_id,
        runtime=rt,
        repo_path=tmp_path,
        profile="feature",
        auto_approve=True,
        timeout_seconds=10,
        poll_interval=0.01,
    )
    assert summary["status"] == "completed", summary
    assert sorted(summary["merged_tasks"]) == ["T1", "T2"]
    # Exec ran only ONCE for T1 because Code Review stepped in and fixed it directly!
    t1_execs = [d for d in rt.dispatches if d["title"].startswith("[exec T1]")]
    assert len(t1_execs) == 1
    review_dispatches = [d for d in rt.dispatches if d["title"].startswith("[beyonder T1]")]
    assert review_dispatches
    assert "Exact permissions of each Machina agent" in review_dispatches[0]["prompt"]
    assert "verdict='fixed'" in review_dispatches[0]["prompt"]


@pytest.mark.asyncio
async def test_continuous_dag_dispatches_dependent_task_while_sibling_still_running(
    tmp_path: Path,
) -> None:
    """When T1 merges and unlocks T3 (depends_on=['T1']) while T2 is still running, T3 MUST start immediately."""
    import asyncio

    _init_repo(tmp_path)
    store = InMemoryStore()
    checkpointer = MemorySaver()
    class _T3DockerRunner(_TaskAwareDockerRunner):
        def run_command(self, **kwargs: Any) -> CheckResult:  # type: ignore[override]
            if kwargs.get("name") == "holdout" and Path(kwargs["worktree_path"]).name == "T3":
                wt = Path(kwargs["worktree_path"])
                ok = (wt / "extra.py").exists() and "return a * b" in (wt / "app.py").read_text(encoding="utf-8")
                return CheckResult(name="holdout", command=str(kwargs.get("command", "")), exit_code=0 if ok else 1, passed=ok, duration_ms=5)
            return super().run_command(**kwargs)

    engine = MachinaEngine(
        store, checkpointer=checkpointer, docker_runner=_T3DockerRunner()
    )  # type: ignore[arg-type]
    run_id = "run-continuous-dag"

    t2_release = asyncio.Event()
    t3_started = asyncio.Event()
    t3_started_while_t2_running = False
    t2_finished = False

    class _OverlapRuntime(ScriptedT3Runtime):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._tid_to_title: dict[str, str] = {}

        async def dispatch(self, *args: Any, **kwargs: Any) -> T3DispatchResult:
            res = await super().dispatch(*args, **kwargs)
            self._tid_to_title[res.thread_id] = str(kwargs.get("title") or "")
            return res

        async def wait(
            self,
            thread_id: str,
            *,
            timeout_seconds: float = 600.0,
            poll_interval: float = 0.05,
            abort_check: Any = None,
            reason: str = "aborted",
            previous_run_id: str = "",
        ) -> T3ThreadSnapshot:
            nonlocal t3_started_while_t2_running, t2_finished
            title = self._tid_to_title.get(thread_id, "")
            if title.startswith("[exec T3]"):
                if not t2_finished:
                    t3_started_while_t2_running = True
                t3_started.set()
                t2_release.set()
            elif title.startswith("[exec T2]"):
                # Stay in-flight until T3 has started (or timeout fails the test).
                await asyncio.wait_for(t2_release.wait(), timeout=25.0)
                t2_finished = True
            return await super().wait(
                thread_id,
                timeout_seconds=timeout_seconds,
                poll_interval=poll_interval,
                abort_check=abort_check,
                reason=reason,
                previous_run_id=previous_run_id,
            )

    def _impl(task_id: str, worktree: Path, _attempt: int) -> None:
        if task_id == "T1":
            (worktree / "app.py").write_text("def multiply(a, b):\n    return a * b\n", encoding="utf-8")
        elif task_id == "T2":
            (worktree / "util.py").write_text("def square(x):\n    return x * x\n", encoding="utf-8")
        elif task_id == "T3":
            (worktree / "extra.py").write_text("def cube(x):\n    return x * x * x\n", encoding="utf-8")

    from machina.models import TaskSpec

    plan = _plan_kwargs(tmp_path, run_id)
    plan["tasks"] = [
        *plan["tasks"],
        TaskSpec(
            id="T3",
            title="Add cube helper depending on T1",
            description="Implement cube(x) in extra.py",
            allowed_files=["extra.py"],
            depends_on=["T1"],
            max_retries=2,
        ),
    ]
    await engine.submit_plan(**plan)
    await engine.approve_run(run_id, approved=True)
    await engine.submit_holdouts(
        run_id,
        {
            "test_t1.py": "assert True\n",
            "test_t2.py": "assert True\n",
            "test_t3.py": "assert True\n",
        },
    )
    rt = _OverlapRuntime(engine, repo_path=tmp_path, run_id=run_id, on_exec=_impl)
    summary = await run_t3_sprint(
        engine,
        run_id,
        runtime=rt,
        repo_path=tmp_path,
        profile="feature",
        auto_approve=True,
        timeout_seconds=30,
        poll_interval=0.01,
        max_parallel=2,
    )
    assert summary["status"] == "completed", summary.get("error") or summary
    assert sorted(summary["merged_tasks"]) == ["T1", "T2", "T3"]
    assert t3_started.is_set()
    assert t3_started_while_t2_running is True


@pytest.mark.asyncio
async def test_plan_revision_reuses_warm_plan_thread_with_surgical_delta_prompt(
    tmp_path: Path,
) -> None:
    """Revising a plan at AWAITING_APPROVAL reuses the warm plan_thread_id with surgical delta rules."""
    _init_repo(tmp_path)
    store = InMemoryStore()
    checkpointer = MemorySaver()
    class _T3DockerRunner(_TaskAwareDockerRunner):
        def run_command(self, **kwargs: Any) -> CheckResult:  # type: ignore[override]
            if kwargs.get("name") == "holdout" and Path(kwargs["worktree_path"]).name == "T3":
                wt = Path(kwargs["worktree_path"])
                ok = (wt / "extra.py").exists() and "return a * b" in (wt / "app.py").read_text(encoding="utf-8")
                return CheckResult(name="holdout", command=str(kwargs.get("command", "")), exit_code=0 if ok else 1, passed=ok, duration_ms=5)
            return super().run_command(**kwargs)

    engine = MachinaEngine(
        store, checkpointer=checkpointer, docker_runner=_T3DockerRunner()
    )  # type: ignore[arg-type]
    run_id = "run-warm-revise"
    rt = ScriptedT3Runtime(engine, repo_path=tmp_path, run_id=run_id)

    paused = await run_t3_sprint(
        engine,
        run_id,
        runtime=rt,
        repo_path=tmp_path,
        profile="feature",
        intent="Add multiply and square helpers",
        auto_approve=False,
        timeout_seconds=10,
        poll_interval=0.01,
    )
    assert paused["interrupted"] is True
    plan_dispatches_1 = [d for d in rt.dispatches if d["title"].startswith("[plan:")]
    assert len(plan_dispatches_1) == 1
    saved_run = await store.get_run(run_id)
    assert saved_run is not None
    first_plan_tid = str((saved_run.baseline_metrics or {}).get("plan_thread_id") or "")
    assert first_plan_tid

    # Revise plan -> must reuse `first_plan_tid` and send surgical delta prompt
    revised = await resume_t3_sprint(
        engine,
        run_id,
        {"action": "revise", "feedback": "Also add keyboard shortcut"},
        runtime=rt,
    )
    assert revised["interrupted"] is True
    plan_dispatches_2 = [d for d in rt.dispatches if d["title"].startswith("[plan:")]
    assert len(plan_dispatches_2) == 2
    assert plan_dispatches_2[1]["existing_thread_id"] == first_plan_tid
    assert "SURGICAL DELTA RULES" in plan_dispatches_2[1]["prompt"]
    assert "Also add keyboard shortcut" in plan_dispatches_2[1]["prompt"]


@pytest.mark.asyncio
async def test_fast_mode_uses_beyonder_supreme_orchestrator_isolated_tester_and_auto_approve(
    tmp_path: Path,
) -> None:
    """Fast Mode splits via Beyonder, auto-approves without human gate, and runs isolated Tester ∥ Exec."""
    _init_repo(tmp_path)
    store = InMemoryStore()
    checkpointer = MemorySaver()
    engine = MachinaEngine(
        store, checkpointer=checkpointer, docker_runner=_TaskAwareDockerRunner()
    )  # type: ignore[arg-type]
    run_id = "run-beyonder-fast"

    class _FastSplitRuntime(ScriptedT3Runtime):
        async def dispatch(self, *args: Any, **kwargs: Any) -> T3DispatchResult:
            title = str(kwargs.get("title") or "")
            if "[beyonder:fast-split]" in title:
                # Simulate Beyonder fast-split submitting the lightweight plan
                kwargs = {**kwargs, "title": title}
                res = await super().dispatch(*args, **kwargs)
                await self.engine.submit_plan(**_plan_kwargs(self.repo_path, self.run_id))
                return res
            return await super().dispatch(*args, **kwargs)

    rt = _FastSplitRuntime(engine, repo_path=tmp_path, run_id=run_id)
    summary = await run_t3_sprint(
        engine,
        run_id,
        runtime=rt,
        repo_path=tmp_path,
        profile="feature",
        intent="Add multiply and square helpers",
        fast_mode=True,
        timeout_seconds=10,
        poll_interval=0.01,
    )
    assert summary["status"] == "completed"
    assert summary.get("interrupted") is False
    assert sorted(summary["merged_tasks"]) == ["T1", "T2"]
    split_calls = [d for d in rt.dispatches if d["title"].startswith("[beyonder:fast-split]")]
    assert len(split_calls) == 1
    assert "Beyonder" in split_calls[0]["prompt"]
    assert "ZERO test leakage" in split_calls[0]["prompt"]
    tester_calls = [d for d in rt.dispatches if d["title"].startswith("[tester]")]
    assert len(tester_calls) == 1


# ---------------------------------------------------------------------------
# Ask mode prompt & title builder tests (AC-1, AC-2)
# ---------------------------------------------------------------------------


def test_build_ask_title_formats_truncates_and_preserves_unicode() -> None:
    from machina.workers.t3_prompts import build_ask_title

    assert build_ask_title("  how does\n  the DAG work? ") == "Ask: how does"
    assert build_ask_title("\n\n   foo   \t  bar\nbaz") == "Ask: foo bar"
    assert build_ask_title("Why does 🚀 fail?") == "Ask: Why does 🚀 fail?"

    long_title = build_ask_title("a" * 100)
    assert long_title.startswith("Ask: ")
    assert long_title.endswith("...")
    assert len(long_title) <= 45

    exact_45 = build_ask_title("a" * 40)
    assert len(exact_45) == 45
    assert not exact_45.endswith("...")

    over_45 = build_ask_title("a" * 41)
    assert over_45.endswith("...")
    assert len(over_45) <= 45


def test_build_ask_title_rejects_blank_question() -> None:
    from machina.workers.t3_prompts import build_ask_title

    for bad in ("", "   ", "   \n\t  "):
        with pytest.raises(ValueError, match="question must not be empty"):
            build_ask_title(bad)


def test_build_ask_prompt_contains_repo_question_and_read_only_rules() -> None:
    from machina.workers.t3_prompts import build_ask_prompt

    question = "line 1\nline 2 — why 🚀?"
    prompt = build_ask_prompt(repo_path=" D:\\Machina ", question=f"  {question}  ")

    assert "ASK MODE" in prompt
    assert "D:\\Machina" in prompt
    assert question in prompt
    low = prompt.lower()
    assert "edit" in low and "create" in low and "delete" in low and "rename" in low
    assert "fix" in low
    assert "mutating" in low
    assert "commit" in low
    assert "branch" in low
    assert "pull request" in low
    assert "plan" in low and "submit" in low and "exec" in low
    assert "read-only" in low
    assert "conversation" in low


def test_build_ask_prompt_rejects_blank_inputs() -> None:
    from machina.workers.t3_prompts import build_ask_prompt

    for bad_repo in ("", "  ", "\n\t"):
        with pytest.raises(ValueError, match="repo_path must not be empty"):
            build_ask_prompt(repo_path=bad_repo, question="hi")

    for bad_q in ("", "  \n ", "\t"):
        with pytest.raises(ValueError, match="question must not be empty"):
            build_ask_prompt(repo_path="D:\\Machina", question=bad_q)


def test_build_tester_prompt_instructs_parallel_subagents_for_multi_task_runs() -> None:
    from machina.workers.t3_prompts import build_tester_prompt

    multi = build_tester_prompt(
        run_id="run-m1",
        repo_path="D:\\Machina",
        holdouts_dir="D:\\Machina\\.machina\\runs\\run-m1\\holdouts",
        tasks=[
            {"id": "T1", "title": "Task 1", "allowed_files": ["a.py"], "depends_on": []},
            {"id": "T2", "title": "Task 2", "allowed_files": ["b.py"], "depends_on": []},
        ],
    )
    assert "PARALLEL SUBAGENTS" in multi
    assert "Holdouts T1" in multi

    single = build_tester_prompt(
        run_id="run-s1",
        repo_path="D:\\Machina",
        holdouts_dir="D:\\Machina\\.machina\\runs\\run-s1\\holdouts",
        tasks=[{"id": "T1", "title": "Task 1", "allowed_files": ["a.py"], "depends_on": []}],
    )
    assert "PARALLEL SUBAGENTS" not in single


@pytest.mark.asyncio
async def test_sprint_reuses_saved_plan_tester_exec_and_beyonder_thread_slots(
    tmp_path: Path,
) -> None:
    """Configured t3_*_thread_id slots are reused across Plan, Tester, sequential Exec, and Beyonder."""
    from machina.config import DefaultsConfig, GateCommands, MachinaConfig, save_config

    _init_repo(tmp_path)
    save_config(
        tmp_path,
        MachinaConfig(
            gates=GateCommands(test="pytest", holdout="pytest /holdouts"),
            defaults=DefaultsConfig(
                t3_plan_thread_id="saved-plan-1",
                t3_tester_thread_id="saved-tester-1",
                t3_exec_thread_id="saved-exec-1",
                t3_review_thread_id="saved-beyonder-1",
            ),
        ),
    )
    store = InMemoryStore()
    checkpointer = MemorySaver()
    run_id = "run-slot-reuse"

    class _FailOnceDocker(DockerRunner):
        def __init__(self) -> None:
            super().__init__(DockerConfig())
            self.t1_test_calls = 0

        def run_command(self, *, name: str, command: str, worktree_path: Path, **kwargs: Any) -> CheckResult:  # type: ignore[override]
            if name == "test" and "T1" in str(worktree_path):
                self.t1_test_calls += 1
                if self.t1_test_calls == 1:
                    return CheckResult(
                        name=name,
                        command=command,
                        exit_code=1,
                        passed=False,
                        stdout="FAILED test_app.py::test_mul",
                        duration_ms=5,
                    )
            return CheckResult(name=name, command=command, exit_code=0, passed=True, duration_ms=5)

    engine = MachinaEngine(store, checkpointer=checkpointer, docker_runner=_FailOnceDocker())  # type: ignore[arg-type]

    class _SlotRuntime(ScriptedT3Runtime):
        async def wait(self, thread_id: str, **kwargs: Any) -> T3ThreadSnapshot:
            snap = await super().wait(thread_id, **kwargs)
            if thread_id == "saved-beyonder-1":
                return T3ThreadSnapshot(
                    thread_id=thread_id,
                    status="completed",
                    raw={
                        "messages": [
                            {"role": "assistant", "text": '{"verdict": "code", "hint": "Fix multiply"}'}
                        ]
                    },
                )
            return snap

    rt = _SlotRuntime(engine, repo_path=tmp_path, run_id=run_id)
    summary = await run_t3_sprint(
        engine,
        run_id,
        runtime=rt,
        repo_path=tmp_path,
        profile="feature",
        intent="Add multiply and square helpers",
        auto_approve=True,
        timeout_seconds=15,
        poll_interval=0.01,
        max_parallel=1,
    )
    assert summary["status"] == "completed", summary

    plan_d = [d for d in rt.dispatches if "[plan" in d["title"]]
    tester_d = [d for d in rt.dispatches if "[tester" in d["title"]]
    exec_d = [d for d in rt.dispatches if "[exec" in d["title"]]
    beyonder_d = [d for d in rt.dispatches if "[beyonder" in d["title"]]

    assert plan_d and all(d["existing_thread_id"] == "saved-plan-1" for d in plan_d)
    assert tester_d and all(d["existing_thread_id"] == "saved-tester-1" for d in tester_d)
    assert exec_d and all(d["existing_thread_id"] == "saved-exec-1" for d in exec_d)
    assert beyonder_d and all(d["existing_thread_id"] == "saved-beyonder-1" for d in beyonder_d)






