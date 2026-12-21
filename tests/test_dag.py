"""Tests for Task DAG validation and wave scheduling."""

import pytest

from machina.gates.dag import (
    DAGValidationError,
    compute_waves,
    find_parallel_file_overlaps,
    get_ready_tasks,
    is_dag_complete,
    validate_dag,
)
from machina.models import TaskRecord, TaskSpec, TaskStatus


def test_validate_dag_and_waves() -> None:
    tasks = [
        TaskSpec(id="T1", title="Schema"),
        TaskSpec(id="T2", title="API", depends_on=["T1"]),
        TaskSpec(id="T3", title="CLI", depends_on=["T1"]),
        TaskSpec(id="T4", title="E2E", depends_on=["T2", "T3"]),
    ]
    assert validate_dag(tasks) == ["T1", "T2", "T3", "T4"]
    assert compute_waves(tasks) == [["T1"], ["T2", "T3"], ["T4"]]


def test_validate_dag_detects_cycle() -> None:
    tasks = [
        TaskSpec(id="T1", title="A", depends_on=["T2"]),
        TaskSpec(id="T2", title="B", depends_on=["T1"]),
    ]
    with pytest.raises(DAGValidationError, match="Cycle detected"):
        validate_dag(tasks)


def test_validate_dag_detects_self_dependency() -> None:
    tasks = [TaskSpec(id="T1", title="Self", depends_on=["T1"])]
    with pytest.raises(DAGValidationError, match="depend on itself"):
        validate_dag(tasks)


def test_validate_dag_detects_missing_dependency() -> None:
    tasks = [TaskSpec(id="T1", title="A", depends_on=["T99"])]
    with pytest.raises(DAGValidationError, match="unknown task"):
        validate_dag(tasks)


def test_validate_dag_detects_duplicate_ids() -> None:
    tasks = [
        TaskSpec(id="T1", title="A"),
        TaskSpec(id="T1", title="B"),
    ]
    with pytest.raises(DAGValidationError, match="Duplicate task id"):
        validate_dag(tasks)


def test_get_ready_tasks_and_completion() -> None:
    records = [
        TaskRecord(run_id="r1", id="T1", title="Root", status=TaskStatus.MERGED),
        TaskRecord(run_id="r1", id="T2", title="Mid A", depends_on=["T1"], status=TaskStatus.PENDING),
        TaskRecord(run_id="r1", id="T3", title="Mid B", depends_on=["T1"], status=TaskStatus.IN_PROGRESS),
        TaskRecord(run_id="r1", id="T4", title="Leaf", depends_on=["T2", "T3"], status=TaskStatus.PENDING),
    ]
    ready = get_ready_tasks(records)
    assert [t.id for t in ready] == ["T2"]
    assert not is_dag_complete(records)

    for rec in records:
        rec.status = TaskStatus.MERGED
    assert is_dag_complete(records)


def test_find_parallel_file_overlaps() -> None:
    overlapping = [
        TaskSpec(id="T1", title="Edit TUI A", allowed_files=["src/machina/tui.py"]),
        TaskSpec(id="T2", title="Edit TUI B", allowed_files=["src/machina/tui.py"]),
    ]
    assert find_parallel_file_overlaps(overlapping) == [("T1", "T2", ["src/machina/tui.py"])]

    serialized = [
        TaskSpec(id="T1", title="Edit TUI A", allowed_files=["src/machina/tui.py"]),
        TaskSpec(id="T2", title="Edit TUI B", depends_on=["T1"], allowed_files=["src/machina/tui.py"]),
    ]
    assert find_parallel_file_overlaps(serialized) == []
