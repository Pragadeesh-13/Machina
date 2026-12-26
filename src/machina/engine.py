"""High-level Machina control-plane service shared by CLI, FastMCP, and Web UI."""

from __future__ import annotations

import asyncio
import re
import uuid
from contextlib import asynccontextmanager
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
)
from machina.sandbox.docker_runner import DockerRunner
from machina.sandbox.worktree import WorktreeManager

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
        if run is None:
            return False
        metrics = run.baseline_metrics or {}
        return run.status == RunStatus.ABORTED or bool(metrics.get("aborted_by_user"))

    @classmethod
    def _ensure_run_not_aborted(cls, run: RunRecord | None, run_id: str) -> None:
        if cls._is_run_aborted(run):
            raise ValueError(
                f"Run {run_id} was aborted and cannot be modified or resumed."
            )

    @staticmethod
    def _is_fast_run(run: RunRecord | None) -> bool:
        if run is None:
            return False
        metrics = run.baseline_metrics or {}
        return str(metrics.get("mode") or "").strip().lower() == "fast"

    @classmethod
    def _ensure_not_fast_mode(cls, run: RunRecord | None, run_id: str, action: str) -> None:
        if cls._is_fast_run(run):
            raise ValueError(
                f"{action} is disabled for Fast Mode run {run_id} (mode='fast')."
            )

    @classmethod
    def _ensure_execution_allowed(cls, run: RunRecord | None, run_id: str, action: str) -> None:
        if run is None or cls._is_fast_run(run):
            return
        if run.status in (RunStatus.PLANNING, RunStatus.DOR_PENDING, RunStatus.AWAITING_APPROVAL):
            raise ValueError(
                f"{action} is blocked while run {run_id} is in {run.status.value!r} "
                "— approve the plan first."
            )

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
        if run is None:
            return 1
        return max(1, int((run.baseline_metrics or {}).get("iteration") or 1))

    async def _mutate_metrics(
        self,
        run_id: str,
        mutator: Any,
    ) -> dict[str, Any]:
        """Atomically update `baseline_metrics` via Postgres row lock (with InMemory fallback)."""
        if hasattr(self.store, "mutate_run_metrics"):
            return await self.store.mutate_run_metrics(run_id, mutator)
        lock = self._fallback_metrics_locks.setdefault(run_id, asyncio.Lock())
        async with lock:
            run = await self.store.get_run(run_id)
            if run is None:
                raise ValueError(f"Run not found: {run_id}")
            current = dict(run.baseline_metrics or {})
            updated = mutator(current)
            final = current if updated is None else dict(updated)
            await self.store.update_run_metrics(run_id, final)
            return final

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
        """Create a run, persist `.machina/runs/<id>/` artifacts + holdouts, and present the plan for review.

        Planning never runs automated checks or implementation work. The run lands in
        `AWAITING_APPROVAL` with its plan docs ready for the user to inspect and Confirm;
        `approve_run()` then unlocks Wave 0. The planner supplies request-specific
        `definition_of_ready` and `definition_of_done` items which are stored with the plan.
        """
        repo_path = repo_path.resolve()
        rid = run_id or f"run-{uuid.uuid4().hex[:8]}"
        if run_id:
            existing_before = await self.store.get_run(rid)
            self._ensure_run_not_aborted(existing_before, rid)
        dor_items = [str(item).strip() for item in (definition_of_ready or []) if str(item).strip()]
        dod_items = [str(item).strip() for item in (definition_of_done or []) if str(item).strip()]

        try:
            validate_dag(tasks)
        except DAGValidationError as exc:
            raise ValueError(f"Invalid task DAG: {exc}") from exc

        derived_title = (title or "").strip()
        if not derived_title:
            first_line = next(
                (ln.strip().lstrip("#").strip() for ln in intent.splitlines() if ln.strip()),
                "",
            )
            derived_title = first_line or (stories[0].title if stories else rid)
        if len(derived_title) > 60:
            derived_title = derived_title[:57].rstrip() + "..."

        existing_before = await self.store.get_run(rid)
        wm = WorktreeManager(repo_path)
        cfg = load_config(repo_path)
        base_commit = await asyncio.to_thread(wm.resolve_base_commit, cfg.defaults.base_branch)
        branch_title = derived_title if derived_title != rid else (stories[0].title if stories else None)
        prior_pr_merged = bool(
            existing_before is not None
            and (existing_before.baseline_metrics or {}).get("pr_merged")
        )
        existing_branch = (
            existing_before.integration_branch
            if existing_before is not None
            and not prior_pr_merged
            and existing_before.integration_branch
            and existing_before.integration_branch not in ("pending", "fast")
            and await asyncio.to_thread(wm.branch_exists, existing_before.integration_branch)
            else None
        )
        integration_branch = existing_branch or await asyncio.to_thread(
            wm.ensure_integration_branch,
            (
                f"{rid}-r{self._run_iteration(existing_before)}"
                if prior_pr_merged and existing_before is not None
                else rid
            ),
            base_commit,
            title=branch_title,
            profile=profile.value,
        )
        if prior_pr_merged and existing_before is not None and existing_before.pr_url:
            await self.store.set_run_pr_url(rid, "")

        r_dir = run_dir(repo_path, rid)
        h_dir = holdouts_dir(repo_path, rid)
        r_dir.mkdir(parents=True, exist_ok=True)
        h_dir.mkdir(parents=True, exist_ok=True)

        (r_dir / "intent.md").write_text(intent, encoding="utf-8")
        (r_dir / "contract.md").write_text(contract, encoding="utf-8")
        (r_dir / "stories.yaml").write_text(
            yaml.safe_dump([s.model_dump(mode="json") for s in stories], sort_keys=False),
            encoding="utf-8",
        )
        (r_dir / "tasks.yaml").write_text(
            yaml.safe_dump([t.model_dump(mode="json") for t in tasks], sort_keys=False),
            encoding="utf-8",
        )
        (r_dir / "dor.yaml").write_text(
            yaml.safe_dump({"definition_of_ready": dor_items}, sort_keys=False),
            encoding="utf-8",
        )
        (r_dir / "dod.yaml").write_text(
            yaml.safe_dump({"definition_of_done": dod_items}, sort_keys=False),
            encoding="utf-8",
        )
        holdouts_map = dict(holdouts or {})
        h_dir_resolved = h_dir.resolve()
        if existing_before is not None and not holdouts_map and h_dir.exists():
            # Clear stale holdout files from a previous round when new holdouts are deferred.
            import shutil as _shutil

            for child in list(h_dir.iterdir()):
                if child.is_dir():
                    _shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
        for filename, content in holdouts_map.items():
            # Prevent path traversal outside holdouts/
            clean_rel = Path(filename).name if Path(filename).is_absolute() else Path(filename)
            target = (h_dir / clean_rel).resolve()
            if not target.is_relative_to(h_dir_resolved):
                raise ValueError(f"Holdout path escapes holdouts directory: {filename}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

        # Persist DB records (preserve existing baseline_metrics/turns if run was pre-created)
        existing_run = await self.store.get_run(rid)
        preserved_metrics = dict(existing_run.baseline_metrics or {}) if existing_run else {}
        run_rec = RunRecord(
            id=rid,
            title=derived_title,
            repo_path=str(repo_path),
            profile=profile,
            base_commit=base_commit,
            integration_branch=integration_branch,
            status=RunStatus.PLANNING,
            baseline_metrics=preserved_metrics,
        )
        await self.store.create_run(run_rec)
        normalized_stories = [s.model_copy(update={"run_id": rid}) for s in stories]
        if existing_run is not None and hasattr(self.store, "prune_stories_and_tasks"):
            await self.store.prune_stories_and_tasks(
                rid,
                keep_story_ids=[s.id for s in normalized_stories],
                keep_task_ids=[t.id for t in tasks],
            )
        await self.store.upsert_stories(rid, normalized_stories)
        await self.store.create_tasks(rid, tasks)
        await self.store.append_event(
            rid,
            "plan_submitted",
            {
                "profile": profile.value,
                "task_count": len(tasks),
                "holdout_files": list(holdouts_map),
                "holdouts_deferred": not bool(holdouts_map),
            },
        )

        is_fast_submit = self._is_fast_run(existing_run)
        story_lbl = "story" if len(stories) == 1 else "stories"
        task_lbl = "task" if len(tasks) == 1 else "tasks"

        if is_fast_submit:
            await self.approve_run(rid, approved=True)
        else:
            await self.store.update_run_status(rid, RunStatus.AWAITING_APPROVAL)
            await self.store.append_event(rid, "plan_ready_for_review", {})
        effective_title = (
            str(title).strip()
            if title and str(title).strip()
            else (stories[0].title.strip() if stories and stories[0].title else "")
        )
        if effective_title and hasattr(self.store, "update_run_title"):
            await self.store.update_run_title(rid, effective_title[:60])

        def _apply_plan_ready(upd_metrics: dict[str, Any]) -> None:
            if not is_fast_submit:
                upd_metrics["plan_status"] = (
                    "Plan ready — review Stories & ACs / DoR & DoD and click Confirm"
                )
            upd_metrics["definition_of_ready"] = dor_items
            upd_metrics["definition_of_done"] = dod_items
            if holdouts_map:
                upd_metrics["holdouts_status"] = "ready"
                upd_metrics["holdouts_ready_tasks"] = [t.id for t in tasks]
                upd_metrics["holdout_files"] = sorted(holdouts_map.keys())
            else:
                upd_metrics["holdouts_status"] = "pending"
                upd_metrics["holdouts_ready_tasks"] = []
                upd_metrics["holdout_files"] = []
            if effective_title:
                upd_metrics["title_generated"] = True
            upd_metrics.pop("user_approved", None)
            upd_metrics.pop("planned_tasks", None)
            upd_metrics.pop("status_message", None)
            if prior_pr_merged:
                upd_metrics.pop("pr_merged", None)

        await self._mutate_metrics(rid, _apply_plan_ready)
        if not is_fast_submit:
            await self.record_run_output(
                rid,
                (
                    f"Plan is ready (**{len(stories)} {story_lbl}**, **{len(tasks)} {task_lbl}**).\n\n"
                    "Please review the **Stories & ACs** and **DoR & DoD** tabs, then click "
                    "**Confirm** to start execution — or type any changes you want below."
                ),
                role="assistant",
                model="planner",
                agent="planner",
            )
        return {
            "run_id": rid,
            "integration_branch": integration_branch,
            "base_commit": base_commit,
            "status": (RunStatus.RUNNING if is_fast_submit else RunStatus.AWAITING_APPROVAL).value,
            "awaiting_approval": not is_fast_submit,
        }

    async def run_dor(self, run_id: str) -> dict[str, Any]:
        """Run Definition of Ready (DoR) checklist checks in Docker on demand."""
        run = await self.store.get_run(run_id)
        if run is None:
            raise ValueError(f"Run not found: {run_id}")
        self._ensure_run_not_aborted(run, run_id)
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
        run = await self.store.get_run(run_id)
        if run is None:
            raise ValueError(f"Run not found: {run_id}")
        self._ensure_run_not_aborted(run, run_id)
        if not approved:
            await self.store.update_run_status(run_id, RunStatus.ABORTED)
            await self.store.append_event(run_id, "plan_rejected", {})
        else:
            graph = self._run_graph()
            config = {
                "configurable": {
                    "thread_id": run_thread_id(run_id, self._run_iteration(run))
                }
            }
            await graph.ainvoke(
                {"run_id": run.id, "repo_path": run.repo_path},
                config=config,
            )
        run = await self.store.get_run(run_id)
        tasks = await self.store.list_tasks(run_id)
        return {
            "run_id": run_id,
            "status": run.status.value if run else "unknown",
            "ready_tasks": [t.id for t in tasks if t.status == TaskStatus.READY],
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
        run = await self.store.get_run(run_id)
        if run is None:
            raise ValueError(f"Run not found: {run_id}")
        self._ensure_run_not_aborted(run, run_id)
        self._ensure_execution_allowed(run, run_id, "claim_task")

        tasks = await self.store.list_tasks(run_id)
        target: TaskRecord | None = None
        if task_id is None:
            for t in tasks:
                if t.status == TaskStatus.READY:
                    target = t
                    break
            if target is None:
                raise ValueError(f"No READY tasks available in run {run_id}.")
        else:
            target = next((t for t in tasks if t.id == task_id), None)
            if target is None:
                raise ValueError(f"Task {task_id} not found in run {run_id}.")
            if target.status not in (TaskStatus.READY, TaskStatus.IN_PROGRESS):
                raise ValueError(
                    f"Task {task_id} is {target.status.value} and cannot be claimed."
                )

        await self.store.update_task(
            run_id,
            target.id,
            claimed_by=claimed_by,
            model_name=model_name,
            platform=platform,
            status_message="Starting task…",
        )

        graph = self._task_graph()
        config = {
            "configurable": {
                "thread_id": task_thread_id(run_id, target.id, self._run_iteration(run))
            }
        }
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
        r_dir = run_dir(Path(run.repo_path), run_id)
        contract_text = (
            (r_dir / "contract.md").read_text(encoding="utf-8")
            if (r_dir / "contract.md").exists()
            else ""
        )
        stories = await self.store.list_stories(run_id)
        story_summary = [
            f"{story.id}: {story.title} — {story.story_text}"
            for story in stories
        ]
        ac_summary = [
            f"{ac.id}: Given {ac.given}, When {ac.when}, Then {ac.then}"
            for story in stories
            for ac in story.acceptance_criteria
        ]

        return {
            "run_id": run_id,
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
        if not (
            last is not None
            and last.get("role") == "status"
            and last.get("agent") == agent
            and (last.get("task_id") or "") == clean_task
            and last.get("text") == text
        ):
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
        """Persist a live milestone update from the working agent (Activity + Conversation).

        Pass `task_id=""` for parent/executor wave-level updates that are not tied to one task.
        """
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
        run = await self.store.get_run(run_id)
        if run is None:
            raise ValueError(f"Run not found: {run_id}")
        self._ensure_run_not_aborted(run, run_id)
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
        """Persist hidden holdout tests for a run (optionally scoped to one task) and mark ready.

        Called by the Tester agent (running on the warm Plan thread in parallel with Exec).
        Validates every path stays strictly inside `.machina/runs/<id>/holdouts/`.
        """
        run = await self.store.get_run(run_id)
        if run is None:
            raise ValueError(f"Run not found: {run_id}")
        self._ensure_run_not_aborted(run, run_id)
        self._ensure_execution_allowed(run, run_id, "submit_holdouts")
        h_dir = holdouts_dir(Path(run.repo_path), run_id)
        h_dir.mkdir(parents=True, exist_ok=True)
        h_dir_resolved = h_dir.resolve()
        written: list[str] = []
        for filename, content in (holdouts or {}).items():
            clean_rel = Path(Path(filename).name) if Path(filename).is_absolute() else Path(filename)
            target = (h_dir / clean_rel).resolve()
            if not target.is_relative_to(h_dir_resolved):
                raise ValueError(f"Holdout path escapes holdouts directory: {filename}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            written.append(clean_rel.as_posix())

        tasks = await self.store.list_tasks(run_id)
        all_task_ids = [t.id for t in tasks]

        def _apply_holdouts(metrics: dict[str, Any]) -> None:
            ready_set = {
                str(tid) for tid in (metrics.get("holdouts_ready_tasks") or []) if str(tid)
            }
            if task_id and str(task_id).strip():
                clean_tid = str(task_id).strip()
                ready_set.add(clean_tid)
                by_task = dict(metrics.get("holdouts_by_task") or {})
                existing = {str(f) for f in (by_task.get(clean_tid) or []) if str(f)}
                existing.update(written)
                by_task[clean_tid] = sorted(existing)
                metrics["holdouts_by_task"] = by_task
            else:
                ready_set.update(all_task_ids)
            files_set = {str(f) for f in (metrics.get("holdout_files") or []) if str(f)}
            files_set.update(written)
            metrics["holdouts_ready_tasks"] = sorted(ready_set)
            metrics["holdout_files"] = sorted(files_set)
            all_ready = bool(all_task_ids) and all(tid in ready_set for tid in all_task_ids)
            metrics["holdouts_status"] = "ready" if all_ready else "writing"
            workers = dict(metrics.get("holdouts_workers") or {})
            w_key = f"holdouts {task_id.strip()}" if task_id and task_id.strip() else "tester"
            workers[w_key] = f"✓ {len(written)} holdout file(s) ready"
            metrics["holdouts_workers"] = workers

        final_metrics = await self._mutate_metrics(run_id, _apply_holdouts)
        ready_list = list(final_metrics.get("holdouts_ready_tasks") or [])
        all_ready = bool(all_task_ids) and all(tid in ready_list for tid in all_task_ids)
        await self.store.append_event(
            run_id,
            "holdouts_submitted",
            {
                "task_id": (task_id or "").strip(),
                "files": written,
                "ready_tasks": ready_list,
                "all_ready": all_ready,
            },
            task_id=(task_id or "").strip() or None,
        )
        return {
            "run_id": run_id,
            "task_id": (task_id or "").strip() or None,
            "files": written,
            "ready_tasks": ready_list,
            "all_ready": all_ready,
            "holdouts_status": final_metrics["holdouts_status"],
        }

    @staticmethod
    def _summarize_failure_trace(trace: str) -> str:
        """Return a clean, user-friendly label for which verification gate failed."""
        raw = (trace or "").strip()
        if not raw:
            return ""
        gate_labels = {
            "lint": "Lint check failed",
            "typecheck": "Typecheck failed",
            "test": "Unit tests failed",
            "holdout": "Holdout tests failed",
            "benchmark": "Benchmark target missed",
            "bugfix_red_first": "Bugfix repro check failed",
            "baseline_test": "Baseline tests failed",
        }
        low = raw.lower()
        if "timed out" in low:
            return "Docker verification timed out"
        failed_labels: list[str] = []
        for ln in raw.splitlines():
            m = re.match(r"^===\s*([a-zA-Z0-9_-]+)\s*\(exit\s+(\d+)\)\s*===$", ln.strip())
            if not m:
                continue
            gate_key = m.group(1).lower()
            exit_code = int(m.group(2))
            if exit_code in (125, 126, 127):
                lbl = "Docker environment error"
            else:
                lbl = gate_labels.get(gate_key, f"{m.group(1)} check failed")
            if lbl not in failed_labels:
                failed_labels.append(lbl)
        return ", ".join(failed_labels) if failed_labels else "Docker verification failed"

    async def verify_task(self, run_id: str, task_id: str) -> dict[str, Any]:
        """Resume a task's `task_graph` to run the Docker DoD gate."""
        run = await self.store.get_run(run_id)
        if run is None:
            raise ValueError(f"Run not found: {run_id}")
        self._ensure_run_not_aborted(run, run_id)
        self._ensure_execution_allowed(run, run_id, "verify_task")
        metrics = dict(run.baseline_metrics or {})
        holdouts_status = str(metrics.get("holdouts_status") or "").strip().lower()
        ready_tasks = {str(tid) for tid in (metrics.get("holdouts_ready_tasks") or []) if str(tid)}
        if holdouts_status in ("pending", "writing") and task_id not in ready_tasks:
            wait_msg = f"Waiting for holdout tests ({task_id})…"
            await self.update_task_status(run_id, task_id, wait_msg)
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
        if task_before.status not in (
            TaskStatus.IN_PROGRESS,
            TaskStatus.VERIFIED,
        ):
            raise ValueError(
                f"Task {task_id} must be claimed (IN_PROGRESS) before verify_task "
                f"(currently {task_before.status.value})."
            )
        attempts_before = task_before.attempts
        max_retries = int(task_before.max_retries or 0)
        attempt_num = attempts_before + 1
        start_msg = (
            "Checking quality & acceptance tests…"
            if attempt_num <= 1
            else f"Retrying quality & acceptance checks (attempt {attempt_num})…"
        )
        await self.update_task_status(run_id, task_id, start_msg)
        graph = self._task_graph()
        config = {
            "configurable": {
                "thread_id": task_thread_id(run_id, task_id, self._run_iteration(run))
            }
        }
        state = await graph.ainvoke(Command(resume={"action": "verify"}), config=config)
        passed = bool(state.get("dod_passed"))
        if passed:
            status_msg = "Verified — ready to merge"
        else:
            attempts_now = int(state.get("attempts") or attempt_num)
            raw_max = state.get("max_retries")
            max_now = int(raw_max if raw_max is not None else max_retries)
            reason = self._summarize_failure_trace(str(state.get("sanitized_trace") or ""))
            reason_suffix = f" ({reason})" if reason else ""
            if max_now <= 0 or attempts_now < max_now:
                status_msg = (
                    f"Verification failed on attempt {attempts_now}"
                    f"{reason_suffix} — retrying…"
                )
            else:
                status_msg = (
                    f"Verification failed on attempt {attempts_now}"
                    f"{reason_suffix} — escalating for manual fix…"
                )
        await self.update_task_status(run_id, task_id, status_msg)
        task = await self.store.get_task(run_id, task_id)
        return {
            "run_id": run_id,
            "task_id": task_id,
            "passed": passed,
            "gate_id": state.get("last_gate_id"),
            "status": task.status.value if task else state.get("status"),
            "attempts": task.attempts if task else state.get("attempts", 0),
            "max_retries": task.max_retries if task else state.get("max_retries", 3),
            "scope_warnings": state.get("scope_warnings", []),
            "sanitized_trace": state.get("sanitized_trace", ""),
        }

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
        run = await self.store.get_run(run_id)
        if run is None:
            raise ValueError(f"Run not found: {run_id}")
        clean_id = " ".join(str(task_id or "").split())[:20]
        clean_title = " ".join(str(title or "").split())[:200]
        if self._is_run_aborted(run):
            return {
                "run_id": run_id,
                "task_id": clean_id,
                "title": clean_title,
                "aborted": True,
            }
        if not clean_id or not clean_title:
            raise ValueError("task_id and title are required.")
        item = {
            "id": clean_id,
            "title": clean_title,
            "description": str(description or "").strip()[:4000],
            "depends_on": [str(dep).strip() for dep in (depends_on or []) if str(dep).strip()],
            "allowed_files": [
                str(path).strip() for path in (allowed_files or []) if str(path).strip()
            ],
        }
        metrics = dict(run.baseline_metrics or {})
        planned = [
            dict(existing)
            for existing in (metrics.get("planned_tasks") or [])
            if isinstance(existing, dict)
        ]
        existing_idx = next(
            (i for i, existing in enumerate(planned) if existing.get("id") == clean_id),
            None,
        )
        if existing_idx is None:
            planned.append(item)
        else:
            planned[existing_idx] = item
        metrics["planned_tasks"] = planned[-100:]
        is_fast = self._is_fast_run(run)
        default_msg = (
            f"Assigned {clean_id}: {clean_title}"
            if is_fast
            else f"Drafted task {clean_id}: {clean_title}"
        )
        status_text = " ".join(str(message or default_msg).splitlines()).strip()[:260]
        if status_text:
            metrics["status_message"] = status_text
            self._append_status_turn(
                metrics,
                agent="beyonder" if is_fast else "planner",
                task_id=None,
                text=status_text,
            )
        await self.store.update_run_metrics(run_id, metrics)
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
        return {
            "run_id": run_id,
            "task_id": clean_id,
            "title": clean_title,
            "planned_tasks": len(metrics["planned_tasks"]),
        }

    async def resume_escalated_task(
        self,
        run_id: str,
        task_id: str,
        *,
        action: str,
        extra_retries: int = 2,
    ) -> dict[str, Any]:
        """Resolve a `human_escalation` interrupt (`grant_retries`, `manual_fix`, or `abort`)."""
        run = await self.store.get_run(run_id)
        if run is None:
            raise ValueError(f"Run not found: {run_id}")
        self._ensure_run_not_aborted(run, run_id)
        graph = self._task_graph()
        config = {
            "configurable": {
                "thread_id": task_thread_id(run_id, task_id, self._run_iteration(run))
            }
        }
        state = await graph.ainvoke(
            Command(resume={"action": action, "extra_retries": extra_retries}),
            config=config,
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
        run = await self.store.get_run(run_id)
        if run is None:
            raise ValueError(f"Run not found: {run_id}")
        self._ensure_run_not_aborted(run, run_id)
        graph = self._task_graph()
        config = {
            "configurable": {
                "thread_id": task_thread_id(run_id, task_id, self._run_iteration(run))
            }
        }
        await graph.ainvoke(
            Command(resume={"action": "release", "reason": reason}),
            config=config,
        )
        task = await self.store.get_task(run_id, task_id)
        return {
            "run_id": run_id,
            "task_id": task_id,
            "status": task.status.value if task else "ready",
            "reason": reason,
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
            run = await self.store.get_run(run_id)
            task = await self.store.get_task(run_id, task_id)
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

            repo_path = Path(run.repo_path)
            wm = WorktreeManager(repo_path)
            wt_path = Path(task.worktree_path)

            await asyncio.to_thread(
                wm.commit_all, wt_path, f"machina({run_id}): complete task {task_id}"
            )
            await self.store.update_run_status(run_id, RunStatus.INTEGRATING)
            await self.update_task_status(run_id, task_id, "Merging into integration branch…")
            pre_merge_sha = await asyncio.to_thread(wm.branch_head_sha, run.integration_branch)
            merged_sha = await asyncio.to_thread(
                wm.merge_task_branch,
                run_id,
                task_id,
                task.branch_name,
                run.integration_branch,
            )

            if run_integration_check:
                cfg = load_config(repo_path)
                all_tasks_now = await self.store.list_tasks(run_id)
                merged_or_current = {
                    t.id for t in all_tasks_now if t.status == TaskStatus.MERGED
                } | {task_id}
                all_task_ids_now = {t.id for t in all_tasks_now}
                # Scope intermediate integration checks to tasks merged so far;
                # once all tasks are merged, pass None to run the entire holdouts dir.
                int_holdout_scope = (
                    None
                    if all_task_ids_now and all_task_ids_now.issubset(merged_or_current)
                    else merged_or_current
                )
                int_branch, int_wt = await asyncio.to_thread(
                    wm.create_worktree,
                    run_id,
                    f"_int_{task_id}",
                    run.integration_branch,
                )
                try:
                    gate = await asyncio.to_thread(
                        evaluate_dod,
                        run_id=run_id,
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
                            f"Integration check failed after merging {task_id}:\n{gate.sanitized_trace}"
                        )
                finally:
                    await asyncio.to_thread(
                        wm.remove_worktree, int_wt, branch_name=int_branch, delete_branch=True
                    )

            latest_before_finish = await self.store.get_run(run_id)
            self._ensure_run_not_aborted(latest_before_finish, run_id)

            await asyncio.to_thread(
                wm.remove_worktree, wt_path, branch_name=task.branch_name, delete_branch=True
            )
            await self.store.update_task(
                run_id,
                task_id,
                status=TaskStatus.MERGED,
                status_message="Verified & merged into integration branch",
            )
            await self.store.append_event(
                run_id,
                "task_merged",
                {"merged_sha": merged_sha},
                task_id=task_id,
            )

            refreshed_tasks_pre = await self.store.list_tasks(run_id)
            if not (defer_finalize and is_dag_complete(refreshed_tasks_pre)):
                graph = self._run_graph()
                config = {
                    "configurable": {
                        "thread_id": run_thread_id(run_id, self._run_iteration(run))
                    }
                }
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
        run = await self.store.get_run(run_id)
        if run is None:
            raise ValueError(f"Run not found: {run_id}")

        existing_metrics = dict(run.baseline_metrics or {})
        if self._is_run_aborted(run):
            return {
                "run_id": run_id,
                "status": RunStatus.ABORTED.value,
                "summary": str(existing_metrics.get("summary") or ""),
                "pr_url": run.pr_url,
                "files_changed": existing_metrics.get("files_changed") or [],
            }
        status_key = status.strip().lower()
        status_map = {
            "completed": RunStatus.COMPLETED,
            "done": RunStatus.COMPLETED,
            "failed": RunStatus.FAILED,
            "aborted": RunStatus.ABORTED,
        }
        if status_key not in status_map:
            raise ValueError(
                f"Invalid status {status!r}; expected 'completed', 'failed', or 'aborted'"
            )
        target_status = status_map[status_key]

        metrics = dict(run.baseline_metrics or {})
        metrics["mode"] = "fast"
        clean_summary = summary.strip()[:2000]
        metrics["summary"] = clean_summary
        metrics["completed_via"] = "mcp"
        metrics["status_message"] = (
            "Ready for follow-up"
            if target_status == RunStatus.COMPLETED
            else f"Burst {target_status.value}"
        )
        clean_files = [f.strip() for f in (files_changed or []) if f and f.strip()]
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

        await self.store.update_run_metrics(run_id, metrics)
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

    async def update_fast_status(
        self, run_id: str, message: str, *, worker: str = ""
    ) -> dict[str, Any]:
        """Update the live status message for a planning run or Fast Mode burst.

        Optional `worker` labels a parallel planning subagent (e.g. `story S1`,
        `contract`, `holdouts AC-1..AC-3`) so its progress is rendered separately.
        """
        run = await self.store.get_run(run_id)
        if run is None:
            raise ValueError(f"Run not found: {run_id}")
        clean = " ".join(message.strip().splitlines())[:240]
        clean_worker = " ".join(str(worker or "").strip().splitlines())[:40]
        metrics = dict(run.baseline_metrics or {})
        if self._is_run_aborted(run):
            return {
                "run_id": run_id,
                "status_message": str(metrics.get("status_message") or "User aborted run"),
            }
        if run.integration_branch == "fast":
            metrics["mode"] = "fast"
        is_fast_mode = run.integration_branch == "fast" or self._is_fast_run(run)
        turn_text = f"[{clean_worker}] {clean}" if clean_worker else clean
        is_title_worker = clean_worker.lower() in ("title", "title agent", "title subagent")
        if is_title_worker:
            # Title subagent runs silently in the background; never clutter UI cards or exec status.
            return {"run_id": run_id, "status_message": str(metrics.get("status_message") or "")}
        orch_lane: str | None = None
        if clean_worker and is_fast_mode and is_orchestrator_worker_label(clean_worker):
            # Lane-level Orchestrator updates belong only in the centered header, never as
            # agent cards/tasks or Conversation entries.
            orch_lane = worker_lane(clean_worker)
            raw_orch_status = metrics.get("orchestrator_status")
            orch_status = dict(raw_orch_status) if isinstance(raw_orch_status, dict) else {}
            orch_status[orch_lane] = clean[:160]
            metrics["orchestrator_status"] = orch_status
            status_seq = int(metrics.get("fast_status_seq") or 0) + 1
            metrics["fast_status_seq"] = status_seq
            orch_seq = dict(metrics.get("orchestrator_status_seq") or {})
            orch_seq[orch_lane] = status_seq
            metrics["orchestrator_status_seq"] = orch_seq
        elif clean_worker:
            # Lightweight producer -> consumer order enforcement for streaming planning.
            if (
                run.status == RunStatus.PLANNING
                and not self._is_fast_run(run)
                and run.integration_branch != "fast"
            ):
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
                    if "dor" in tokens or "dod" in tokens:
                        pipeline["dor_dod"] = int(pipeline.get("dor_dod") or 0) + 1
                    else:
                        pipeline["contract_dag"] = int(pipeline.get("contract_dag") or 0) + 1
                metrics["plan_pipeline"] = pipeline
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
        metrics["status_message"] = turn_text if clean_worker else clean
        if is_fast_mode:
            low_clean = clean.lower()
            if (
                not clean_worker
                and (("recording" in low_clean and "video" in low_clean) or "creating pr" in low_clean)
            ):
                workers = dict(metrics.get("planning_workers") or {})
                for wk, wv in list(workers.items()):
                    text_v = str(wv or "").strip()
                    if text_v and "✓" not in text_v and "✗" not in text_v:
                        workers[wk] = f"✓ {text_v}"[:160]
                if workers:
                    metrics["planning_workers"] = workers
            low_w = clean_worker.lower()
            fast_agent = (
                "beyonder"
                if any(tok in low_w for tok in ("beyonder", "review", "slop"))
                else (
                    "tester"
                    if any(tok in low_w for tok in ("test", "holdout", "qa"))
                    else "executor"
                )
            )
            if orch_lane is None:
                self._append_status_turn(
                    metrics, agent=fast_agent, task_id=None, text=turn_text
                )
            if clean_worker and orch_lane is None:
                m_tid = re.search(r"\b(T\d+)\b", clean_worker, flags=re.IGNORECASE)
                if m_tid is not None:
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
        else:
            self._append_status_turn(
                metrics, agent="planner", task_id=None, text=turn_text
            )
        await self.store.update_run_metrics(run_id, metrics)
        await self.store.append_event(
            run_id,
            "fast_status",
            {"message": clean, **({"worker": clean_worker} if clean_worker else {})},
        )
        return {"run_id": run_id, "status_message": metrics["status_message"]}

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
        run = await self.store.get_run(run_id)
        if run is None:
            raise ValueError(f"Run not found: {run_id}")
        clean_text = summary.strip()[:4000]
        clean_files = [f.strip() for f in (files_changed or []) if f and f.strip()]
        metrics = dict(run.baseline_metrics or {})
        if self._is_run_aborted(run):
            return {
                "run_id": run_id,
                "turns_count": len(metrics.get("turns") or []),
                "summary": str(metrics.get("summary") or ""),
                "aborted": True,
            }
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
                "model": (model or str(metrics.get("model") or "")),
                "agent": clean_agent,
            }
        )
        metrics["turns"] = turns[-120:]
        if role == "assistant" and clean_text:
            metrics["summary"] = clean_text
        await self.store.update_run_metrics(run_id, metrics)
        await self.store.append_event(
            run_id,
            "run_output",
            {"role": role, "summary": clean_text[:300], "files_changed": clean_files[:15]},
            task_id=task_id,
        )
        return {
            "run_id": run_id,
            "turns_count": len(metrics["turns"]),
            "summary": clean_text,
        }
