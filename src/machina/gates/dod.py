"""Automated Definition of Done (DoD) exit gate and warn-only scope guard."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from machina.config import MachinaConfig, holdouts_dir
from machina.gates.dor import parse_benchmark_metric
from machina.models import (
    CheckResult,
    GateRunRecord,
    GateType,
    RunProfile,
    TaskRecord,
)
from machina.sandbox.docker_runner import DockerRunner, sanitize_trace
from machina.sandbox.worktree import WorktreeManager


def evaluate_dod(
    *,
    run_id: str,
    repo_path: Path,
    profile: RunProfile,
    base_ref: str,
    task: TaskRecord,
    worktree_path: Path,
    config: MachinaConfig,
    baseline_metrics: dict[str, Any] | None = None,
    gate_type: GateType = GateType.DOD,
    docker_runner: DockerRunner | None = None,
    worktree_manager: WorktreeManager | None = None,
    on_check: Callable[[str, str, CheckResult | None], None] | None = None,
) -> GateRunRecord:
    """Execute the deterministic Docker-only DoD gate for a task worktree.

    - Computes warn-only scope warnings against `task.allowed_files`.
    - Runs lint, typecheck, existing unit tests, hidden holdouts (:ro), and
      (for `optimize` profile) benchmark improvement check inside Docker.
    """
    start = time.monotonic()
    repo_path = repo_path.resolve()
    wm = worktree_manager or WorktreeManager(repo_path)
    runner = docker_runner or DockerRunner(config.docker)

    # Warn-only scope guard (per-task DoD only; never blocks a green build)
    scope_warnings = (
        wm.check_scope_warnings(worktree_path, base_ref, task.allowed_files)
        if gate_type == GateType.DOD and task.allowed_files
        else []
    )

    h_dir = holdouts_dir(repo_path, run_id)
    has_holdouts = h_dir.exists() and any(p.is_file() for p in h_dir.rglob("*"))

    checks: list[CheckResult] = []
    ordered_steps: list[tuple[str, str | None, Path | None]] = [
        ("lint", config.gates.lint, None),
        ("typecheck", config.gates.typecheck, None),
        ("test", config.gates.test, None),
        ("holdout", config.gates.holdout if has_holdouts else None, h_dir if has_holdouts else None),
    ]

    for name, command, h_path in ordered_steps:
        if not command:
            continue
        if on_check is not None:
            on_check("start", name, None)
        res = runner.run_command(
            name=name,
            command=command,
            worktree_path=worktree_path,
            holdouts_path=h_path,
            setup_commands=config.gates.setup,
        )
        checks.append(res)
        if on_check is not None:
            on_check("done", name, res)
        if not res.passed:
            break

    # Optimize profile: benchmark must pass and beat baseline metric (lower is better)
    if (
        all(c.passed for c in checks)
        and profile == RunProfile.OPTIMIZE
        and config.gates.benchmark
    ):
        if on_check is not None:
            on_check("start", "benchmark", None)
        bench_res = runner.run_command(
            name="benchmark",
            command=config.gates.benchmark,
            worktree_path=worktree_path,
            holdouts_path=h_dir if has_holdouts else None,
            setup_commands=config.gates.setup,
        )
        if bench_res.passed and baseline_metrics and "baseline_metric" in baseline_metrics:
            baseline = float(baseline_metrics["baseline_metric"])
            current = parse_benchmark_metric(
                f"{bench_res.stdout}\n{bench_res.stderr}",
                bench_res.duration_ms,
            )
            improved = current < baseline
            bench_res = CheckResult(
                name="benchmark",
                command=bench_res.command,
                exit_code=0 if improved else 1,
                passed=improved,
                stdout=f"baseline={baseline:.4f}, current={current:.4f}\n{bench_res.stdout}".strip(),
                stderr=(
                    bench_res.stderr
                    if improved
                    else f"Optimization target missed: current ({current:.4f}) >= baseline ({baseline:.4f})"
                ),
                duration_ms=bench_res.duration_ms,
                timed_out=bench_res.timed_out,
            )
        checks.append(bench_res)
        if on_check is not None:
            on_check("done", "benchmark", bench_res)

    passed = bool(checks) and all(c.passed for c in checks)
    duration_ms = int((time.monotonic() - start) * 1000)

    return GateRunRecord(
        id=f"gate-{uuid.uuid4().hex[:10]}",
        run_id=run_id,
        task_id=task.id if gate_type == GateType.DOD else None,
        gate_type=gate_type,
        passed=passed,
        checks=checks,
        scope_warnings=scope_warnings,
        sanitized_trace=""
        if passed
        else sanitize_trace(checks, holdouts_mount=config.docker.holdouts_mount),
        duration_ms=duration_ms,
    )
