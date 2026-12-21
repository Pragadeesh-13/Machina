"""Task DAG validation (Kahn's algorithm) and ready-wave scheduling."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence

from machina.models import TaskRecord, TaskSpec, TaskStatus


class DAGValidationError(ValueError):
    """Raised when a Task DAG has cycles, duplicate IDs, or missing dependencies."""


def validate_dag(tasks: Sequence[TaskSpec]) -> list[str]:
    """Validate task DAG acyclicity and return a deterministic topological order.

    Uses Kahn's algorithm with lexicographical tie-breaking on task IDs.
    """
    if not tasks:
        raise DAGValidationError("Task DAG cannot be empty.")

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
    ready: list[TaskRecord] = []
    for task in tasks:
        if task.status != TaskStatus.PENDING:
            continue
        if all(status_by_id.get(dep) == TaskStatus.MERGED for dep in task.depends_on):
            ready.append(task)
    return sorted(ready, key=lambda t: t.id)


def is_dag_complete(tasks: Sequence[TaskRecord]) -> bool:
    """Return True when every task in the DAG has reached MERGED."""
    return bool(tasks) and all(t.status == TaskStatus.MERGED for t in tasks)
