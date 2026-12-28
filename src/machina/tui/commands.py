"""Slash commands, prompt submission, attachments, guided chips, and action bar."""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import subprocess
from pathlib import Path
from typing import Any, ClassVar

from rich.text import Text
from textual.containers import Horizontal, Vertical
from textual.widgets import Input, Static

from machina.attachments import (
    dedupe_attachments,
    is_probably_image_path,
    read_clipboard_image_paths,
    remove_attachment,
    validate_image_path,
)
from machina.config import detect_repo_config, save_config
from machina.db.store import MachinaStore, get_database_url
from machina.models import (
    RunProfile,
    RunRecord,
    RunStatus,
    TaskStatus,
    get_run_mode_policy,
)
from machina.tui.theme import (
    _BRAND_PURPLE,
    _KNOWN_SLASH_COMMANDS,
    _looks_like_explicit_image_path,
    tui_attr,
)
from machina.tui.widgets import _PromptInput

_ACTION_BAR_BUTTON_IDS: tuple[str, ...] = (
    "#act-approve",
    "#act-reject",
    "#act-grant-retries",
    "#act-manual-fix",
    "#act-abort",
    "#act-mark-done",
    "#act-open-pr",
    "#act-merge-pr",
    "#act-stop-run",
)


class CommandsMixin:
    """Mixin handling slash commands, prompt submission, attachments, and contextual action bar."""

    _SLASH_TAB_COMMANDS: ClassVar[dict[str, str]] = {
        "/overview": "overview",
        "/status": "overview",
        "/stories": "stories",
        "/ac": "stories",
        "/acs": "stories",
        "/gates": "gates",
        "/dor": "gates",
        "/dod": "gates",
        "/events": "events",
        "/diff": "diff",
        "/report": "report",
        "/pull": "pr",
    }

    # --- Guided bar, fast mode & slash autocomplete menu ---

    def _set_fast_mode(self, enabled: bool) -> None:
        self._fast_mode = enabled
        with contextlib.suppress(Exception):
            btn = self.query_one("#fast-mode-btn", Static)
            btn.set_class(enabled, "-fast-on")
            btn.update("⚡ Fast: ON" if enabled else "⚡ Fast")
        self._set_guided_profile(self._selected_profile)

    def _toggle_fast_mode(self) -> None:
        self._set_fast_mode(not self._fast_mode)
        if self._fast_mode:
            self._show(
                Text("⚡ Fast Mode ON — planning disabled, 1 anti-slop pass.", style="#fbbf24"),
                ttl=5.0,
            )
        else:
            self._show(
                Text(
                    "Fast Mode OFF — full Machina planning, DoR & DoD gates enabled.",
                    style="#a1a1aa",
                ),
                ttl=5.0,
            )

    def _set_guided_profile(self, profile: RunProfile | None) -> None:
        self._selected_profile = profile
        if profile is not None:
            self._ask_mode = False
            with contextlib.suppress(Exception):
                self.query_one("#prof-ask", Static).set_class(False, "-selected")
        prompt = self.query_one("#prompt-input", _PromptInput)
        hint = self.query_one("#guided-hint", Static)
        for prof in (RunProfile.FEATURE, RunProfile.BUGFIX, RunProfile.OPTIMIZE):
            self.query_one(f"#prof-{prof.value}", Static).set_class(prof == profile, "-selected")
        if profile is None:
            hint.update("⚡ skips DoR/DoD" if self._fast_mode else "")
            prompt.placeholder = (
                "⚡ Pick Feature / Bugfix / Optimize for a fast burst..."
                if self._fast_mode
                else "Pick Feature / Bugfix / Optimize / Ask, or type / for commands"
            )
            return
        prompts = {
            RunProfile.FEATURE: "Describe the feature to build and press Enter...",
            RunProfile.BUGFIX: "Describe the bug to fix and press Enter...",
            RunProfile.OPTIMIZE: "Describe what to optimize and press Enter...",
        }
        if self._fast_mode:
            hint.update("⚡ skips DoR/DoD · Esc")
            prompt.placeholder = f"⚡ Fast {profile.value}: describe change and press Enter..."
        else:
            hint.update("Esc to cancel")
            prompt.placeholder = prompts[profile]
        self._focus_prompt()

    def _hide_slash_menu(self) -> None:
        self._slash_matches = []
        self._slash_idx = 0
        self.query_one("#slash-menu", Vertical).display = False
        if not self._planning_in_progress:
            self._sync_guided_bar()

    def _update_slash_menu(self, raw: str) -> None:
        menu = self.query_one("#slash-menu", Vertical)
        guided = self.query_one("#guided-bar", Horizontal)
        if not raw.startswith("/") or " " in raw:
            self._hide_slash_menu()
            return
        needle = raw.lower()
        matches = [item for item in self._SLASH_COMMANDS if item[0].startswith(needle)]
        if not matches:
            self._hide_slash_menu()
            return
        self._slash_matches = matches[:8]
        if self._slash_idx >= len(self._slash_matches):
            self._slash_idx = 0
        self._render_slash_menu()
        self.query_one("#actions-menu-box", Vertical).display = False
        guided.display = False
        menu.display = True

    def _render_slash_menu(self) -> None:
        for idx in range(8):
            item = self.query_one(f"#slash-opt-{idx}", Static)
            if idx < len(self._slash_matches):
                cmd, desc, _ = self._slash_matches[idx]
                is_sel = idx == self._slash_idx
                txt = Text()
                txt.append(f"{cmd:<12} ", style="bold #c4b5fd" if is_sel else _BRAND_PURPLE)
                txt.append(desc, style="#e4e4e7" if is_sel else "#71717a")
                item.update(txt)
                item.set_class(is_sel, "-selected")
                item.display = True
            else:
                item.display = False

    @staticmethod
    def _active_run_prompt_placeholder(active: RunRecord) -> str:
        if active.is_aborted:
            return "Run aborted — read-only (use /new or + New Run for a fresh run)"
        if active.mode_policy.is_fast and active.is_ongoing:
            return "⚡ Fast run in progress — click ■ Stop above to stop…"
        if active.mode_policy.is_fast:
            return f"⚡ Continue this fast run (Round {active.iteration + 1}) — or /new for a fresh run"
        if active.is_planning:
            return "Type to steer the live plan, or click ■ Stop…"
        if active.status == RunStatus.AWAITING_APPROVAL:
            return "Type changes to revise Stories / ACs / DoR, or click Confirm…"
        if active.is_executing:
            return "Sprint running — click ■ Stop above to stop…"
        return f"Continue this run (Round {active.iteration + 1}) — or /new for a fresh run"

    def _sync_guided_bar(self) -> None:
        with contextlib.suppress(Exception):
            self.query_one("#guided-bar").display = self._new_run_page
            if self._new_run_page:
                return
            prompt = self.query_one("#prompt-input", _PromptInput)
            if self._ask_session_active:
                prompt.placeholder = (
                    "Ask a follow-up question (read-only) — or /ask new for a fresh chat"
                )
                return
            active = self._active_run()
            if active is not None:
                prompt.placeholder = self._active_run_prompt_placeholder(active)

    def _open_new_run_page(self) -> None:
        self._ask_session_active = False
        self._stop_ask_polling()
        self._clear_live_video_preview()
        self._new_run_page = True
        self.active_run_id = None
        if self.active_tab == "conversation":
            self.active_tab = "overview"
        self._sync_ask_tab_chrome()
        self.active_stories = []
        self.active_tasks = []
        self.active_gates = []
        self.active_events = []
        self._last_detail_key = None
        self._refresh_gen += 1
        self._planning_in_progress = False
        self._plan_started_at = None
        self._pending_handoff_run_id = None
        self._hide_handoff()
        self._show("")
        self._sync_guided_bar()
        self._update_action_bar(None)
        self._update_sidebar(force=True)
        self._render_live_board(force=True)
        self._set_guided_profile(RunProfile.FEATURE)
        self._focus_prompt()

    # --- Contextual action bar ---

    def _disable_plan_decision_buttons(self, label_text: str) -> None:
        with contextlib.suppress(Exception):
            for bid in ("#act-approve", "#act-reject"):
                btn = self.query_one(bid, Static)
                btn.set_class(True, "-disabled")
                btn.display = False
            self.query_one("#action-label", Static).update(label_text)

    async def _handle_plan_decision_click(self, widget_id: str, active: RunRecord) -> bool:
        if active.id in self._plan_decision_in_flight:
            return True
        if widget_id == "act-approve":
            if active.status != RunStatus.AWAITING_APPROVAL:
                self._show(
                    Text(
                        "Waiting for the Planning Agent to finish the plan before confirming…",
                        style="#a1a1aa",
                    ),
                    ttl=3.0,
                )
                return True
            self._plan_decision_in_flight.add(active.id)
            self._disable_plan_decision_buttons("Starting sprint:")
            try:
                await self._confirm_plan_via_langgraph(active)
            finally:
                self._plan_decision_in_flight.discard(active.id)
            return True

        has_feedback = False
        with contextlib.suppress(Exception):
            prompt = self.query_one("#prompt-input", _PromptInput)
            has_feedback = bool(prompt.expand_pasted(prompt.value).strip())
        if has_feedback:
            self._plan_decision_in_flight.add(active.id)
            self._disable_plan_decision_buttons("Revising plan:")
        try:
            await self._reject_plan_via_langgraph(active)
        finally:
            self._plan_decision_in_flight.discard(active.id)
        return True

    async def _run_contextual_action(self, widget_id: str) -> bool:
        if widget_id == "act-stop-run" and self._ask_session_active and not self._new_run_page:
            await self._stop_ask_turn()
            return True
        active = self._active_run()
        if active is None:
            return False
        if widget_id in ("act-approve", "act-reject"):
            return await self._handle_plan_decision_click(widget_id, active)
        simple_actions = {
            "act-stop-run": self._stop_turn_only,
            "act-open-pr": self._open_pr_in_browser,
            "act-mark-done": self._complete_fast_run,
            "act-create-pr": self._create_pr_for_run,
            "act-merge-pr": self._merge_pr_for_run,
            "act-stop-clear": self._stop_and_clear_run,
        }
        if (handler := simple_actions.get(widget_id)) is not None:
            await handler(active)
            return True
        escalation_actions = {
            "act-grant-retries": "grant_retries",
            "act-manual-fix": "manual_fix",
            "act-abort": "abort",
        }
        if (esc_action := escalation_actions.get(widget_id)) is not None:
            _, task_id = self._action_context
            if not task_id:
                return False
            await self._resume_escalation_via_langgraph(active, task_id, action=esc_action)
            return True
        return False

    def _sync_prompt_send_btn(self, active: RunRecord | None) -> None:
        """Keep ``#prompt-send`` permanently as ▶ Send (stop lives in dedicated ``#act-stop-run``)."""
        _ = active
        with contextlib.suppress(Exception):
            send_btn = self.query_one("#prompt-send", Static)
            send_btn.set_class(False, "-stop")
            send_btn.update("▶ ")

    def _hide_all_action_bar_buttons(self) -> None:
        for bid in _ACTION_BAR_BUTTON_IDS:
            self.query_one(bid, Static).display = False

    def _action_bar_flags(self, active: RunRecord) -> tuple[bool, bool, bool, bool]:
        pr_merged = bool((active.baseline_metrics or {}).get("pr_merged"))
        handoff_new = self._pending_handoff is not None and self._pending_handoff_run_id is None
        has_pr = bool(not self._new_run_page and not handoff_new and active.pr_url)
        is_ongoing = bool(not self._new_run_page and active.is_ongoing)
        is_plan = (
            active.status == RunStatus.AWAITING_APPROVAL
            and active.id not in self._plan_decision_in_flight
        )
        is_pr_tab = self.active_tab == "pr" and has_pr and not is_plan
        return is_ongoing, pr_merged, is_plan, is_pr_tab

    def _compute_action_bar_context(
        self, active: RunRecord | None
    ) -> tuple[tuple[str, str | None], bool, bool]:
        if active is None:
            return ("", None), False, False
        is_ongoing, pr_merged, is_plan, is_pr_tab = self._action_bar_flags(active)
        if self.active_tab != "overview" and not (is_plan or is_pr_tab or is_ongoing):
            return ("", None), is_ongoing, pr_merged
        ctx = self._select_action_bar_pair(
            active, is_ongoing=is_ongoing, pr_merged=pr_merged, is_plan=is_plan, is_pr_tab=is_pr_tab
        )
        return ctx, is_ongoing, pr_merged

    def _select_action_bar_pair(
        self,
        active: RunRecord,
        *,
        is_ongoing: bool,
        pr_merged: bool,
        is_plan: bool,
        is_pr_tab: bool,
    ) -> tuple[str, str | None]:
        if is_plan:
            return ("approval", active.id)
        if is_pr_tab:
            can_merge = "1" if (active.status == RunStatus.COMPLETED and not pr_merged) else "0"
            return ("pr", f"{active.id}:{can_merge}")
        if is_ongoing and self._is_fast_run(active):
            return ("fast_ongoing", active.id)
        escalated = next((t for t in self.active_tasks if t.status == TaskStatus.ESCALATED), None)
        if escalated is not None:
            return ("escalated", escalated.id)
        if is_ongoing:
            return ("ongoing", f"{active.id}:{active.status.value}")
        return ("", None)

    def _apply_action_bar_kind(
        self,
        kind: str,
        ref_id: str | None,
        active: RunRecord | None,
        label: Static,
        *,
        is_active_ongoing: bool,
        pr_merged: bool,
    ) -> bool:
        if kind == "fast_ongoing":
            label.update("⚡ Fast run:")
            self.query_one("#act-stop-run", Static).display = True
            return True
        if kind == "pr" and active is not None:
            label.update("Pull request:")
            self.query_one("#act-open-pr", Static).display = True
            self.query_one("#act-merge-pr", Static).display = bool(
                active.status == RunStatus.COMPLETED and not pr_merged
            )
            self.query_one("#act-stop-run", Static).display = is_active_ongoing
            return True
        if kind == "approval":
            label.update("Plan ready:")
            self.query_one("#act-approve", Static).display = True
            self.query_one("#act-reject", Static).display = True
            self.query_one("#act-stop-run", Static).display = True
            return True
        if kind == "escalated" and ref_id is not None:
            label.update(f"{ref_id} escalated:")
            for bid in ("#act-grant-retries", "#act-manual-fix", "#act-abort"):
                self.query_one(bid, Static).display = True
            self.query_one("#act-stop-run", Static).display = is_active_ongoing
            return True
        if kind == "ongoing" and active is not None:
            ongoing_labels = {
                RunStatus.PLANNING: "Planning:",
                RunStatus.DOR_PENDING: "Planning:",
                RunStatus.INTEGRATING: "Integrating:",
            }
            label.update(ongoing_labels.get(active.status, "Running:"))
            self.query_one("#act-stop-run", Static).display = True
            return True
        return False

    def _update_action_bar(self, active: RunRecord | None) -> None:
        self._sync_prompt_send_btn(active)
        bar = self.query_one("#action-bar", Horizontal)
        label = self.query_one("#action-label", Static)
        new_ctx, is_active_ongoing, pr_merged = self._compute_action_bar_context(active)
        if new_ctx == ("", None):
            self._action_context = new_ctx
            self._hide_all_action_bar_buttons()
            bar.display = False
            return
        if new_ctx == self._action_context:
            return
        self._action_context = new_ctx
        kind, ref_id = new_ctx
        self._hide_all_action_bar_buttons()
        self.query_one("#act-approve", Static).set_class(False, "-disabled")
        self.query_one("#act-reject", Static).set_class(False, "-disabled")
        bar.display = self._apply_action_bar_kind(
            kind, ref_id, active, label, is_active_ongoing=is_active_ongoing, pr_merged=pr_merged
        )

    # --- Attachments ---

    async def _refresh_attachments_bar(self) -> None:
        bar = self.query_one("#attachments-bar", Horizontal)
        await bar.remove_children()
        if not self._attached_images:
            bar.display = False
            return
        chips = [
            Static(Text(f"🖼 {path.name} ×"), id=f"att-chip-{idx}", classes="att-chip", markup=False)
            for idx, path in enumerate(self._attached_images)
        ]
        await bar.mount(*chips)
        bar.display = True

    async def on__prompt_input_image_paste_requested(
        self, event: _PromptInput.ImagePasteRequested
    ) -> None:
        if event.paths is not None:
            paths = list(event.paths)
        else:
            dest_dir = self.repo_path / ".machina" / "attachments"
            read_clip = tui_attr("read_clipboard_image_paths", read_clipboard_image_paths)
            subproc_mod = tui_attr("subprocess", subprocess)
            try:
                paths = await asyncio.to_thread(read_clip, dest_dir)
            except (OSError, subproc_mod.SubprocessError, ValueError) as exc:
                self._show(Text(f"Clipboard check failed: {exc}", style="#f38ba8"))
                return
            if not paths:
                self._show(
                    Text(
                        "No image found in clipboard — paste an image path or use /attach <path>.",
                        style="#a1a1aa",
                    )
                )
                return
        if not paths:
            return
        added: list[Path] = []
        skipped: list[Path] = []
        for path in paths:
            before = len(self._attached_images)
            self._attached_images = dedupe_attachments(self._attached_images, path)
            (added if len(self._attached_images) > before else skipped).append(path.resolve())
        await self._refresh_attachments_bar()
        if added:
            msg = (
                f"✓ Attached {added[0].name} ({added[0]})"
                if len(added) == 1
                else f"✓ Attached {len(added)} images: {', '.join(p.name for p in added)}"
            )
            self._show(Text(msg, style="#a6e3a1"))
        elif skipped:
            self._show(Text(f"Already attached: {', '.join(p.name for p in skipped)}", style="#a1a1aa"))

    async def _attach_image_impl(self, raw_path: str, *, report_error: bool) -> bool:
        try:
            validated = validate_image_path(raw_path, base_dir=self.repo_path)
        except ValueError as exc:
            if report_error:
                self._show(Text(f"Attach failed: {exc}", style="#f38ba8"))
            return False
        before = len(self._attached_images)
        self._attached_images = dedupe_attachments(self._attached_images, validated)
        await self._refresh_attachments_bar()
        if len(self._attached_images) == before:
            self._show(Text(f"Already attached: {validated.name}", style="#a1a1aa"))
        else:
            self._show(Text(f"✓ Attached {validated.name} ({validated})", style="#a6e3a1"))
        return True

    async def _attach_image(self, raw_path: str) -> bool:
        return await self._attach_image_impl(raw_path, report_error=True)

    async def _try_auto_attach(self, raw_path: str, *, report_error: bool = False) -> bool:
        return await self._attach_image_impl(raw_path, report_error=report_error)

    async def _detach_image(self, selector: str | None = None) -> None:
        if not self._attached_images:
            self._show(Text("No images attached.", style="#a1a1aa"))
            return
        try:
            updated = remove_attachment(self._attached_images, selector, base_dir=self.repo_path)
        except ValueError as exc:
            self._show(Text(f"Detach failed: {exc}", style="#f38ba8"))
            return
        removed_count = len(self._attached_images) - len(updated)
        self._attached_images = updated
        await self._refresh_attachments_bar()
        if selector is None or selector.strip().lower() in ("all", "clear"):
            self._show(Text(f"✓ Cleared {removed_count} attached image(s).", style="#a6e3a1"))
        else:
            self._show(Text(f"✓ Detached {selector} ({len(updated)} remaining).", style="#a6e3a1"))

    # --- Prompt submission ---

    async def on__prompt_input_submitted(self, event: _PromptInput.Submitted) -> None:
        await self._handle_prompt_submitted(event.input, event.value)

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id in ("ho-provider", "ho-model", "ho-thread"):
            await self._handle_handoff_action("ho-send-t3")
            return
        thread_inputs = {
            "tp-plan-input": "plan",
            "tp-exec-input": "exec",
            "tp-tester-input": "tester",
            "tp-review-input": "review",
            "tp-ask-input": "ask",
        }
        if (role := thread_inputs.get(event.input.id or "")) is not None:
            self._apply_t3_thread(role, event.value.strip() or None)
            return
        await self._handle_prompt_submitted(event.input, event.value)

    @staticmethod
    def _clear_prompt_pasted(prompt_widget: Input | _PromptInput) -> None:
        if isinstance(prompt_widget, _PromptInput):
            prompt_widget.clear_pasted()

    async def _submit_selected_slash_match(
        self, prompt_widget: Input | _PromptInput, raw: str
    ) -> bool:
        if not (self._slash_matches and raw.startswith("/") and " " not in raw):
            return False
        cmd, _, needs_args = self._slash_matches[self._slash_idx]
        self._hide_slash_menu()
        if needs_args and raw != cmd:
            prompt_widget.value = f"{cmd} "
            prompt_widget.cursor_position = len(prompt_widget.value)
            return True
        prompt_widget.value = ""
        self._clear_prompt_pasted(prompt_widget)
        await self._handle_slash_command(cmd)
        return True

    async def _handle_empty_prompt_submit(self) -> None:
        active_now = self._active_run()
        if (
            not self._new_run_page
            and active_now is not None
            and self._pending_plan_revision_run_id == active_now.id
        ):
            self._show(
                Text(
                    "⚠ Input box is empty — please describe the changes you want before sending.",
                    style="#fbbf24",
                ),
                ttl=6.0,
            )
            self._focus_prompt()
            return
        if self._ask_mode and (self._new_run_page or active_now is None):
            await self._start_ask_thread("")

    async def _route_active_run_prompt(self, active_run: RunRecord, raw: str) -> None:
        if (
            active_run.status in (RunStatus.PLANNING, RunStatus.DOR_PENDING)
            and get_run_mode_policy(active_run).allow_live_plan_steer
        ):
            await self._steer_active_plan(active_run, raw)
            return
        if (
            self._pending_plan_revision_run_id == active_run.id
            or active_run.status == RunStatus.AWAITING_APPROVAL
        ):
            await self._submit_plan_revision(active_run, raw)
            return
        await self._continue_active_run(active_run, raw)

    def _prompt_pick_profile(
        self, prompt_widget: Input | _PromptInput, display_value: str
    ) -> None:
        self._set_guided_profile(RunProfile.FEATURE)
        prompt_widget.value = display_value
        prompt_widget.cursor_position = len(display_value)
        msg = Text()
        msg.append("▶ ", style=_BRAND_PURPLE)
        msg.append("Pick ", style="#a1a1aa")
        msg.append("Feature", style="bold #c4b5fd")
        msg.append(", ", style="#71717a")
        msg.append("Bugfix", style="bold #c4b5fd")
        msg.append(", or ", style="#71717a")
        msg.append("Optimize", style="bold #c4b5fd")
        msg.append(" above, then press Enter to start.", style="#a1a1aa")
        self._show(msg)

    @staticmethod
    def _is_slash_command_input(raw: str) -> bool:
        first_token = raw.split()[0].lower()
        return first_token.startswith("/") and (
            first_token in _KNOWN_SLASH_COMMANDS
            or ("/" not in first_token[1:] and not is_probably_image_path(raw))
        )

    async def _handle_non_slash_prompt(
        self, prompt_widget: Input | _PromptInput, raw: str
    ) -> bool:
        if is_probably_image_path(raw) and (
            await self._try_auto_attach(raw, report_error=_looks_like_explicit_image_path(raw))
            or _looks_like_explicit_image_path(raw)
        ):
            self._clear_prompt_pasted(prompt_widget)
            return True
        if not self._new_run_page and self._ask_session_active:
            self._clear_prompt_pasted(prompt_widget)
            await self._start_ask_thread(raw, force_new=False)
            return True
        if not self._new_run_page and (active_run := self._active_run()) is not None:
            self._clear_prompt_pasted(prompt_widget)
            await self._route_active_run_prompt(active_run, raw)
            return True
        if self._ask_mode:
            self._clear_prompt_pasted(prompt_widget)
            await self._start_ask_thread(raw)
            return True
        if self._selected_profile is not None:
            self._clear_prompt_pasted(prompt_widget)
            await self._start_guided_run(self._selected_profile, raw)
            return True
        return False

    async def _handle_prompt_submitted(
        self, prompt_widget: Input | _PromptInput, display_value: str
    ) -> None:
        raw = (
            prompt_widget.expand_pasted(display_value).strip()
            if isinstance(prompt_widget, _PromptInput)
            else display_value.strip()
        )
        if await self._submit_selected_slash_match(prompt_widget, raw):
            return
        self._hide_slash_menu()
        prompt_widget.value = ""
        if not raw:
            self._clear_prompt_pasted(prompt_widget)
            await self._handle_empty_prompt_submit()
            return
        if self._is_slash_command_input(raw):
            self._clear_prompt_pasted(prompt_widget)
            await self._handle_slash_command(raw)
            return
        if await self._handle_non_slash_prompt(prompt_widget, raw):
            return
        self._prompt_pick_profile(prompt_widget, display_value)

    # --- Slash command handlers ---

    async def _cmd_ask(self, args: list[str]) -> None:
        if not args:
            if not self._new_run_page:
                self._open_new_run_page()
            self._set_ask_mode(True)
            return
        if args[0].lower() == "new":
            rest = " ".join(args[1:]).strip()
            if not rest:
                self._stop_ask_polling()
                self._reset_ask_session(clear_thread_id=True)
                self._ask_session_active = False
                if not self._new_run_page:
                    self._open_new_run_page()
                else:
                    self._sync_ask_tab_chrome()
                self._set_ask_mode(True)
                return
            await self._start_ask_thread(rest, force_new=True)
            return
        await self._start_ask_thread(" ".join(args), force_new=False)

    def _cmd_fast(self, args: list[str]) -> None:
        sub = args[0].lower() if args else ""
        if sub in ("on", "true", "1"):
            self._set_fast_mode(True)
            self._show(
                Text("⚡ Fast Mode ON — planning disabled, 1 anti-slop pass.", style="#fbbf24"),
                ttl=5.0,
            )
            return
        if sub in ("off", "false", "0"):
            self._set_fast_mode(False)
            self._show(
                Text(
                    "Fast Mode OFF — full Machina planning, DoR & DoD gates enabled.",
                    style="#a1a1aa",
                ),
                ttl=5.0,
            )
            return
        self._toggle_fast_mode()

    async def _cmd_runs(self) -> None:
        await self._refresh_state()
        txt = Text()
        if not self.runs:
            txt.append("No runs recorded yet.", style="#7f849c")
            self._show(txt)
            return
        ongoing, completed = self._partition_runs()
        active = self._active_run()
        for heading, group in (("ONGOING", ongoing), ("COMPLETED", completed)):
            if not group:
                continue
            txt.append(f"{heading} ({len(group)})\n", style="bold #71717a")
            for r in group:
                mark = "▶ " if active and r.id == active.id else "  "
                txt.append(mark, style=_BRAND_PURPLE)
                if self._is_fast_run(r):
                    txt.append("⚡ ", style="bold #fbbf24")
                txt.append(f"{(r.title or r.id):<28} ", style="#cdd6f4")
                txt.append(f"{r.id:<14} ", style="#52525b")
                txt.append(f"{r.profile.value:<9}", style=_BRAND_PURPLE)
                txt.append(f" {r.status.value}\n", style="#7f849c")
            txt.append("\n")
        self._show(txt)

    async def _cmd_use(self, args: list[str]) -> None:
        target_id = args[0]
        if any(r.id == target_id for r in self.runs):
            was_ask = self._ask_session_active
            self._ask_session_active = False
            self._stop_ask_polling()
            self._new_run_page = False
            if was_ask:
                self._show("")
            self.active_run_id = target_id
            self._sync_guided_bar()
            self.action_set_tab("overview")
            await self._refresh_state(force=True)
            return
        self._show(Text(f"Run not found: {target_id}", style="#f38ba8"))

    async def _cmd_run_action(self, cmd: str) -> None:
        actions: dict[str, tuple[bool, str, Any]] = {
            "/done": (True, "No ongoing run selected to mark done.", self._complete_fast_run),
            "/pause": (True, "No ongoing run selected to stop turn.", self._stop_turn_only),
            "/pr": (False, "No run selected to create a PR for.", self._create_pr_for_run),
            "/merge-pr": (False, "No run selected to merge a PR for.", self._merge_pr_for_run),
            "/stop": (True, "No ongoing run selected to stop.", self._stop_and_clear_run),
        }
        require_ongoing, error_msg, handler = actions[cmd]
        active = self._active_run()
        if active is None or (require_ongoing and self._is_completed_run(active)):
            self._show(Text(error_msg, style="#f38ba8"))
            return
        await handler(active)

    async def _cmd_approve(self, args: list[str]) -> None:
        target_id = args[0] if args else (self._active_run().id if self._active_run() else "")
        if not target_id:
            self._show(Text("No run selected to approve.", style="#f38ba8"))
            return
        target_run = next((r for r in self.runs if r.id == target_id), None)
        if target_run is None:
            try:
                async def _get_run(s: MachinaStore) -> RunRecord | None:
                    return await s.get_run(target_id)

                target_run = await self._with_store(_get_run)
            except Exception as exc:  # noqa: BLE001
                self._show(Text(f"Approve failed: {exc}", style="#f38ba8"))
                return
        if target_run is None:
            self._show(Text(f"Run not found: {target_id}", style="#f38ba8"))
            return
        await self._confirm_plan_via_langgraph(target_run)

    def _cmd_model(self, args: list[str]) -> None:
        if not args:
            self._toggle_model_picker()
            return
        if len(args) == 1 and args[0].lower() in ("clear", "reset"):
            self._apply_t3_model(None, None)
            return
        if len(args) >= 2:
            self._apply_t3_model(args[0].strip(), " ".join(args[1:]).strip())
            return
        self._show(
            Text("Usage: /model  |  /model <provider> <model>  |  /model clear", style="#f38ba8")
        )

    def _cmd_threads(self, args: list[str]) -> None:
        if not args:
            self._show(self._format_threads_status())
            return
        sub = args[0].lower()
        if sub in ("clear", "reset"):
            for role in self._THREAD_ROLES:
                self._persist_t3_thread(role, None)
            self._show(
                Text("✓ Cleared all 5 saved threads — next runs start fresh.", style="#a6e3a1")
            )
            return
        if sub not in ("plan", "exec", "ask"):
            self._show(
                Text(
                    "Usage: /threads  |  /threads plan <id|new|clear>  |  "
                    "/threads exec <id|new|clear>  |  /threads ask <id|new|clear>  |  "
                    "/threads clear",
                    style="#f38ba8",
                )
            )
            return
        if len(args) == 1:
            info = {
                "plan": (self._t3_plan_thread_id, "Planning", "(none — next plan starts fresh)"),
                "ask": (self._t3_ask_thread_id, "Ask", "(none — next ask starts fresh)"),
                "exec": (self._t3_exec_thread_id, "Execution", "(none — next run starts fresh)"),
            }
            current, label, empty_note = info[sub]
            self._show(
                Text(
                    f"{label} thread: {current or empty_note}",
                    style=_BRAND_PURPLE if current else "#71717a",
                )
            )
            return
        self._apply_t3_thread(sub, " ".join(args[1:]).strip())

    async def _cmd_doctor(self) -> None:
        shutil_mod = tui_attr("shutil", shutil)
        get_db_url_fn = tui_attr("get_database_url", get_database_url)
        await self._refresh_state(force=True)
        txt = Text()
        txt.append(f"git      : {shutil_mod.which('git') or 'MISSING'}\n", style="#bac2de")
        txt.append(f"gh       : {shutil_mod.which('gh') or 'MISSING'}\n", style="#bac2de")
        txt.append(
            f"Docker   : {self.docker_version or 'UNAVAILABLE'}\n",
            style="#a6e3a1" if self.docker_version else "#f38ba8",
        )
        txt.append(
            f"Postgres : {get_db_url_fn() if self.pg_online else 'UNAVAILABLE'}\n",
            style="#a6e3a1" if self.pg_online else "#f38ba8",
        )
        self._show(txt)

    def _cmd_help(self) -> None:
        txt = Text()
        for name, desc, _ in self._SLASH_COMMANDS:
            txt.append(f"{name:<14}", style=_BRAND_PURPLE)
            txt.append(f"{desc}\n", style="#bac2de")
        self._show(txt)

    async def _cmd_resume(self, args: list[str]) -> None:
        if len(args) < 2:
            self._show(Text("Unknown command: /resume. Type /help.", style="#f38ba8"))
            return
        active = self._active_run()
        if not active:
            self._show(Text("No active run.", style="#f38ba8"))
            return
        await self._resume_escalation_via_langgraph(active, args[0], action=args[1])

    def _cmd_init(self) -> None:
        detect_cfg = tui_attr("detect_repo_config", detect_repo_config)
        save_cfg = tui_attr("save_config", save_config)
        cfg = detect_cfg(self.repo_path)
        saved = save_cfg(self.repo_path, cfg)
        self._show(Text(f"Initialized {saved} ({cfg.docker.image})", style="#a6e3a1"))

    def _cmd_provider(self, args: list[str]) -> None:
        if args:
            self._apply_t3_provider(args[0].strip())
        else:
            self._toggle_provider_picker()

    def _slash_handlers(self, args: list[str], tail: str) -> dict[str, Any]:
        return {
            "/quit": self.exit,
            "/exit": self.exit,
            "/q": self.exit,
            "/clear": lambda: self._show(""),
            "/new": self._open_new_run_page,
            "/ask": lambda: self._cmd_ask(args),
            "/fast": lambda: self._cmd_fast(args),
            "/open-pr": lambda: self._open_pr_in_browser(self._active_run()),
            "/provider": lambda: self._cmd_provider(args),
            "/help": self._cmd_help,
            "/runs": self._cmd_runs,
            "/use": lambda: (
                self._cmd_use(args)
                if args
                else self._show(Text("Unknown command: /use. Type /help.", style="#f38ba8"))
            ),
            "/approve": lambda: self._cmd_approve(args),
            "/resume": lambda: self._cmd_resume(args),
            "/attach": lambda: self._attach_image(tail),
            "/detach": lambda: self._detach_image(tail or None),
            "/model": lambda: self._cmd_model(args),
            "/threads": lambda: self._cmd_threads(args),
            "/thread": lambda: self._cmd_threads(args),
            "/doctor": self._cmd_doctor,
            "/start-postgres": self._start_postgres,
            "/init": self._cmd_init,
        }

    async def _handle_slash_command(self, raw: str) -> None:
        parts = raw.split()
        cmd, args = parts[0].lower(), parts[1:]
        tail = raw[len(parts[0]) :].strip()
        if (tab := self._SLASH_TAB_COMMANDS.get(cmd)) is not None:
            await self._refresh_state()
            self.action_set_tab(tab)
            self._show("")
            return
        if cmd in ("/done", "/pause", "/pr", "/merge-pr", "/stop"):
            await self._cmd_run_action(cmd)
            return
        handler = self._slash_handlers(args, tail).get(cmd)
        if handler is None:
            self._show(Text(f"Unknown command: {cmd}. Type /help.", style="#f38ba8"))
            return
        result = handler()
        if asyncio.iscoroutine(result):
            await result
