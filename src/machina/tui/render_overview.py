"""Overview tab, pipeline stages, orchestrator grid, shimmer, and conversation renderers."""

from __future__ import annotations

import contextlib
import math
import re
from datetime import UTC, datetime
from typing import Any, ClassVar

from rich.console import Group, RenderableType
from rich.markdown import Markdown
from rich.padding import Padding
from rich.rule import Rule
from rich.table import Table
from rich.text import Text
from textual.widgets import Static

from machina.engine import is_orchestrator_worker_label, worker_lane
from machina.models import (
    GateType,
    RunRecord,
    RunStatus,
    TaskRecord,
    TaskStatus,
    get_run_mode_policy,
)
from machina.tui.theme import _BRAND_PURPLE

_FAST_DONE_RE = re.compile(
    r"^\s*(?:done|passed|completed|finished|merged)\b|\b(?:tests?\s+passed|all\s+passed)\b"
)


class OverviewRenderMixin:
    """Mixin rendering the Overview tab, pipeline progress, orchestrator grid, and conversation."""

    _SHIMMER_PALETTES: ClassVar[dict[str, tuple[str, str, str, str, str]]] = {
        "purple": ("#f4f4f5", "#ddd6fe", "#a78bfa", _BRAND_PURPLE, "#71717a"),
        "cyan": ("#ecfeff", "#a5f3fc", "#22d3ee", "#0e7490", "#155e75"),
        "amber": ("#fffbeb", "#fde68a", "#fbbf24", "#b45309", "#78350f"),
    }

    # --- Turn reveal & shimmer helpers ---

    def _visible_turns_for(self, active: RunRecord) -> int:
        turns = (active.baseline_metrics or {}).get("turns") or []
        total = len([t for t in turns if isinstance(t, dict)])
        if self._injected_store is not None:
            return total
        shown = self._revealed_turns.get(active.id)
        if shown is None:
            shown = total
            self._revealed_turns[active.id] = shown
        return min(shown, total)

    def _advance_turn_reveal(self) -> None:
        """Reveal newly arrived planner/executor updates one at a time."""
        if self._new_run_page:
            return
        active = self._active_run()
        if active is None:
            return
        turns = (active.baseline_metrics or {}).get("turns") or []
        total = len([t for t in turns if isinstance(t, dict)])
        shown = self._revealed_turns.get(active.id)
        if shown is None:
            self._revealed_turns[active.id] = total
            return
        if shown < total:
            self._revealed_turns[active.id] = shown + 1
            if self.active_tab in ("overview", "stories", "gates"):
                self._render_live_board(force=True)

    def _should_shimmer_overview(self, active: RunRecord | None) -> bool:
        if self.active_tab != "overview" or active is None:
            return False
        if not self._is_completed_run(active):
            return True
        return (
            active.status == RunStatus.COMPLETED
            and self._display_pct.get(active.id, 100.0) < 100.0
        )

    def _tick_shimmer(self) -> None:
        ongoing, _ = self._partition_runs()
        has_ongoing = bool(ongoing)
        active = self._active_run()
        render_overview = self._should_shimmer_overview(active)
        render_ask = (
            self._ask_session_active and not self._new_run_page and self._is_ask_turn_active()
        )
        if not has_ongoing and not render_overview and not render_ask:
            return
        self._shimmer_frame += 1
        with self.batch_update():
            if has_ongoing:
                self._update_sidebar()
            if not (self._ask_session_active and not self._new_run_page):
                self._sync_tab_shimmer(active)
            if render_overview or render_ask:
                self._render_live_board()
        with contextlib.suppress(Exception):
            self._driver.write("\x1b[?25l")

    def _is_verifying_active(self, active: RunRecord | None) -> bool:
        if active is None or self._is_completed_run(active):
            return False
        if active.status not in (RunStatus.RUNNING, RunStatus.INTEGRATING):
            return False
        return any(t.status == TaskStatus.IN_PROGRESS for t in self.active_tasks) or any(
            st == "verifying" for st, _ in self._resolve_ac_proofs(active).values()
        )

    def _sync_agile_tab_shimmer(self, active: RunRecord | None, verifying: bool) -> None:
        stories_tab = self.query_one("#tab-stories", Static)
        gates_tab = self.query_one("#tab-gates", Static)
        show_agile = get_run_mode_policy(active).show_agile_tabs
        stories_tab.display = show_agile
        gates_tab.display = show_agile
        if verifying:
            stories_tab.update(
                self._shimmer_text("Stories & ACs", self._shimmer_frame, dots=False, palette="cyan")
            )
            gates_tab.update(
                self._shimmer_text("DoR & DoD", self._shimmer_frame, dots=False, palette="amber")
            )
        else:
            stories_tab.update("Stories & ACs")
            gates_tab.update("DoR & DoD")

    def _sync_diff_pr_tab_highlights(self, active: RunRecord | None, metrics: dict[str, Any]) -> None:
        diff_tab = self.query_one("#tab-diff", Static)
        pr_tab = self.query_one("#tab-pr", Static)
        has_pr_url = active is not None and bool(active.pr_url or metrics.get("pr_url"))
        has_diff_update = active is not None and (
            bool(metrics.get("files_changed") or [])
            or any(t.status in (TaskStatus.VERIFIED, TaskStatus.MERGED) for t in self.active_tasks)
            or (self._is_completed_run(active) and has_pr_url)
        )
        diff_tab.set_class(has_diff_update, "-diff-ready")
        diff_tab.update(Text("Diff", style="bold #22d3ee") if has_diff_update else "Diff")

        pr_activity = self._activity_indicator(active) if active is not None else None
        pr_tab.set_class(has_pr_url and pr_activity is None, "-pr-ready")
        if pr_activity is not None:
            palette = "amber" if pr_activity[1] == "#fbbf24" else "purple"
            pr_tab.update(self._shimmer_text("PR", self._shimmer_frame, dots=False, palette=palette))
        elif has_pr_url:
            pr_tab.update(Text("PR", style="bold #a6e3a1"))
        else:
            pr_tab.update("PR")

    def _sync_tab_shimmer(self, active: RunRecord | None) -> None:
        """Animate review-tab labels while active and highlight Diff/PR once updated."""
        with contextlib.suppress(Exception):
            conv_tab = self.query_one("#tab-conversation", Static)
            conv_tab.display = False
            conv_tab.set_class(False, "-active")
            for base_tab in ("overview", "events", "diff", "report", "pr"):
                self.query_one(f"#tab-{base_tab}", Static).display = True
            self._sync_agile_tab_shimmer(active, self._is_verifying_active(active))
            metrics = (active.baseline_metrics or {}) if active is not None else {}
            self._sync_diff_pr_tab_highlights(active, metrics)

    @staticmethod
    def _model_icon(model_name: str | None) -> str:
        if not model_name:
            return "◈"
        low = model_name.lower()
        if "gemini" in low:
            return "✦"
        if "claude" in low:
            return "◆"
        if any(k in low for k in ("gpt", "codex", "o1", "o3", "o4")):
            return "◎"
        return "◈"

    @classmethod
    def _shimmer_text(
        cls, label: str, frame: int, *, dots: bool = True, palette: str = "purple"
    ) -> Text:
        """Render an active label with a smooth, even shimmer sweep."""
        clean_label = label.rstrip(".…") if dots else label
        suffix = "." * ((frame // 4) % 3 + 1) if dots else ""
        full = f"{clean_label}{suffix}"
        base_len = len(clean_label) + (3 if dots else 0)
        span = base_len + 8
        peak = (frame % span) - 3
        colors = cls._SHIMMER_PALETTES.get(palette, cls._SHIMMER_PALETTES["purple"])
        txt = Text()
        for i, ch in enumerate(full):
            dist = abs(i - peak)
            txt.append(ch, style=colors[dist] if dist < 4 else colors[4])
        return txt

    # --- Timing & pipeline progress helpers ---

    def _is_verifying_now(self) -> bool:
        """Return True if any in-progress task is actively running quality/DoD verification."""
        for t in self.active_tasks:
            if t.status != TaskStatus.IN_PROGRESS:
                continue
            msg = (t.status_message or "").lower()
            if "checking quality" in msg or "verifying" in msg:
                return True
        return False

    def _is_merging_now(self, active: RunRecord) -> bool:
        """Return True if the run is integrating or any task status mentions merging."""
        if active.status == RunStatus.INTEGRATING:
            return True
        return any("merging" in (t.status_message or "").lower() for t in self.active_tasks)

    def _smooth_progress_pct(self, active: RunRecord, target_pct: float) -> int:
        """Ease displayed progress smoothly & monotonically toward target_pct."""
        rid = active.id
        clamped = max(0.0, min(100.0, float(target_pct)))
        prev = self._display_pct.get(rid)
        if active.status == RunStatus.COMPLETED:
            if prev is None:
                self._display_pct[rid] = 100.0
                return 100
            if prev < 100.0:
                nxt = min(100.0, prev + max(4.0, (100.0 - prev) * 0.45))
                self._display_pct[rid] = nxt
                return round(nxt)
            return 100
        if active.status in (RunStatus.FAILED, RunStatus.ABORTED):
            held = prev if prev is not None else clamped
            self._display_pct[rid] = held
            return round(held)
        if active.status == RunStatus.PLANNING and prev is not None and prev >= 99.0:
            prev = None
        if prev is None:
            self._display_pct[rid] = clamped
            return round(clamped)
        goal = max(prev, min(99.0, clamped))
        nxt = goal if goal - prev <= 0.2 else min(goal, prev + max(0.4, (goal - prev) * 0.25))
        self._display_pct[rid] = nxt
        return min(99, max(0, round(nxt)))

    @staticmethod
    def _format_elapsed(start: datetime | None, end: datetime | None = None) -> str:
        if start is None:
            return "—"
        if end is None:
            end = datetime.now(UTC) if start.tzinfo is not None else datetime.now()
        secs = max(0, int((end - start).total_seconds()))
        if secs < 60:
            return f"{secs}s"
        mins, rem = divmod(secs, 60)
        if mins < 60:
            return f"{mins}m {rem:02d}s"
        hrs, mins = divmod(mins, 60)
        return f"{hrs}h {mins:02d}m"

    @staticmethod
    def _format_stage_duration(seconds: int) -> str:
        seconds = max(0, int(seconds))
        if seconds >= 60:
            return f"{seconds // 60}m {seconds % 60:02d}s"
        return f"{seconds}s"

    @staticmethod
    def _diff_secs(start: datetime | None, end: datetime | None) -> int | None:
        if start is None:
            return None
        if end is None:
            end = datetime.now(UTC) if start.tzinfo is not None else datetime.now()
        return max(0, int((end - start).total_seconds()))

    @staticmethod
    def _event_ts(events: list[Any], types: tuple[str, ...]) -> datetime | None:
        for ev in events:
            ts = getattr(ev, "created_at", None)
            if getattr(ev, "event_type", None) in types and ts is not None:
                return ts
        return None

    def _estimate_sprint_seconds(
        self, t_claim: datetime | None, t_merge: datetime | None, dod_ms: int
    ) -> int | None:
        task_secs = 0
        for t in self.active_tasks:
            if t.started_at is None:
                continue
            end_ts = None if t.status == TaskStatus.IN_PROGRESS else t.updated_at
            d = self._diff_secs(t.started_at, end_ts)
            if d is not None:
                task_secs += d
        if task_secs > 0:
            return task_secs
        if t_claim is not None:
            return self._diff_secs(t_claim, t_merge)
        return max(1, round(dod_ms / 1000)) if dod_ms > 0 else None

    def _stage_duration_from_events(self, active: RunRecord) -> dict[str, int | None]:
        events_asc = list(reversed(self.active_events))
        dod_ms = sum(g.duration_ms for g in self.active_gates if g.gate_type == GateType.DOD)
        int_ms = sum(g.duration_ms for g in self.active_gates if g.gate_type == GateType.INTEGRATION)
        t_approve = self._event_ts(events_asc, ("run_approved", "dor_approved"))
        t_exec = self._event_ts(events_asc, ("exec_dispatched",))
        t_claim = self._event_ts(events_asc, ("task_claimed",))
        t_merge = self._event_ts(self.active_events, ("task_merged",))
        t_done = self._event_ts(self.active_events, ("run_completed",)) or (
            active.updated_at if self._is_completed_run(active) else None
        )
        plan_end = t_approve or (
            active.updated_at if active.status in (RunStatus.RUNNING, RunStatus.COMPLETED) else None
        )
        return {
            "PLAN": self._diff_secs(active.created_at, plan_end),
            "EXEC": self._diff_secs(t_approve, t_exec) if t_approve and t_exec else None,
            "SPRINT": self._estimate_sprint_seconds(t_claim, t_merge, dod_ms),
            "DoD": max(1, round(dod_ms / 1000)) if dod_ms > 0 else None,
            "MERGE": max(1, round(int_ms / 1000)) if int_ms > 0 else self._diff_secs(t_merge, t_done),
            "DONE": self._diff_secs(t_merge or active.created_at, t_done),
        }

    def _stage_seconds(self, active: RunRecord) -> dict[str, int | None]:
        """Estimate per-stage duration in seconds from gates, events, and task timestamps."""
        if self._is_fast_run(active):
            end_ts = active.updated_at if self._is_completed_run(active) else None
            return {
                "BURST": self._diff_secs(active.created_at, end_ts),
                "DONE": 0 if active.status == RunStatus.COMPLETED else None,
            }
        return self._stage_duration_from_events(active)

    # --- Decomposed _pipeline_stages ---

    @staticmethod
    def _round_clock_anchor(active: RunRecord, now_utc: datetime) -> tuple[datetime, float]:
        metrics = active.baseline_metrics or {}
        created = active.created_at or now_utc
        if int(metrics.get("iteration") or 1) > 1 and metrics.get("round_started_at"):
            with contextlib.suppress(ValueError, TypeError):
                created = datetime.fromisoformat(str(metrics["round_started_at"]))
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        return created, max(0.0, (now_utc - created).total_seconds())

    @staticmethod
    def _fast_round_status_turns(metrics: dict[str, Any]) -> list[dict[str, Any]]:
        raw_turns = [t for t in (metrics.get("turns") or []) if isinstance(t, dict)]
        last_div = max(
            (i for i, t in enumerate(raw_turns) if str(t.get("role") or "").lower() == "divider"),
            default=-1,
        )
        round_turns = raw_turns[last_div + 1 :] if last_div >= 0 else raw_turns
        return [t for t in round_turns if str(t.get("role") or "").lower() == "status"]

    def _fast_pipeline_stages(
        self, active: RunRecord, elapsed_s: float
    ) -> tuple[int, list[tuple[str, str]]]:
        terminal_map = {
            RunStatus.COMPLETED: (100.0, [("BURST", "done"), ("DONE", "done")]),
            RunStatus.FAILED: (0.0, [("BURST", "fail"), ("DONE", "fail")]),
            RunStatus.ABORTED: (0.0, [("BURST", "fail"), ("DONE", "pending")]),
        }
        if active.status in terminal_map:
            pct_val, stages = terminal_map[active.status]
            return self._smooth_progress_pct(active, pct_val), stages

        metrics = active.baseline_metrics or {}
        turns = self._fast_round_status_turns(metrics)
        done_turns = sum(1 for t in turns if "✓" in str(t.get("text") or ""))
        title_bonus = 6.0 if bool(metrics.get("title_generated")) else 0.0
        dispatched = any(str(getattr(ev, "event_type", "")) == "fast_burst_dispatched" for ev in self.active_events)
        dispatched_bonus = 6.0 if dispatched else 2.0
        milestone_pct = min(86.0, dispatched_bonus + title_bonus + len(turns) * 9.0 + done_turns * 11.0)
        time_creep = 72.0 * (1.0 - math.exp(-elapsed_s / 48.0))
        target = min(94.0, max(milestone_pct, time_creep * 0.55 + milestone_pct * 0.65))
        return self._smooth_progress_pct(active, target), [("BURST", "active"), ("DONE", "pending")]

    @staticmethod
    def _resolve_plan_stage_state(
        active: RunRecord,
        metrics: dict[str, Any],
        dor_gates: list[Any],
        dod_gates: list[Any],
        *,
        in_flight: bool,
        any_failed: bool,
    ) -> str:
        has_post_plan_work = bool(
            in_flight
            or any_failed
            or dod_gates
            or metrics.get("exec_thread_id")
            or metrics.get("tester_thread_id")
            or metrics.get("holdouts_ready_tasks")
        )
        plan_completed = active.status in (
            RunStatus.RUNNING,
            RunStatus.INTEGRATING,
            RunStatus.COMPLETED,
        ) or (active.status in (RunStatus.FAILED, RunStatus.ABORTED) and has_post_plan_work)
        if plan_completed:
            return "done"
        if active.status in (RunStatus.DOR_FAILED, RunStatus.ABORTED, RunStatus.FAILED) or (
            dor_gates and not dor_gates[0].passed
        ):
            return "fail"
        return "active"

    @staticmethod
    def _resolve_exec_sprint_dod_states(
        active: RunRecord,
        metrics: dict[str, Any],
        dod_gates: list[Any],
        *,
        plan_st: str,
        in_flight: bool,
        any_failed: bool,
        all_verified_or_merged: bool,
    ) -> tuple[str, str, str]:
        exec_dispatched = bool(metrics.get("exec_thread_id")) or in_flight
        if plan_st != "done":
            exec_st = "pending"
        elif active.status in (RunStatus.INTEGRATING, RunStatus.COMPLETED) or exec_dispatched:
            exec_st = "done"
        elif str(metrics.get("exec_status") or "").startswith("✗"):
            exec_st = "fail"
        else:
            exec_st = "active"

        done_all = all_verified_or_merged or active.status == RunStatus.COMPLETED
        if done_all:
            sprint_st = "done"
        elif any_failed:
            sprint_st = "fail"
        else:
            sprint_st = "active" if exec_st == "done" else "pending"

        if done_all:
            dod_st = "done"
        elif dod_gates and not dod_gates[0].passed:
            dod_st = "fail"
        else:
            dod_st = "active" if dod_gates else "pending"
        return exec_st, sprint_st, dod_st

    def _resolve_merge_stage_state(
        self,
        active: RunRecord,
        *,
        merged: int,
        all_merged: bool,
        run_terminal_fail: bool,
    ) -> str:
        any_merge_failed = any(
            t.status == TaskStatus.FAILED and "merge" in (t.status_message or "").lower()
            for t in self.active_tasks
        )
        if all_merged or active.status == RunStatus.COMPLETED:
            return "done"
        if any_merge_failed or (active.status == RunStatus.FAILED and merged > 0 and not all_merged):
            return "fail"
        if (merged > 0 or active.status == RunStatus.INTEGRATING) and not run_terminal_fail:
            return "active"
        return "pending"

    def _task_stage_summary_counts(self) -> tuple[int, int, int, bool, bool]:
        total = len(self.active_tasks)
        merged = verified_or_merged = 0
        in_flight = any_failed = False
        for t in self.active_tasks:
            st = t.status
            if st == TaskStatus.MERGED:
                merged += 1
            if st in (TaskStatus.VERIFIED, TaskStatus.MERGED):
                verified_or_merged += 1
            if st in (TaskStatus.IN_PROGRESS, TaskStatus.VERIFIED, TaskStatus.MERGED):
                in_flight = True
            if st in (TaskStatus.ESCALATED, TaskStatus.FAILED):
                any_failed = True
        return total, merged, verified_or_merged, in_flight, any_failed

    def _compute_agile_stage_states(self, active: RunRecord) -> list[tuple[str, str]]:
        dor_gates = [g for g in self.active_gates if g.gate_type == GateType.DOR]
        dod_gates = [g for g in self.active_gates if g.gate_type == GateType.DOD]
        metrics = active.baseline_metrics or {}
        total, merged, verified_or_merged, in_flight, any_failed = self._task_stage_summary_counts()
        all_merged = total > 0 and merged == total
        plan_st = self._resolve_plan_stage_state(
            active, metrics, dor_gates, dod_gates, in_flight=in_flight, any_failed=any_failed
        )
        exec_st, sprint_st, dod_st = self._resolve_exec_sprint_dod_states(
            active, metrics, dod_gates,
            plan_st=plan_st, in_flight=in_flight, any_failed=any_failed,
            all_verified_or_merged=(total > 0 and verified_or_merged == total),
        )
        run_terminal_fail = active.status in (RunStatus.FAILED, RunStatus.ABORTED)
        merge_st = self._resolve_merge_stage_state(
            active, merged=merged, all_merged=all_merged, run_terminal_fail=run_terminal_fail
        )
        if active.status == RunStatus.COMPLETED:
            plan_st, exec_st = "done", "done"
        elif not run_terminal_fail and self._is_verifying_now():
            sprint_st, dod_st, merge_st = "done", "active", "pending"
        elif not run_terminal_fail and self._is_merging_now(active) and not all_merged:
            sprint_st, dod_st, merge_st = "done", "done", "active"
        report_st = "done" if active.status == RunStatus.COMPLETED else "pending"
        return [
            ("PLAN", plan_st), ("EXEC", exec_st), ("SPRINT", sprint_st),
            ("DoD", dod_st), ("MERGE", merge_st), ("DONE", report_st),
        ]

    @staticmethod
    def _single_task_progress(
        task: TaskRecord,
        active: RunRecord,
        now_utc: datetime,
        created: datetime,
        slop_checked: set[Any],
    ) -> float:
        if task.status == TaskStatus.MERGED:
            return 1.0
        if task.status == TaskStatus.VERIFIED:
            return 0.90 if task.id in slop_checked else 0.80
        if task.status == TaskStatus.READY:
            return 0.06
        if task.status != TaskStatus.IN_PROGRESS:
            return 0.0
        t_created = task.updated_at or active.updated_at or created
        if t_created.tzinfo is None:
            t_created = t_created.replace(tzinfo=UTC)
        t_el = max(0.0, (now_utc - t_created).total_seconds())
        msg_boost = 0.12 if (task.status_message or "").strip() else 0.0
        return min(0.64, 0.18 + msg_boost + 0.34 * (1.0 - math.exp(-t_el / 40.0)))

    def _task_progress_points(
        self, active: RunRecord, now_utc: datetime, created: datetime
    ) -> float:
        total = len(self.active_tasks)
        if total == 0:
            return 0.0
        slop_checked = {
            getattr(ev, "task_id", None)
            for ev in self.active_events
            if str(getattr(ev, "event_type", "")) == "orchestrator_slop_checked"
        }
        task_sum = sum(
            self._single_task_progress(t, active, now_utc, created, slop_checked)
            for t in self.active_tasks
        )
        return 58.0 * (task_sum / total)

    @staticmethod
    def _planning_progress_pct(
        metrics: dict[str, Any], ev_set: set[str], elapsed_s: float
    ) -> float:
        turns = [
            t for t in (metrics.get("turns") or [])
            if isinstance(t, dict) and str(t.get("role") or "").lower() == "status"
        ]
        planned = metrics.get("planned_tasks")
        drafted = len(planned) if isinstance(planned, list) else 0
        title_done = bool(metrics.get("title_generated")) or "title_updated" in ev_set
        milestones = (
            (2.0 if "orchestrator_plan_dispatched" in ev_set else 1.0)
            + (4.0 if title_done else 0.0)
            + min(10.0, drafted * 4.0)
            + min(6.0, len(turns) * 1.5)
        )
        plan_creep = 19.0 * (1.0 - math.exp(-elapsed_s / 38.0))
        return min(22.0, max(milestones, plan_creep))

    @staticmethod
    def _holdout_progress_pts(
        event_types: list[str], ev_set: set[str], total: int, elapsed_s: float
    ) -> float:
        if "orchestrator_tester_completed" in ev_set:
            return 12.0
        holdout_events = sum(1 for et in event_types if et == "holdouts_submitted")
        if total > 0 and holdout_events > 0:
            return min(11.0, 12.0 * (holdout_events / total))
        if "orchestrator_tester_dispatched" in ev_set:
            return 8.0 * (1.0 - math.exp(-elapsed_s / 45.0))
        return 0.0

    def _compute_agile_target_pct(
        self, active: RunRecord, now_utc: datetime, created: datetime, elapsed_s: float
    ) -> float:
        total = len(self.active_tasks)
        if active.status == RunStatus.COMPLETED:
            return 100.0
        if active.status in (RunStatus.FAILED, RunStatus.ABORTED) and total == 0:
            return 0.0
        metrics = active.baseline_metrics or {}
        event_types = [str(getattr(ev, "event_type", "")) for ev in self.active_events]
        ev_set = set(event_types)
        if active.status == RunStatus.PLANNING:
            return self._planning_progress_pct(metrics, ev_set, elapsed_s)
        if active.status in (RunStatus.AWAITING_APPROVAL, RunStatus.DOR_PENDING):
            return 24.0
        holdout_pts = self._holdout_progress_pts(event_types, ev_set, total, elapsed_s)
        task_pts = self._task_progress_points(active, now_utc, created)
        final_pts = 0.0
        if active.status == RunStatus.INTEGRATING or "pr_creating" in ev_set:
            final_pts += 2.5
        if active.pr_url or "pr_created" in ev_set or "run_completed" in ev_set:
            final_pts = 4.0
        return min(99.0, 25.0 + holdout_pts + task_pts + final_pts)

    def _pipeline_stages(self, active: RunRecord) -> tuple[int, list[tuple[str, str]]]:
        """Return ``(overall_pct, [(stage_label, state)])`` where state is done|active|fail|pending."""
        now_utc = datetime.now(UTC)
        created, elapsed_s = self._round_clock_anchor(active, now_utc)
        if self._is_fast_run(active):
            return self._fast_pipeline_stages(active, elapsed_s)
        stages = self._compute_agile_stage_states(active)
        target_pct = self._compute_agile_target_pct(active, now_utc, created, elapsed_s)
        return self._smooth_progress_pct(active, target_pct), stages

    # --- Conversation blocks ---

    @staticmethod
    def _split_user_turn_attachments(text: str) -> tuple[str, list[str]]:
        """Split a user turn into prompt body text and attached image basenames."""
        if not text:
            return "", []
        match = re.search(r"(?:^|\n\n)Attached images:\s*\n", text, flags=re.IGNORECASE)
        if match is None:
            return text.strip(), []
        body = text[: match.start()].strip()
        names: list[str] = []
        for line in text[match.end() :].splitlines():
            stripped = line.strip()
            if not stripped.startswith("- "):
                continue
            raw_path = stripped[2:].strip()
            if not raw_path:
                continue
            normalized = raw_path.replace("\\", "/").rstrip("/")
            basename = normalized.rsplit("/", 1)[-1].strip() if normalized else ""
            names.append(basename or raw_path)
        return body, names

    @staticmethod
    def _legacy_conversation_turns(metrics: dict[str, Any]) -> list[dict[str, Any]]:
        """Synthesize a single assistant turn from legacy summary/files metrics."""
        legacy_summary = str(metrics.get("summary") or "").strip()
        legacy_files = metrics.get("files_changed")
        has_files = isinstance(legacy_files, list) and bool(legacy_files)
        if not legacy_summary and not has_files:
            return []
        return [
            {
                "role": "assistant",
                "text": legacy_summary,
                "files_changed": legacy_files if has_files else [],
                "model": str(metrics.get("model") or ""),
                "agent": "executor",
            }
        ]

    @staticmethod
    def _is_orchestrator_status_turn(turn: dict[str, Any]) -> bool:
        """Return True if a status turn belongs to an internal orchestrator worker."""
        if str(turn.get("role") or "").lower() != "status":
            return False
        m_worker = re.match(r"^\[([^\]]+)\]\s*(.*)$", str(turn.get("text") or "").strip())
        return bool(m_worker and is_orchestrator_worker_label(m_worker.group(1)))

    def _load_visible_conversation_turns(self, active: RunRecord) -> list[dict[str, Any]]:
        metrics = active.baseline_metrics or {}
        raw_turns = metrics.get("turns")
        turns = (
            [t for t in raw_turns if isinstance(t, dict)] if isinstance(raw_turns, list) else []
        )
        if not turns:
            turns = self._legacy_conversation_turns(metrics)
        if not turns:
            return []
        turns = turns[: self._visible_turns_for(active)]
        if not self._is_fast_run(active):
            return turns
        return [t for t in turns if not self._is_orchestrator_status_turn(t)]

    def _render_user_turn_blocks(self, text: str) -> list[RenderableType]:
        items: list[RenderableType] = [
            Padding(Text("You ◂", style="bold #c4b5fd", justify="right"), (0, 2, 0, 0))
        ]
        body, attachment_names = self._split_user_turn_attachments(text)
        if body:
            items.append(Padding(Text(body, style="#e4e4e7", justify="right"), (0, 2, 0, 8)))
        items.extend(
            Padding(Text(f"🖼 {att_name}", style="#c4b5fd", justify="right"), (0, 2, 0, 8))
            for att_name in attachment_names
        )
        return items

    def _render_status_turn_line(
        self,
        *,
        status_agent: str,
        shown_text: str,
        task_id: str,
        planner_worker: str,
        task_state: TaskStatus | None,
        is_live_tail: bool,
    ) -> Text:
        low = shown_text.lower()
        failure_tokens = ("failed", "failure", "failing", "error", "escalat")
        success_tokens = ("verified", "passed", "passing", "merged", "complete", "completed")
        if any(tok in low for tok in failure_tokens):
            bullet_style = "#f38ba8"
        elif task_state in (TaskStatus.VERIFIED, TaskStatus.MERGED) or any(
            tok in low for tok in success_tokens
        ):
            bullet_style = "#a6e3a1"
        elif task_state in (TaskStatus.ESCALATED, TaskStatus.FAILED):
            bullet_style = "#f38ba8"
        elif is_live_tail:
            bullet_style = "#22d3ee" if status_agent == "executor" else "#c4b5fd"
        else:
            bullet_style = "#c4b5fd"
        line = Text(no_wrap=False)
        indented = (status_agent == "executor" and task_id) or (
            status_agent == "planner" and planner_worker
        )
        line.append("      ● " if indented else "  ● ", style=bullet_style)
        if is_live_tail:
            line.append_text(
                self._shimmer_text(
                    shown_text,
                    self._shimmer_frame,
                    dots=False,
                    palette="cyan" if status_agent == "executor" else "purple",
                )
            )
        else:
            line.append(shown_text, style="#e4e4e7")
        return line

    def _render_assistant_turn_blocks(
        self,
        *,
        blocks: list[RenderableType],
        section: str | None,
        is_planner: bool,
        text: str,
        model_lbl: str,
        task_id: str,
        files_changed: Any,
    ) -> str:
        target = "planner" if is_planner else "executor"
        if section != target:
            if len(blocks) > 1:
                blocks.append(Text(""))
            hdr = Text()
            if is_planner:
                hdr.append("✦ ", style="bold #c4b5fd")
                hdr.append("Plan Orchestrator", style="bold #c4b5fd")
            else:
                hdr.append("✦ ", style="bold #a6e3a1")
                hdr.append("Exec Orchestrator", style="bold #a6e3a1")
                if model_lbl:
                    hdr.append(f" · {model_lbl}", style="#71717a")
                if task_id:
                    hdr.append(f" · {task_id}", style="#71717a")
            blocks.append(hdr)
        if text:
            blocks.append(Padding(Markdown(text), (0, 8, 0, 2)))
        if not is_planner and isinstance(files_changed, list) and files_changed:
            f_line = Text()
            f_line.append("  Files: ", style="#71717a")
            f_line.append(", ".join(str(f) for f in files_changed[:10]), style="#a1a1aa")
            blocks.append(f_line)
        return target

    def _append_live_placeholder_blocks(
        self,
        blocks: list[RenderableType],
        active: RunRecord,
        seen_status_lanes: set[str],
        section: str | None,
    ) -> None:
        lane_specs = {
            "tester": ("✦ Tester Orchestrator", "bold #22d3ee", "cyan"),
            "executor": ("✦ Exec Orchestrator", "bold #a6e3a1", "purple"),
            "planner": ("✦ Plan Orchestrator", "bold #c4b5fd", "purple"),
            "beyonder": ("✦ Beyonder", "bold #fbbf24", "amber"),
        }

        def _append_lane(lane: str) -> None:
            if len(blocks) > 1:
                blocks.append(Text(""))
            label, style, palette = lane_specs[lane]
            blocks.append(Text(label, style=style))
            wait_line = Text("  ")
            wait_line.append_text(
                self._shimmer_text("Working", self._shimmer_frame, dots=True, palette=palette)
            )
            blocks.append(wait_line)

        if self._is_fast_run(active):
            if not self.active_tasks:
                if "beyonder" not in seen_status_lanes:
                    _append_lane("beyonder")
            else:
                for lane in ("tester", "executor"):
                    if lane not in seen_status_lanes:
                        _append_lane(lane)
        elif section is None:
            lane = (
                "planner"
                if active.status in (RunStatus.PLANNING, RunStatus.DOR_PENDING)
                else "executor"
            )
            _append_lane(lane)

    def _render_status_turn_blocks(
        self,
        *,
        blocks: list[RenderableType],
        section: str | None,
        current_task_id: str | None,
        agent_raw: str,
        text: str,
        task_id: str,
        task_titles: dict[str, str],
        task_status_by_id: dict[str, TaskStatus],
        seen_status_lanes: set[str],
        is_live_tail: bool,
    ) -> tuple[str, str | None]:
        lane_headers = {
            "planner": ("Plan Orchestrator", "bold #c4b5fd"),
            "tester": ("Tester Orchestrator", "bold #22d3ee"),
            "executor": ("Exec Orchestrator", "bold #a6e3a1"),
            "beyonder": ("Beyonder", "bold #fbbf24"),
        }
        status_agent = agent_raw if agent_raw in ("planner", "tester", "beyonder") else "executor"
        seen_status_lanes.add(status_agent)
        if section != status_agent:
            if len(blocks) > 1:
                blocks.append(Text(""))
            h_label, h_style = lane_headers[status_agent]
            hdr = Text()
            hdr.append("✦ ", style=h_style)
            hdr.append(h_label, style=h_style)
            blocks.append(hdr)
            current_task_id = None

        shown_text, planner_worker, next_task_id = self._append_status_subheader(
            blocks=blocks,
            status_agent=status_agent,
            text=text,
            task_id=task_id,
            current_task_id=current_task_id,
            task_titles=task_titles,
        )
        blocks.append(
            self._render_status_turn_line(
                status_agent=status_agent,
                shown_text=shown_text,
                task_id=task_id,
                planner_worker=planner_worker,
                task_state=task_status_by_id.get(task_id) if task_id else None,
                is_live_tail=is_live_tail,
            )
        )
        return status_agent, next_task_id

    def _append_status_subheader(
        self,
        *,
        blocks: list[RenderableType],
        status_agent: str,
        text: str,
        task_id: str,
        current_task_id: str | None,
        task_titles: dict[str, str],
    ) -> tuple[str, str, str | None]:
        shown_text = text
        planner_worker = ""
        if status_agent == "planner":
            m_worker = re.match(r"^\[([^\]]+)\]\s*(.*)$", shown_text)
            if m_worker:
                planner_worker = self._format_worker_label(m_worker.group(1))
                shown_text = m_worker.group(2).strip() or shown_text
            if planner_worker and planner_worker != current_task_id:
                if current_task_id is not None:
                    blocks.extend((Text(""), Rule(style="#27272a"), Text("")))
                w_hdr = Text()
                w_hdr.append("  ▸ ", style="#52525b")
                w_hdr.append(planner_worker, style="bold #c4b5fd")
                blocks.append(w_hdr)
                current_task_id = planner_worker
        elif task_id and task_id != current_task_id:
            if current_task_id is not None:
                blocks.extend((Text(""), Rule(style="#27272a"), Text("")))
            task_line = Text()
            task_line.append("  ▸ ", style="#52525b")
            task_line.append(task_id, style="bold #c4b5fd")
            task_title = task_titles.get(task_id, "")
            if task_title:
                task_line.append(f"  {task_title}", style="#e4e4e7")
            blocks.append(task_line)
            current_task_id = task_id
        if task_id:
            shown_text = (
                re.sub(
                    rf"^{re.escape(task_id)}\s*[—–\-:·]?\s*",
                    "",
                    shown_text,
                    count=1,
                    flags=re.IGNORECASE,
                )
                or shown_text
            )
        return shown_text, planner_worker, current_task_id

    def _render_special_conversation_turn(
        self, blocks: list[RenderableType], role: str, text: str
    ) -> bool:
        if role == "divider":
            if blocks:
                blocks.append(Text(""))
            blocks.append(Rule(title=f" {text or 'New Round'} ", style="#22d3ee"))
            return True
        if role == "abort":
            blocks.append(Text(""))
            abort_txt = Text()
            abort_txt.append("⏹ ", style="bold #f38ba8")
            abort_txt.append(text or "User aborted run", style="bold #f38ba8")
            blocks.append(abort_txt)
            return True
        if role == "user":
            if blocks and (not isinstance(blocks[-1], Text) or blocks[-1].plain.strip()):
                blocks.append(Text(""))
            blocks.extend(self._render_user_turn_blocks(text))
            return True
        return False

    def _render_conversation_turn(
        self,
        *,
        blocks: list[RenderableType],
        turn: dict[str, Any],
        section: str | None,
        current_task_id: str | None,
        task_titles: dict[str, str],
        task_status_by_id: dict[str, TaskStatus],
        seen_status_lanes: set[str],
        is_live_tail: bool,
    ) -> tuple[str | None, str | None]:
        role = str(turn.get("role") or "assistant").lower()
        text = str(turn.get("text") or "").strip()
        if self._render_special_conversation_turn(blocks, role, text):
            return None, None
        task_id = str(turn.get("task_id") or "").strip()
        agent_raw = str(turn.get("agent") or "").strip().lower()
        if role == "status":
            return self._render_status_turn_blocks(
                blocks=blocks, section=section, current_task_id=current_task_id,
                agent_raw=agent_raw, text=text, task_id=task_id,
                task_titles=task_titles, task_status_by_id=task_status_by_id,
                seen_status_lanes=seen_status_lanes, is_live_tail=is_live_tail,
            )
        model_lbl = str(turn.get("model") or "").strip()
        next_section = self._render_assistant_turn_blocks(
            blocks=blocks, section=section,
            is_planner=(agent_raw == "planner" or model_lbl.lower() == "planner"),
            text=text, model_lbl=model_lbl, task_id=task_id, files_changed=turn.get("files_changed"),
        )
        return next_section, current_task_id

    def _is_conversation_live(self, active: RunRecord) -> bool:
        if self._is_completed_run(active):
            return False
        if active.status in (RunStatus.FAILED, RunStatus.ABORTED, RunStatus.AWAITING_APPROVAL):
            return False
        return not any(t.status == TaskStatus.ESCALATED for t in self.active_tasks)

    def _build_conversation_blocks(self, active: RunRecord) -> list[RenderableType]:
        turns = self._load_visible_conversation_turns(active)
        if not turns:
            return []
        blocks: list[RenderableType] = [Text("Conversation", style="bold #71717a")]
        run_live = self._is_conversation_live(active)
        last_status_idx = max(
            (i for i, t in enumerate(turns) if str(t.get("role") or "").lower() == "status"),
            default=-1,
        )
        task_titles = {t.id: (t.title or "").strip() for t in self.active_tasks if t.id}
        task_status_by_id = {t.id: t.status for t in self.active_tasks if t.id}
        section: str | None = None
        current_task_id: str | None = None
        seen_status_lanes: set[str] = set()
        for idx, turn in enumerate(turns):
            section, current_task_id = self._render_conversation_turn(
                blocks=blocks, turn=turn, section=section, current_task_id=current_task_id,
                task_titles=task_titles, task_status_by_id=task_status_by_id,
                seen_status_lanes=seen_status_lanes, is_live_tail=run_live and idx == last_status_idx,
            )
        if run_live:
            self._append_live_placeholder_blocks(blocks, active, seen_status_lanes, section)
        return blocks

    # --- Decomposed Orchestrator Grid ---

    def _orchestrator_card(
        self,
        title: str,
        glyph: str,
        color: str,
        status_line: str,
        *,
        title_color: str | None = None,
        detail: str = "",
        badge: str = "",
        badge_color: str = "#71717a",
    ) -> RenderableType:
        """Render a clean borderless Orchestrator agent column."""
        hdr = Text(no_wrap=True, overflow="ellipsis")
        hdr.append(f"{glyph} ", style=f"bold {color}")
        hdr.append(title, style=f"bold {title_color or color}")
        body_lines: list[RenderableType] = [hdr]
        raw_status = (status_line or "Idle").strip()
        if glyph == "●":
            st = self._shimmer_text(raw_status.rstrip(".…"), self._shimmer_frame, dots=True)
            st.no_wrap = False
        else:
            st = Text(
                raw_status,
                style="#e4e4e7" if glyph == "✓" else "#a1a1aa",
                no_wrap=False,
            )
        body_lines.append(st)
        if detail:
            body_lines.append(Text(detail, style="#71717a", no_wrap=False))
        if badge:
            body_lines.append(Text(badge, style=f"bold {badge_color}", no_wrap=False))
        return Padding(Group(*body_lines), (0, 1))

    def _orchestrator_row(self, cards: list[RenderableType], cols: int) -> Table:
        """Pack Orchestrator columns side-by-side separated by exact-height vertical lines."""
        from rich.console import Console as _MeasureConsole

        try:
            board_w = self.query_one("#live-board").size.width
            avail_w = max(36, board_w - 4) if board_w > 0 else max(36, self.size.width - 28)
        except Exception:  # noqa: BLE001
            avail_w = 100
        col_w = max(16, (avail_w - max(0, cols - 1)) // max(1, cols))
        measure = _MeasureConsole(width=col_w, force_terminal=False, no_color=True)

        grid = Table.grid(expand=True)
        for c in range(cols):
            if c > 0:
                grid.add_column(width=1, no_wrap=True)
            grid.add_column(ratio=1)
        for i in range(0, len(cards), cols):
            chunk: list[RenderableType] = list(cards[i : i + cols])
            while len(chunk) < cols:
                chunk.append(Text(""))
            max_lines = 1
            for cell in chunk:
                with contextlib.suppress(Exception):
                    lines = measure.render_lines(cell, measure.options, pad=False)
                    max_lines = max(max_lines, len(lines))
            divider = Text("\n".join(["│"] * max_lines), style="#3f3f46")
            row_cells: list[RenderableType] = []
            for c, cell in enumerate(chunk):
                if c > 0:
                    row_cells.append(divider)
                row_cells.append(cell)
            grid.add_row(*row_cells)
        return grid

    @staticmethod
    def _parse_int_map(raw: Any, *, lower_keys: bool = False) -> dict[str, int]:
        out: dict[str, int] = {}
        if not isinstance(raw, dict):
            return out
        for k, v in raw.items():
            key = str(k).strip().lower() if lower_keys else str(k)
            with contextlib.suppress(TypeError, ValueError):
                out[key] = int(v)
        return out

    @staticmethod
    def _fast_worker_is_done(msg: str, *, t_done: bool, post_phase: bool) -> bool:
        if t_done or post_phase or "✓" in msg:
            return True
        return bool(_FAST_DONE_RE.search(msg.lower()))

    def _build_fast_beyonder_header_grid(
        self, beyonder_msg: str, *, t_done: bool, t_aborted: bool
    ) -> RenderableType:
        b_hdr = Text(justify="center")
        if t_aborted:
            b_hdr.append("■ ", style="#f38ba8")
            b_hdr.append("Beyonder", style="bold #fbbf24")
            b_hdr.append("  ·  ", style="#52525b")
            b_hdr.append("Stopped", style="#f38ba8")
        elif t_done:
            b_hdr.append("✓ ", style="#a6e3a1")
            b_hdr.append("Beyonder", style="bold #fbbf24")
            b_hdr.append("  ·  ", style="#52525b")
            b_hdr.append("Completed", style="#a6e3a1")
        else:
            b_hdr.append("✦ ", style="#fbbf24")
            b_hdr.append("Beyonder", style="bold #fbbf24")
            b_hdr.append("  ·  ", style="#52525b")
            b_hdr.append_text(
                self._shimmer_text(beyonder_msg, self._shimmer_frame, dots=True, palette="amber")
            )
        t_idle = Text(justify="center")
        t_idle.append("○ ", style="#71717a")
        t_idle.append("Tester Orchestrator", style="bold #22d3ee")
        t_idle.append("  ·  ", style="#52525b")
        t_idle.append("Idle", style="#71717a")
        e_idle = Text(justify="center")
        e_idle.append("○ ", style="#71717a")
        e_idle.append("Exec Orchestrator", style="bold #c4b5fd")
        e_idle.append("  ·  ", style="#52525b")
        e_idle.append("Idle", style="#71717a")
        return Group(
            b_hdr,
            Rule(style="#3f3f46"),
            t_idle,
            Rule(style="#27272a"),
            e_idle,
            Rule(style="#3f3f46"),
        )

    @staticmethod
    def _extract_orch_status(raw_orch: Any) -> dict[str, str]:
        orch_status: dict[str, str] = {}
        if not isinstance(raw_orch, dict):
            return orch_status
        for k, v in raw_orch.items():
            lane = str(k).strip().lower()
            msg = str(v or "").strip()
            if lane in ("tester", "exec") and msg:
                orch_status[lane] = msg
        return orch_status

    def _classify_fast_workers(
        self, metrics: dict[str, Any]
    ) -> tuple[
        list[tuple[str, str]],
        list[tuple[str, str]],
        dict[str, str],
        dict[str, int],
        dict[str, int],
    ]:
        hw = metrics.get("holdouts_workers") if isinstance(metrics.get("holdouts_workers"), dict) else {}
        pw = metrics.get("planning_workers") if isinstance(metrics.get("planning_workers"), dict) else {}
        orch_status = self._extract_orch_status(metrics.get("orchestrator_status"))
        orch_seq = self._parse_int_map(metrics.get("orchestrator_status_seq"), lower_keys=True)
        worker_seq = self._parse_int_map(metrics.get("worker_status_seq"))
        tester_map: dict[str, str] = {}
        exec_map: dict[str, str] = {}
        for source in (hw, pw):
            for label, value in source.items():
                key, msg = str(label).strip(), str(value or "").strip()
                if not key or "title" in key.lower() or not msg:
                    continue
                if is_orchestrator_worker_label(key):
                    lane = worker_lane(key)
                    orch_status.setdefault(lane, msg)
                    if lane not in orch_seq and key in worker_seq:
                        orch_seq[lane] = worker_seq[key]
                elif worker_lane(key) == "tester":
                    tester_map[key] = msg
                else:
                    exec_map[key] = msg
        return list(tester_map.items()), list(exec_map.items()), orch_status, orch_seq, worker_seq

    def _resolve_active_fast_items_status(
        self,
        lane: str,
        items: list[tuple[str, str]],
        lane_color: str,
        done_msg: str,
        *,
        t_done: bool,
        post_phase: bool,
        orch_status: dict[str, str],
        orch_seq: dict[str, int],
        worker_seq: dict[str, int],
    ) -> tuple[str, str, str, bool]:
        done_flags = [self._fast_worker_is_done(v, t_done=t_done, post_phase=post_phase) for _, v in items]
        if all(done_flags):
            return "✓", "#a6e3a1", done_msg, False
        active_pairs = [
            (k, v.strip(), worker_seq.get(k, 0))
            for (k, v), is_done in zip(items, done_flags, strict=True)
            if not is_done and v.strip()
        ]
        latest = max(active_pairs, key=lambda item: item[2]) if active_pairs else None
        orch_msg = orch_status.get(lane, "")
        if orch_msg and (latest is None or orch_seq.get(lane, 0) > latest[2]):
            return "●", lane_color, orch_msg, True
        if latest is not None:
            return "●", lane_color, latest[1], True
        return "●", lane_color, "Working", True

    def _resolve_fast_lane_status(
        self,
        lane: str,
        items: list[tuple[str, str]],
        lane_color: str,
        done_msg: str,
        *,
        t_done: bool,
        t_aborted: bool,
        post_phase: bool,
        orch_status: dict[str, str],
        orch_seq: dict[str, int],
        worker_seq: dict[str, int],
        allow_orch_when_empty: bool,
    ) -> tuple[str, str, str, bool]:
        if t_aborted:
            return "■", "#f38ba8", "Stopped", False
        if t_done or post_phase:
            return "✓", "#a6e3a1", done_msg, False
        if items:
            return self._resolve_active_fast_items_status(
                lane, items, lane_color, done_msg, t_done=t_done, post_phase=post_phase,
                orch_status=orch_status, orch_seq=orch_seq, worker_seq=worker_seq,
            )
        if lane != "tester" and allow_orch_when_empty and orch_status.get(lane):
            return "●", lane_color, orch_status[lane], True
        return "●", lane_color, "Working", True

    def _build_lane_header(
        self,
        glyph: str,
        glyph_col: str,
        title: str,
        title_col: str,
        msg: str,
        *,
        shimmer: bool,
        palette: str,
        sep: str = " · ",
    ) -> Text:
        hdr = Text(justify="center")
        hdr.append(f"{glyph} ", style=f"bold {glyph_col}")
        hdr.append(title, style=f"bold {title_col}")
        hdr.append(sep, style="#52525b")
        if shimmer:
            hdr.append_text(
                self._shimmer_text(msg.rstrip(".…"), self._shimmer_frame, dots=True, palette=palette)
            )
        else:
            hdr.append(msg, style=glyph_col)
        return hdr

    def _build_fast_worker_cards(
        self,
        items: list[tuple[str, str]],
        lane_color: str,
        *,
        t_done: bool,
        t_aborted: bool,
        post_phase: bool,
    ) -> list[RenderableType]:
        cards: list[RenderableType] = []
        for k, v in items[-6:]:
            done = self._fast_worker_is_done(str(v), t_done=t_done, post_phase=post_phase)
            glyph = "✓" if done else ("■" if t_aborted else "●")
            col = "#a6e3a1" if done else ("#f38ba8" if t_aborted else lane_color)
            cards.append(
                self._orchestrator_card(
                    self._format_worker_label(str(k)), glyph, col, str(v), title_color=lane_color
                )
            )
        return cards

    @staticmethod
    def _fast_beyonder_message(
        raw_pw: dict[str, Any], raw_hw: dict[str, Any], *, t_done: bool, t_aborted: bool
    ) -> str:
        beyonder_msg = ""
        for k, v in raw_pw.items():
            if ("beyonder" in str(k).lower() or "dag" in str(k).lower()) and (
                msg_s := str(v or "").strip()
            ):
                beyonder_msg = msg_s
        if beyonder_msg or raw_hw:
            return beyonder_msg
        if t_aborted:
            return "Stopped"
        return "Completed" if t_done else "Splitting request into parallel tasks for Tester ∥ Exec"

    def _append_fast_lane_blocks(
        self,
        blocks: list[RenderableType],
        *,
        lane: str,
        title: str,
        color: str,
        palette: str,
        items: list[tuple[str, str]],
        done_label: str,
        cols: int,
        t_done: bool,
        t_aborted: bool,
        post_phase: bool,
        orch_status: dict[str, str],
        orch_seq: dict[str, int],
        worker_seq: dict[str, int],
        allow_orch_when_empty: bool,
        holdouts_ready: bool = False,
        drafts: list[dict[str, Any]] | None = None,
    ) -> None:
        glyph, col, msg, shimmer = self._resolve_fast_lane_status(
            lane, items, color, done_label,
            t_done=t_done, t_aborted=t_aborted, post_phase=post_phase,
            orch_status=orch_status, orch_seq=orch_seq, worker_seq=worker_seq,
            allow_orch_when_empty=allow_orch_when_empty,
        )
        if holdouts_ready and not items and not t_aborted and not t_done:
            glyph, col, msg, shimmer = "✓", "#a6e3a1", done_label, False
        blocks.append(
            self._build_lane_header(glyph, col, title, color, msg, shimmer=shimmer, palette=palette)
        )
        if items:
            cards = self._build_fast_worker_cards(
                items, color, t_done=t_done, t_aborted=t_aborted, post_phase=post_phase
            )
            blocks.extend([Text(""), self._orchestrator_row(cards, min(cols, max(1, len(cards))))])
        elif drafts:
            cards = [
                self._orchestrator_card(
                    f"Task {d.get('id')} agent",
                    "✓" if t_done else ("■" if t_aborted else "●"),
                    "#a6e3a1" if t_done else ("#f38ba8" if t_aborted else color),
                    str(d.get("title") or "Working"),
                    title_color=color,
                )
                for d in drafts[:6]
            ]
            blocks.extend([Text(""), self._orchestrator_row(cards, min(cols, max(1, len(cards))))])

    def _build_fast_orchestrator_grid(
        self, active: RunRecord, metrics: dict[str, Any], cols: int
    ) -> RenderableType:
        t_done = active.status == RunStatus.COMPLETED
        t_aborted = active.status in (RunStatus.ABORTED, RunStatus.FAILED)
        raw_hw = metrics.get("holdouts_workers") if isinstance(metrics.get("holdouts_workers"), dict) else {}
        raw_pw = metrics.get("planning_workers") if isinstance(metrics.get("planning_workers"), dict) else {}
        beyonder_msg = self._fast_beyonder_message(raw_pw, raw_hw, t_done=t_done, t_aborted=t_aborted)
        if beyonder_msg and not raw_hw:
            return self._build_fast_beyonder_header_grid(
                beyonder_msg, t_done=t_done, t_aborted=t_aborted
            )

        post_phase = self._activity_indicator(active) is not None
        holdouts_ready = str(metrics.get("holdouts_status") or "").strip().lower() == "ready"
        tester_items, exec_items, orch_status, orch_seq, worker_seq = self._classify_fast_workers(metrics)
        drafts = [
            d for d in (metrics.get("planned_tasks") or [])
            if isinstance(d, dict) and str(d.get("id") or "").strip()
        ]
        blocks: list[RenderableType] = []
        self._append_fast_lane_blocks(
            blocks, lane="tester", title="Tester Orchestrator", color="#22d3ee", palette="cyan",
            items=tester_items, done_label="Tests passed", cols=cols, t_done=t_done,
            t_aborted=t_aborted, post_phase=post_phase, orch_status=orch_status,
            orch_seq=orch_seq, worker_seq=worker_seq, allow_orch_when_empty=False,
            holdouts_ready=holdouts_ready,
        )
        blocks.append(Rule(style="#3f3f46"))
        self._append_fast_lane_blocks(
            blocks, lane="exec", title="Exec Orchestrator", color="#c4b5fd", palette="purple",
            items=exec_items, done_label="Completed", cols=cols, t_done=t_done,
            t_aborted=t_aborted, post_phase=post_phase, orch_status=orch_status,
            orch_seq=orch_seq, worker_seq=worker_seq, allow_orch_when_empty=True, drafts=drafts,
        )
        return Group(*blocks)

    @staticmethod
    def _find_planning_worker(workers: dict[str, Any], *needles: str) -> str:
        for k, v in workers.items():
            tokens = set(re.findall(r"[a-z]+", str(k).lower()))
            if any(n in tokens for n in needles):
                return str(v).strip()
        return ""

    def _build_plan_orchestrator_header(
        self, lead_msg: str, *, lead_active: bool, is_aborted_plan: bool
    ) -> Text:
        lead_txt = (
            "User aborted"
            if is_aborted_plan
            else (lead_msg or ("Coordinating stories, ACs & DAG" if lead_active else "Plan submitted"))
        )
        lead_glyph = "■ " if is_aborted_plan else ("● " if lead_active else "✓ ")
        lead_style = (
            "bold #f38ba8"
            if is_aborted_plan
            else ("bold #c4b5fd" if lead_active else "bold #a6e3a1")
        )
        hdr = Text(justify="center")
        hdr.append(lead_glyph, style=lead_style)
        hdr.append("Plan Orchestrator", style=lead_style)
        hdr.append(" · ", style="#52525b")
        if lead_active:
            hdr.append_text(self._shimmer_text(lead_txt.rstrip(".…"), self._shimmer_frame, dots=True))
        else:
            hdr.append(lead_txt, style="#f38ba8" if is_aborted_plan else "#a1a1aa")
        return hdr

    def _planning_card(
        self, title: str, active: bool, active_color: str, msg: str, *, detail: str = ""
    ) -> RenderableType:
        return self._orchestrator_card(
            title,
            "●" if active else "◌",
            active_color if active else "#71717a",
            msg,
            detail=detail,
        )

    def _resolve_story_card_state(
        self,
        active: RunRecord,
        workers: dict[str, Any],
        metrics: dict[str, Any],
        *,
        is_aborted_plan: bool,
    ) -> tuple[bool, str]:
        story_msg = self._find_planning_worker(workers, "story")
        fallback_msg = str(metrics.get("status_message") or metrics.get("plan_status") or "").strip()
        is_active = not is_aborted_plan and (
            bool(story_msg) or (not workers and active.status == RunStatus.PLANNING)
        )
        if story_msg:
            return is_active, story_msg
        return is_active, (fallback_msg if is_active and fallback_msg else "Inspecting repo…")

    def _resolve_downstream_card_state(
        self,
        workers: dict[str, Any],
        planned: list[dict[str, Any]],
        *,
        is_aborted_plan: bool,
    ) -> tuple[bool, str, str]:
        dor_msg = self._find_planning_worker(workers, "dor", "dod")
        contract_msg = self._find_planning_worker(workers, "contract", "dag")
        draft_msg = f"{len(planned)} task(s) drafted" if planned else ""
        msg = dor_msg or contract_msg or draft_msg
        detail = f"DAG: {', '.join(str(d.get('id')) for d in planned[:5])}" if planned else ""
        return not is_aborted_plan and bool(msg), msg or "Waiting for ACs…", detail

    def _build_planning_agent_cards(
        self,
        active: RunRecord,
        workers: dict[str, Any],
        metrics: dict[str, Any],
        planned: list[dict[str, Any]],
        *,
        is_aborted_plan: bool,
    ) -> list[RenderableType]:
        story_active, story_text = self._resolve_story_card_state(
            active, workers, metrics, is_aborted_plan=is_aborted_plan
        )
        ac_msg = self._find_planning_worker(workers, "ac")
        down_active, down_text, dag_detail = self._resolve_downstream_card_state(
            workers, planned, is_aborted_plan=is_aborted_plan
        )
        return [
            self._planning_card("Story agent", story_active, "#c4b5fd", story_text),
            self._planning_card(
                "AC agent", not is_aborted_plan and bool(ac_msg), "#22d3ee", ac_msg or "Waiting for story…"
            ),
            self._planning_card(
                "DoR & DAG agent", down_active, "#fbbf24", down_text, detail=dag_detail
            ),
        ]

    def _build_planning_orchestrator_grid(
        self, active: RunRecord, metrics: dict[str, Any], cols: int, *, is_aborted_plan: bool
    ) -> RenderableType:
        raw_workers = metrics.get("planning_workers")
        workers = raw_workers if isinstance(raw_workers, dict) else {}
        lead_msg = self._find_planning_worker(workers, "lead")
        planned = [
            d for d in (metrics.get("planned_tasks") or [])
            if isinstance(d, dict) and str(d.get("id") or "").strip()
        ]
        parent_hdr = self._build_plan_orchestrator_header(
            lead_msg,
            lead_active=(active.status == RunStatus.PLANNING and not is_aborted_plan),
            is_aborted_plan=is_aborted_plan,
        )
        cards = self._build_planning_agent_cards(
            active, workers, metrics, planned, is_aborted_plan=is_aborted_plan
        )
        return Group(parent_hdr, Text(""), self._orchestrator_row(cards, cols))

    def _tester_card_for_task(
        self,
        task: TaskRecord,
        holdouts_workers: dict[str, Any],
        ready_holdouts: set[str],
        *,
        t_writing: bool,
    ) -> RenderableType:
        w_msg = str(holdouts_workers.get(f"holdouts {task.id}") or "").strip()
        if task.id in ready_holdouts:
            glyph, color, st_line, badge, badge_col = (
                "✓", "#a6e3a1", w_msg or "Holdout tests ready", "ready ✓", "#a6e3a1"
            )
        elif t_writing:
            glyph, color, st_line, badge, badge_col = (
                "●", "#22d3ee", w_msg or f"Writing holdouts for {task.id}", "", "#22d3ee"
            )
        else:
            glyph, color, st_line, badge, badge_col = (
                "◌", "#71717a", w_msg or "Starts after approval", "", "#52525b"
            )
        return self._orchestrator_card(
            f"Holdouts {task.id} agent", glyph, color, st_line, badge=badge, badge_color=badge_col
        )

    @staticmethod
    def _lane_state_glyph(done: bool, active: bool, active_color: str) -> tuple[str, str]:
        if done:
            return "✓", "#a6e3a1"
        if active:
            return "●", active_color
        return "◌", "#71717a"

    def _build_tester_orchestrator_lane(
        self, active: RunRecord, metrics: dict[str, Any], cols: int
    ) -> RenderableType | None:
        ready_holdouts = {str(tid) for tid in (metrics.get("holdouts_ready_tasks") or []) if str(tid)}
        holdouts_status = str(metrics.get("holdouts_status") or "").strip().lower()
        raw_hw = metrics.get("holdouts_workers")
        holdouts_workers = raw_hw if isinstance(raw_hw, dict) else {}
        if not (holdouts_status in ("pending", "writing", "ready") or holdouts_workers or ready_holdouts):
            return None

        total_tasks = len(self.active_tasks)
        ready_count = sum(1 for t in self.active_tasks if t.id in ready_holdouts)
        t_all_done = ready_count == total_tasks and total_tasks > 0
        t_writing = holdouts_status in ("pending", "writing") and active.status in (
            RunStatus.RUNNING,
            RunStatus.INTEGRATING,
        )
        t_glyph, t_col = self._lane_state_glyph(t_all_done, t_writing, "#22d3ee")
        t_hdr = self._build_lane_header(
            t_glyph, t_col, "Tester Orchestrator", "#22d3ee",
            f"{ready_count}/{total_tasks} holdouts ready",
            shimmer=t_writing, palette="cyan",
        )
        tester_cards = [
            self._tester_card_for_task(task, holdouts_workers, ready_holdouts, t_writing=t_writing)
            for task in self.active_tasks[:9]
        ]
        return Group(t_hdr, Text(""), self._orchestrator_row(tester_cards, cols))

    @staticmethod
    def _exec_card_visuals(task: TaskRecord) -> tuple[str, str, str, str, str]:
        msg = (task.status_message or "").strip()
        if task.status == TaskStatus.MERGED:
            return "✓", "#a6e3a1", msg or "Merged", "merged ✓", "#a6e3a1"
        if task.status == TaskStatus.VERIFIED:
            return "✓", "#22d3ee", msg or "Verified — ready to merge", "verified ✓", "#a6e3a1"
        if task.status == TaskStatus.ESCALATED:
            return "✗", "#f38ba8", msg or "Escalated for fix", "needs fix", "#f38ba8"
        if "waiting for holdout" in msg.lower():
            return "◌", "#fbbf24", msg, "waiting on holdouts", "#fbbf24"
        if task.status == TaskStatus.IN_PROGRESS:
            return "●", "#c4b5fd", msg or (task.title or "Implementing"), "working", "#c4b5fd"
        if task.status == TaskStatus.READY:
            return "◌", "#c4b5fd", task.title or "Ready to claim", "READY", "#c4b5fd"
        return "·", "#52525b", task.title or task.status.value, task.status.value, "#52525b"

    def _build_exec_orchestrator_lane(self, cols: int) -> RenderableType:
        total_tasks = len(self.active_tasks)
        active_exec = sum(1 for t in self.active_tasks if t.status == TaskStatus.IN_PROGRESS)
        merged_exec = sum(1 for t in self.active_tasks if t.status == TaskStatus.MERGED)
        e_all_done = merged_exec == total_tasks and total_tasks > 0
        e_lead_msg = (
            f"{merged_exec}/{total_tasks} tasks merged"
            if e_all_done
            else f"{active_exec} active · {merged_exec}/{total_tasks} merged"
        )
        e_glyph, e_col = self._lane_state_glyph(e_all_done, bool(active_exec), "#c4b5fd")
        e_hdr = self._build_lane_header(
            e_glyph, e_col, "Exec Orchestrator", e_col, e_lead_msg,
            shimmer=bool(active_exec and not e_all_done), palette="purple",
        )
        exec_cards = [
            self._orchestrator_card(
                f"Task {task.id} agent", glyph, color, st_line, badge=badge, badge_color=badge_col
            )
            for task in self.active_tasks[:9]
            for glyph, color, st_line, badge, badge_col in (self._exec_card_visuals(task),)
        ]
        return Group(e_hdr, Text(""), self._orchestrator_row(exec_cards, cols))

    def _build_orchestrator_grid(self, active: RunRecord, avail_w: int) -> RenderableType | None:
        """Build the 3-column parallel Orchestrator view for Planning and Exec ∥ Tester."""
        metrics = active.baseline_metrics or {}
        cols = 3 if avail_w >= 90 else (2 if avail_w >= 58 else 1)

        if self._is_fast_run(active) and not self.active_tasks:
            return self._build_fast_orchestrator_grid(active, metrics, cols)

        is_aborted_plan = active.status == RunStatus.ABORTED and not self.active_tasks
        if active.status in (RunStatus.PLANNING, RunStatus.DOR_PENDING) or is_aborted_plan:
            return self._build_planning_orchestrator_grid(
                active, metrics, cols, is_aborted_plan=is_aborted_plan
            )

        if not self.active_tasks:
            return None

        blocks: list[RenderableType] = []
        tester_lane = self._build_tester_orchestrator_lane(active, metrics, cols)
        if tester_lane is not None:
            blocks.append(tester_lane)
            blocks.append(Rule(style="#3f3f46"))
        blocks.append(self._build_exec_orchestrator_lane(cols))
        return Group(*blocks)

    # --- Decomposed Overview Tab ---

    def _build_recording_status_blocks(self, demo_caption: str) -> list[RenderableType]:
        rec_line = Text()
        rec_line.append("  ● ", style="bold #fbbf24")
        rec_line.append_text(
            self._shimmer_text("Recording video…", self._shimmer_frame, dots=False, palette="amber")
        )
        blocks: list[RenderableType] = [rec_line]
        clean_caption = demo_caption.strip()
        if clean_caption and clean_caption != "Recording video…":
            cap_line = Text(no_wrap=True, overflow="ellipsis")
            cap_line.append("    ╰ ", style="#3f3f46")
            cap_line.append(clean_caption, style="#d4d4d8")
            blocks.append(cap_line)
        if self._live_preview_error:
            err_line = Text()
            err_line.append("    ✗ ", style="bold #f38ba8")
            err_line.append(self._live_preview_error, style="#f38ba8")
            blocks.append(err_line)
        return blocks

    def _build_overview_tab(self, active: RunRecord) -> RenderableType:
        top, bottom = self._build_overview_parts(active)
        if bottom is None:
            return top
        return Group(top, bottom)

    @staticmethod
    def _build_stage_copy(
        active: RunRecord,
        *,
        pr_merged: bool,
        aborted_by_user: bool,
        stages: list[tuple[str, str]],
    ) -> tuple[list[tuple[str, str]], dict[str, tuple[str, str, str, str]]]:
        if active.status == RunStatus.AWAITING_APPROVAL:
            plan_active_lbl = "Awaiting confirmation"
        elif active.status == RunStatus.DOR_PENDING:
            plan_active_lbl = "Checking DoR"
        else:
            plan_active_lbl = "Planning"
        stage_copy: dict[str, tuple[str, str, str, str]] = {
            "BURST": ("Fast burst", "Running fast burst", "Ran fast burst", "Fast burst failed"),
            "PLAN": ("Plan", plan_active_lbl, "Planned", "Planning failed"),
            "EXEC": (
                "Dispatch executor",
                "Dispatching executor",
                "Executor dispatched",
                "Executor dispatch failed",
            ),
            "SPRINT": ("Build sprint", "Building sprint", "Built sprint", "Sprint failed"),
            "DoD": ("Verify DoD", "Verifying DoD", "Verified DoD", "DoD verification failed"),
            "MERGE": (
                ("Merge PR", "Merging PR", "Merged PR", "Merge failed")
                if pr_merged
                else ("Integrate", "Integrating", "Integrated", "Integration failed")
            ),
            "DONE": ("Complete", "Completing", "Completed", "Run failed"),
        }
        if aborted_by_user:
            stages = [(k, "fail" if st == "active" else st) for k, st in stages]
            stage_copy = {
                k: (p, a, d, "Aborted by user") for k, (p, a, d, _) in stage_copy.items()
            }
        return stages, stage_copy

    def _resolve_current_stage_badge(
        self,
        active: RunRecord,
        stages: list[tuple[str, str]],
        stage_copy: dict[str, tuple[str, str, str, str]],
        *,
        aborted_by_user: bool,
        activity_indicator: tuple[str, str] | None,
    ) -> tuple[str, str]:
        if aborted_by_user:
            return "User aborted", "#f38ba8"
        if activity_indicator is not None:
            return activity_indicator[0], activity_indicator[1]
        for key, st in stages:
            _, active_lbl, _, fail_lbl = stage_copy.get(key, (key, key, key, f"{key} failed"))
            if st == "fail":
                return fail_lbl, "#f38ba8"
            if st == "active":
                dots = "." * ((self._shimmer_frame // 2) % 3 + 1)
                return f"{active_lbl}{dots}", "#c4b5fd"
        if active.status == RunStatus.COMPLETED:
            return "Completed", "#a6e3a1"
        return "Pending", "#71717a"

    def _build_overview_title_line(
        self,
        active: RunRecord,
        metrics: dict[str, Any],
        *,
        is_fast: bool,
        iteration: int,
        cur_lbl: str,
        cur_style: str,
    ) -> Text:
        title_line = Text(no_wrap=False)
        if is_fast:
            title_line.append("⚡ ", style="bold #fbbf24")
        title_pending = not bool(metrics.get("title_generated")) and (
            active.status == RunStatus.PLANNING or (is_fast and active.status == RunStatus.RUNNING)
        )
        if title_pending:
            title_line.append_text(self._shimmer_text("Generating title", self._shimmer_frame, dots=True))
        else:
            title_line.append(active.title or active.id, style="bold #f4f4f5")
        if iteration > 1:
            title_line.append("  ·  ", style="#52525b")
            title_line.append(f"Round {iteration}", style="bold #22d3ee")
        if is_fast:
            title_line.append("  ·  ", style="#52525b")
            title_line.append("FAST", style="bold #fbbf24")
        title_line.append("  ·  ", style="#52525b")
        title_line.append(cur_lbl, style=cur_style)
        return title_line

    def _build_overview_progress_bar(
        self,
        active: RunRecord,
        pct: int,
        bar_color: str,
        run_elapsed: str,
        *,
        aborted_by_user: bool,
        avail_w: int,
    ) -> Text:
        bar_w = max(16, min(40, avail_w - 16))
        filled = max(0, min(bar_w, round(bar_w * (pct / 100.0))))
        bar_line = Text(no_wrap=True)
        is_active_bar = not aborted_by_user and active.status not in (
            RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.ABORTED
        )
        if filled > 0:
            if is_active_bar and filled < bar_w:
                bar_line.append("━" * (filled - 1), style=f"bold {bar_color}")
                bar_line.append("╸", style="bold #f4f4f5")
            else:
                bar_line.append("━" * filled, style=f"bold {bar_color}")
        if bar_w - filled > 0:
            bar_line.append("─" * (bar_w - filled), style="#3f3f46")
        bar_line.append(f"  {pct}%", style=f"bold {bar_color}")
        bar_line.append("  ·  ", style="#3f3f46")
        bar_line.append(run_elapsed, style="#a1a1aa" if not self._is_completed_run(active) else "#52525b")
        if aborted_by_user:
            bar_line.append("  ·  ", style="#3f3f46")
            bar_line.append("⏹ aborted", style="bold #f38ba8")
        return bar_line

    def _build_overview_header(
        self,
        active: RunRecord,
        pct: int,
        stages: list[tuple[str, str]],
        stage_copy: dict[str, tuple[str, str, str, str]],
        *,
        aborted_by_user: bool,
        activity_indicator: tuple[str, str] | None,
        avail_w: int,
    ) -> tuple[RenderableType, str]:
        metrics = active.baseline_metrics or {}
        is_fast = self._is_fast_run(active)
        cur_lbl, cur_style = self._resolve_current_stage_badge(
            active, stages, stage_copy, aborted_by_user=aborted_by_user, activity_indicator=activity_indicator
        )
        bar_color = (
            "#f38ba8"
            if aborted_by_user or active.status == RunStatus.FAILED
            else ("#a6e3a1" if active.status == RunStatus.COMPLETED else ("#fbbf24" if is_fast else _BRAND_PURPLE))
        )
        iteration = max(1, int(metrics.get("iteration") or 1))
        title_line = self._build_overview_title_line(
            active, metrics, is_fast=is_fast, iteration=iteration, cur_lbl=cur_lbl, cur_style=cur_style
        )
        elapsed_start = active.created_at
        if iteration > 1 and metrics.get("round_started_at"):
            with contextlib.suppress(ValueError, TypeError):
                elapsed_start = datetime.fromisoformat(str(metrics["round_started_at"]))
        run_elapsed = self._format_elapsed(
            elapsed_start, active.updated_at if self._is_completed_run(active) else None
        )
        bar_line = self._build_overview_progress_bar(
            active, pct, bar_color, run_elapsed, aborted_by_user=aborted_by_user, avail_w=avail_w
        )
        return Group(title_line, bar_line), run_elapsed

    def _append_sprint_stage_sublines(self, pipeline_lines: list[RenderableType]) -> None:
        workers = [
            t for t in self.active_tasks
            if t.status in (TaskStatus.IN_PROGRESS, TaskStatus.VERIFIED, TaskStatus.ESCALATED)
        ]
        if not workers:
            return
        noun = "subagent" if len(workers) == 1 else "subagents"
        worker_hdr = Text()
        worker_hdr.append("    ⚡ ", style="bold #c4b5fd")
        worker_hdr.append_text(
            self._shimmer_text(f"{len(workers)} {noun} active", self._shimmer_frame, dots=False)
        )
        pipeline_lines.append(worker_hdr)
        for worker in workers[:6]:
            glyph, w_color = (
                ("✓", "#22d3ee")
                if worker.status == TaskStatus.VERIFIED
                else (("!", "#f38ba8") if worker.status == TaskStatus.ESCALATED else ("●", "#c4b5fd"))
            )
            w_line = Text(no_wrap=True, overflow="ellipsis")
            w_line.append(f"      {glyph} ", style=f"bold {w_color}")
            w_line.append(worker.id, style="bold #e4e4e7")
            if title_txt := (worker.title or "").strip():
                w_line.append(f" · {title_txt}", style="#e4e4e7")
            if w_msg := (worker.status_message or "").strip():
                w_line.append(" — ", style="#52525b")
                w_line.append(w_msg, style="#a1a1aa")
            pipeline_lines.append(w_line)

    def _append_exec_stage_sublines(
        self, pipeline_lines: list[RenderableType], st: str, metrics: dict[str, Any]
    ) -> None:
        live_exec_msg = str(metrics.get("exec_status") or "").strip()
        exec_tid = str(metrics.get("exec_thread_id") or "").strip()
        if not (live_exec_msg or exec_tid):
            return
        sub = Text()
        sub.append("    ╰ ", style="#3f3f46")
        if live_exec_msg:
            if st == "fail":
                sub.append(live_exec_msg, style="#f38ba8")
            else:
                sub.append_text(self._shimmer_text(live_exec_msg, self._shimmer_frame, dots=False))
        if exec_tid and exec_tid[:12] not in live_exec_msg:
            if live_exec_msg:
                sub.append(" · ", style="#52525b")
            short_tid = exec_tid if len(exec_tid) <= 18 else f"{exec_tid[:15]}…"
            sub.append(f"Exec thread {short_tid}", style="#71717a")
        pipeline_lines.append(sub)

    def _append_stage_sublines(
        self,
        pipeline_lines: list[RenderableType],
        active: RunRecord,
        key: str,
        st: str,
        metrics: dict[str, Any],
    ) -> None:
        if key == "SPRINT":
            self._append_sprint_stage_sublines(pipeline_lines)
        elif key == "PLAN" and st in ("active", "fail"):
            self._append_plan_stage_sublines(pipeline_lines, st, metrics)
        elif key == "EXEC" and (
            st in ("active", "fail") or (st == "done" and active.status == RunStatus.RUNNING)
        ):
            self._append_exec_stage_sublines(pipeline_lines, st, metrics)

    def _append_plan_stage_sublines(
        self, pipeline_lines: list[RenderableType], st: str, metrics: dict[str, Any]
    ) -> None:
        live_plan_msg = str(metrics.get("status_message") or metrics.get("plan_status") or "").strip()
        plan_tid = str(metrics.get("plan_thread_id") or "").strip()
        if live_plan_msg or plan_tid:
            sub = Text()
            sub.append("    ╰ ", style="#3f3f46")
            if live_plan_msg:
                if st == "active":
                    sub.append_text(self._shimmer_text(live_plan_msg, self._shimmer_frame, dots=False))
                else:
                    sub.append(live_plan_msg, style="#f38ba8")
            if plan_tid:
                if live_plan_msg:
                    sub.append(" · ", style="#52525b")
                short_tid = plan_tid if len(plan_tid) <= 18 else f"{plan_tid[:15]}…"
                sub.append(f"Plan thread {short_tid}", style="#71717a")
            pipeline_lines.append(sub)
        planning_workers = metrics.get("planning_workers")
        if isinstance(planning_workers, dict) and planning_workers:
            worker_items = list(planning_workers.items())[-6:]
            if len(worker_items) >= 2:
                whdr = Text()
                whdr.append("    ⚡ ", style="bold #c4b5fd")
                whdr.append_text(
                    self._shimmer_text(
                        f"{len(worker_items)} planning subagents active",
                        self._shimmer_frame,
                        dots=False,
                    )
                )
                pipeline_lines.append(whdr)
            for wlabel, wmsg in worker_items:
                wline = Text(no_wrap=True, overflow="ellipsis")
                wline.append("      ● ", style="#c4b5fd")
                wline.append(f"[{self._format_worker_label(str(wlabel))}] ", style="bold #c4b5fd")
                wline.append(str(wmsg), style="#a1a1aa")
                pipeline_lines.append(wline)

    @staticmethod
    def _build_video_activity_line(
        active: RunRecord, *, demo_recorded: bool, col_w: int
    ) -> Text:
        line = Text()
        if demo_recorded:
            line.append("  ✓ ", style="#a6e3a1")
            line.append("Recorded PR video".ljust(col_w), style="#d4d4d8")
        elif active.status == RunStatus.COMPLETED:
            line.append("  · ", style="#3f3f46")
            line.append("No PR video", style="#52525b")
        else:
            line.append("  · ", style="#3f3f46")
            line.append("Record PR video", style="#52525b")
        return line

    @staticmethod
    def _build_pr_creation_line(
        active: RunRecord, *, creating_pr_active: bool, pr_created: bool, col_w: int
    ) -> Text:
        line = Text()
        if creating_pr_active:
            line.append("  ● ", style="bold #c4b5fd")
            line.append("Creating PR…", style="bold #c4b5fd")
        elif pr_created:
            line.append("  ✓ ", style="#a6e3a1")
            line.append("Created PR".ljust(col_w), style="#d4d4d8")
        elif active.status == RunStatus.COMPLETED:
            line.append("  ✗ ", style="bold #f38ba8")
            line.append("PR not created", style="bold #f38ba8")
        else:
            line.append("  · ", style="#3f3f46")
            line.append("Create PR", style="#52525b")
        return line

    def _pr_activity_flags(
        self,
        active: RunRecord,
        metrics: dict[str, Any],
        *,
        aborted_by_user: bool,
        activity_indicator: tuple[str, str] | None,
    ) -> tuple[bool, bool, bool, bool, bool, bool]:
        event_types = {str(getattr(ev, "event_type", "")) for ev in self.active_events}
        recording_active = activity_indicator is not None and activity_indicator[1] == "#fbbf24"
        creating_pr = activity_indicator is not None and "Creating PR" in activity_indicator[0]
        demo_recorded = bool(metrics.get("demo_recorded") or event_types & {"demos_recorded", "demo_recorded"})
        pr_created = bool(active.pr_url or event_types & {"run_completed", "pr_created"})
        show_video = demo_recorded or recording_active or (
            not aborted_by_user
            and (self._demo_video_enabled or bool(event_types & {"pr_video_recording", "demos_recorded"}))
        )
        show_pr = pr_created or creating_pr or (
            not aborted_by_user
            and ("pr_creating" in event_types or active.status in (RunStatus.INTEGRATING, RunStatus.COMPLETED))
        )
        return recording_active, creating_pr, demo_recorded, pr_created, show_video, show_pr

    def _build_pr_activity_lines(
        self,
        active: RunRecord,
        metrics: dict[str, Any],
        *,
        aborted_by_user: bool,
        activity_indicator: tuple[str, str] | None,
        col_w: int,
    ) -> tuple[list[Text], bool]:
        recording_active, creating_pr, demo_recorded, pr_created, show_video, show_pr = (
            self._pr_activity_flags(
                active, metrics, aborted_by_user=aborted_by_user, activity_indicator=activity_indicator
            )
        )
        lines: list[Text] = []
        if show_video and not recording_active:
            lines.append(self._build_video_activity_line(active, demo_recorded=demo_recorded, col_w=col_w))
        if show_pr:
            lines.append(
                self._build_pr_creation_line(
                    active, creating_pr_active=creating_pr, pr_created=pr_created, col_w=col_w
                )
            )
        return lines, recording_active

    def _format_pipeline_stage_line(
        self,
        st: str,
        labels: tuple[str, str, str, str],
        secs: int | None,
        col_w: int,
    ) -> Text:
        pending_lbl, active_lbl, done_lbl, fail_lbl = labels
        sec_str = self._format_stage_duration(secs) if secs is not None else ""
        line = Text()
        if st == "done":
            line.append("  ✓ ", style="#a6e3a1")
            line.append(done_lbl.ljust(col_w), style="#d4d4d8")
            if sec_str:
                line.append(sec_str, style="#52525b")
        elif st == "active":
            line.append("  ✦ ", style=f"bold {_BRAND_PURPLE}")
            shimmer = self._shimmer_text(active_lbl, self._shimmer_frame)
            line.append_text(shimmer)
            if sec_str:
                line.append(" " * max(1, col_w - len(shimmer.plain)) + sec_str, style="#a1a1aa")
        elif st == "fail":
            line.append("  ✗ ", style="bold #f38ba8")
            line.append(fail_lbl.ljust(col_w), style="bold #f38ba8")
            if sec_str:
                line.append(sec_str, style="#52525b")
        else:
            line.append("  · ", style="#3f3f46")
            line.append(pending_lbl, style="#52525b")
        return line

    def _build_pipeline_lines(
        self,
        active: RunRecord,
        stages: list[tuple[str, str]],
        stage_copy: dict[str, tuple[str, str, str, str]],
        stage_secs: dict[str, int | None],
        *,
        aborted_by_user: bool,
        activity_indicator: tuple[str, str] | None,
        run_elapsed: str,
    ) -> tuple[list[RenderableType], bool]:
        metrics = active.baseline_metrics or {}
        activity_hdr = Text()
        activity_hdr.append("Activity", style="bold #71717a")
        activity_hdr.append("  ·  ", style="#3f3f46")
        activity_hdr.append(
            run_elapsed, style="#a1a1aa" if not self._is_completed_run(active) else "#52525b"
        )
        pipeline_lines: list[RenderableType] = [activity_hdr]
        if aborted_by_user:
            abort_line = Text()
            abort_line.append("  ⏹ ", style="bold #f38ba8")
            abort_line.append("User aborted run", style="bold #f38ba8")
            pipeline_lines.append(abort_line)
        col_w = 24
        for key, st in stages:
            labels = stage_copy.get(key, (key, key, key, f"{key} failed"))
            pipeline_lines.append(self._format_pipeline_stage_line(st, labels, stage_secs.get(key), col_w))
            self._append_stage_sublines(pipeline_lines, active, key, st, metrics)

        pr_lines, recording_active = self._build_pr_activity_lines(
            active, metrics, aborted_by_user=aborted_by_user, activity_indicator=activity_indicator, col_w=col_w
        )
        if pr_lines:
            if len(pipeline_lines) > 1:
                final_stage = pipeline_lines.pop()
                pipeline_lines.extend(pr_lines)
                pipeline_lines.append(final_stage)
            else:
                pipeline_lines.extend(pr_lines)
        return pipeline_lines, recording_active

    @staticmethod
    def _is_tester_worker_key(val: str) -> bool:
        return any(tok in val.lower() for tok in ("test", "holdout", "qa"))

    def _index_fast_worker_status(self, raw_workers: Any) -> dict[tuple[str, str], str]:
        worker_status: dict[tuple[str, str], str] = {}
        if not isinstance(raw_workers, dict):
            return worker_status
        for wk, wv in raw_workers.items():
            wk_str = str(wk).strip()
            if not wk_str or is_orchestrator_worker_label(wk_str):
                continue
            grp = "tester" if self._is_tester_worker_key(wk_str) else "exec"
            m_tid = re.search(r"\b(T\d+)\b", wk_str, flags=re.IGNORECASE)
            row_id = m_tid.group(1).upper() if m_tid else self._format_worker_label(wk_str)
            worker_status[(grp, row_id)] = str(wv or "").strip()
        return worker_status

    def _append_fast_row(
        self,
        buckets: dict[str, list[tuple[str, str, bool]]],
        seen: set[tuple[str, str]],
        grp: str,
        row_id: str,
        title: str,
        live_msg: str,
        *,
        run_done: bool,
        post_phase: bool,
    ) -> None:
        if (grp, row_id) in seen:
            return
        seen.add((grp, row_id))
        done = self._fast_worker_is_done(live_msg, t_done=run_done, post_phase=post_phase)
        buckets[grp].append((row_id, title or row_id, done))

    def _collect_fast_task_rows(
        self, active: RunRecord
    ) -> tuple[list[tuple[str, str, bool]], list[tuple[str, str, bool]]]:
        metrics_fast = active.baseline_metrics or {}
        post_phase = self._activity_indicator(active) is not None
        run_done = self._is_completed_run(active) and active.status == RunStatus.COMPLETED
        worker_status = self._index_fast_worker_status(metrics_fast.get("planning_workers") or {})
        buckets: dict[str, list[tuple[str, str, bool]]] = {"tester": [], "exec": []}
        seen: set[tuple[str, str]] = set()
        for draft in metrics_fast.get("planned_tasks") or []:
            if not isinstance(draft, dict) or not str(draft.get("id") or "").strip():
                continue
            grp = "tester" if self._is_tester_worker_key(str(draft.get("agent") or "exec")) else "exec"
            row_id = str(draft.get("id") or "").strip().upper()
            d_title = str(draft.get("title") or "").strip()
            self._append_fast_row(
                buckets, seen, grp, row_id, d_title, worker_status.get((grp, row_id), d_title),
                run_done=run_done, post_phase=post_phase,
            )
        for (grp, row_id), wv_str in worker_status.items():
            if "beyonder" not in row_id.lower():
                self._append_fast_row(
                    buckets, seen, grp, row_id, wv_str, wv_str, run_done=run_done, post_phase=post_phase
                )
        return buckets["tester"], buckets["exec"]

    def _build_fast_overview_tasks(self, active: RunRecord) -> list[RenderableType]:
        blocks: list[RenderableType] = [Rule(style="#3f3f46"), Text("Tasks", style="bold #71717a")]
        tester_rows, exec_rows = self._collect_fast_task_rows(active)

        def _append_group(heading: str, color: str, rows: list[tuple[str, str, bool]]) -> None:
            if not rows:
                return
            blocks.append(Text(heading, style=f"bold {color}"))
            for rid, rtitle, rdone in rows:
                d_row = Table.grid(expand=True)
                d_row.add_column(ratio=1, justify="left", no_wrap=True)
                d_row.add_column(justify="right", no_wrap=True)
                d_left = Text()
                d_left.append("  ")
                d_left.append("✓ " if rdone else "● ", style="#a6e3a1" if rdone else color)
                d_left.append(f"{rid} ", style=f"bold {color}")
                d_left.append(rtitle.lstrip("✓ ").strip() or rtitle, style="#f4f4f5")
                d_right = Text(no_wrap=True, overflow="ellipsis")
                d_right.append("  done" if rdone else "  working", style="#a6e3a1" if rdone else color)
                d_row.add_row(d_left, d_right)
                blocks.append(d_row)

        if tester_rows or exec_rows:
            _append_group("Tester", "#22d3ee", tester_rows)
            if tester_rows and exec_rows:
                blocks.append(Text(""))
            _append_group("Exec", "#c4b5fd", exec_rows)
        elif active.status == RunStatus.RUNNING:
            ph = Text()
            ph.append("  ✦ ", style="#c4b5fd")
            ph.append_text(
                self._shimmer_text(
                    "Beyonder is splitting tasks for Tester ∥ Exec",
                    self._shimmer_frame,
                    dots=True,
                    palette="purple",
                )
            )
            blocks.append(ph)
        return blocks

    def _build_agile_tester_row(
        self,
        active: RunRecord,
        task: TaskRecord,
        *,
        h_ready: bool,
        tester_done: bool,
        tester_ok: bool,
    ) -> Table:
        if h_ready:
            h_glyph, h_color, h_msg = "✓", "#a6e3a1", "holdouts ready"
        elif tester_done and not tester_ok:
            h_glyph, h_color, h_msg = "!", "#f38ba8", "holdouts failed"
        elif active.status == RunStatus.RUNNING:
            h_glyph, h_color, h_msg = "●", "#22d3ee", "writing holdouts…"
        else:
            h_glyph, h_color, h_msg = "○", "#52525b", "pending"
        h_row = Table.grid(expand=True)
        h_row.add_column(ratio=1, justify="left", no_wrap=True)
        h_row.add_column(justify="right", no_wrap=True)
        h_left = Text()
        h_left.append("  ")
        h_left.append(f"{h_glyph} ", style=h_color)
        h_left.append(f"{task.id} ", style="bold #22d3ee")
        h_left.append(f"Holdouts · {task.title}", style="#f4f4f5")
        h_right = Text(no_wrap=True, overflow="ellipsis")
        if not h_ready and not tester_done and active.status == RunStatus.RUNNING:
            h_right.append_text(
                self._shimmer_text(h_msg.rstrip(".…"), self._shimmer_frame, dots=True, palette="cyan")
            )
        else:
            h_right.append(h_msg, style=h_color)
        h_row.add_row(h_left, h_right)
        return h_row

    @staticmethod
    def _should_show_agile_tester_section(
        active: RunRecord, metrics: dict[str, Any], ready_holdouts: set[str]
    ) -> bool:
        if active.status not in (
            RunStatus.RUNNING, RunStatus.INTEGRATING, RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.ABORTED,
        ):
            return False
        workers = metrics.get("orchestrator_workers")
        tester_active = bool(metrics.get("tester_thread_id") or (isinstance(workers, dict) and "tester" in workers))
        holdouts_ready = str(metrics.get("holdouts_status") or "").strip().lower() == "ready"
        return tester_active or bool(ready_holdouts) or holdouts_ready or bool(metrics.get("orchestrator_tester_done"))

    def _append_agile_tester_task_rows(
        self, task_blocks: list[RenderableType], active: RunRecord, display_tasks: list[TaskRecord]
    ) -> None:
        metrics = active.baseline_metrics or {}
        ready_holdouts = {str(t) for t in (metrics.get("holdouts_ready_tasks") or []) if str(t)}
        if not self._should_show_agile_tester_section(active, metrics, ready_holdouts):
            task_blocks.append(Text("Exec", style="bold #c4b5fd"))
            return
        holdouts_all_ready = str(metrics.get("holdouts_status") or "").strip().lower() == "ready"
        tester_done = bool(metrics.get("orchestrator_tester_done"))
        tester_ok = bool(metrics.get("orchestrator_tester_ok"))
        task_blocks.append(Text("Tester", style="bold #22d3ee"))
        for idx_h, task in enumerate(display_tasks):
            task_blocks.append(
                self._build_agile_tester_row(
                    active,
                    task,
                    h_ready=(holdouts_all_ready or task.id in ready_holdouts),
                    tester_done=tester_done,
                    tester_ok=tester_ok,
                )
            )
            if idx_h < len(display_tasks) - 1:
                task_blocks.append(Text(""))
        task_blocks.extend([Text(""), Text("Exec", style="bold #c4b5fd")])

    def _build_agile_exec_task_row(
        self, task: TaskRecord, gate_ms_by_task: dict[str, int], *, pr_merged: bool
    ) -> list[RenderableType]:
        visual_map = {
            TaskStatus.MERGED: ("✓", "#a6e3a1", "merged", "Merged"),
            TaskStatus.VERIFIED: ("✓", _BRAND_PURPLE, "verified", "Passed checks"),
            TaskStatus.IN_PROGRESS: ("●", "#c4b5fd", "working", "Working…"),
            TaskStatus.READY: ("◐", "#c4b5fd", "ready", "Ready"),
            TaskStatus.ESCALATED: ("!", "#f38ba8", task.status.value, task.status.value),
            TaskStatus.FAILED: ("!", "#f38ba8", task.status.value, task.status.value),
        }
        glyph, color, _, default_msg = visual_map.get(
            task.status, ("○", "#52525b", task.status.value, task.status.value)
        )
        if task.started_at is not None:
            end_ts = None if task.status == TaskStatus.IN_PROGRESS else task.updated_at
            elapsed_str = self._format_elapsed(task.started_at, end_ts)
        elif task.id in gate_ms_by_task:
            elapsed_str = f"{max(1, round(gate_ms_by_task[task.id] / 1000))}s"
        else:
            elapsed_str = "—"

        status_msg = task.status_message.strip() or default_msg
        if not pr_merged and status_msg.lower() == "completed & merged":
            status_msg = "Merged"

        row_tbl = Table.grid(expand=True)
        row_tbl.add_column(ratio=1, justify="left", no_wrap=True)
        row_tbl.add_column(justify="right", no_wrap=True)
        t_left = Text()
        t_left.append("  ")
        t_left.append(f"{glyph} ", style=color)
        t_left.append(f"{task.id} ", style="bold #c4b5fd")
        t_left.append(task.title, style="#f4f4f5")
        t_right = Text(no_wrap=True, overflow="ellipsis")
        if task.status == TaskStatus.IN_PROGRESS:
            t_right.append_text(
                self._shimmer_text(status_msg.rstrip(".…"), self._shimmer_frame, dots=True)
            )
        else:
            t_right.append(status_msg, style=color if task.status != TaskStatus.PENDING else "#71717a")
        if elapsed_str and elapsed_str != "—":
            t_right.append(f"  {elapsed_str}", style="#52525b")
        row_tbl.add_row(t_left, t_right)

        out: list[RenderableType] = [row_tbl]
        if task.depends_on:
            dep_line = Text(no_wrap=True, overflow="ellipsis")
            dep_line.append("  ↳ ", style="#3f3f46")
            dep_line.append("depends on ", style="#71717a")
            dep_line.append(", ".join(task.depends_on), style="#a1a1aa")
            out.append(dep_line)
        return out

    def _build_planned_draft_task_blocks(
        self, planned_drafts: list[dict[str, Any]]
    ) -> list[RenderableType]:
        blocks: list[RenderableType] = [Text("Tasks", style="bold #71717a")]
        if not planned_drafts:
            ph = Text()
            ph.append("  ✦ ", style="#c4b5fd")
            ph.append_text(
                self._shimmer_text(
                    "Plan Orchestrator is drafting tasks", self._shimmer_frame, dots=True, palette="purple"
                )
            )
            blocks.append(ph)
            return blocks
        for idx_d, draft in enumerate(planned_drafts):
            draft_row = Table.grid(expand=True)
            draft_row.add_column(ratio=1, justify="left", no_wrap=True)
            draft_row.add_column(justify="right", no_wrap=True)
            d_left = Text()
            d_left.append("◐ ", style="#c4b5fd")
            d_left.append(f"{str(draft.get('id') or '').strip()} ", style="bold #e4e4e7")
            d_left.append(str(draft.get("title") or "").strip(), style="#f4f4f5")
            draft_row.add_row(d_left, Text("drafted", style="#c4b5fd", no_wrap=True))
            blocks.append(draft_row)
            if idx_d < len(planned_drafts) - 1:
                blocks.append(Text(""))
        return blocks

    def _build_agile_overview_tasks(
        self, active: RunRecord, *, pr_merged: bool
    ) -> list[RenderableType]:
        planned_drafts = [
            draft
            for draft in ((active.baseline_metrics or {}).get("planned_tasks") or [])
            if isinstance(draft, dict) and str(draft.get("id") or "").strip()
        ]
        if active.status in (RunStatus.PLANNING, RunStatus.DOR_PENDING) and (
            planned_drafts or not self.active_tasks
        ):
            return self._build_planned_draft_task_blocks(planned_drafts)

        gate_ms_by_task: dict[str, int] = {}
        for g in self.active_gates:
            if g.task_id:
                gate_ms_by_task[g.task_id] = gate_ms_by_task.get(g.task_id, 0) + g.duration_ms
        task_blocks: list[RenderableType] = [Text("Tasks", style="bold #71717a")]
        if self.active_tasks:
            self._append_agile_tester_task_rows(task_blocks, active, self.active_tasks)
        for idx_t, task in enumerate(self.active_tasks):
            task_blocks.extend(
                self._build_agile_exec_task_row(task, gate_ms_by_task, pr_merged=pr_merged)
            )
            if idx_t < len(self.active_tasks) - 1:
                task_blocks.append(Text(""))
        return task_blocks

    def _overview_available_width(self) -> int:
        try:
            board_w = self.query_one("#live-board").size.width
            return max(24, board_w - 4) if board_w > 0 else max(24, self.size.width - 28)
        except Exception:  # noqa: BLE001
            return 100

    @staticmethod
    def _demo_recording_caption(metrics: dict[str, Any]) -> str:
        workers_map = metrics.get("planning_workers")
        pr_vid_worker = (
            str(workers_map.get("pr-video") or "").strip() if isinstance(workers_map, dict) else ""
        )
        pr_vid_active = bool(pr_vid_worker and not pr_vid_worker.startswith("✓"))
        return str((pr_vid_worker if pr_vid_active else "") or metrics.get("demo_status") or "").strip()

    def _build_overview_parts(
        self, active: RunRecord
    ) -> tuple[RenderableType, RenderableType | None]:
        pct, raw_stages = self._pipeline_stages(active)
        metrics = active.baseline_metrics or {}
        pr_merged = bool(metrics.get("pr_merged"))
        aborted_by_user = bool(metrics.get("aborted_by_user") or active.status == RunStatus.ABORTED)
        activity_indicator = self._activity_indicator(active)
        stages, stage_copy = self._build_stage_copy(
            active, pr_merged=pr_merged, aborted_by_user=aborted_by_user, stages=raw_stages
        )
        avail_w = self._overview_available_width()
        header_txt, run_elapsed = self._build_overview_header(
            active, pct, stages, stage_copy,
            aborted_by_user=aborted_by_user, activity_indicator=activity_indicator, avail_w=avail_w,
        )
        pipeline_lines, recording_active = self._build_pipeline_lines(
            active, stages, stage_copy, self._stage_seconds(active),
            aborted_by_user=aborted_by_user, activity_indicator=activity_indicator, run_elapsed=run_elapsed,
        )
        orchestrator_view = self._build_orchestrator_grid(active, avail_w)
        rail_tbl: RenderableType = (
            orchestrator_view if orchestrator_view is not None else Group(*pipeline_lines)
        )
        recording_blocks = (
            self._build_recording_status_blocks(self._demo_recording_caption(metrics))
            if recording_active
            else []
        )
        convo_blocks = self._build_conversation_blocks(active)
        tail: list[RenderableType] = [Rule(style="#3f3f46"), *convo_blocks] if convo_blocks else []
        top = Group(header_txt, Text(""), rail_tbl, *recording_blocks)
        if self._is_fast_run(active) and not self.active_tasks:
            return top, Group(*self._build_fast_overview_tasks(active), *tail)
        return top, Group(Rule(style="#8b5cf6"), *self._build_agile_overview_tasks(active, pr_merged=pr_merged), *tail)
