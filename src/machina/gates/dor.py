"""Automated Definition of Ready (DoR) entry gate."""

from __future__ import annotations

import json
import re
import time
import uuid
from collections.abc import Callable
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
    r"(?:MACHINA_METRIC|METRIC)\s*[:=]\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)",
    re.IGNORECASE,
)

_INFRA_ERROR_EXIT_CODES = frozenset({124, 125, 126, 127, 137})
_PYTEST_NON_FAILURE_EXIT_CODES = frozenset({2, 3, 4, 5})
_OnCheckFn = Callable[[str, str, CheckResult | None], None]


def _extract_json_metric(candidate: str) -> float | None:
    try:
        payload = json.loads(candidate)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    if isinstance(payload, dict) and "metric" in payload:
        try:
            return float(payload["metric"])
        except (TypeError, ValueError):
            return None
    return None


def parse_benchmark_metric(output: str, fallback_duration_ms: int) -> float:
    """Extract a numeric benchmark metric from command output, or fall back to duration_ms."""
    stripped = output.strip()
    if stripped.startswith("{"):
        direct = _extract_json_metric(stripped)
        if direct is not None:
            return direct

    for line in stripped.splitlines():
        cand = line.strip()
        if cand.startswith("{") and cand.endswith("}"):
            found = _extract_json_metric(cand)
            if found is not None:
                return found

    match = _METRIC_RE.search(output)
    if match:
        return float(match.group(1))
    return float(fallback_duration_ms)


def _emit_check(
    on_check: _OnCheckFn | None,
    phase: str,
    name: str,
    result: CheckResult | None = None,
) -> None:
    if on_check is not None:
        on_check(phase, name, result)


def _make_check(
    name: str,
    command: str,
    *,
    passed: bool,
    stdout: str = "",
    stderr: str = "",
    exit_code: int | None = None,
) -> CheckResult:
    return CheckResult(
        name=name,
        command=command,
        exit_code=(0 if passed else 1) if exit_code is None else exit_code,
        passed=passed,
        stdout=stdout,
        stderr=stderr,
    )


def _check_dag_validation(tasks: list[TaskSpec], on_check: _OnCheckFn | None) -> CheckResult:
    _emit_check(on_check, "start", "dag_validation")
    try:
        order = validate_dag(tasks)
        result = _make_check(
            "dag_validation",
            "validate_dag",
            passed=True,
            stdout=f"Valid DAG ({len(order)} tasks): {', '.join(order)}",
        )
    except DAGValidationError as exc:
        result = _make_check("dag_validation", "validate_dag", passed=False, stderr=str(exc))
    _emit_check(on_check, "done", "dag_validation", result)
    return result


def _check_parallel_overlaps(tasks: list[TaskSpec], on_check: _OnCheckFn | None) -> CheckResult:
    _emit_check(on_check, "start", "parallel_file_overlap")
    overlaps = find_parallel_file_overlaps(tasks)
    if overlaps:
        details = "; ".join(
            f"{a} & {b} overlap on {', '.join(files)}" for a, b, files in overlaps
        )
        stdout = ""
        stderr = (
            f"Parallel tasks have overlapping allowed_files ({details}). "
            "Add a depends_on edge between overlapping tasks to prevent merge conflicts."
        )
    else:
        stdout = "No overlapping allowed_files between parallel tasks."
        stderr = ""
    result = _make_check(
        "parallel_file_overlap",
        "find_parallel_file_overlaps",
        passed=not overlaps,
        stdout=stdout,
        stderr=stderr,
    )
    _emit_check(on_check, "done", "parallel_file_overlap", result)
    return result


def _check_holdouts_present(
    h_dir: Path, config: MachinaConfig, on_check: _OnCheckFn | None
) -> tuple[CheckResult, bool]:
    _emit_check(on_check, "start", "holdouts_present")
    has_holdouts = h_dir.exists() and any(p.is_file() for p in h_dir.rglob("*"))
    cmd = f"ls {h_dir}"
    if config.gates.holdout and not has_holdouts:
        result = _make_check(
            "holdouts_present",
            cmd,
            passed=False,
            stderr=f"No holdout test files found in {h_dir}.",
        )
    else:
        msg = "Holdout tests present." if has_holdouts else "No holdout command configured."
        result = _make_check("holdouts_present", cmd, passed=True, stdout=msg)
    _emit_check(on_check, "done", "holdouts_present", result)
    return result, has_holdouts


def _evaluate_bugfix_repro(
    runner: DockerRunner,
    config: MachinaConfig,
    wt_path: Path,
    h_dir: Path,
    on_check: _OnCheckFn | None,
) -> CheckResult:
    _emit_check(on_check, "start", "bugfix_red_first")
    raw_repro = runner.run_command(
        name="bugfix_red_first",
        command=config.gates.holdout or "",
        worktree_path=wt_path,
        holdouts_path=h_dir,
        setup_commands=config.gates.setup,
    )
    is_pytest_cmd = "pytest" in (config.gates.holdout or "").lower()
    infra_or_usage_error = (
        raw_repro.timed_out
        or raw_repro.exit_code in _INFRA_ERROR_EXIT_CODES
        or (is_pytest_cmd and raw_repro.exit_code in _PYTEST_NON_FAILURE_EXIT_CODES)
    )
    repro_failed_as_expected = raw_repro.exit_code != 0 and not infra_or_usage_error
    if repro_failed_as_expected:
        repro_stderr = ""
    elif raw_repro.timed_out:
        repro_stderr = "Bugfix red-first gate failed: repro holdout test timed out on base commit."
    elif infra_or_usage_error:
        repro_stderr = (
            f"Bugfix red-first gate failed: repro command errored with exit code "
            f"{raw_repro.exit_code} instead of a clean test failure.\n"
            f"{raw_repro.stderr}"
        ).strip()
    else:
        repro_stderr = "Bugfix red-first gate failed: repro holdout test passed on base commit!"

    repro_res = CheckResult(
        name="bugfix_red_first",
        command=raw_repro.command,
        exit_code=0 if repro_failed_as_expected else 1,
        passed=repro_failed_as_expected,
        stdout=raw_repro.stdout,
        stderr=repro_stderr,
        duration_ms=raw_repro.duration_ms,
        timed_out=raw_repro.timed_out,
    )
    _emit_check(on_check, "done", "bugfix_red_first", repro_res)
    return repro_res


