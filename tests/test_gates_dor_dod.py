"""Tests for DoR (feature, bugfix red-first, optimize baseline) and DoD gates."""

from __future__ import annotations

import subprocess
from pathlib import Path

from machina.config import DockerConfig, GateCommands, MachinaConfig, holdouts_dir
from machina.gates.dod import evaluate_dod
from machina.gates.dor import evaluate_dor, parse_benchmark_metric
from machina.models import CheckResult, RunProfile, TaskRecord, TaskSpec
from machina.sandbox.docker_runner import DockerRunner


class FakeDockerRunner(DockerRunner):
    """Deterministic in-memory DockerRunner stub for unit tests."""

    def __init__(self, responses: dict[str, CheckResult]) -> None:
        super().__init__(DockerConfig())
        self.responses = responses
        self.calls: list[tuple[str, str, Path | None]] = []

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
        self.calls.append((name, command, holdouts_path))
        if name in self.responses:
            return self.responses[name]
        return CheckResult(name=name, command=command, exit_code=0, passed=True, duration_ms=10)


def _init_repo(repo_path: Path) -> str:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@machina.local"], cwd=repo_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_path, check=True)
    (repo_path / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_path, check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_path, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_parse_benchmark_metric() -> None:
    assert parse_benchmark_metric("MACHINA_METRIC=42.5", 100) == 42.5
    assert parse_benchmark_metric('{"metric": 12.25}', 100) == 12.25
    assert parse_benchmark_metric("no metric here", 250) == 250.0


def test_dor_bugfix_red_first_passes_when_repro_fails_on_base(tmp_path: Path) -> None:
    base = _init_repo(tmp_path)
    h_dir = holdouts_dir(tmp_path, "run-bug")
    h_dir.mkdir(parents=True)
    (h_dir / "test_repro.py").write_text("def test_bug(): assert False\n", encoding="utf-8")

    cfg = MachinaConfig(gates=GateCommands(test="pytest", holdout="pytest /holdouts"))
    fake = FakeDockerRunner(
        {
            "baseline_test": CheckResult(name="baseline_test", command="pytest", exit_code=0, passed=True),
            "bugfix_red_first": CheckResult(
                name="bugfix_red_first",
                command="pytest /holdouts",
                exit_code=1,
                passed=False,
                stdout="AssertionError",
            ),
        }
    )

    gate, _ = evaluate_dor(
        run_id="run-bug",
        repo_path=tmp_path,
        profile=RunProfile.BUGFIX,
        base_commit=base,
        tasks=[TaskSpec(id="T1", title="Fix add", allowed_files=["calc.py"])],
        config=cfg,
        docker_runner=fake,
    )
    assert gate.passed is True


def test_dor_and_dod_optimize_profile_delta(tmp_path: Path) -> None:
    base = _init_repo(tmp_path)
    h_dir = holdouts_dir(tmp_path, "run-opt")
    h_dir.mkdir(parents=True)
    (h_dir / "test_opt.py").write_text("def test_ok(): assert True\n", encoding="utf-8")

    cfg = MachinaConfig(
        gates=GateCommands(
            test="pytest",
            holdout="pytest /holdouts",
            benchmark="python bench.py",
        )
    )
    dor_runner = FakeDockerRunner(
        {
            "optimize_baseline": CheckResult(
                name="optimize_baseline",
                command="python bench.py",
                exit_code=0,
                passed=True,
                stdout="MACHINA_METRIC=100.0",
                duration_ms=100,
            )
        }
    )
    dor_gate, metrics = evaluate_dor(
        run_id="run-opt",
        repo_path=tmp_path,
        profile=RunProfile.OPTIMIZE,
        base_commit=base,
        tasks=[TaskSpec(id="T1", title="Speed up", allowed_files=["calc.py"])],
        config=cfg,
        docker_runner=dor_runner,
    )
    assert dor_gate.passed is True
    assert metrics["baseline_metric"] == 100.0

    # DoD passes when benchmark improves (< 100.0)
    dod_runner_fast = FakeDockerRunner(
        {
            "benchmark": CheckResult(
                name="benchmark",
                command="python bench.py",
                exit_code=0,
                passed=True,
                stdout="MACHINA_METRIC=45.0",
                duration_ms=45,
            )
        }
    )
    task = TaskRecord(run_id="run-opt", id="T1", title="Speed up", allowed_files=["calc.py"])
    dod_fast = evaluate_dod(
        run_id="run-opt",
        repo_path=tmp_path,
        profile=RunProfile.OPTIMIZE,
        base_ref=base,
        task=task,
        worktree_path=tmp_path,
        config=cfg,
        baseline_metrics=metrics,
        docker_runner=dod_runner_fast,
    )
    assert dod_fast.passed is True

    # DoD fails when benchmark regresses (>= 100.0)
    dod_runner_slow = FakeDockerRunner(
        {
            "benchmark": CheckResult(
                name="benchmark",
                command="python bench.py",
                exit_code=0,
                passed=True,
                stdout="MACHINA_METRIC=120.0",
                duration_ms=120,
            )
        }
    )
    dod_slow = evaluate_dod(
        run_id="run-opt",
        repo_path=tmp_path,
        profile=RunProfile.OPTIMIZE,
        base_ref=base,
        task=task,
        worktree_path=tmp_path,
        config=cfg,
        baseline_metrics=metrics,
        docker_runner=dod_runner_slow,
    )
    assert dod_slow.passed is False
    assert "Optimization target missed" in dod_slow.sanitized_trace


def test_dor_on_check_callbacks(tmp_path: Path) -> None:
    base = _init_repo(tmp_path)
    h_dir = holdouts_dir(tmp_path, "run-cb-dor")
    h_dir.mkdir(parents=True)
    (h_dir / "test_repro.py").write_text("def test_bug(): assert False\n", encoding="utf-8")

    cfg = MachinaConfig(
        gates=GateCommands(test="pytest", holdout="pytest /holdouts", benchmark="python bench.py")
    )
    fake = FakeDockerRunner(
        {
            "baseline_test": CheckResult(name="baseline_test", command="pytest", exit_code=0, passed=True),
            "bugfix_red_first": CheckResult(
                name="bugfix_red_first", command="pytest /holdouts", exit_code=1, passed=False
            ),
            "optimize_baseline": CheckResult(
                name="optimize_baseline",
                command="python bench.py",
                exit_code=0,
                passed=True,
                stdout="MACHINA_METRIC=50.0",
            ),
        }
    )

    events: list[tuple[str, str, bool | None]] = []

    def _on_check(phase: str, name: str, result: CheckResult | None) -> None:
        events.append((phase, name, None if result is None else result.passed))

    evaluate_dor(
        run_id="run-cb-dor",
        repo_path=tmp_path,
        profile=RunProfile.BUGFIX,
        base_commit=base,
        tasks=[TaskSpec(id="T1", title="Fix add", allowed_files=["calc.py"])],
        config=cfg,
        docker_runner=fake,
        on_check=_on_check,
    )
    assert events == [
        ("start", "dag_validation", None),
        ("done", "dag_validation", True),
        ("start", "parallel_file_overlap", None),
        ("done", "parallel_file_overlap", True),
        ("start", "holdouts_present", None),
        ("done", "holdouts_present", True),
        ("start", "baseline_test", None),
        ("done", "baseline_test", True),
        ("start", "bugfix_red_first", None),
        ("done", "bugfix_red_first", True),
    ]

    opt_events: list[tuple[str, str, bool | None]] = []

    evaluate_dor(
        run_id="run-cb-dor",
        repo_path=tmp_path,
        profile=RunProfile.OPTIMIZE,
        base_commit=base,
        tasks=[TaskSpec(id="T1", title="Opt add", allowed_files=["calc.py"])],
        config=cfg,
        docker_runner=fake,
        on_check=lambda p, n, r: opt_events.append((p, n, None if r is None else r.passed)),
    )
    assert ("start", "baseline_benchmark", None) in opt_events
    assert ("done", "baseline_benchmark", True) in opt_events


def test_dod_on_check_callbacks(tmp_path: Path) -> None:
    base = _init_repo(tmp_path)
    h_dir = holdouts_dir(tmp_path, "run-cb-dod")
    h_dir.mkdir(parents=True)
    (h_dir / "test_h.py").write_text("def test_ok(): assert True\n", encoding="utf-8")

    cfg = MachinaConfig(
        gates=GateCommands(
            lint="ruff check",
            typecheck="mypy",
            test="pytest",
            holdout="pytest /holdouts",
            benchmark="python bench.py",
        )
    )
    fake = FakeDockerRunner(
        {
            "benchmark": CheckResult(
                name="benchmark",
                command="python bench.py",
                exit_code=0,
                passed=True,
                stdout="MACHINA_METRIC=25.0",
                duration_ms=25,
            )
        }
    )
    task = TaskRecord(run_id="run-cb-dod", id="T1", title="Opt", allowed_files=["calc.py"])
    events: list[tuple[str, str, bool | None]] = []

    evaluate_dod(
        run_id="run-cb-dod",
        repo_path=tmp_path,
        profile=RunProfile.OPTIMIZE,
        base_ref=base,
        task=task,
        worktree_path=tmp_path,
        config=cfg,
        baseline_metrics={"baseline_metric": 100.0},
        docker_runner=fake,
        on_check=lambda p, n, r: events.append((p, n, None if r is None else r.passed)),
    )
    assert events == [
        ("start", "lint", None),
        ("done", "lint", True),
        ("start", "typecheck", None),
        ("done", "typecheck", True),
        ("start", "test", None),
        ("done", "test", True),
        ("start", "holdout", None),
        ("done", "holdout", True),
        ("start", "benchmark", None),
        ("done", "benchmark", True),
    ]
