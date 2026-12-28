"""Automated Definition of Done (DoD) exit gate and warn-only scope guard."""

from __future__ import annotations

import re
import shutil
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
from machina.utils import normalize_rel_path

_TASK_TOKEN_RE = re.compile(r"(?<![a-z0-9])(t\d+)(?![a-z0-9])", re.IGNORECASE)
_OnCheckFn = Callable[[str, str, CheckResult | None], None]

_TEST_FILE_SUFFIXES = (
    "_test.py",
    ".test.ts",
    ".test.tsx",
    ".test.js",
    ".test.jsx",
    ".spec.ts",
    ".spec.tsx",
    ".spec.js",
    ".spec.jsx",
    "_test.go",
    "_test.rs",
)


def _is_test_file(rel_posix: str) -> bool:
    name = Path(rel_posix).name.lower()
    return name.startswith("test_") or name.endswith(_TEST_FILE_SUFFIXES)


def _collect_mapped_holdouts(
    baseline_metrics: dict[str, Any] | None,
    allowed_lower: set[str],
) -> tuple[set[str], set[str]]:
    mapped_allowed: set[str] = set()
    mapped_other: set[str] = set()
    by_task = (baseline_metrics or {}).get("holdouts_by_task")
    if not isinstance(by_task, dict):
        return mapped_allowed, mapped_other
    for tid, rels in by_task.items():
        if not isinstance(rels, list):
            continue
        target_set = mapped_allowed if str(tid).strip().lower() in allowed_lower else mapped_other
        for rel in rels:
            clean = normalize_rel_path(rel)
            if clean:
                target_set.add(clean)
    return mapped_allowed, mapped_other


def _classify_holdout_file(
    rel: str,
    mapped_allowed: set[str],
    mapped_other: set[str],
    allowed_lower: set[str],
) -> str:
    if rel in mapped_allowed:
        return "matched"
    if rel in mapped_other:
        return "other"
    if not _is_test_file(rel):
        return "support"
    tokens = {m.group(1).lower() for m in _TASK_TOKEN_RE.finditer(rel)}
    if tokens & allowed_lower:
        return "matched"
    return "other" if tokens else "support"


def _select_scoped_holdout_files(
    h_dir: Path,
    allowed_task_ids: set[str],
    baseline_metrics: dict[str, Any] | None = None,
) -> list[Path] | None:
    """Return the subset of holdout files for `allowed_task_ids`, or None to mount all of `h_dir`."""
    all_files = sorted(
        p for p in h_dir.rglob("*") if p.is_file() and "__pycache__" not in p.parts
    )
    if not all_files or not allowed_task_ids:
        return None

    allowed_lower = {tid.strip().lower() for tid in allowed_task_ids if str(tid).strip()}
    mapped_allowed, mapped_other = _collect_mapped_holdouts(baseline_metrics, allowed_lower)

    buckets: dict[str, list[Path]] = {"matched": [], "other": [], "support": []}
    for path in all_files:
        rel = path.relative_to(h_dir).as_posix()
        kind = _classify_holdout_file(rel, mapped_allowed, mapped_other, allowed_lower)
        buckets[kind].append(path)

    return (buckets["support"] + buckets["matched"]) if buckets["other"] else None


def _prepare_holdout_mount(
    h_dir: Path,
    task_id: str,
    gate_type: GateType,
    holdout_task_ids: set[str] | None,
    baseline_metrics: dict[str, Any] | None,
) -> tuple[bool, Path | None, Path | None]:
    """Resolve `(has_holdouts, effective_h_dir, temp_scoped_dir)` for DoD execution."""
    has_holdouts = h_dir.exists() and any(p.is_file() for p in h_dir.rglob("*"))
    if not has_holdouts:
        return False, None, None

    scope_ids = (
        set(holdout_task_ids)
        if holdout_task_ids is not None
        else ({task_id} if gate_type == GateType.DOD else set())
    )
    selected = _select_scoped_holdout_files(h_dir, scope_ids, baseline_metrics)
    if selected is None:
        return True, h_dir, None
    if not selected:
        return False, None, None

    scoped_dir = h_dir.parent / f".holdouts_scope_{task_id}_{uuid.uuid4().hex[:8]}"
    scoped_dir.mkdir(parents=True, exist_ok=True)
    for src in selected:
        dest = scoped_dir / src.relative_to(h_dir)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
    return True, scoped_dir, scoped_dir


def _run_ordered_dod_steps(
    runner: DockerRunner,
    ordered_steps: list[tuple[str, str | None, Path | None]],
    *,
    worktree_path: Path,
    setup_commands: list[str],
    on_check: _OnCheckFn | None,
) -> list[CheckResult]:
    checks: list[CheckResult] = []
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
            setup_commands=setup_commands,
        )
        checks.append(res)
        if on_check is not None:
            on_check("done", name, res)
        if not res.passed:
            break
    return checks