def _evaluate_optimize_baseline(
    runner: DockerRunner,
    config: MachinaConfig,
    wt_path: Path,
    h_dir: Path,
    has_holdouts: bool,
    on_check: _OnCheckFn | None,
) -> tuple[CheckResult, dict[str, Any]]:
    _emit_check(on_check, "start", "baseline_benchmark")
    bench_res = runner.run_command(
        name="optimize_baseline",
        command=config.gates.benchmark or "",
        worktree_path=wt_path,
        holdouts_path=h_dir if has_holdouts else None,
        setup_commands=config.gates.setup,
    )
    _emit_check(on_check, "done", "baseline_benchmark", bench_res)
    metrics: dict[str, Any] = {}
    if bench_res.passed:
        metric = parse_benchmark_metric(
            f"{bench_res.stdout}\n{bench_res.stderr}",
            bench_res.duration_ms,
        )
        metrics["baseline_metric"] = metric
        metrics["baseline_duration_ms"] = bench_res.duration_ms
    return bench_res, metrics


def _build_dor_record(
    run_id: str,
    checks: list[CheckResult],
    start: float,
    config: MachinaConfig,
    *,
    passed: bool,
) -> GateRunRecord:
    trace = "" if passed else sanitize_trace(checks, holdouts_mount=config.docker.holdouts_mount)
    elapsed_ms = int((time.monotonic() - start) * 1000)
    return GateRunRecord(
        id=f"gate-{uuid.uuid4().hex[:10]}",
        run_id=run_id,
        task_id=None,
        gate_type=GateType.DOR,
        passed=passed,
        checks=checks,
        sanitized_trace=trace,
        duration_ms=elapsed_ms,
    )


def _run_worktree_baseline_checks(
    *,
    run_id: str,
    profile: RunProfile,
    base_commit: str,
    config: MachinaConfig,
    h_dir: Path,
    has_holdouts: bool,
    wm: WorktreeManager,
    runner: DockerRunner,
    on_check: _OnCheckFn | None,
) -> tuple[list[CheckResult], dict[str, Any]]:
    checks: list[CheckResult] = []
    baseline_metrics: dict[str, Any] = {}
    wt_branch, wt_path = wm.create_worktree(run_id, "_dor_baseline", base_commit)
    try:
        if config.gates.test:
            _emit_check(on_check, "start", "baseline_test")
            res = runner.run_command(
                name="baseline_test",
                command=config.gates.test,
                worktree_path=wt_path,
                setup_commands=config.gates.setup,
            )
            checks.append(res)
            _emit_check(on_check, "done", "baseline_test", res)

        if profile == RunProfile.BUGFIX and config.gates.holdout and has_holdouts:
            checks.append(_evaluate_bugfix_repro(runner, config, wt_path, h_dir, on_check))

        if profile == RunProfile.OPTIMIZE and config.gates.benchmark:
            bench_res, opt_metrics = _evaluate_optimize_baseline(
                runner, config, wt_path, h_dir, has_holdouts, on_check
            )
            checks.append(bench_res)
            baseline_metrics.update(opt_metrics)
    finally:
        wm.remove_worktree(wt_path, branch_name=wt_branch, delete_branch=True)
    return checks, baseline_metrics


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
    on_check: _OnCheckFn | None = None,
) -> tuple[GateRunRecord, dict[str, Any]]:
    """Run all automated Definition of Ready (DoR) checks."""
    start = time.monotonic()
    repo_path = repo_path.resolve()

    dag_res = _check_dag_validation(tasks, on_check)
    checks: list[CheckResult] = [dag_res]
    if not dag_res.passed:
        return _build_dor_record(run_id, checks, start, config, passed=False), {}

    checks.append(_check_parallel_overlaps(tasks, on_check))
    h_dir = holdouts_dir(repo_path, run_id)
    holdouts_res, has_holdouts = _check_holdouts_present(h_dir, config, on_check)
    checks.append(holdouts_res)

    wt_checks, baseline_metrics = _run_worktree_baseline_checks(
        run_id=run_id,
        profile=profile,
        base_commit=base_commit,
        config=config,
        h_dir=h_dir,
        has_holdouts=has_holdouts,
        wm=worktree_manager or WorktreeManager(repo_path),
        runner=docker_runner or DockerRunner(config.docker),
        on_check=on_check,
    )
    checks.extend(wt_checks)
    passed = all(c.passed for c in checks)
    return _build_dor_record(run_id, checks, start, config, passed=passed), baseline_metrics
