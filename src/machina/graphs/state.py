"""TypedDict state schemas for Parent `run_graph` and Child `task_graph`."""

from __future__ import annotations

from typing import Any, TypedDict


class RunGraphState(TypedDict, total=False):
    run_id: str
    repo_path: str
    profile: str
    base_commit: str
    integration_branch: str
    dor_passed: bool
    dor_gate_id: str
    dor_trace: str
    approved: bool
    ready_task_ids: list[str]
    all_merged: bool
    report_path: str
    pr_url: str | None
    status: str


class TaskGraphState(TypedDict, total=False):
    run_id: str
    task_id: str
    repo_path: str
    profile: str
    integration_branch: str
    branch_name: str
    worktree_path: str
    mode: str  # "interactive" | "autonomous"
    attempts: int
    max_retries: int
    dod_passed: bool
    last_gate_id: str
    sanitized_trace: str
    scope_warnings: list[str]
    escalation_action: str
    released: bool
    status: str
    extra: dict[str, Any]
