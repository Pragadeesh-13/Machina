"""Core domain models for Machina."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class RunProfile(StrEnum):
    FEATURE = "feature"
    BUGFIX = "bugfix"
    OPTIMIZE = "optimize"


class RunStatus(StrEnum):
    PLANNING = "planning"
    DOR_PENDING = "dor_pending"
    DOR_FAILED = "dor_failed"
    AWAITING_APPROVAL = "awaiting_approval"
    RUNNING = "running"
    INTEGRATING = "integrating"
    COMPLETED = "completed"
    FAILED = "failed"
    ABORTED = "aborted"


class TaskStatus(StrEnum):
    PENDING = "pending"
    READY = "ready"
    IN_PROGRESS = "in_progress"
    VERIFIED = "verified"
    MERGED = "merged"
    ESCALATED = "escalated"
    FAILED = "failed"


class GateType(StrEnum):
    DOR = "dor"
    DOD = "dod"
    INTEGRATION = "integration"


class AcceptanceCriterion(BaseModel):
    id: str
    given: str
    when: str
    then: str


class Story(BaseModel):
    id: str
    run_id: str
    title: str
    story_text: str
    acceptance_criteria: list[AcceptanceCriterion] = Field(default_factory=list)


class TaskSpec(BaseModel):
    """Input definition for a task in the DAG."""

    id: str
    title: str
    description: str = ""
    depends_on: list[str] = Field(default_factory=list)
    allowed_files: list[str] = Field(default_factory=list)
    max_retries: int = 3


class TaskRecord(TaskSpec):
    """Persisted task state in PostgreSQL."""

    run_id: str
    branch_name: str | None = None
    worktree_path: str | None = None
    status: TaskStatus = TaskStatus.PENDING
    attempts: int = 0
    claimed_by: str | None = None
    model_name: str | None = None
    platform: str | None = None
    status_message: str = ""
    started_at: datetime | None = None
    updated_at: datetime | None = None


class RunRecord(BaseModel):
    """Persisted run state in PostgreSQL."""

    id: str
    title: str = ""
    repo_path: str
    profile: RunProfile = RunProfile.FEATURE
    base_commit: str
    integration_branch: str
    status: RunStatus = RunStatus.PLANNING
    baseline_metrics: dict[str, Any] = Field(default_factory=dict)
    pr_url: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class CheckResult(BaseModel):
    """Result of a single command check executed inside Docker."""

    name: str
    command: str
    exit_code: int
    passed: bool
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0
    timed_out: bool = False


class GateRunRecord(BaseModel):
    """Persisted result of a DoR, DoD, or integration gate run."""

    id: str
    run_id: str
    task_id: str | None = None
    gate_type: GateType
    passed: bool
    checks: list[CheckResult] = Field(default_factory=list)
    scope_warnings: list[str] = Field(default_factory=list)
    sanitized_trace: str = ""
    duration_ms: int = 0
    created_at: datetime | None = None


class EventRecord(BaseModel):
    """Append-only audit log event."""

    id: int | None = None
    run_id: str
    task_id: str | None = None
    event_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime | None = None
