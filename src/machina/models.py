"""Core domain models for Machina."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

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


TERMINAL_RUN_STATUSES = frozenset({RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.ABORTED})
PLANNING_RUN_STATUSES = frozenset({RunStatus.PLANNING, RunStatus.DOR_PENDING})
PRE_EXECUTION_RUN_STATUSES = frozenset(
    {RunStatus.PLANNING, RunStatus.DOR_PENDING, RunStatus.AWAITING_APPROVAL}
)
EXECUTING_RUN_STATUSES = frozenset({RunStatus.RUNNING, RunStatus.INTEGRATING})
ACTIVE_RUN_STATUSES = PRE_EXECUTION_RUN_STATUSES | EXECUTING_RUN_STATUSES
BEYONDER_WORKER_ROLES = frozenset({"code_review", "slop_reviewer", "beyonder"})

ROUND_RESET_METRIC_KEYS: tuple[str, ...] = (
    "user_approved",
    "orchestrator_tester_done",
    "orchestrator_tester_ok",
    "orchestrator_workers",
    "orchestrator_state",
    "orchestrator_status",
    "orchestrator_status_seq",
    "worker_status_seq",
    "holdouts_status",
    "holdouts_ready_tasks",
    "holdouts_by_task",
    "holdout_files",
    "holdouts_workers",
    "planning_workers",
    "plan_pipeline",
    "planned_tasks",
    "fast_workers",
    "fast_status",
    "demo_recording",
    "demo_status",
    "pr_creating",
    "pr_status",
    "status_message",
    "plan_status",
)


def reset_round_metrics(metrics: dict[str, Any]) -> None:
    """Clear per-round transient keys from `baseline_metrics` before starting a new round."""
    for key in ROUND_RESET_METRIC_KEYS:
        metrics.pop(key, None)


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
    max_retries: int = 0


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

    @property
    def is_aborted(self) -> bool:
        return self.status == RunStatus.ABORTED or bool(
            (self.baseline_metrics or {}).get("aborted_by_user")
        )

    @property
    def is_terminal(self) -> bool:
        return self.is_aborted or self.status in TERMINAL_RUN_STATUSES

    @property
    def is_ongoing(self) -> bool:
        return not self.is_terminal and self.status in ACTIVE_RUN_STATUSES

    @property
    def is_planning(self) -> bool:
        return self.status in PLANNING_RUN_STATUSES

    @property
    def is_pre_execution(self) -> bool:
        return self.status in PRE_EXECUTION_RUN_STATUSES

    @property
    def is_executing(self) -> bool:
        return self.status in EXECUTING_RUN_STATUSES

    @property
    def iteration(self) -> int:
        return max(1, int((self.baseline_metrics or {}).get("iteration") or 1))

    @property
    def mode_policy(self) -> RunModePolicy:
        return get_run_mode_policy(self)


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


@dataclass(frozen=True)
class RunModePolicy:
    """Single source of truth for Normal vs Fast Mode orchestration and UI flags."""

    is_fast: bool
    lead_agent: Literal["planner", "beyonder"]
    lead_worker_key: str
    lead_orchestrator_state: str
    require_approval: bool
    show_agile_tabs: bool
    emit_plan_ready_msg: bool
    allow_live_plan_steer: bool
    max_slop_passes: int
    task_assign_verb: str
    plan_doc_files: tuple[str, ...]


NORMAL_MODE_POLICY = RunModePolicy(
    is_fast=False,
    lead_agent="planner",
    lead_worker_key="planner",
    lead_orchestrator_state="planning",
    require_approval=True,
    show_agile_tabs=True,
    emit_plan_ready_msg=True,
    allow_live_plan_steer=True,
    max_slop_passes=2,
    task_assign_verb="Drafted task",
    plan_doc_files=("contract.md", "stories.yaml", "tasks.yaml"),
)

FAST_MODE_POLICY = RunModePolicy(
    is_fast=True,
    lead_agent="beyonder",
    lead_worker_key="beyonder",
    lead_orchestrator_state="beyonder_split",
    require_approval=False,
    show_agile_tabs=False,
    emit_plan_ready_msg=False,
    allow_live_plan_steer=False,
    max_slop_passes=1,
    task_assign_verb="Assigned",
    plan_doc_files=("intent.md", "tasks.yaml"),
)


def get_run_mode_policy(
    run: RunRecord | None = None,
    *,
    fast_mode: bool = False,
) -> RunModePolicy:
    """Resolve the canonical `RunModePolicy` for a run (single parent check)."""
    if fast_mode:
        return FAST_MODE_POLICY
    if run is not None:
        metrics = run.baseline_metrics or {}
        if (
            str(metrics.get("mode") or "").strip().lower() == "fast"
            or run.integration_branch == "fast"
        ):
            return FAST_MODE_POLICY
    return NORMAL_MODE_POLICY