def _run_optimize_benchmark(
    runner: DockerRunner,
    config: MachinaConfig,
    *,
    worktree_path: Path,
    effective_h_dir: Path | None,
    has_holdouts: bool,
    baseline_metrics: dict[str, Any] | None,
    on_check: _OnCheckFn | None,
) -> CheckResult:
    if on_check is not None:
        on_check("start", "benchmark", None)
    bench_res = runner.run_command(
        name="benchmark",
        command=config.gates.benchmark or "",
        worktree_path=worktree_path,
        holdouts_path=effective_h_dir if has_holdouts else None,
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
                else (
                    f"Optimization target missed: current ({current:.4f}) >= "
                    f"baseline ({baseline:.4f})"
                )
            ),
            duration_ms=bench_res.duration_ms,
            timed_out=bench_res.timed_out,
        )
    if on_check is not None:
        on_check("done", "benchmark", bench_res)
    return bench_res


def _build_ordered_dod_steps(
    config: MachinaConfig,
    has_holdouts: bool,
    effective_h_dir: Path | None,
) -> list[tuple[str, str | None, Path | None]]:
    return [
        ("lint", config.gates.lint, None),
        ("typecheck", config.gates.typecheck, None),
        ("test", config.gates.test, None),
        (
            "holdout",
            config.gates.holdout if has_holdouts else None,
            effective_h_dir if has_holdouts else None,
        ),
    ]


def _build_dod_record(
    *,
    run_id: str,
    task_id: str,
    gate_type: GateType,
    checks: list[CheckResult],
    scope_warnings: list[str],
    config: MachinaConfig,
    start: float,
) -> GateRunRecord:
    passed = bool(checks) and all(c.passed for c in checks)
    return GateRunRecord(
        id=f"gate-{uuid.uuid4().hex[:10]}",
        run_id=run_id,
        task_id=task_id if gate_type == GateType.DOD else None,
        gate_type=gate_type,
        passed=passed,
        checks=checks,
        scope_warnings=scope_warnings,
        sanitized_trace=""
        if passed
        else sanitize_trace(checks, holdouts_mount=config.docker.holdouts_mount),
        duration_ms=int((time.monotonic() - start) * 1000),
    )


def _run_dod_suite(
    *,
    runner: DockerRunner,
    config: MachinaConfig,
    profile: RunProfile,
    worktree_path: Path,
    has_holdouts: bool,
    effective_h_dir: Path | None,
    baseline_metrics: dict[str, Any] | None,
    on_check: _OnCheckFn | None,
) -> list[CheckResult]:
    ordered_steps = _build_ordered_dod_steps(config, has_holdouts, effective_h_dir)
    checks = _run_ordered_dod_steps(
        runner,
        ordered_steps,
        worktree_path=worktree_path,
        setup_commands=config.gates.setup,
        on_check=on_check,
    )
    should_bench = (
        all(c.passed for c in checks)
        and profile == RunProfile.OPTIMIZE
        and bool(config.gates.benchmark)
    )
    if should_bench:
        checks.append(
            _run_optimize_benchmark(
                runner,
                config,
                worktree_path=worktree_path,
                effective_h_dir=effective_h_dir,
                has_holdouts=has_holdouts,
                baseline_metrics=baseline_metrics,
                on_check=on_check,
            )
        )
    return checks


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
    holdout_task_ids: set[str] | None = None,
    docker_runner: DockerRunner | None = None,
    worktree_manager: WorktreeManager | None = None, on_check: _OnCheckFn | None = None,
) -> GateRunRecord:
    """Execute the deterministic Docker-only DoD gate for a task worktree."""
    start = time.monotonic()
    repo_path = repo_path.resolve()
    wm = worktree_manager or WorktreeManager(repo_path)
    runner = docker_runner or DockerRunner(config.docker)

    scope_warnings = (
        wm.check_scope_warnings(worktree_path, base_ref, task.allowed_files)
        if gate_type == GateType.DOD and task.allowed_files
        else []
    )
    h_dir = holdouts_dir(repo_path, run_id)
    has_holdouts, effective_h_dir, scoped_dir = _prepare_holdout_mount(
        h_dir, task.id, gate_type, holdout_task_ids, baseline_metrics
    )
    try:
        checks = _run_dod_suite(
            runner=runner,
            config=config,
            profile=profile,
            worktree_path=worktree_path,
            has_holdouts=has_holdouts,
            effective_h_dir=effective_h_dir,
            baseline_metrics=baseline_metrics,
            on_check=on_check,
        )
    finally:
        if scoped_dir is not None:
            shutil.rmtree(scoped_dir, ignore_errors=True)

    return _build_dod_record(
        run_id=run_id,
        task_id=task.id,
        gate_type=gate_type,
        checks=checks,
        scope_warnings=scope_warnings,
        config=config,
        start=start,
    )
