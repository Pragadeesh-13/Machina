"""High-level Machina control-plane service shared by CLI, FastMCP, and Web UI."""

from __future__ import annotations

import asyncio
import re
import shutil
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from machina.config import holdouts_dir, load_config, run_dir
from machina.db.store import MachinaStore
from machina.gates.dag import DAGValidationError, is_dag_complete, validate_dag
from machina.gates.dod import evaluate_dod
from machina.gates.dor import evaluate_dor
from machina.graphs.run_graph import build_run_graph, run_thread_id
from machina.graphs.task_graph import ImplementerFn, build_task_graph, task_thread_id
from machina.models import (
    GateType,
    RunProfile,
    RunRecord,
    RunStatus,
    Story,
    TaskRecord,
    TaskSpec,
    TaskStatus,
    get_run_mode_policy,
)
from machina.sandbox.docker_runner import DockerRunner
from machina.sandbox.worktree import WorktreeManager
from machina.utils import mutate_store_metrics

_FAST_ORCHESTRATOR_LABELS = frozenset({
    "lead",
    "lead agent",
    "plan lead",
    "planner lead",
    "main",
    "root",
    "coordinator",
    "planner",
    "exec",
    "executor",
    "exec agent",
    "executor agent",
    "tester",
    "testing",
    "test",
    "tests",
    "qa",
    "holdout",
    "holdouts",
    "holdout agent",
    "holdouts agent",
    "orchestrator",
    "orchestrator agent",
})

_FAST_COMPLETION_STATUS_MAP = {
    "completed": RunStatus.COMPLETED,
    "done": RunStatus.COMPLETED,
    "failed": RunStatus.FAILED,
    "aborted": RunStatus.ABORTED,
}

_GATE_FAILURE_LABELS = {
    "lint": "Lint check failed",
    "typecheck": "Typecheck failed",
    "test": "Unit tests failed",
    "holdout": "Holdout tests failed",
    "benchmark": "Benchmark target missed",
    "bugfix_red_first": "Bugfix repro check failed",
    "baseline_test": "Baseline tests failed",
}


def is_orchestrator_worker_label(worker: str) -> bool:
    """Return True for lane-level Orchestrator status labels (not concrete subagents)."""
    low = " ".join(str(worker or "").strip().lower().split())
    if not low:
        return False
    if "orchestrator" in low or "coordinator" in low:
        return True
    return low in _FAST_ORCHESTRATOR_LABELS


def worker_lane(worker: str) -> str:
    """Map a worker label to the tester or exec lane."""
    low = str(worker or "").lower()
    if any(tok in low for tok in ("test", "holdout", "qa")):
        return "tester"
    return "exec"


def _derive_plan_title(
    title: str | None, intent: str, stories: list[Story], rid: str
) -> str:
    derived = (title or "").strip()
    if not derived:
        first_line = next(
            (ln.strip().lstrip("#").strip() for ln in intent.splitlines() if ln.strip()),
            "",
        )
        derived = first_line or (stories[0].title if stories else rid)
    if len(derived) > 60:
        derived = derived[:57].rstrip() + "..."
    return derived


def _clear_dir_contents(directory: Path) -> None:
    if not directory.exists():
        return
    for child in list(directory.iterdir()):
        if child.is_dir():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)


