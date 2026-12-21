"""Automated Definition of Ready (DoR) entry gate."""

from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path
from typing import Any

from machina.config import MachinaConfig, holdouts_dir
from machina.gates.dag import DAGValidationError, find_parallel_file_overlaps, validate_dag
from machina.models import (
    CheckResult,
    GateRunRecord,
    GateType,
    RunProfile,
    TaskSpec,
)
from machina.sandbox.docker_runner import DockerRunner, sanitize_trace
from machina.sandbox.worktree import WorktreeManager

_METRIC_RE = re.compile(
    r"(?:MACHINA_METRIC|METRIC)\s*[:=]\s*([-+]?\d+(?:\.\d+)?)",
    re.IGNORECASE,
)


def parse_benchmark_metric(output: str, fallback_duration_ms: int) -> float:
    """Extract a numeric benchmark metric from command output, or fall back to duration_ms."""
    stripped = output.strip()
    if stripped.startswith("{"):
        try:
            payload = json.loads(stripped)
            if isinstance(payload, dict) and "metric" in payload:
                return float(payload["metric"])
        except (json.JSONDecodeError, TypeError, ValueError):
            pass

    match = _METRIC_RE.search(output)
    if match:
        return float(match.group(1))
    return float(fallback_duration_ms)


def evaluate_dor(
    *,
    run_id: str,
    repo_path: Path,
    profile: RunProfile,
    base_commit: str,
    tasks: list[TaskSpec],
    config: MachinaConfig,
    docker_runner: DockerRunner | None = None,
    worktree_manager: WorktreeManager | None = None,
) -> tuple[GateRunRecord, dict[str, Any]]:
    """Run all automated Definition of Ready (DoR) checks.

    1. Validate Task DAG acyclicity & references.
    2. Verify holdouts directory exists when holdout command is configured.
    3. Spin up a clean read-only/ephemeral worktree at `base_commit` and run
       profile-specific Docker baseline checks:
       - feature: clean baseline unit tests on `base_commit`
       - bugfix: red-first check (holdout repro test MUST fail on `base_commit`)
       - optimize: capture baseline benchmark metric on `base_commit`
    """
    start = time.monotonic()
    checks: list[CheckResult] = []
    baseline_metrics: dict[str, Any] = {}
    repo_path = repo_path.resolve()

    # 1. DAG validation
    try:
        order = validate_dag(tasks)
        checks.append(
            CheckResult(
                name="dag_validation",
                command="validate_dag",
                exit_code=0,
                passed=True,
                stdout=f"Valid DAG ({len(order)} tasks): {', '.join(order)}",
            )
        )
    except DAGValidationError as exc:
        checks.append(
            CheckResult(
                name="dag_validation",
                command="validate_dag",
                exit_code=1,
                passed=False,
                stderr=str(exc),
            )
        )
        duration_ms = int((time.monotonic() - start) * 1000)
        return (
            GateRunRecord(
                id=f"gate-{uuid.uuid4().hex[:10]}",
                run_id=run_id,
                task_id=None,
                gate_type=GateType.DOR,
                passed=False,
                checks=checks,
                sanitized_trace=sanitize_trace(checks, holdouts_mount=config.docker.holdouts_mount),
                duration_ms=duration_ms,
            ),
            baseline_metrics,
        )

    # 1b. Parallel task file-overlap check (prevents intra-run merge conflicts)
    overlaps = find_parallel_file_overlaps(tasks)
    if overlaps:
        details = "; ".join(
            f"{a} & {b} overlap on {', '.join(files)}" for a, b, files in overlaps
        )
        checks.append(
            CheckResult(
                name="parallel_file_overlap",
                command="find_parallel_file_overlaps",
                exit_code=1,
                passed=False,
                stderr=(
                    f"Parallel tasks have overlapping allowed_files ({details}). "
                    "Add a depends_on edge between overlapping tasks to prevent merge conflicts."
                ),
            )
        )
    else:
        checks.append(
            CheckResult(
                name="parallel_file_overlap",
                command="find_parallel_file_overlaps",
                exit_code=0,
                passed=True,
                stdout="No overlapping allowed_files between parallel tasks.",
            )
        )

    # 2. Holdouts presence check
    h_dir = holdouts_dir(repo_path, run_id)
    has_holdouts = h_dir.exists() and any(p.is_file() for p in h_dir.rglob("*"))
    if config.gates.holdout and not has_holdouts:
        checks.append(
            CheckResult(
                name="holdouts_present",
                command=f"ls {h_dir}",
                exit_code=1,
                passed=False,
                stderr=f"No holdout test files found in {h_dir}.",
            )
        )
    else:
        checks.append(
            CheckResult(
                name="holdouts_present",
                command=f"ls {h_dir}",
                exit_code=0,
                passed=True,
                stdout="Holdout tests present." if has_holdouts else "No holdout command configured.",
            )
        )

    # 3. Docker baseline checks on an isolated ephemeral worktree at base_commit
    wm = worktree_manager or WorktreeManager(repo_path)
    runner = docker_runner or DockerRunner(config.docker)

    wt_branch, wt_path = wm.create_worktree(run_id, "_dor_baseline", base_commit)
    try:
        if config.gates.test:
            res = runner.run_command(
                name="baseline_test",
                command=config.gates.test,
                worktree_path=wt_path,
                setup_commands=config.gates.setup,
            )
            checks.append(res)

        if profile == RunProfile.BUGFIX and config.gates.holdout and has_holdouts:
            # Red-first gate: repro holdout MUST fail (non-zero exit) on base_commit.
            raw_repro = runner.run_command(
                name="bugfix_red_first",
                command=config.gates.holdout,
                worktree_path=wt_path,
                holdouts_path=h_dir,
                setup_commands=config.gates.setup,
            )
            repro_failed_as_expected = raw_repro.exit_code != 0 and not raw_repro.timed_out
            checks.append(
                CheckResult(
                    name="bugfix_red_first",
                    command=raw_repro.command,
                    exit_code=0 if repro_failed_as_expected else 1,
                    passed=repro_failed_as_expected,
                    stdout=raw_repro.stdout,
                    stderr=(
                        ""
                        if repro_failed_as_expected
                        else "Bugfix red-first gate failed: repro holdout test passed on base commit!"
                    ),
                    duration_ms=raw_repro.duration_ms,
                    timed_out=raw_repro.timed_out,
                )
            )

        if profile == RunProfile.OPTIMIZE and config.gates.benchmark:
            bench_res = runner.run_command(
                name="optimize_baseline",
                command=config.gates.benchmark,
                worktree_path=wt_path,
                holdouts_path=h_dir if has_holdouts else None,
                setup_commands=config.gates.setup,
            )
            checks.append(bench_res)
            if bench_res.passed:
                metric = parse_benchmark_metric(
                    f"{bench_res.stdout}\n{bench_res.stderr}",
                    bench_res.duration_ms,
                )
                baseline_metrics["baseline_metric"] = metric
                baseline_metrics["baseline_duration_ms"] = bench_res.duration_ms
    finally:
        wm.remove_worktree(wt_path, branch_name=wt_branch, delete_branch=True)

    passed = all(c.passed for c in checks)
    duration_ms = int((time.monotonic() - start) * 1000)
    gate = GateRunRecord(
        id=f"gate-{uuid.uuid4().hex[:10]}",
        run_id=run_id,
        task_id=None,
        gate_type=GateType.DOR,
        passed=passed,
        checks=checks,
        sanitized_trace=""
        if passed
        else sanitize_trace(checks, holdouts_mount=config.docker.holdouts_mount),
        duration_ms=duration_ms,
    )
    return gate, baseline_metrics
