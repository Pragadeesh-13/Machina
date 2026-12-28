"""Task DAG validation (Kahn's algorithm) and ready-wave scheduling."""

from __future__ import annotations

import fnmatch
from collections import defaultdict
from collections.abc import Sequence

from machina.models import TaskRecord, TaskSpec, TaskStatus
from machina.utils import normalize_rel_path


class DAGValidationError(ValueError):
    """Raised when a Task DAG has cycles, duplicate IDs, or missing dependencies."""


def _build_dag_graph(
    tasks: Sequence[TaskSpec],
) -> tuple[dict[str, int], dict[str, list[str]]]:
    seen: set[str] = set()
    for task in tasks:
        if task.id in seen:
            raise DAGValidationError(f"Duplicate task id in DAG: {task.id!r}")
        seen.add(task.id)

    in_degree: dict[str, int] = {t.id: 0 for t in tasks}
    dependents: dict[str, list[str]] = defaultdict(list)
    for task in tasks:
        for dep in task.depends_on:
            if dep == task.id:
                raise DAGValidationError(f"Task {task.id!r} cannot depend on itself.")
            if dep not in seen:
                raise DAGValidationError(
                    f"Task {task.id!r} depends on unknown task {dep!r}."
                )
            dependents[dep].append(task.id)
            in_degree[task.id] += 1
    return in_degree, dependents


def validate_dag(tasks: Sequence[TaskSpec]) -> list[str]:
    """Validate task DAG acyclicity and return a deterministic topological order.

    Uses Kahn's algorithm with lexicographical tie-breaking on task IDs.
    """
    if not tasks:
        raise DAGValidationError("Task DAG cannot be empty.")

    in_degree, dependents = _build_dag_graph(tasks)
    ready = sorted(tid for tid, deg in in_degree.items() if deg == 0)
    order: list[str] = []

    while ready:
        current = ready.pop(0)
        order.append(current)
        for nxt in dependents[current]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                ready.append(nxt)
                ready.sort()

    if len(order) != len(tasks):
        cyclic = sorted(tid for tid, deg in in_degree.items() if deg > 0)
        raise DAGValidationError(
            f"Cycle detected in task DAG involving tasks: {', '.join(cyclic)}"
        )

    return order


def compute_waves(tasks: Sequence[TaskSpec]) -> list[list[str]]:
    """Group tasks into parallel topological execution waves."""
    validate_dag(tasks)
    remaining: dict[str, set[str]] = {t.id: set(t.depends_on) for t in tasks}
    waves: list[list[str]] = []

    while remaining:
        wave = sorted(tid for tid, deps in remaining.items() if not deps)
        if not wave:
            raise DAGValidationError("Unable to compute waves due to cycle.")
        waves.append(wave)
        wave_set = set(wave)
        for tid in wave:
            del remaining[tid]
        for deps in remaining.values():
            deps.difference_update(wave_set)

    return waves


def get_ready_tasks(tasks: Sequence[TaskRecord]) -> list[TaskRecord]:
    """Return PENDING tasks whose upstream dependencies are all MERGED."""
    status_by_id = {t.id: t.status for t in tasks}
    ready = [
        task
        for task in tasks
        if task.status == TaskStatus.PENDING
        and all(status_by_id.get(dep) == TaskStatus.MERGED for dep in task.depends_on)
    ]
    return sorted(ready, key=lambda t: t.id)


def is_dag_complete(tasks: Sequence[TaskRecord]) -> bool:
    """Return True when every task in the DAG has reached MERGED."""
    return bool(tasks) and all(t.status == TaskStatus.MERGED for t in tasks)


def _patterns_overlap(a: str, b: str) -> bool:
    na = normalize_rel_path(a)
    nb = normalize_rel_path(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if na.endswith("/") and nb.startswith(na):
        return True
    if nb.endswith("/") and na.startswith(nb):
        return True
    return fnmatch.fnmatch(na, nb) or fnmatch.fnmatch(nb, na)


def _compute_ancestors_map(tasks: Sequence[TaskSpec]) -> dict[str, set[str]]:
    by_id = {t.id: t for t in tasks}
    ancestors: dict[str, set[str]] = {}

    def _walk(tid: str, visiting: set[str] | None = None) -> set[str]:
        if tid in ancestors:
            return ancestors[tid]
        seen = set() if visiting is None else visiting
        if tid in seen:
            return set()
        next_seen = seen | {tid}
        res: set[str] = set()
        task = by_id.get(tid)
        if task is not None:
            for dep in task.depends_on:
                res.add(dep)
                res.update(_walk(dep, next_seen))
        if visiting is None:
            ancestors[tid] = res
        return res

    for task in tasks:
        _walk(task.id)
    return ancestors


def _overlapping_patterns(files_a: Sequence[str], files_b: Sequence[str]) -> list[str]:
    matched: list[str] = []
    for p1 in files_a:
        for p2 in files_b:
            if not _patterns_overlap(p1, p2):
                continue
            label = p1 if p1 == p2 else f"{p1} <-> {p2}"
            if label not in matched:
                matched.append(label)
    return matched


def find_parallel_file_overlaps(
    tasks: Sequence[TaskSpec],
) -> list[tuple[str, str, list[str]]]:
    """Find pairs of parallelizable tasks whose `allowed_files` overlap.

    Two tasks are parallelizable when neither is a transitive dependency of the other.
    Returns `(task_a_id, task_b_id, overlapping_patterns)` sorted deterministically.
    """
    ancestors = _compute_ancestors_map(tasks)
    ordered = sorted(tasks, key=lambda t: t.id)
    overlaps: list[tuple[str, str, list[str]]] = []
    for i, t1 in enumerate(ordered):
        if not t1.allowed_files:
            continue
        anc1 = ancestors.get(t1.id, set())
        for t2 in ordered[i + 1 :]:
            if not t2.allowed_files:
                continue
            if t1.id in ancestors.get(t2.id, set()) or t2.id in anc1:
                continue
            matched = _overlapping_patterns(t1.allowed_files, t2.allowed_files)
            if matched:
                overlaps.append((t1.id, t2.id, matched))
    return overlaps