def _write_holdout_files(h_dir: Path, holdouts_map: dict[str, str]) -> list[str]:
    h_dir.mkdir(parents=True, exist_ok=True)
    h_dir_resolved = h_dir.resolve()
    written: list[str] = []
    for filename, content in holdouts_map.items():
        clean_rel = Path(Path(filename).name) if Path(filename).is_absolute() else Path(filename)
        target = (h_dir / clean_rel).resolve()
        if not target.is_relative_to(h_dir_resolved):
            raise ValueError(f"Holdout path escapes holdouts directory: {filename}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        written.append(clean_rel.as_posix())
    return written


@dataclass(frozen=True)
class _PlanPayload:
    rid: str
    repo_path: Path
    profile: RunProfile
    intent: str
    contract: str
    title: str | None
    derived_title: str
    stories: list[Story]
    tasks: list[TaskSpec]
    dor_items: list[str]
    dod_items: list[str]
    holdouts_map: dict[str, str]


def _write_plan_artifacts(plan: _PlanPayload, *, clear_stale_holdouts: bool) -> None:
    r_dir = run_dir(plan.repo_path, plan.rid)
    h_dir = holdouts_dir(plan.repo_path, plan.rid)
    r_dir.mkdir(parents=True, exist_ok=True)
    h_dir.mkdir(parents=True, exist_ok=True)

    (r_dir / "intent.md").write_text(plan.intent, encoding="utf-8")
    (r_dir / "contract.md").write_text(plan.contract, encoding="utf-8")
    (r_dir / "stories.yaml").write_text(
        yaml.safe_dump([s.model_dump(mode="json") for s in plan.stories], sort_keys=False),
        encoding="utf-8",
    )
    (r_dir / "tasks.yaml").write_text(
        yaml.safe_dump([t.model_dump(mode="json") for t in plan.tasks], sort_keys=False),
        encoding="utf-8",
    )
    (r_dir / "dor.yaml").write_text(
        yaml.safe_dump({"definition_of_ready": plan.dor_items}, sort_keys=False),
        encoding="utf-8",
    )
    (r_dir / "dod.yaml").write_text(
        yaml.safe_dump({"definition_of_done": plan.dod_items}, sort_keys=False),
        encoding="utf-8",
    )
    if clear_stale_holdouts:
        _clear_dir_contents(h_dir)
    _write_holdout_files(h_dir, plan.holdouts_map)


def _append_output_turn(
    metrics: dict[str, Any],
    *,
    role: str,
    clean_text: str,
    task_id: str | None,
    clean_files: list[str],
    model: str | None,
    agent: str | None,
) -> None:
    turns = list(metrics.get("turns") or [])
    clean_agent = (agent or "").strip().lower()
    if not clean_agent and role == "assistant":
        clean_agent = "planner" if (model or "").strip().lower() == "planner" else "executor"
    turns.append(
        {
            "role": role,
            "text": clean_text,
            "task_id": task_id or "",
            "files_changed": clean_files[:30],
            "model": model or str(metrics.get("model") or ""),
            "agent": clean_agent,
        }
    )
    metrics["turns"] = turns[-120:]
    if role == "assistant" and clean_text:
        metrics["summary"] = clean_text


def _apply_plan_ready_metrics(
    upd_metrics: dict[str, Any],
    plan: _PlanPayload,
    *,
    policy: Any,
    effective_title: str,
    prior_pr_merged: bool,
    plan_ready_msg: str | None,
) -> None:
    if policy.emit_plan_ready_msg:
        upd_metrics["plan_status"] = (
            "Plan ready — review Stories & ACs / DoR & DoD and click Confirm"
        )
    upd_metrics["definition_of_ready"] = plan.dor_items
    upd_metrics["definition_of_done"] = plan.dod_items
    if plan.holdouts_map:
        upd_metrics["holdouts_status"] = "ready"
        upd_metrics["holdouts_ready_tasks"] = [t.id for t in plan.tasks]
        upd_metrics["holdout_files"] = sorted(plan.holdouts_map.keys())
    else:
        upd_metrics["holdouts_status"] = "pending"
        upd_metrics["holdouts_ready_tasks"] = []
        upd_metrics["holdout_files"] = []
    if effective_title:
        upd_metrics["title_generated"] = True
    for stale_key in ("user_approved", "planned_tasks", "status_message"):
        upd_metrics.pop(stale_key, None)
    if prior_pr_merged:
        upd_metrics.pop("pr_merged", None)
    if plan_ready_msg:
        _append_output_turn(
            upd_metrics,
            role="assistant",
            clean_text=plan_ready_msg,
            task_id=None,
            clean_files=[],
            model=policy.lead_agent,
            agent=policy.lead_agent,
        )


def _select_claimable_task(
    tasks: list[TaskRecord], run_id: str, task_id: str | None
) -> TaskRecord:
    if task_id is None:
        target = next((t for t in tasks if t.status == TaskStatus.READY), None)
        if target is None:
            raise ValueError(f"No READY tasks available in run {run_id}.")
        return target
    target = next((t for t in tasks if t.id == task_id), None)
    if target is None:
        raise ValueError(f"Task {task_id} not found in run {run_id}.")
    if target.status not in (TaskStatus.READY, TaskStatus.IN_PROGRESS):
        raise ValueError(f"Task {task_id} is {target.status.value} and cannot be claimed.")
    return target


def _non_empty_str_set(values: Any) -> set[str]:
    return {str(v) for v in (values or []) if str(v)}


def _update_holdouts_metrics(
    metrics: dict[str, Any],
    *,
    written: list[str],
    all_task_ids: list[str],
    task_id: str | None,
) -> None:
    ready_set = _non_empty_str_set(metrics.get("holdouts_ready_tasks"))
    clean_tid = (task_id or "").strip()
    if clean_tid:
        ready_set.add(clean_tid)
        by_task = dict(metrics.get("holdouts_by_task") or {})
        existing = _non_empty_str_set(by_task.get(clean_tid)) | set(written)
        by_task[clean_tid] = sorted(existing)
        metrics["holdouts_by_task"] = by_task
    else:
        ready_set.update(all_task_ids)

    files_set = _non_empty_str_set(metrics.get("holdout_files")) | set(written)
    metrics["holdouts_ready_tasks"] = sorted(ready_set)
    metrics["holdout_files"] = sorted(files_set)
    all_ready = bool(all_task_ids) and all(tid in ready_set for tid in all_task_ids)
    metrics["holdouts_status"] = "ready" if all_ready else "writing"
    workers = dict(metrics.get("holdouts_workers") or {})
    w_key = f"holdouts {clean_tid}" if clean_tid else "tester"
    workers[w_key] = f"✓ {len(written)} holdout file(s) ready"
    metrics["holdouts_workers"] = workers


def _is_waiting_for_holdouts(run: RunRecord, task_id: str) -> bool:
    metrics = dict(run.baseline_metrics or {})
    holdouts_status = str(metrics.get("holdouts_status") or "").strip().lower()
    ready_tasks = {str(tid) for tid in (metrics.get("holdouts_ready_tasks") or []) if str(tid)}
    return holdouts_status in ("pending", "writing") and task_id not in ready_tasks


def _build_planned_task_item(
    clean_id: str,
    clean_title: str,
    *,
    description: str,
    depends_on: list[str] | None,
    allowed_files: list[str] | None,
) -> dict[str, Any]:
    return {
        "id": clean_id,
        "title": clean_title,
        "description": str(description or "").strip()[:4000],
        "depends_on": [str(dep).strip() for dep in (depends_on or []) if str(dep).strip()],
        "allowed_files": [
            str(path).strip() for path in (allowed_files or []) if str(path).strip()
        ],
    }


def _resolve_fast_target_status(status: str) -> RunStatus:
    status_key = status.strip().lower()
    if status_key not in _FAST_COMPLETION_STATUS_MAP:
        raise ValueError(
            f"Invalid status {status!r}; expected 'completed', 'failed', or 'aborted'"
        )
    return _FAST_COMPLETION_STATUS_MAP[status_key]


def _apply_fast_completion_metrics(
    metrics: dict[str, Any],
    *,
    target_status: RunStatus,
    clean_summary: str,
    clean_files: list[str],
) -> None:
    metrics["mode"] = "fast"
    metrics["summary"] = clean_summary
    metrics["completed_via"] = "mcp"
    metrics["status_message"] = (
        "Ready for follow-up"
        if target_status == RunStatus.COMPLETED
        else f"Burst {target_status.value}"
    )
    if clean_files:
        metrics["files_changed"] = clean_files[:30]
    turns = list(metrics.get("turns") or [])
    if clean_summary or clean_files:
        turns.append(
            {
                "role": "assistant",
                "text": clean_summary,
                "files_changed": clean_files[:30],
                "model": str(metrics.get("model") or ""),
                "status": target_status.value,
            }
        )
        metrics["turns"] = turns[-30:]


def _apply_orchestrator_lane_status(
    metrics: dict[str, Any], *, lane: str, clean: str
) -> None:
    raw_orch_status = metrics.get("orchestrator_status")
    orch_status = dict(raw_orch_status) if isinstance(raw_orch_status, dict) else {}
    orch_status[lane] = clean[:160]
    metrics["orchestrator_status"] = orch_status
    status_seq = int(metrics.get("fast_status_seq") or 0) + 1
    metrics["fast_status_seq"] = status_seq
    orch_seq = dict(metrics.get("orchestrator_status_seq") or {})
    orch_seq[lane] = status_seq
    metrics["orchestrator_status_seq"] = orch_seq


def _advance_plan_pipeline(metrics: dict[str, Any], clean_worker: str) -> None:
    tokens = set(re.findall(r"[a-z]+", clean_worker.lower()))
    pipeline = dict(metrics.get("plan_pipeline") or {})
    stories_n = int(pipeline.get("stories") or 0)
    acs_n = int(pipeline.get("acs") or 0)
    if "story" in tokens or "stories" in tokens:
        pipeline["stories"] = stories_n + 1
    elif "ac" in tokens or "acs" in tokens:
        if stories_n < 1:
            raise ValueError(
                "Producer-consumer order: emit at least one Story "
                "before starting the AC agent."
            )
        pipeline["acs"] = acs_n + 1
    elif any(k in tokens for k in ("dor", "dod", "contract", "dag")):
        if acs_n < 1:
            raise ValueError(
                "Producer-consumer order: emit at least one AC "
                "before starting DoR/DoD or Contract/DAG."
            )
        key = "dor_dod" if ("dor" in tokens or "dod" in tokens) else "contract_dag"
        pipeline[key] = int(pipeline.get(key) or 0) + 1
    metrics["plan_pipeline"] = pipeline


def _record_worker_status(
    metrics: dict[str, Any], *, clean_worker: str, clean: str, is_fast_mode: bool
) -> None:
    workers = dict(metrics.get("planning_workers") or {})
    workers[clean_worker] = clean[:160]
    if len(workers) > 12:
        workers = dict(list(workers.items())[-12:])
    metrics["planning_workers"] = workers
    if is_fast_mode:
        status_seq = int(metrics.get("fast_status_seq") or 0) + 1
        metrics["fast_status_seq"] = status_seq
        wseq = dict(metrics.get("worker_status_seq") or {})
        wseq[clean_worker] = status_seq
        metrics["worker_status_seq"] = wseq


def _mark_workers_done_for_handoff(metrics: dict[str, Any], clean: str) -> None:
    low_clean = clean.lower()
    is_handoff = ("recording" in low_clean and "video" in low_clean) or "creating pr" in low_clean
    if not is_handoff:
        return
    workers = dict(metrics.get("planning_workers") or {})
    for wk, wv in list(workers.items()):
        text_v = str(wv or "").strip()
        if text_v and "✓" not in text_v and "✗" not in text_v:
            workers[wk] = f"✓ {text_v}"[:160]
    if workers:
        metrics["planning_workers"] = workers


def _infer_status_agent(clean_worker: str, *, is_fast_mode: bool) -> str:
    low_w = clean_worker.lower()
    if any(tok in low_w for tok in ("beyonder", "review", "slop")):
        return "beyonder"
    if any(tok in low_w for tok in ("test", "holdout", "qa")):
        return "tester"
    if is_fast_mode:
        return "executor"
    if any(tok in low_w for tok in ("pr-video", "video", "demo", "exec")):
        return "executor"
    return "planner"


def _maybe_append_inferred_fast_task(
    metrics: dict[str, Any], *, clean_worker: str, clean: str, fast_agent: str
) -> None:
    m_tid = re.search(r"\b(T\d+)\b", clean_worker, flags=re.IGNORECASE)
    if m_tid is None:
        return
    inferred_tid = m_tid.group(1).upper()
    drafts = list(metrics.get("planned_tasks") or [])
    existing_keys = {
        (
            str(d.get("agent") or "executor").strip().lower(),
            str(d.get("id") or "").strip().upper(),
        )
        for d in drafts
        if isinstance(d, dict)
    }
    if (fast_agent, inferred_tid) not in existing_keys:
        drafts.append(
            {
                "id": inferred_tid,
                "title": clean[:90],
                "agent": fast_agent,
                "description": "",
                "depends_on": [],
                "allowed_files": [],
            }
        )
        metrics["planned_tasks"] = drafts


def _sync_fast_demo_recording_flags(
    metrics: dict[str, Any], *, clean: str, clean_worker: str
) -> None:
    """Persist or clear demo_recording/demo_status across Fast Mode status updates."""
    low_clean = clean.lower()
    is_pr_video_worker = clean_worker.lower() == "pr-video"
    is_pr_phase = "creating pr" in low_clean or "preparing pr" in low_clean
    is_done_marker = clean.startswith(("✓", "✗"))
    mentions_recording = "recording" in low_clean and "video" in low_clean

    if (
        is_pr_phase
        or (is_pr_video_worker and is_done_marker)
        or (mentions_recording and is_done_marker)
    ):
        metrics["demo_recording"] = False
        metrics.pop("demo_status", None)
    elif (is_pr_video_worker and clean) or (mentions_recording and not is_done_marker):
        metrics["demo_recording"] = True
        metrics["demo_status"] = clean


class MachinaEngine:
    """Facade coordinating Postgres state, on-disk `.machina/` artifacts, and LangGraph threads."""

    def __init__(
        self,
        store: MachinaStore,
        checkpointer: BaseCheckpointSaver[Any] | None = None,
        *,
        docker_runner: DockerRunner | None = None,
    ) -> None:
        self.store = store
        if checkpointer is not None:
            self.checkpointer = checkpointer
        elif hasattr(store, "checkpointer") and callable(store.checkpointer):
            self.checkpointer = store.checkpointer()
        else:
            self.checkpointer = MemorySaver()
        self.docker_runner = docker_runner
        self._fallback_merge_locks: dict[str, asyncio.Lock] = {}
        self._fallback_metrics_locks: dict[str, asyncio.Lock] = {}

    @asynccontextmanager
    async def _merge_run_lock(self, run_id: str):
        """Serialize merges for one run across engine instances/processes."""
        lock_fn = getattr(self.store, "run_merge_lock", None)
        if callable(lock_fn):
            async with lock_fn(run_id):
                yield
            return
        lock = self._fallback_merge_locks.setdefault(run_id, asyncio.Lock())
        async with lock:
            yield

    @staticmethod
    def _is_run_aborted(run: RunRecord | None) -> bool:
        return bool(run is not None and run.is_aborted)

    @classmethod
    def _ensure_run_not_aborted(cls, run: RunRecord | None, run_id: str) -> None:
        if cls._is_run_aborted(run):
            raise ValueError(
                f"Run {run_id} was aborted and cannot be modified or resumed."
            )

    @staticmethod
    def _is_fast_run(run: RunRecord | None) -> bool:
        return get_run_mode_policy(run).is_fast

    @classmethod
    def _ensure_execution_allowed(cls, run: RunRecord | None, run_id: str, action: str) -> None:
        if run is None or not run.mode_policy.require_approval:
            return
        if run.is_pre_execution:
            raise ValueError(
                f"{action} is blocked while run {run_id} is in {run.status.value!r} "
                "— approve the plan first."
            )

    @staticmethod
    def _graph_config(thread_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": thread_id}}

    def _run_graph(self) -> Any:
        return build_run_graph(
            self.store,
            self.checkpointer,
            docker_runner=self.docker_runner,
        )

    def _task_graph(self, *, autonomous_implementer: ImplementerFn | None = None) -> Any:
        return build_task_graph(
            self.store,
            self.checkpointer,
            docker_runner=self.docker_runner,
            autonomous_implementer=autonomous_implementer,
        )

    @staticmethod
    def _run_iteration(run: RunRecord | None) -> int:
        return run.iteration if run is not None else 1

    async def _require_run(self, run_id: str, *, check_aborted: bool = True) -> RunRecord:
        run = await self.store.get_run(run_id)
        if run is None:
            raise ValueError(f"Run not found: {run_id}")
        if check_aborted:
            self._ensure_run_not_aborted(run, run_id)
        return run

    async def _mutate_metrics(
        self,
        run_id: str,
        mutator: Any,
    ) -> dict[str, Any]:
        """Atomically update `baseline_metrics` via Postgres row lock (with InMemory fallback)."""
        if callable(getattr(self.store, "mutate_run_metrics", None)):
            result = await mutate_store_metrics(self.store, run_id, mutator)
        else:
            lock = self._fallback_metrics_locks.setdefault(run_id, asyncio.Lock())
            async with lock:
                result = await mutate_store_metrics(self.store, run_id, mutator)
        if result is None:
            raise ValueError(f"Run not found: {run_id}")
        return result

    async def _reusable_integration_branch(
        self,
        wm: WorktreeManager,
        existing_run: RunRecord | None,
        *,
        prior_pr_merged: bool,
    ) -> str | None:
        if existing_run is None or prior_pr_merged:
            return None
        branch = existing_run.integration_branch
        if not branch or branch in ("pending", "fast"):
            return None
        return branch if await asyncio.to_thread(wm.branch_exists, branch) else None

    async def _resolve_integration_branch(
        self,
        wm: WorktreeManager,
        plan: _PlanPayload,
        existing_run: RunRecord | None,
    ) -> tuple[str, str, bool]:
        cfg = load_config(plan.repo_path)
        base_commit = await asyncio.to_thread(wm.resolve_base_commit, cfg.defaults.base_branch)
        branch_title = (
            plan.derived_title
            if plan.derived_title != plan.rid
            else (plan.stories[0].title if plan.stories else None)
        )
        prior_pr_merged = bool(
            existing_run is not None
            and (existing_run.baseline_metrics or {}).get("pr_merged")
        )
        existing_branch = await self._reusable_integration_branch(
            wm, existing_run, prior_pr_merged=prior_pr_merged
        )
        branch_run_id = (
            f"{plan.rid}-r{self._run_iteration(existing_run)}"
            if prior_pr_merged and existing_run is not None
            else plan.rid
        )
        integration_branch = existing_branch or await asyncio.to_thread(
            wm.ensure_integration_branch,
            branch_run_id,
            base_commit,
            title=branch_title,
            profile=plan.profile.value,
        )
        if prior_pr_merged and existing_run is not None and existing_run.pr_url:
            await self.store.set_run_pr_url(plan.rid, "")
        return base_commit, integration_branch, prior_pr_merged

    async def _persist_plan_records(
        self,
        plan: _PlanPayload,
        *,
        base_commit: str,
        integration_branch: str,
        existing_run: RunRecord | None,
    ) -> dict[str, Any]:
        preserved_metrics = dict(existing_run.baseline_metrics or {}) if existing_run else {}
        run_rec = RunRecord(
            id=plan.rid,
            title=plan.derived_title,
            repo_path=str(plan.repo_path),
            profile=plan.profile,
            base_commit=base_commit,
            integration_branch=integration_branch,
            status=RunStatus.PLANNING,
            baseline_metrics=preserved_metrics,
        )
        await self.store.create_run(run_rec)
        normalized_stories = [s.model_copy(update={"run_id": plan.rid}) for s in plan.stories]
        if existing_run is not None and hasattr(self.store, "prune_stories_and_tasks"):
            await self.store.prune_stories_and_tasks(
                plan.rid,
                keep_story_ids=[s.id for s in normalized_stories],
                keep_task_ids=[t.id for t in plan.tasks],
            )
        await self.store.upsert_stories(plan.rid, normalized_stories)
        await self.store.create_tasks(plan.rid, plan.tasks)
        await self.store.append_event(
            plan.rid,
            "plan_submitted",
            {
                "profile": plan.profile.value,
                "task_count": len(plan.tasks),
                "holdout_files": list(plan.holdouts_map),
                "holdouts_deferred": not bool(plan.holdouts_map),
            },
        )
        return preserved_metrics

    @staticmethod
    def _plan_ready_message(plan: _PlanPayload, policy: Any) -> str | None:
        if not policy.emit_plan_ready_msg:
            return None
        story_lbl = "story" if len(plan.stories) == 1 else "stories"
        task_lbl = "task" if len(plan.tasks) == 1 else "tasks"
        return (
            f"Plan is ready (**{len(plan.stories)} {story_lbl}**, "
            f"**{len(plan.tasks)} {task_lbl}**).\n\n"
            "Please review the **Stories & ACs** and **DoR & DoD** tabs, then click "
            "**Confirm** to start execution — or type any changes you want below."
        )

    async def _finalize_plan_state(
        self,
        plan: _PlanPayload,
        *,
        policy: Any,
        prior_pr_merged: bool,
        preserved_metrics: dict[str, Any],
    ) -> None:
        if not policy.require_approval:
            await self.approve_run(plan.rid, approved=True)
        else:
            await self.store.update_run_status(plan.rid, RunStatus.AWAITING_APPROVAL)
            await self.store.append_event(plan.rid, "plan_ready_for_review", {})

        effective_title = (
            str(plan.title).strip()
            if plan.title and str(plan.title).strip()
            else (plan.stories[0].title.strip() if plan.stories and plan.stories[0].title else "")
        )
        if effective_title and hasattr(self.store, "update_run_title"):
            await self.store.update_run_title(plan.rid, effective_title[:60])

        plan_ready_msg = self._plan_ready_message(plan, policy)

        def _apply(upd_metrics: dict[str, Any]) -> None:
            _apply_plan_ready_metrics(
                upd_metrics,
                plan,
                policy=policy,
                effective_title=effective_title,
                prior_pr_merged=prior_pr_merged,
                plan_ready_msg=plan_ready_msg,
            )

        if callable(getattr(self.store, "mutate_run_metrics", None)):
            await self._mutate_metrics(plan.rid, _apply)
        else:
            _apply(preserved_metrics)
            await self.store.update_run_metrics(plan.rid, preserved_metrics)

        if plan_ready_msg:
            await self.store.append_event(
                plan.rid,
                "run_output",
                {"role": "assistant", "summary": plan_ready_msg[:300], "files_changed": []},
                task_id=None,
            )

    async def submit_plan(
        self,
        *,
        repo_path: Path,
        profile: RunProfile,
        intent: str,
        stories: list[Story],
        contract: str,
        tasks: list[TaskSpec],
        holdouts: dict[str, str] | None = None,
        run_id: str | None = None,
        title: str | None = None,
        definition_of_ready: list[str] | None = None,
        definition_of_done: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create a run, persist `.machina/runs/<id>/` artifacts + holdouts, and present the plan."""
        resolved_repo = repo_path.resolve()
        rid = run_id or f"run-{uuid.uuid4().hex[:8]}"
        existing_run = await self.store.get_run(rid) if run_id else None
        self._ensure_run_not_aborted(existing_run, rid)
        try:
            validate_dag(tasks)
        except DAGValidationError as exc:
            raise ValueError(f"Invalid task DAG: {exc}") from exc

        plan = _PlanPayload(
            rid=rid,
            repo_path=resolved_repo,
            profile=profile,
            intent=intent,
            contract=contract,
            title=title,
            derived_title=_derive_plan_title(title, intent, stories, rid),
            stories=stories,
            tasks=tasks,
            dor_items=[str(x).strip() for x in (definition_of_ready or []) if str(x).strip()],
            dod_items=[str(x).strip() for x in (definition_of_done or []) if str(x).strip()],
            holdouts_map=dict(holdouts or {}),
        )
        base_commit, integration_branch, prior_pr_merged = await self._resolve_integration_branch(
            WorktreeManager(resolved_repo), plan, existing_run
        )
        _write_plan_artifacts(plan, clear_stale_holdouts=existing_run is not None and not plan.holdouts_map)
        preserved = await self._persist_plan_records(
            plan, base_commit=base_commit, integration_branch=integration_branch, existing_run=existing_run
        )
        policy = get_run_mode_policy(existing_run)
        await self._finalize_plan_state(
            plan, policy=policy, prior_pr_merged=prior_pr_merged, preserved_metrics=preserved
        )
        status = RunStatus.AWAITING_APPROVAL if policy.require_approval else RunStatus.RUNNING
        return {
            "run_id": rid,
            "integration_branch": integration_branch,
            "base_commit": base_commit,
            "status": status.value,
            "awaiting_approval": policy.require_approval,
        }

    async def run_dor(self, run_id: str) -> dict[str, Any]:
        """Run Definition of Ready (DoR) checklist checks in Docker on demand."""
        run = await self._require_run(run_id)
        repo_path = Path(run.repo_path).resolve()
        cfg = load_config(repo_path)
        tasks = await self.store.list_tasks(run_id)
        gate, baseline_metrics = await asyncio.to_thread(
            evaluate_dor,
            run_id=run_id,
            repo_path=repo_path,
            profile=run.profile,
            base_commit=run.base_commit,
            tasks=tasks,
            config=cfg,
            docker_runner=self.docker_runner,
        )
        await self.store.record_gate_run(gate)
        if baseline_metrics:
            await self._mutate_metrics(run_id, lambda m: m.update(baseline_metrics))
        await self.store.append_event(
            run_id,
            "dor_passed" if gate.passed else "dor_failed",
            {"gate_id": gate.id, "trace": gate.sanitized_trace},
        )
        return {
            "run_id": run_id,
            "dor_passed": gate.passed,
            "dor_gate_id": gate.id,
            "dor_trace": gate.sanitized_trace,
        }

    async def approve_run(self, run_id: str, *, approved: bool = True) -> dict[str, Any]:
        """Confirm the reviewed plan: unlock Wave 0, or reject/abort the run."""
        run = await self._require_run(run_id)
        if not approved:
            await self.store.update_run_status(run_id, RunStatus.ABORTED)
            await self.store.append_event(run_id, "plan_rejected", {})
        else:
            graph = self._run_graph()
            config = self._graph_config(run_thread_id(run_id, self._run_iteration(run)))
            await graph.ainvoke({"run_id": run.id, "repo_path": run.repo_path}, config=config)
        run = await self.store.get_run(run_id)
        tasks = await self.store.list_tasks(run_id)
        return {
            "run_id": run_id,
            "status": run.status.value if run else "unknown",
            "ready_tasks": [t.id for t in tasks if t.status == TaskStatus.READY],
        }

    async def _build_task_brief(self, run: RunRecord, updated: TaskRecord) -> dict[str, Any]:
        r_dir = run_dir(Path(run.repo_path), run.id)
        contract_path = r_dir / "contract.md"
        contract_text = (
            contract_path.read_text(encoding="utf-8") if contract_path.exists() else ""
        )
        stories = await self.store.list_stories(run.id)
        story_summary = [f"{s.id}: {s.title} — {s.story_text}" for s in stories]
        ac_summary = [
            f"{ac.id}: Given {ac.given}, When {ac.when}, Then {ac.then}"
            for story in stories
            for ac in story.acceptance_criteria
        ]
        return {
            "run_id": run.id,
            "task_id": updated.id,
            "title": updated.title,
            "description": updated.description,
            "allowed_files": updated.allowed_files,
            "branch_name": updated.branch_name,
            "worktree_path": updated.worktree_path,
            "contract": contract_text,
            "stories": story_summary,
            "acceptance_criteria": ac_summary,
            "max_retries": updated.max_retries,
        }

    async def claim_task(
        self,
        run_id: str,
        task_id: str | None = None,
        *,
        claimed_by: str = "interactive",
        model_name: str | None = None,
        platform: str | None = None,
        mode: str = "interactive",
    ) -> dict[str, Any]:
        """Claim a READY task, start its `task_graph`, create its worktree, and return its brief."""
        run = await self._require_run(run_id)
        self._ensure_execution_allowed(run, run_id, "claim_task")

        tasks = await self.store.list_tasks(run_id)
        target = _select_claimable_task(tasks, run_id, task_id)
        await self.store.update_task(
            run_id,
            target.id,
            claimed_by=claimed_by,
            model_name=model_name,
            platform=platform,
            status_message="Starting task…",
        )

        graph = self._task_graph()
        config = self._graph_config(task_thread_id(run_id, target.id, self._run_iteration(run)))
        await graph.ainvoke(
            {
                "run_id": run.id,
                "task_id": target.id,
                "repo_path": run.repo_path,
                "profile": run.profile.value,
                "integration_branch": run.integration_branch,
                "mode": mode,
                "attempts": target.attempts,
                "max_retries": target.max_retries,
            },
            config=config,
        )
        updated = await self.store.get_task(run_id, target.id)
        assert updated is not None
        return await self._build_task_brief(run, updated)

    @staticmethod
    def _append_status_turn(
        metrics: dict[str, Any],
        *,
        agent: str,
        task_id: str | None,
        text: str,
    ) -> None:
        """Append a deduplicated live status turn to baseline metrics."""
        turns = list(metrics.get("turns") or [])
        last = turns[-1] if turns and isinstance(turns[-1], dict) else None
        clean_task = task_id or ""
        is_duplicate = (
            last is not None
            and last.get("role") == "status"
            and last.get("agent") == agent
            and (last.get("task_id") or "") == clean_task
            and last.get("text") == text
        )
        if not is_duplicate:
            turns.append(
                {
                    "role": "status",
                    "agent": agent,
                    "task_id": clean_task,
                    "text": text,
                }
            )
            metrics["turns"] = turns[-120:]

    async def update_task_status(
        self,
        run_id: str,
        task_id: str,
        message: str,
    ) -> dict[str, Any]:
        """Persist a live milestone update from the working agent (Activity + Conversation)."""
        clean = " ".join(message.strip().splitlines())[:260]
        clean_task = (task_id or "").strip()
        run = await self.store.get_run(run_id)
        if self._is_run_aborted(run):
            aborted_msg = str(
                ((run.baseline_metrics or {}) if run is not None else {}).get("status_message")
                or "User aborted run"
            )
            return {
                "run_id": run_id,
                "task_id": clean_task,
                "status_message": aborted_msg,
                "aborted": True,
            }
        if clean_task:
            await self.store.update_task(run_id, clean_task, status_message=clean)
        if run is not None:
            await self._mutate_metrics(
                run_id,
                lambda m: self._append_status_turn(
                    m, agent="executor", task_id=clean_task or None, text=clean
                ),
            )
        await self.store.append_event(
            run_id,
            "task_status",
            {"message": clean},
            task_id=clean_task or None,
        )
        return {"run_id": run_id, "task_id": clean_task, "status_message": clean}

    async def set_run_title(self, run_id: str, title: str) -> dict[str, Any]:
        """Set a short AI-generated title for a run and mark `title_generated` immediately."""
        await self._require_run(run_id)
        clean = " ".join(str(title or "").split())
        if not clean:
            raise ValueError("title must not be empty")
        if len(clean) > 60:
            clean = clean[:57].rstrip() + "..."
        await self.store.update_run_title(run_id, clean)
        await self._mutate_metrics(run_id, lambda m: m.__setitem__("title_generated", True))
        await self.store.append_event(run_id, "title_updated", {"title": clean})
        return {"run_id": run_id, "title": clean, "title_generated": True}

    async def submit_holdouts(
        self,
        run_id: str,
        holdouts: dict[str, str],
        *,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """Persist hidden holdout tests for a run (optionally scoped to one task) and mark ready."""
        run = await self._require_run(run_id)
        self._ensure_execution_allowed(run, run_id, "submit_holdouts")
        h_dir = holdouts_dir(Path(run.repo_path), run_id)
        written = _write_holdout_files(h_dir, dict(holdouts or {}))

        tasks = await self.store.list_tasks(run_id)
        all_task_ids = [t.id for t in tasks]
        final_metrics = await self._mutate_metrics(
            run_id,
            lambda m: _update_holdouts_metrics(
                m, written=written, all_task_ids=all_task_ids, task_id=task_id
            ),
        )
        ready_list = list(final_metrics.get("holdouts_ready_tasks") or [])
        all_ready = bool(all_task_ids) and all(tid in ready_list for tid in all_task_ids)
        clean_tid = (task_id or "").strip()
        summary = {"files": written, "ready_tasks": ready_list, "all_ready": all_ready}
        await self.store.append_event(
            run_id,
            "holdouts_submitted",
            {"task_id": clean_tid, **summary},
            task_id=clean_tid or None,
        )
        return {
            "run_id": run_id,
            "task_id": clean_tid or None,
            **summary,
            "holdouts_status": final_metrics["holdouts_status"],
        }

    @staticmethod
    def _summarize_failure_trace(trace: str) -> str:
        """Return a clean, user-friendly label for which verification gate failed."""
        raw = (trace or "").strip()
        if not raw:
            return ""
        if "timed out" in raw.lower():
            return "Docker verification timed out"
        failed_labels: list[str] = []
        for ln in raw.splitlines():
            m = re.match(r"^===\s*([a-zA-Z0-9_-]+)\s*\(exit\s+(\d+)\)\s*===$", ln.strip())
            if not m:
                continue
            gate_key = m.group(1).lower()
            exit_code = int(m.group(2))
            lbl = (
                "Docker environment error"
                if exit_code in (125, 126, 127)
                else _GATE_FAILURE_LABELS.get(gate_key, f"{m.group(1)} check failed")
            )
            if lbl not in failed_labels:
                failed_labels.append(lbl)
        return ", ".join(failed_labels) if failed_labels else "Docker verification failed"

    def _format_verify_status_message(
        self, state: dict[str, Any], *, attempt_num: int, max_retries: int
    ) -> str:
        if bool(state.get("dod_passed")):
            return "Verified — ready to merge"
        attempts_now = int(state.get("attempts") or attempt_num)
        raw_max = state.get("max_retries")
        max_now = int(raw_max if raw_max is not None else max_retries)
        reason = self._summarize_failure_trace(str(state.get("sanitized_trace") or ""))
        suffix = f" ({reason})" if reason else ""
        tail = "retrying…" if (max_now <= 0 or attempts_now < max_now) else "escalating for manual fix…"
        return f"Verification failed on attempt {attempts_now}{suffix} — {tail}"

    async def _resume_task_graph(
        self, run: RunRecord, task_id: str, resume_payload: dict[str, Any]
    ) -> dict[str, Any]:
        graph = self._task_graph()
        config = self._graph_config(task_thread_id(run.id, task_id, self._run_iteration(run)))
        return await graph.ainvoke(Command(resume=resume_payload), config=config)

    async def verify_task(self, run_id: str, task_id: str) -> dict[str, Any]:
        """Resume a task's `task_graph` to run the Docker DoD gate."""
        run = await self._require_run(run_id)
        self._ensure_execution_allowed(run, run_id, "verify_task")
        if _is_waiting_for_holdouts(run, task_id):
            await self.update_task_status(run_id, task_id, f"Waiting for holdout tests ({task_id})…")
            return {
                "run_id": run_id,
                "task_id": task_id,
                "passed": False,
                "waiting_for_holdouts": True,
                "status": "waiting_for_holdouts",
                "message": (
                    f"Holdout tests for {task_id} are not ready yet — wait for the Tester agent "
                    "to submit holdouts and call machina_verify_task again."
                ),
            }

        task_before = await self.store.get_task(run_id, task_id)
        if task_before is None:
            raise ValueError(f"Task {task_id} not found in run {run_id}.")
        if task_before.status not in (TaskStatus.IN_PROGRESS, TaskStatus.VERIFIED):
            raise ValueError(
                f"Task {task_id} must be claimed (IN_PROGRESS) before verify_task "
                f"(currently {task_before.status.value})."
            )

        attempt_num = task_before.attempts + 1
        start_msg = (
            "Checking quality & acceptance tests…"
            if attempt_num <= 1
            else f"Retrying quality & acceptance checks (attempt {attempt_num})…"
        )
        await self.update_task_status(run_id, task_id, start_msg)
        state = await self._resume_task_graph(run, task_id, {"action": "verify"})
        passed = bool(state.get("dod_passed"))
        status_msg = self._format_verify_status_message(
            state, attempt_num=attempt_num, max_retries=int(task_before.max_retries or 0)
        )
        await self.update_task_status(run_id, task_id, status_msg)
        refreshed = await self.store.get_task(run_id, task_id)
        return {
            "run_id": run_id,
            "task_id": task_id,
            "passed": passed,
            "gate_id": state.get("last_gate_id"),
            "status": refreshed.status.value if refreshed else state.get("status"),
            "attempts": refreshed.attempts if refreshed else state.get("attempts", 0),
            "max_retries": refreshed.max_retries if refreshed else state.get("max_retries", 3),
            "scope_warnings": state.get("scope_warnings", []),
            "sanitized_trace": state.get("sanitized_trace", ""),
        }

    def _upsert_planned_task_metrics(
        self,
        metrics: dict[str, Any],
        *,
        item: dict[str, Any],
        policy: Any,
        message: str | None,
    ) -> None:
        planned = [
            dict(existing)
            for existing in (metrics.get("planned_tasks") or [])
            if isinstance(existing, dict)
        ]
        existing_idx = next(
            (i for i, existing in enumerate(planned) if existing.get("id") == item["id"]),
            None,
        )
        if existing_idx is None:
            planned.append(item)
        else:
            planned[existing_idx] = item
        metrics["planned_tasks"] = planned[-100:]
        default_msg = f"{policy.task_assign_verb} {item['id']}: {item['title']}"
        status_text = " ".join(str(message or default_msg).splitlines()).strip()[:260]
        if status_text:
            metrics["status_message"] = status_text
            self._append_status_turn(
                metrics, agent=policy.lead_agent, task_id=None, text=status_text
            )

    async def report_plan_task(
        self,
        run_id: str,
        task_id: str,
        title: str,
        *,
        description: str = "",
        depends_on: list[str] | None = None,
        allowed_files: list[str] | None = None,
        message: str | None = None,
    ) -> dict[str, Any]:
        """Record one task drafted by the planner so the TUI shows tasks progressively."""
        run = await self._require_run(run_id, check_aborted=False)
        clean_id = " ".join(str(task_id or "").split())[:20]
        clean_title = " ".join(str(title or "").split())[:200]
        base = {"run_id": run_id, "task_id": clean_id, "title": clean_title}
        if self._is_run_aborted(run):
            return {**base, "aborted": True}
        if not clean_id or not clean_title:
            raise ValueError("task_id and title are required.")

        item = _build_planned_task_item(
            clean_id,
            clean_title,
            description=description,
            depends_on=depends_on,
            allowed_files=allowed_files,
        )
        policy = get_run_mode_policy(run)
        final_metrics = await self._mutate_metrics(
            run_id,
            lambda m: self._upsert_planned_task_metrics(
                m, item=item, policy=policy, message=message
            ),
        )
        await self.store.append_event(
            run_id,
            "plan_task_drafted",
            {
                "task_id": clean_id,
                "title": clean_title,
                "depends_on": item["depends_on"],
                "allowed_files": item["allowed_files"],
            },
        )
        return {**base, "planned_tasks": len(final_metrics.get("planned_tasks") or [])}

    async def resume_escalated_task(
        self,
        run_id: str,
        task_id: str,
        *,
        action: str,
        extra_retries: int = 2,
    ) -> dict[str, Any]:
        """Resolve a `human_escalation` interrupt (`grant_retries`, `manual_fix`, or `abort`)."""
        run = await self._require_run(run_id)
        state = await self._resume_task_graph(
            run, task_id, {"action": action, "extra_retries": extra_retries}
        )
        task = await self.store.get_task(run_id, task_id)
        return {
            "run_id": run_id,
            "task_id": task_id,
            "action": action,
            "status": task.status.value if task else state.get("status"),
            "dod_passed": bool(state.get("dod_passed")),
            "sanitized_trace": state.get("sanitized_trace", ""),
        }

    async def release_task(
        self, run_id: str, task_id: str, reason: str = "released by worker"
    ) -> dict[str, Any]:
        """Release a claimed task back to READY."""
        run = await self._require_run(run_id)
        await self._resume_task_graph(run, task_id, {"action": "release", "reason": reason})
        released = await self.store.get_task(run_id, task_id)
        return {
            "run_id": run_id,
            "task_id": task_id,
            "status": released.status.value if released else "ready",
            "reason": reason,
        }

    async def _run_integration_dod_check(
        self,
        *,
        run: RunRecord,
        task: TaskRecord,
        wm: WorktreeManager,
        pre_merge_sha: str,
    ) -> None:
        repo_path = Path(run.repo_path)
        cfg = load_config(repo_path)
        all_tasks_now = await self.store.list_tasks(run.id)
        merged_or_current = {
            t.id for t in all_tasks_now if t.status == TaskStatus.MERGED
        } | {task.id}
        all_task_ids_now = {t.id for t in all_tasks_now}
        int_holdout_scope = (
            None
            if all_task_ids_now and all_task_ids_now.issubset(merged_or_current)
            else merged_or_current
        )
        int_branch, int_wt = await asyncio.to_thread(
            wm.create_worktree, run.id, f"_int_{task.id}", run.integration_branch
        )
        try:
            gate = await asyncio.to_thread(
                evaluate_dod,
                run_id=run.id,
                repo_path=repo_path,
                profile=run.profile,
                base_ref=run.base_commit,
                task=task,
                worktree_path=int_wt,
                config=cfg,
                baseline_metrics=run.baseline_metrics,
                gate_type=GateType.INTEGRATION,
                holdout_task_ids=int_holdout_scope,
                docker_runner=self.docker_runner,
                worktree_manager=wm,
            )
            await self.store.record_gate_run(gate)
            if not gate.passed:
                await asyncio.to_thread(
                    wm.reset_branch_ref, run.integration_branch, pre_merge_sha
                )
                raise RuntimeError(
                    f"Integration check failed after merging {task.id}:\n{gate.sanitized_trace}"
                )
        finally:
            await asyncio.to_thread(
                wm.remove_worktree, int_wt, branch_name=int_branch, delete_branch=True
            )

    def _validate_merge_preconditions(
        self, run: RunRecord | None, task: TaskRecord | None, run_id: str, task_id: str
    ) -> tuple[RunRecord, TaskRecord]:
        if run is None or task is None:
            raise ValueError(f"Run {run_id} or task {task_id} not found.")
        self._ensure_run_not_aborted(run, run_id)
        self._ensure_execution_allowed(run, run_id, "merge_task")
        if task.status != TaskStatus.VERIFIED:
            raise ValueError(
                f"Task {task_id} must be VERIFIED before merging (currently {task.status.value})."
            )
        if not task.branch_name or not task.worktree_path:
            raise ValueError(f"Task {task_id} is missing branch or worktree metadata.")
        return run, task

    async def _finish_task_merge(
        self,
        *,
        run: RunRecord,
        task: TaskRecord,
        wm: WorktreeManager,
        merged_sha: str,
        defer_finalize: bool,
    ) -> dict[str, Any]:
        run_id, task_id = run.id, task.id
        self._ensure_run_not_aborted(await self.store.get_run(run_id), run_id)
        await asyncio.to_thread(
            wm.remove_worktree,
            Path(task.worktree_path or ""),
            branch_name=task.branch_name,
            delete_branch=True,
        )
        await self.store.update_task(
            run_id,
            task_id,
            status=TaskStatus.MERGED,
            status_message="Verified & merged into integration branch",
        )
        await self.store.append_event(
            run_id, "task_merged", {"merged_sha": merged_sha}, task_id=task_id
        )
        refreshed_tasks_pre = await self.store.list_tasks(run_id)
        if not (defer_finalize and is_dag_complete(refreshed_tasks_pre)):
            graph = self._run_graph()
            config = self._graph_config(run_thread_id(run_id, self._run_iteration(run)))
            await graph.ainvoke(Command(resume={"merged_task_id": task_id}), config=config)

        refreshed_run = await self.store.get_run(run_id)
        refreshed_tasks = await self.store.list_tasks(run_id)
        return {
            "run_id": run_id,
            "task_id": task_id,
            "merged_sha": merged_sha,
            "run_status": refreshed_run.status.value if refreshed_run else "unknown",
            "unlocked_tasks": [t.id for t in refreshed_tasks if t.status == TaskStatus.READY],
            "pr_url": refreshed_run.pr_url if refreshed_run else None,
        }

    async def merge_task(
        self,
        run_id: str,
        task_id: str,
        *,
        run_integration_check: bool = True,
        defer_finalize: bool = False,
    ) -> dict[str, Any]:
        """Merge a VERIFIED task into the integration branch, clean up worktree, and advance DAG."""
        async with self._merge_run_lock(run_id):
            run, task = self._validate_merge_preconditions(
                await self.store.get_run(run_id),
                await self.store.get_task(run_id, task_id),
                run_id,
                task_id,
            )
            wm = WorktreeManager(Path(run.repo_path))
            wt_path = Path(task.worktree_path or "")

            await asyncio.to_thread(
                wm.commit_all, wt_path, f"machina({run_id}): complete task {task_id}"
            )
            await self.store.update_run_status(run_id, RunStatus.INTEGRATING)
            await self.update_task_status(run_id, task_id, "Merging into integration branch…")
            pre_merge_sha = await asyncio.to_thread(wm.branch_head_sha, run.integration_branch)
            merged_sha = await asyncio.to_thread(
                wm.merge_task_branch, run_id, task_id, task.branch_name or "", run.integration_branch
            )
            if run_integration_check:
                await self._run_integration_dod_check(
                    run=run, task=task, wm=wm, pre_merge_sha=pre_merge_sha
                )
            return await self._finish_task_merge(
                run=run,
                task=task,
                wm=wm,
                merged_sha=merged_sha,
                defer_finalize=defer_finalize,
            )

    async def complete_fast_run(
        self,
        run_id: str,
        summary: str,
        *,
        status: str = "completed",
        files_changed: list[str] | None = None,
        pr_url: str | None = None,
    ) -> dict[str, Any]:
        """Complete a Fast Mode burst and persist its agent summary for the Machina TUI."""
        run = await self._require_run(run_id, check_aborted=False)
        if self._is_run_aborted(run):
            existing = dict(run.baseline_metrics or {})
            return {
                "run_id": run_id,
                "status": RunStatus.ABORTED.value,
                "summary": str(existing.get("summary") or ""),
                "pr_url": run.pr_url,
                "files_changed": existing.get("files_changed") or [],
            }

        target_status = _resolve_fast_target_status(status)
        clean_summary = summary.strip()[:2000]
        clean_files = [f.strip() for f in (files_changed or []) if f and f.strip()]
        await self._mutate_metrics(
            run_id,
            lambda m: _apply_fast_completion_metrics(
                m,
                target_status=target_status,
                clean_summary=clean_summary,
                clean_files=clean_files,
            ),
        )
        clean_pr_url = (pr_url or "").strip() or None
        if clean_pr_url:
            await self.store.set_run_pr_url(run_id, clean_pr_url)
        await self.store.update_run_status(run_id, target_status)
        await self.store.append_event(
            run_id,
            "fast_burst_completed" if target_status == RunStatus.COMPLETED else "fast_burst_failed",
            {
                "status": target_status.value,
                "summary": clean_summary[:300],
                "files_changed": clean_files[:15],
                "pr_url": clean_pr_url,
            },
        )
        return {
            "run_id": run_id,
            "status": target_status.value,
            "summary": clean_summary,
            "pr_url": clean_pr_url,
            "files_changed": clean_files,
        }

    def _route_worker_status(
        self,
        metrics: dict[str, Any],
        *,
        run: RunRecord,
        clean: str,
        clean_worker: str,
        is_fast_mode: bool,
    ) -> str | None:
        if not clean_worker:
            return None
        if is_fast_mode and is_orchestrator_worker_label(clean_worker):
            orch_lane = worker_lane(clean_worker)
            _apply_orchestrator_lane_status(metrics, lane=orch_lane, clean=clean)
            return orch_lane
        if run.status == RunStatus.PLANNING and not is_fast_mode:
            _advance_plan_pipeline(metrics, clean_worker)
        _record_worker_status(
            metrics, clean_worker=clean_worker, clean=clean, is_fast_mode=is_fast_mode
        )
        return None

    def _apply_fast_status_update(
        self,
        metrics: dict[str, Any],
        *,
        run: RunRecord,
        clean: str,
        clean_worker: str,
    ) -> None:
        if run.integration_branch == "fast":
            metrics["mode"] = "fast"
        is_fast_mode = run.integration_branch == "fast" or self._is_fast_run(run)
        turn_text = f"[{clean_worker}] {clean}" if clean_worker else clean

        orch_lane = self._route_worker_status(
            metrics,
            run=run,
            clean=clean,
            clean_worker=clean_worker,
            is_fast_mode=is_fast_mode,
        )
        metrics["status_message"] = turn_text if clean_worker else clean
        if is_fast_mode or clean_worker.lower() == "pr-video":
            _sync_fast_demo_recording_flags(metrics, clean=clean, clean_worker=clean_worker)
        if is_fast_mode and not clean_worker:
            _mark_workers_done_for_handoff(metrics, clean)
        if orch_lane is not None:
            return

        agent = _infer_status_agent(clean_worker, is_fast_mode=is_fast_mode)
        self._append_status_turn(metrics, agent=agent, task_id=None, text=turn_text)
        if is_fast_mode and clean_worker:
            _maybe_append_inferred_fast_task(
                metrics, clean_worker=clean_worker, clean=clean, fast_agent=agent
            )

    async def update_fast_status(
        self, run_id: str, message: str, *, worker: str = ""
    ) -> dict[str, Any]:
        """Update the live status message for a planning run or Fast Mode burst."""
        run = await self._require_run(run_id, check_aborted=False)
        clean = " ".join(message.strip().splitlines())[:240]
        clean_worker = " ".join(str(worker or "").strip().splitlines())[:40]
        metrics = dict(run.baseline_metrics or {})
        if self._is_run_aborted(run):
            return {
                "run_id": run_id,
                "status_message": str(metrics.get("status_message") or "User aborted run"),
            }
        if clean_worker.lower() in ("title", "title agent", "title subagent"):
            return {"run_id": run_id, "status_message": str(metrics.get("status_message") or "")}

        final_metrics = await self._mutate_metrics(
            run_id,
            lambda m: self._apply_fast_status_update(
                m, run=run, clean=clean, clean_worker=clean_worker
            ),
        )
        await self.store.append_event(
            run_id,
            "fast_status",
            {"message": clean, **({"worker": clean_worker} if clean_worker else {})},
        )
        return {"run_id": run_id, "status_message": final_metrics["status_message"]}

    async def record_run_output(
        self,
        run_id: str,
        summary: str,
        *,
        role: str = "assistant",
        task_id: str | None = None,
        files_changed: list[str] | None = None,
        model: str | None = None,
        agent: str | None = None,
    ) -> dict[str, Any]:
        """Append a model/user output turn to a run's persistent conversation log."""
        run = await self._require_run(run_id, check_aborted=False)
        clean_text = summary.strip()[:4000]
        clean_files = [f.strip() for f in (files_changed or []) if f and f.strip()]
        if self._is_run_aborted(run):
            aborted_metrics = dict(run.baseline_metrics or {})
            return {
                "run_id": run_id,
                "turns_count": len(aborted_metrics.get("turns") or []),
                "summary": str(aborted_metrics.get("summary") or ""),
                "aborted": True,
            }

        final_metrics = await self._mutate_metrics(
            run_id,
            lambda m: _append_output_turn(
                m,
                role=role,
                clean_text=clean_text,
                task_id=task_id,
                clean_files=clean_files,
                model=model,
                agent=agent,
            ),
        )
        await self.store.append_event(
            run_id,
            "run_output",
            {"role": role, "summary": clean_text[:300], "files_changed": clean_files[:15]},
            task_id=task_id,
        )
        return {
            "run_id": run_id,
            "turns_count": len(final_metrics.get("turns") or []),
            "summary": clean_text,
        }
