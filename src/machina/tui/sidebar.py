"""Sidebar rendering, run groups, git sync controls, and agent thread status."""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from datetime import datetime
from typing import Any

from rich.cells import cell_len
from rich.text import Text
from textual import events
from textual.widgets import Static

from machina.git_sync import (
    GitSyncStatus,
    format_git_sync_label,
    get_git_sync_status,
    sync_git_branch,
)
from machina.models import (
    BEYONDER_WORKER_ROLES,
    RunProfile,
    RunRecord,
    RunStatus,
)
from machina.tui.theme import (
    _BRAND_PURPLE,
    _SIDEBAR_DELETE_ICON,
    _truncate_to_cells,
    tui_attr,
)


def _sidebar_run_display_label(r: RunRecord, *, is_fast: bool) -> str:
    """Return the normalized single-line display title for a sidebar run row."""
    title_pending = (
        r.status in (RunStatus.PLANNING, RunStatus.RUNNING)
        and not bool((r.baseline_metrics or {}).get("title_generated"))
        and (r.status == RunStatus.PLANNING or is_fast)
    )
    raw_label = "Generating title…" if title_pending else (r.title or r.id)
    return re.sub(r"\s+", " ", raw_label).strip() or r.id


class SidebarMixin:
    """Mixin managing sidebar rendering, hit-testing, git sync, and worker status."""

    def _sidebar_click_line(self, event: events.MouseEvent) -> int | None:
        sidebar_content = self.query_one("#sidebar-content", Static)
        sidebar = self.query_one("#sidebar")
        if not sidebar_content.display or not sidebar.display:
            return None
        if not sidebar_content.region.contains(int(event.screen_x), int(event.screen_y)):
            return None
        return int(event.screen_y) - sidebar_content.region.y

    def _click_hits_sidebar_run(self, event: events.MouseEvent) -> str | None:
        line_idx = self._sidebar_click_line(event)
        if line_idx is None:
            return None
        for start_line, end_line, run_id in self._sidebar_run_lines:
            if start_line <= line_idx <= end_line:
                return run_id
        return None

    def _click_hits_sidebar_delete(self, event: events.MouseEvent) -> str | None:
        sidebar_content = self.query_one("#sidebar-content", Static)
        sidebar = self.query_one("#sidebar")
        if not sidebar_content.display or not sidebar.display:
            return None
        content_reg = sidebar_content.content_region
        if not content_reg.contains(int(event.screen_x), int(event.screen_y)):
            return None
        line_idx = int(event.screen_y) - content_reg.y
        col_idx = int(event.screen_x) - content_reg.x
        reg_width = content_reg.width
        for target_line, start_col, end_col, run_id in self._sidebar_delete_lines:
            if line_idx == target_line and start_col <= col_idx <= end_col:
                return run_id
            if reg_width > 0 and end_col >= reg_width:
                wrapped_line = target_line + (start_col // reg_width)
                wrapped_start = start_col % reg_width
                wrapped_end = wrapped_start + (end_col - start_col)
                if line_idx == wrapped_line and wrapped_start <= col_idx <= wrapped_end:
                    return run_id
        return None

    def _click_hits_sidebar_header(self, event: events.MouseEvent) -> str | None:
        line_idx = self._sidebar_click_line(event)
        if line_idx is None:
            return None
        if (
            self._sidebar_ongoing_header_line is not None
            and line_idx == self._sidebar_ongoing_header_line
        ):
            return "ongoing"
        if (
            self._sidebar_completed_header_line is not None
            and line_idx == self._sidebar_completed_header_line
        ):
            return "completed"
        return None

    def _click_hits_sidebar_start_pg(self, event: events.MouseEvent) -> bool:
        if self._sidebar_start_pg_line is None or self.pg_online or self._starting_postgres:
            return False
        return self._sidebar_click_line(event) == self._sidebar_start_pg_line

    def _click_hits_sidebar_git_sync(self, event: events.MouseEvent) -> bool:
        if self._sidebar_git_sync_line is None or self._git_syncing:
            return False
        return self._sidebar_click_line(event) == self._sidebar_git_sync_line

    async def _delete_completed_run(self, run_id: str) -> None:
        """Delete a completed run from the store and refresh the UI."""
        run = next((r for r in self.runs if r.id == run_id), None)
        if run is None or not self._is_completed_run(run):
            return
        label = run.title or run.id
        try:
            await self._with_store(lambda s: s.delete_run(run.id))
        except Exception as exc:  # noqa: BLE001
            self._show(Text(f"✗ Failed to delete {label}: {exc}", style="#f38ba8"))
            return
        if self.active_run_id == run.id:
            self.active_run_id = None
        await self._refresh_state()
        self._show(Text(f"✓ Deleted {label}", style="#a6e3a1"), ttl=4.0)

    def _handle_resizer_mouse_down(self, event: events.MouseDown) -> bool:
        with contextlib.suppress(Exception):
            resizer = self.query_one("#sidebar-resizer", Static)
            if resizer.display and resizer.region.contains(int(event.screen_x), int(event.screen_y)):
                self._resizing_sidebar = True
                resizer.set_class(True, "-dragging")
                resizer.update("↔")
                self.capture_mouse(resizer)
                event.stop()
                return True
        return False

    async def _handle_sidebar_click(self, event: events.MouseDown) -> bool:
        group_hit = self._click_hits_sidebar_header(event)
        if group_hit == "ongoing":
            self._ongoing_expanded = not self._ongoing_expanded
            self._update_sidebar(force=True)
            return True
        if group_hit == "completed":
            self._completed_expanded = not self._completed_expanded
            self._update_sidebar(force=True)
            return True
        delete_run_id = self._click_hits_sidebar_delete(event)
        if delete_run_id is not None:
            event.stop()
            self.screen.set_focus(None)
            await self._delete_completed_run(delete_run_id)
            return True
        run_id = self._click_hits_sidebar_run(event)
        if run_id is not None:
            self.screen.set_focus(None)
            if run_id != self.active_run_id or self._new_run_page or self._ask_session_active:
                was_ask = self._ask_session_active
                self._ask_session_active = False
                self._stop_ask_polling()
                self._new_run_page = False
                if self.active_tab == "conversation":
                    self.active_tab = "overview"
                if was_ask:
                    self._show("")
                self._sync_guided_bar()
                self.active_run_id = run_id
                await self._refresh_state(force=True)
            return True
        if self._click_hits_sidebar_start_pg(event):
            await self._start_postgres()
            return True
        if self._click_hits_sidebar_git_sync(event):
            self._trigger_git_sync()
            return True
        return False

    def _schedule_git_sync_refresh(self) -> None:
        if not self.is_mounted:
            return
        self.run_worker(self._refresh_git_sync(fetch=True), exclusive=False)

    async def _refresh_git_sync(self, *, fetch: bool = True) -> None:
        get_status_fn = tui_attr("get_git_sync_status", get_git_sync_status)
        try:
            status = await asyncio.to_thread(get_status_fn, self.repo_path, fetch=fetch)
        except Exception as exc:  # noqa: BLE001
            status = GitSyncStatus(is_repo=False, branch="", error=str(exc))
        if not self.is_mounted:
            return
        self._git_sync_status = status
        self._update_sidebar()

    def _trigger_git_sync(self) -> None:
        if self._git_syncing:
            return
        self._git_syncing = True
        self._update_sidebar(force=True)
        self.run_worker(self._run_git_sync_worker(), exclusive=False)

    async def _run_git_sync_worker(self) -> None:
        sync_fn = tui_attr("sync_git_branch", sync_git_branch)
        try:
            result = await asyncio.to_thread(sync_fn, self.repo_path)
            self._git_sync_status = result.status
            self.notify(
                result.message,
                severity="information" if result.ok else "error",
                timeout=6.0,
            )
        except Exception as exc:  # noqa: BLE001
            self.notify(f"Git sync failed: {exc}", severity="error", timeout=6.0)
        finally:
            self._git_syncing = False
            if self.is_mounted:
                self._update_sidebar(force=True)

    @staticmethod
    def _sidebar_profile_style(profile: RunProfile) -> str:
        """Return the sidebar accent color for a run profile."""
        return {
            RunProfile.FEATURE: "#a78bfa",
            RunProfile.BUGFIX: "#fbbf24",
            RunProfile.OPTIMIZE: "#2dd4bf",
        }.get(profile, "#71717a")

    def _sidebar_run_tuples(self, runs: list[RunRecord]) -> tuple[tuple[Any, ...], ...]:
        return tuple(
            (
                r.id,
                r.title,
                r.profile.value,
                r.status.value,
                self._is_fast_run(r),
                self._activity_indicator(r),
            )
            for r in runs[:6]
        )

    def _sidebar_render_key(self) -> tuple[Any, ...]:
        ongoing, completed = self._partition_runs()
        active = self._active_run()
        active_stages = (
            RunStatus.RUNNING,
            RunStatus.INTEGRATING,
            RunStatus.DOR_PENDING,
        )
        has_shimmering = any(r.status in active_stages for r in ongoing[:6])
        return (
            self.pg_online,
            self._starting_postgres,
            bool(self.docker_version),
            self._git_sync_status,
            self._git_syncing,
            self._t3_model,
            self._t3_thought_option_id,
            self._t3_thought_level,
            self._t3_plan_thread_id,
            self._t3_exec_thread_id,
            self._new_run_page,
            self._ongoing_expanded,
            self._completed_expanded,
            active.id if active is not None else None,
            len(ongoing),
            self._sidebar_run_tuples(ongoing),
            len(completed),
            self._sidebar_run_tuples(completed),
            self._shimmer_frame if has_shimmering else None,
        )

    def _git_sync_style(self, status: GitSyncStatus | None) -> str:
        """Return the sidebar color token for the current Git Sync state."""
        if self._git_syncing:
            return "#c4b5fd"
        if status is None or not status.is_repo:
            return "#71717a"
        if status.error:
            return "#f38ba8"
        if status.branch == "HEAD" or not status.has_upstream:
            return "#fbbf24"
        if status.behind == 0 and status.ahead == 0:
            return "#a6e3a1"
        return "#fbbf24"

    def _append_run_status_tail(
        self,
        txt: Text,
        r: RunRecord,
        *,
        is_active: bool,
        is_active_stage: bool,
    ) -> None:
        """Append the colored status text suffix for a non-completed sidebar run."""
        txt.append(" · ", style="#52525b")
        if is_active_stage:
            txt.append_text(self._shimmer_text(r.status.value, self._shimmer_frame))
            return
        if r.status == RunStatus.AWAITING_APPROVAL:
            txt.append(r.status.value, style="#c4b5fd")
            return
        if (r.baseline_metrics or {}).get("aborted_by_user"):
            txt.append("aborted", style="#f38ba8")
            return
        if r.status in (RunStatus.FAILED, RunStatus.ABORTED):
            txt.append(r.status.value, style="#f38ba8")
            return
        txt.append(r.status.value, style=_BRAND_PURPLE if is_active else "#52525b")

    def _append_sidebar_run_status(
        self,
        txt: Text,
        r: RunRecord,
        *,
        is_active: bool,
        is_active_stage: bool,
        is_fast: bool,
        narrow_sb: bool,
    ) -> None:
        """Append the profile/iteration/status metadata line for a sidebar run."""
        txt.append("  ", style="#52525b")
        txt.append(r.profile.value, style=self._sidebar_profile_style(r.profile))
        r_iter = max(1, int((r.baseline_metrics or {}).get("iteration") or 1))
        if r_iter > 1:
            txt.append(" · ", style="#52525b")
            txt.append(f"R{r_iter}", style="bold #22d3ee")
        if is_fast:
            txt.append(" · ", style="#52525b")
            txt.append("fast", style="#fbbf24")
        activity_indicator = self._activity_indicator(r)
        if activity_indicator is not None:
            _act_label, act_color = activity_indicator
            short_act = "video" if act_color == "#fbbf24" else "PR"
            txt.append(" · ", style="#52525b")
            txt.append(f"● {short_act}", style=f"bold {act_color}")
        elif r.status != RunStatus.COMPLETED and not (is_fast and narrow_sb):
            self._append_run_status_tail(
                txt,
                r,
                is_active=is_active,
                is_active_stage=is_active_stage,
            )
        txt.append("\n")

    def _sidebar_run_glyph(
        self,
        r: RunRecord,
        *,
        is_active: bool,
        is_active_stage: bool,
    ) -> tuple[str, str]:
        """Return ``(glyph_prefix, rich_style)`` for a sidebar run row."""
        ongoing_glyphs = ("✦", "✧", "⋆", "✧")
        ongoing_glyph_styles = ("#f4f4f5", "#c4b5fd", "#8b5cf6", "#a78bfa")
        if r.status == RunStatus.AWAITING_APPROVAL:
            return "◆ ", "#c4b5fd"
        if is_active_stage:
            idx = self._shimmer_frame % len(ongoing_glyphs)
            return f"{ongoing_glyphs[idx]} ", ongoing_glyph_styles[idx]
        if r.status == RunStatus.COMPLETED:
            return "✓ ", "#a6e3a1"
        if r.status in (RunStatus.FAILED, RunStatus.ABORTED):
            return "✗ ", "#f38ba8"
        if is_active:
            return "▶ ", _BRAND_PURPLE
        return "  ", "#52525b"

    @staticmethod
    def _format_sidebar_run_label(
        r: RunRecord,
        *,
        is_fast: bool,
        sb_width: int,
        show_delete: bool = False,
        prefix: str | None = None,
    ) -> str:
        """Compute the truncated display title for a sidebar run row."""
        label = _sidebar_run_display_label(r, is_fast=is_fast)
        if prefix is not None:
            prefix_cols = cell_len(prefix)
        else:
            prefix_cols = cell_len("✓ ") + (cell_len("⚡ ") if is_fast else 0)
        delete_cols = (1 + cell_len(_SIDEBAR_DELETE_ICON)) if show_delete else 0
        usable_cols = max(12, sb_width - 5)
        max_cols = max(0, usable_cols - prefix_cols - delete_cols)
        return _truncate_to_cells(label, max_cols)

    def _append_sidebar_run_row(
        self,
        txt: Text,
        r: RunRecord,
        *,
        active: RunRecord | None,
        sb_width: int,
    ) -> None:
        """Append a single sidebar run entry and record its clickable line span."""
        start_line = txt.plain.count("\n")
        is_active = (not self._new_run_page) and active is not None and r.id == active.id
        is_fast = self._is_fast_run(r)
        is_active_stage = r.status in (
            RunStatus.RUNNING,
            RunStatus.INTEGRATING,
            RunStatus.DOR_PENDING,
        )
        glyph, g_style = self._sidebar_run_glyph(
            r, is_active=is_active, is_active_stage=is_active_stage
        )
        prefix = f"{glyph}⚡ " if is_fast else glyph
        txt.append(glyph, style=g_style)
        if is_fast:
            txt.append("⚡ ", style="bold #fbbf24")
        show_delete = self._is_completed_run(r)
        short_label = self._format_sidebar_run_label(
            r,
            is_fast=is_fast,
            sb_width=sb_width,
            show_delete=show_delete,
            prefix=prefix,
        )
        txt.append(short_label, style="bold #f4f4f5" if is_active else "#a1a1aa")
        if show_delete:
            txt.append(" ")
            delete_line = txt.plain.count("\n")
            line_before_icon = txt.plain.rsplit("\n", 1)[-1]
            start_col = cell_len(line_before_icon)
            txt.append(_SIDEBAR_DELETE_ICON, style="#71717a")
            end_col = start_col + cell_len(_SIDEBAR_DELETE_ICON) - 1
            self._sidebar_delete_lines.append((delete_line, start_col, end_col, r.id))
        txt.append("\n")
        self._append_sidebar_run_status(
            txt,
            r,
            is_active=is_active,
            is_active_stage=is_active_stage,
            is_fast=is_fast,
            narrow_sb=sb_width < 34,
        )
        end_line = max(start_line, txt.plain.count("\n") - 1)
        self._sidebar_run_lines.append((start_line, end_line, r.id))

    def _append_sidebar_system_section(self, txt: Text, *, sb_width: int = 34) -> None:
        """Append the SYSTEM health rows (Postgres, Start PG action, Docker, Git Sync)."""
        txt.append("SYSTEM\n", style="bold #a78bfa")
        pg_style = "#a6e3a1" if self.pg_online else "#f38ba8"
        txt.append("● ", style=pg_style)
        txt.append("Postgres ", style="#e4e4e7")
        txt.append("online\n" if self.pg_online else "offline\n", style=pg_style)

        self._sidebar_start_pg_line = None
        if not self.pg_online:
            self._sidebar_start_pg_line = txt.plain.count("\n")
            if self._starting_postgres:
                txt.append("  ⋯ Starting Postgres…\n", style="#c4b5fd")
            else:
                txt.append("  ▸ Start Postgres\n", style=f"bold {_BRAND_PURPLE}")

        docker_style = "#a6e3a1" if self.docker_version else "#f38ba8"
        txt.append("● ", style=docker_style)
        txt.append("Docker ", style="#e4e4e7")
        txt.append("online\n" if self.docker_version else "offline\n", style=docker_style)

        self._sidebar_git_sync_line = txt.plain.count("\n")
        git_status = self._git_sync_status
        git_label = format_git_sync_label(git_status, syncing=self._git_syncing)
        git_label = _truncate_to_cells(git_label, max(12, sb_width - 6))
        git_style = self._git_sync_style(git_status)
        txt.append("● ", style=git_style)
        txt.append("Git ", style="#e4e4e7")
        txt.append(f"{git_label}\n", style=git_style)

    def _append_sidebar_run_group(
        self,
        txt: Text,
        group_key: str,
        heading: str,
        items: list[RunRecord],
        *,
        active: RunRecord | None,
        sb_width: int,
        limit: int,
        expanded: bool,
    ) -> None:
        """Append a collapsible run group (ONGOING or COMPLETED) to the sidebar."""
        arrow = "▾" if expanded else "▸"
        txt.append("\n")
        header_line = txt.plain.count("\n")
        if group_key == "ongoing":
            self._sidebar_ongoing_header_line = header_line
        else:
            self._sidebar_completed_header_line = header_line
        txt.append(f"{arrow} {heading} ({len(items)})\n", style="bold #a78bfa")
        if not expanded:
            return
        if not items:
            txt.append("  none\n", style="#52525b")
            return
        for r in items[:limit]:
            self._append_sidebar_run_row(txt, r, active=active, sb_width=sb_width)

    def _update_sidebar(self, *, force: bool = False) -> None:
        render_key = self._sidebar_render_key()
        if not force and render_key == self._last_sidebar_key:
            return
        self._last_sidebar_key = render_key

        txt = Text(no_wrap=True, overflow="ellipsis")
        try:
            sidebar = self.query_one("#sidebar")
            sidebar_content = self.query_one("#sidebar-content", Static)
            content_width = sidebar_content.content_region.width
            sb_width = content_width if content_width > 0 else max(24, sidebar.size.width) - 5
        except Exception:  # noqa: BLE001
            sb_width = 25
        self._append_sidebar_system_section(txt, sb_width=sb_width)
        ongoing, completed = self._partition_runs()
        active = self._active_run()
        self._sidebar_run_lines = []
        self._sidebar_delete_lines = []
        self._sidebar_ongoing_header_line = None
        self._sidebar_completed_header_line = None

        self._append_sidebar_run_group(
            txt,
            "ongoing",
            "ONGOING",
            ongoing,
            active=active,
            sb_width=sb_width,
            limit=6,
            expanded=self._ongoing_expanded,
        )
        self._append_sidebar_run_group(
            txt,
            "completed",
            "COMPLETED",
            completed,
            active=active,
            sb_width=sb_width,
            limit=6,
            expanded=self._completed_expanded,
        )
        self._sync_guided_bar()
        self._update_agent_thread_status()
        if self.is_mounted:
            with contextlib.suppress(Exception):
                self.query_one("#sidebar-content", Static).update(txt)

    def _sync_sidebar_toggle_btn(self) -> None:
        with contextlib.suppress(Exception):
            sb_open = self.query_one("#sidebar").display
            self.query_one("#top-sidebar-btn").display = not sb_open
            self.query_one("#sidebar-resizer").display = sb_open

    def action_toggle_sidebar(self) -> None:
        sb = self.query_one("#sidebar")
        sb.display = not sb.display
        self._sync_sidebar_toggle_btn()
        self._update_responsive_logo()

    def _format_runtime_short(self, seconds: float) -> str:
        secs = max(0, int(seconds))
        if secs < 60:
            return f"{secs}s"
        mins, rem = divmod(secs, 60)
        if mins < 60:
            return f"{mins}m{rem:02d}s"
        hrs, mins = divmod(mins, 60)
        return f"{hrs}h{mins:02d}m"

    @staticmethod
    def _short_tid(raw_tid: str) -> str:
        return (raw_tid[:7] + "…") if len(raw_tid) > 8 else (raw_tid or "fresh")

    @staticmethod
    def _elapsed_since(anchor: datetime | None) -> float | None:
        if anchor is None:
            return None
        now = datetime.now(anchor.tzinfo) if anchor.tzinfo is not None else datetime.now()
        return (now - anchor).total_seconds()

    @staticmethod
    def _orch_worker_running(orch_workers: dict[str, Any], key: str) -> bool:
        entry = orch_workers.get(key)
        return isinstance(entry, dict) and str(entry.get("status") or "") == "running"

    def _compute_exec_worker_activity(
        self, active_exec: RunRecord | None
    ) -> tuple[bool, float | None, bool, bool]:
        if active_exec is None:
            return False, None, False, False
        metrics = active_exec.baseline_metrics or {}
        raw_workers = metrics.get("orchestrator_workers")
        orch_workers = raw_workers if isinstance(raw_workers, dict) else {}
        tester_running = self._orch_worker_running(orch_workers, "tester")
        review_running = any(
            isinstance(w, dict)
            and str(w.get("role") or "") in BEYONDER_WORKER_ROLES
            and str(w.get("status") or "") == "running"
            for w in orch_workers.values()
        )
        beyonder_splitting = (
            self._orch_worker_running(orch_workers, "beyonder")
            and str(metrics.get("orchestrator_state") or "") == "beyonder_split"
        )
        exec_running = not beyonder_splitting
        exec_elapsed = (
            self._elapsed_since(active_exec.updated_at or active_exec.created_at)
            if exec_running
            else None
        )
        return exec_running, exec_elapsed, tester_running, review_running

    def _compute_worker_activity(
        self, ongoing: list[RunRecord]
    ) -> dict[str, tuple[bool, float | None]]:
        active_plan = next(
            (r for r in ongoing if r.status in (RunStatus.PLANNING, RunStatus.DOR_PENDING)),
            None,
        )
        plan_elapsed = (
            (time.monotonic() - self._plan_started_at)
            if self._plan_started_at is not None
            else self._elapsed_since(active_plan.updated_at or active_plan.created_at)
            if active_plan is not None
            else None
        )
        active_exec = next(
            (r for r in ongoing if r.status in (RunStatus.RUNNING, RunStatus.INTEGRATING)),
            None,
        )
        exec_running, exec_elapsed, tester_running, review_running = (
            self._compute_exec_worker_activity(active_exec)
        )
        return {
            "plan": (bool(self._planning_in_progress or active_plan is not None), plan_elapsed),
            "exec": (exec_running, exec_elapsed),
            "tester": (tester_running, None),
            "review": (review_running, None),
            "ask": (self._is_ask_turn_active(), None),
        }

    def _append_idle_or_running_line(
        self,
        txt: Text,
        label: str,
        thread_id: str,
        running: bool,
        run_style: str,
        elapsed: float | None = None,
    ) -> None:
        txt.append(f"{label} ", style="#a1a1aa")
        if running:
            txt.append("✦ running", style=run_style)
            if elapsed is not None:
                txt.append(f" {self._format_runtime_short(elapsed)}", style="#71717a")
            return
        txt.append("● idle", style="#71717a")
        txt.append(f" · {self._short_tid(thread_id)}", style="#a6e3a1" if thread_id else "#52525b")

    def _update_agent_thread_status(self) -> None:
        with contextlib.suppress(Exception):
            widget = self.query_one("#agent-thread-status", Static)
            ongoing, _ = self._partition_runs()
            activity = self._compute_worker_activity(ongoing)
            rows = (
                ("Plan", self._t3_plan_thread_id, "plan", "#c4b5fd"),
                ("Exec", self._t3_exec_thread_id, "exec", "#a6e3a1"),
                ("Test", self._t3_tester_thread_id, "tester", "#22d3ee"),
                ("Bynd", self._t3_review_thread_id, "review", "#fbbf24"),
                ("Ask", self._t3_ask_thread_id, "ask", "#c4b5fd"),
            )
            txt = Text()
            for idx, (label, tid, key, run_style) in enumerate(rows):
                if idx > 0:
                    txt.append("\n")
                running, elapsed = activity[key]
                self._append_idle_or_running_line(txt, label, tid, running, run_style, elapsed)
            widget.update(txt)
