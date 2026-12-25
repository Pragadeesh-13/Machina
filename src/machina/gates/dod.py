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

_TASK_TOKEN_RE = re.compile(r"(?<![a-z0-9])(t\d+)(?![a-z0-9])", re.IGNORECASE)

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


def _strip_rel_prefix(rel: str) -> str:
    clean = str(rel).replace("\\", "/").strip()
    while clean.startswith("./"):
        clean = clean[2:]
    return clean.lstrip("/")


def _is_test_file(rel_posix: str) -> bool:
    name = Path(rel_posix).name.lower()
    return name.startswith("test_") or name.endswith(_TEST_FILE_SUFFIXES)


def _select_scoped_holdout_files(
    h_dir: Path,
    allowed_task_ids: set[str],
    baseline_metrics: dict[str, Any] | None = None,
) -> list[Path] | None:
    """Return the subset of holdout files for `allowed_task_ids`, or None to mount all of `h_dir`.

    When a multi-task run has per-task holdout files (recorded in `holdouts_by_task`
    or named with task IDs like `test_t1_*.py` / `test_t2_*.py`), running every task's
    holdouts against a single isolated task worktree fails collection on imports for
    sibling tasks that haven't been merged yet. Returning `None` preserves legacy
    full-directory mounting when holdouts are not split by task.
    """
    all_files = sorted(
        p
        for p in h_dir.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts
    )
    if not all_files or not allowed_task_ids:
        return None

    allowed_lower = {tid.strip().lower() for tid in allowed_task_ids if str(tid).strip()}
    by_task = (baseline_metrics or {}).get("holdouts_by_task")
    mapped_allowed: set[str] = set()
    mapped_other: set[str] = set()
    if isinstance(by_task, dict):
        for tid, rels in by_task.items():
            if not isinstance(rels, list):
                continue
            target_set = mapped_allowed if str(tid).strip().lower() in allowed_lower else mapped_other
            for rel in rels:
                clean = _strip_rel_prefix(rel)
                if clean:
                    target_set.add(clean)

    matched_tests: list[Path] = []
    other_task_tests: list[Path] = []
    support_files: list[Path] = []

    for path in all_files:
        rel = path.relative_to(h_dir).as_posix()
        if rel in mapped_allowed:
            matched_tests.append(path)
            continue
        if rel in mapped_other:
            other_task_tests.append(path)
            continue
        if not _is_test_file(rel):
            support_files.append(path)
            continue
        tokens = {m.group(1).lower() for m in _TASK_TOKEN_RE.finditer(rel)}
        if tokens & allowed_lower:
            matched_tests.append(path)
        elif tokens:
            other_task_tests.append(path)
        else:
            support_files.append(path)

    if other_task_tests:
        return support_files + matched_tests
    return None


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

    scoped_dir: Path | None = None
    effective_h_dir: Path | None = h_dir if has_holdouts else None
    if has_holdouts:
        scope_ids = (
            set(holdout_task_ids)
            if holdout_task_ids is not None
            else ({task.id} if gate_type == GateType.DOD else set())
        )
        selected = _select_scoped_holdout_files(h_dir, scope_ids, baseline_metrics)
        if selected is not None:
            if not any(_is_test_file(p.relative_to(h_dir).as_posix()) for p in selected) and not selected:
                has_holdouts = False
                effective_h_dir = None
            else:
                scoped_dir = h_dir.parent / f".holdouts_scope_{task.id}_{uuid.uuid4().hex[:8]}"
                scoped_dir.mkdir(parents=True, exist_ok=True)
                for src in selected:
                    dest = scoped_dir / src.relative_to(h_dir)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dest)
                effective_h_dir = scoped_dir

    checks: list[CheckResult] = []
    ordered_steps: list[tuple[str, str | None, Path | None]] = [
        ("lint", config.gates.lint, None),
        ("typecheck", config.gates.typecheck, None),
        ("test", config.gates.test, None),
        (
            "holdout",
            config.gates.holdout if has_holdouts else None,
            effective_h_dir if has_holdouts else None,
        ),
    ]

    try:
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
                        else f"Optimization target missed: current ({current:.4f}) >= baseline ({baseline:.4f})"
                    ),
                    duration_ms=bench_res.duration_ms,
                    timed_out=bench_res.timed_out,
                )
            checks.append(bench_res)
            if on_check is not None:
                on_check("done", "benchmark", bench_res)
    finally:
        if scoped_dir is not None:
            shutil.rmtree(scoped_dir, ignore_errors=True)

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
