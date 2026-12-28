"""Read-only Ask mode conversation session, polling, and rendering mixin."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from typing import Any, ClassVar

from rich.console import Group, RenderableType
from rich.markdown import Markdown
from rich.padding import Padding
from rich.rule import Rule
from rich.style import Style
from rich.text import Text
from textual.containers import Horizontal
from textual.widgets import Static

from machina.attachments import format_intent_with_attachments
from machina.models import RunProfile
from machina.t3_threads import (
    T3ActivityItem,
    T3ActivityPage,
    interrupt_t3_threads,
    merge_t3_activity_items,
    read_t3_thread_activity,
)
from machina.tui.theme import _BRAND_PURPLE, tui_attr
from machina.tui.widgets import _PromptInput
from machina.workers.planner import dispatch_t3_prompt
from machina.workers.t3_prompts import build_ask_prompt, build_ask_title


class AskModeMixin:
    """Mixin managing read-only Ask mode conversations and live T3 activity polling."""

    _ASK_ACTIVE_STATUSES: ClassVar[frozenset[str]] = frozenset(
        {"preparing", "queued", "starting", "running", "waiting", "busy"}
    )

    def _set_ask_mode(self, enabled: bool) -> None:
        self._ask_mode = enabled
        with contextlib.suppress(Exception):
            ask_chip = self.query_one("#prof-ask", Static)
            ask_chip.set_class(enabled, "-selected")
        if enabled:
            self._selected_profile = None
            with contextlib.suppress(Exception):
                for prof in (RunProfile.FEATURE, RunProfile.BUGFIX, RunProfile.OPTIMIZE):
                    self.query_one(f"#prof-{prof.value}", Static).set_class(False, "-selected")
                self.query_one("#guided-hint", Static).update("read-only · Esc to cancel")
                self.query_one("#prompt-input", _PromptInput).placeholder = (
                    "Ask a question about this project (read-only) and press Enter..."
                )
            self._focus_prompt()
        else:
            self._set_guided_profile(self._selected_profile)

    def _is_ask_turn_active(self) -> bool:
        return bool(
            self._ask_active_run_id
            or (self._ask_thread_status or "").strip().lower() in self._ASK_ACTIVE_STATUSES
        )

    def _stop_ask_polling(self) -> None:
        timer = self._ask_poll_timer
        self._ask_poll_timer = None
        if timer is not None:
            with contextlib.suppress(Exception):
                timer.stop()

    def _ensure_ask_poll_timer(self) -> None:
        if self._ask_poll_timer is None and self.is_mounted:
            self._ask_poll_timer = self.set_interval(1.0, self._poll_ask_activity)

    def _reset_ask_session(self, *, clear_thread_id: bool = False) -> None:
        self._ask_activity_items.clear()
        self._ask_activity_cursor = -1
        self._ask_settled_cursor = -1
        self._ask_expanded_work_turns.clear()
        self._ask_thread_title = ""
        self._ask_thread_status = "idle"
        self._ask_active_run_id = None
        self._ask_waiting_for_input = False
        self._ask_poll_error = None
        if clear_thread_id:
            self._t3_ask_thread_id = ""
            self._sync_thread_widgets()

    def _sync_ask_tab_chrome(self) -> None:
        with contextlib.suppress(Exception):
            tab_bar = self.query_one("#tab-bar")
            conv_tab = self.query_one("#tab-conversation", Static)
            if self._ask_session_active and not self._new_run_page:
                tab_bar.display = True
                conv_tab.display = True
                conv_tab.set_class(True, "-active")
                for name in self._TAB_ORDER:
                    tab = self.query_one(f"#tab-{name}", Static)
                    tab.display = False
                    tab.set_class(False, "-active")
            else:
                conv_tab.display = False
                conv_tab.set_class(False, "-active")

    def _update_ask_action_bar(self) -> None:
        self._sync_prompt_send_btn(None)
        bar = self.query_one("#action-bar", Horizontal)
        label = self.query_one("#action-label", Static)
        btn_stop = self.query_one("#act-stop-run", Static)
        for btn_id in (
            "#act-approve",
            "#act-reject",
            "#act-grant-retries",
            "#act-manual-fix",
            "#act-abort",
            "#act-mark-done",
            "#act-open-pr",
            "#act-merge-pr",
        ):
            self.query_one(btn_id, Static).display = False
        tid = self._t3_ask_thread_id
        short_tid = (tid[:7] + "…") if len(tid) > 8 else (tid or "starting…")
        label.update(f"Ask mode · read-only · {short_tid}")
        btn_stop.display = self._is_ask_turn_active()
        bar.display = True
        self._action_context = ("ask", tid or None)

    async def _stop_ask_turn(self) -> None:
        tid = self._t3_ask_thread_id.strip()
        if tid:
            interrupt_fn = tui_attr("interrupt_t3_threads", interrupt_t3_threads)
            with contextlib.suppress(Exception):
                await asyncio.to_thread(interrupt_fn, [tid], reason="User stopped Ask turn")
        self._ask_active_run_id = None
        self._ask_waiting_for_input = False
        self._ask_thread_status = "interrupted"
        self._show(Text("⏹ Stopped Ask turn", style="#fbbf24"))
        self._update_agent_thread_status()
        self._render_live_board(force=True)

    @staticmethod
    def _ask_items_snapshot(items: list[T3ActivityItem]) -> tuple[tuple[Any, ...], ...]:
        return tuple(
            (
                it.item_id,
                it.position,
                it.kind,
                it.title,
                it.text,
                it.status,
                it.tool_name,
                it.truncated,
            )
            for it in items
        )

    def _ask_state_snapshot(self) -> tuple[Any, ...]:
        return (
            self._ask_items_snapshot(self._ask_activity_items),
            self._ask_activity_cursor,
            self._ask_thread_status,
            self._ask_active_run_id,
            self._ask_waiting_for_input,
            self._ask_poll_error,
        )

    @staticmethod
    def _strip_ask_prompt_wrapper(text: str) -> str:
        """Strip Machina's read-only ASK MODE instruction prefix so only the user's question shows."""
        raw = text or ""
        normalized = raw.replace("\r\n", "\n").strip()
        if normalized.startswith("You are in **ASK MODE**"):
            marker = "\nUser question:\n"
            idx = normalized.find(marker)
            if idx != -1:
                return normalized[idx + len(marker) :].strip()
        return raw.strip()

    @classmethod
    def _clean_ask_activity_items(
        cls, items: tuple[T3ActivityItem, ...] | list[T3ActivityItem]
    ) -> list[T3ActivityItem]:
        cleaned: list[T3ActivityItem] = []
        for it in items:
            if it.kind == "user":
                stripped = cls._strip_ask_prompt_wrapper(it.text or it.title)
                cleaned.append(replace(it, text=stripped, title=""))
            else:
                cleaned.append(it)
        return cleaned

    @classmethod
    def _is_optimistic_user_item(cls, it: T3ActivityItem) -> bool:
        return (
            it.kind == "user"
            and it.item_id.startswith("local-user-")
            and it.status in ("sending", "sent")
        )

    @classmethod
    def _reconcile_optimistic_ask_items(
        cls,
        existing: list[T3ActivityItem],
        incoming: tuple[T3ActivityItem, ...] | list[T3ActivityItem],
    ) -> list[T3ActivityItem]:
        """Drop optimistic ``local-user-*`` entries once echoed back by the server."""
        existing_ids = {it.item_id for it in existing}
        new_user_texts: list[str] = []
        for it in incoming:
            if it.kind != "user" or it.item_id in existing_ids or it.item_id.startswith("local-user-"):
                continue
            stripped = cls._strip_ask_prompt_wrapper(it.text or it.title)
            if stripped:
                new_user_texts.append(stripped)
        if not new_user_texts:
            return existing
        remaining = list(new_user_texts)
        kept: list[T3ActivityItem] = []
        for it in existing:
            stripped = cls._strip_ask_prompt_wrapper(it.text or it.title)
            if cls._is_optimistic_user_item(it) and stripped in remaining:
                remaining.remove(stripped)
                continue
            kept.append(it)
        return kept

    def _is_ask_poll_current(self, tid: str) -> bool:
        return bool(
            self.is_mounted and self._ask_session_active and self._t3_ask_thread_id == tid
        )

    def _apply_ask_activity_page(self, page: T3ActivityPage) -> None:
        if page.items:
            cleaned_items = self._clean_ask_activity_items(page.items)
            base = self._reconcile_optimistic_ask_items(self._ask_activity_items, cleaned_items)
            self._ask_activity_items = merge_t3_activity_items(base, cleaned_items)
        self._ask_activity_cursor = max(self._ask_activity_cursor, int(page.next_position))
        self._ask_poll_error = page.error
        if page.thread_status and page.thread_status != "unknown":
            self._ask_thread_status = page.thread_status
        if not page.error or page.thread_status != "unknown":
            self._ask_active_run_id = page.active_run_id
            self._ask_waiting_for_input = bool(page.waiting_for_input)
        if (
            not self._is_ask_turn_active()
            and not page.error
            and (page.thread_status or "").strip().lower() not in ("", "unknown")
        ):
            self._ask_settled_cursor = max(self._ask_settled_cursor, self._ask_activity_cursor)

    async def _poll_ask_activity(self) -> None:
        tid = self._t3_ask_thread_id
        if not tid or self._ask_poll_inflight or not self._is_ask_poll_current(tid):
            return
        self._ask_poll_inflight = True
        cursor = self._ask_settled_cursor
        before = self._ask_state_snapshot()
        try:
            reader = self._injected_ask_activity_reader
            if reader is not None:
                res = reader(tid, after_position=cursor)
                page: T3ActivityPage = await res if inspect.isawaitable(res) else res
            else:
                read_fn = tui_attr("read_t3_thread_activity", read_t3_thread_activity)
                page = await asyncio.to_thread(read_fn, tid, after_position=cursor)
            if not self._is_ask_poll_current(tid):
                return
            self._apply_ask_activity_page(page)
        except Exception as exc:  # noqa: BLE001
            if not self._is_ask_poll_current(tid):
                return
            self._ask_poll_error = str(exc)
        finally:
            self._ask_poll_inflight = False

        if self._ask_state_snapshot() != before:
            self._update_agent_thread_status()
            self._render_live_board()

    @staticmethod
    def _ask_status_glyph(status: str) -> tuple[str, str]:
        low = (status or "").strip().lower()
        if low in {"completed", "done", "ok", "succeeded", "success"}:
            return "✓", "#a6e3a1"
        if low in {"error", "failed", "failure"}:
            return "✗", "#f38ba8"
        if low in {
            "running",
            "starting",
            "in_progress",
            "queued",
            "pending",
            "sending",
            "preparing",
            "waiting",
            "busy",
        }:
            return "●", "#c4b5fd"
        if low in {"interrupted", "cancelled", "canceled", "stopped"}:
            return "⏹", "#fbbf24"
        return "·", "#71717a"

    def _build_ask_header(self) -> Text:
        header = Text()
        header.append("Ask", style=f"bold {_BRAND_PURPLE}")
        header.append("  ·  ", style="#52525b")
        header.append(self._ask_thread_title or "Read-only chat", style="bold #f4f4f5")
        header.append("  ·  ", style="#52525b")
        header.append(self._t3_ask_thread_id or "starting…", style="#a1a1aa")
        header.append("  ·  ", style="#52525b")
        status_label = (self._ask_thread_status or "idle").strip().lower()
        if self._is_ask_turn_active():
            header.append(f"✦ {status_label or 'running'}", style="bold #c4b5fd")
        elif status_label in {"interrupted", "cancelled", "canceled"}:
            header.append("⏹ interrupted", style="bold #fbbf24")
        elif status_label in {"error", "failed"}:
            header.append(f"✗ {status_label}", style="bold #f38ba8")
        elif status_label in {"completed", "done"}:
            header.append(f"● {status_label}", style="#a6e3a1")
        else:
            header.append(f"● {status_label}", style="#71717a")
        return header

    @staticmethod
    def _build_ask_compact_row(
        label: str,
        label_style: str,
        detail: str,
        detail_style: str,
        item: T3ActivityItem,
        glyph: str,
        glyph_style: str,
    ) -> Padding:
        row = Text()
        row.append(label, style=label_style)
        if detail:
            row.append(f"  {detail}", style=detail_style)
        if item.status:
            row.append(f"  {glyph}", style=glyph_style)
        return Padding(row, (0, 2, 0, 2))

    def _render_ask_thinking_blocks(
        self, item: T3ActivityItem, glyph: str, glyph_style: str
    ) -> list[RenderableType]:
        t_hdr = Text("💭 Thinking", style="dim italic #a1a1aa")
        if item.status:
            t_hdr.append(f" {glyph}", style=glyph_style)
        out: list[RenderableType] = [Padding(t_hdr, (0, 2, 0, 2))]
        if body := (item.text or item.title):
            out.append(Padding(Text(body, style="dim italic #71717a"), (0, 4, 0, 4)))
        return out

    def _render_ask_command_blocks(
        self, item: T3ActivityItem, glyph: str, glyph_style: str
    ) -> list[RenderableType]:
        out: list[RenderableType] = [
            self._build_ask_compact_row(
                "› Running", "#fbbf24", item.title or item.text, "#e4e4e7", item, glyph, glyph_style
            )
        ]
        if item.text and item.title and item.text.strip() != item.title.strip():
            lines = item.text.splitlines()
            if len(lines) > 12:
                clipped = "\n".join(lines[:12]) + f"\n… (+{len(lines) - 12} more lines)"
            else:
                clipped = item.text
            out.append(Padding(Text(clipped, style="dim #a1a1aa"), (0, 4, 0, 4)))
        return out

    def _render_ask_tool_blocks(
        self, item: T3ActivityItem, glyph: str, glyph_style: str
    ) -> list[RenderableType]:
        if item.title and item.title != item.tool_name:
            detail = item.title
        elif item.text:
            detail = " ".join(item.text.split())[:140]
        else:
            detail = ""
        return [
            self._build_ask_compact_row(
                f"⚙ {item.tool_name or 'Tool'}",
                "#a78bfa",
                detail,
                "#d4d4d8",
                item,
                glyph,
                glyph_style,
            )
        ]

    def _render_ask_item_blocks(self, item: T3ActivityItem) -> list[RenderableType]:
        kind = item.kind
        glyph, glyph_style = self._ask_status_glyph(item.status)
        detail_fallback = item.title or item.tool_name or item.text
        handlers: dict[str, Callable[[], list[RenderableType]]] = {
            "user": lambda: list(self._render_user_turn_blocks(item.text or item.title)),
            "thinking": lambda: self._render_ask_thinking_blocks(item, glyph, glyph_style),
            "read": lambda: [
                self._build_ask_compact_row(
                    "📖 Reading", "#22d3ee", detail_fallback, "#d4d4d8", item, glyph, glyph_style
                )
            ],
            "search": lambda: [
                self._build_ask_compact_row(
                    "🔎 Searching", "#60a5fa", detail_fallback, "#d4d4d8", item, glyph, glyph_style
                )
            ],
            "command": lambda: self._render_ask_command_blocks(item, glyph, glyph_style),
            "tool": lambda: self._render_ask_tool_blocks(item, glyph, glyph_style),
            "status": lambda: [
                Padding(Text(f"· {item.text or item.title}", style="#71717a"), (0, 2, 0, 2))
            ],
            "error": lambda: [
                Padding(
                    Text.assemble(
                        ("✗ ", "bold #f38ba8"),
                        (item.text or item.title or "Error", "#f38ba8"),
                    ),
                    (0, 2, 0, 2),
                )
            ],
            "assistant": lambda: [
                Padding(Text("✦ Ask Assistant", style="bold #c4b5fd"), (0, 2, 0, 0)),
                *(
                    [Padding(Markdown(body), (0, 8, 0, 2))]
                    if (body := (item.text or item.title))
                    else []
                ),
            ],
        }
        handler = handlers.get(kind)
        if handler is not None:
            return handler()
        return [Padding(Text(item.text or item.title, style="#a1a1aa"), (0, 2, 0, 2))]

    def action_toggle_ask_work(self, turn_idx: int) -> None:
        """Expand or collapse intermediate thinking/tool activity for an Ask turn."""
        if turn_idx in self._ask_expanded_work_turns:
            self._ask_expanded_work_turns.discard(turn_idx)
        else:
            self._ask_expanded_work_turns.add(turn_idx)
        self._render_live_board(force=True)

    @staticmethod
    def _parse_iso_timestamp(ts: str) -> datetime | None:
        raw = (ts or "").strip()
        if not raw:
            return None
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        with contextlib.suppress(ValueError):
            return datetime.fromisoformat(raw)
        return None

    @classmethod
    def _format_ask_work_duration(
        cls,
        user_item: T3ActivityItem | None,
        work_items: list[T3ActivityItem],
        assistant_items: list[T3ActivityItem],
    ) -> str:
        start_ts = cls._parse_iso_timestamp(
            (user_item.timestamp if user_item else "")
            or (work_items[0].timestamp if work_items else "")
        )
        end_candidates = [
            *(it.timestamp for it in reversed(assistant_items) if it.timestamp),
            *(it.timestamp for it in reversed(work_items) if it.timestamp),
        ]
        end_ts = cls._parse_iso_timestamp(end_candidates[0]) if end_candidates else None
        if start_ts is None or end_ts is None:
            return ""
        secs = max(1, round((end_ts - start_ts).total_seconds()))
        if secs < 60:
            return f"{secs}s"
        mins, rem = divmod(secs, 60)
        return f"{mins}m {rem}s" if rem else f"{mins}m"

    @staticmethod
    def _group_ask_turns(
        items: list[T3ActivityItem],
    ) -> list[
        tuple[
            T3ActivityItem | None,
            list[T3ActivityItem],
            list[T3ActivityItem],
            list[T3ActivityItem],
        ]
    ]:
        """Group flat Ask activity items into ``(user, work, errors, assistant)`` turns."""
        turns: list[
            tuple[
                T3ActivityItem | None,
                list[T3ActivityItem],
                list[T3ActivityItem],
                list[T3ActivityItem],
            ]
        ] = []
        cur_user: T3ActivityItem | None = None
        cur_work: list[T3ActivityItem] = []
        cur_errors: list[T3ActivityItem] = []
        cur_assistant: list[T3ActivityItem] = []
        for item in items:
            if item.kind == "user":
                if cur_user is not None or cur_work or cur_errors or cur_assistant:
                    turns.append((cur_user, cur_work, cur_errors, cur_assistant))
                cur_user = item
                cur_work, cur_errors, cur_assistant = [], [], []
            elif item.kind == "assistant":
                cur_assistant.append(item)
            elif item.kind == "error":
                cur_errors.append(item)
            else:
                cur_work.append(item)
        if cur_user is not None or cur_work or cur_errors or cur_assistant:
            turns.append((cur_user, cur_work, cur_errors, cur_assistant))
        return turns

    def _render_ask_item_with_trunc(self, item: T3ActivityItem) -> list[RenderableType]:
        out = self._render_ask_item_blocks(item)
        if item.truncated:
            out.append(Padding(Text("… (truncated)", style="dim italic #71717a"), (0, 2, 0, 4)))
        return out

    def _render_ask_work_group(
        self,
        idx: int,
        user_item: T3ActivityItem | None,
        work_items: list[T3ActivityItem],
        assistant_items: list[T3ActivityItem],
        *,
        is_last_turn: bool,
        turn_active: bool,
    ) -> list[RenderableType]:
        out: list[RenderableType] = []
        can_collapse = bool(assistant_items) and (not is_last_turn or not turn_active)
        is_expanded = (not can_collapse) or (idx in self._ask_expanded_work_turns)
        if can_collapse:
            dur = self._format_ask_work_duration(user_item, work_items, assistant_items)
            step_n = len(work_items)
            step_lbl = f"{step_n} step" if step_n == 1 else f"{step_n} steps"
            arrow = "▾" if is_expanded else "▸"
            title = (
                f"{arrow} Worked for {dur} ({step_lbl})"
                if dur
                else f"{arrow} Worked ({step_lbl})"
            )
            toggle_style = Style(color="#a1a1aa", meta={"@click": f"app.toggle_ask_work({idx})"})
            out.append(Padding(Text(title, style=toggle_style), (0, 2, 0, 2)))
        if is_expanded:
            for w_item in work_items:
                out.extend(self._render_ask_item_with_trunc(w_item))
        return out

    def _build_ask_conversation_tab(self) -> RenderableType:
        blocks: list[RenderableType] = [self._build_ask_header(), Rule(style="#2e1065")]
        if not self._ask_activity_items:
            blocks.append(Text("Waiting for response…", style="dim #71717a"))
        turns = self._group_ask_turns(self._ask_activity_items)
        turn_active = self._is_ask_turn_active()
        for idx, (user_item, work_items, error_items, assistant_items) in enumerate(turns):
            if user_item is not None:
                blocks.extend(
                    self._render_user_turn_blocks(
                        self._strip_ask_prompt_wrapper(user_item.text or user_item.title)
                    )
                )
            if work_items:
                blocks.extend(
                    self._render_ask_work_group(
                        idx,
                        user_item,
                        work_items,
                        assistant_items,
                        is_last_turn=idx == len(turns) - 1,
                        turn_active=turn_active,
                    )
                )
            for e_item in error_items:
                blocks.extend(self._render_ask_item_with_trunc(e_item))
            for a_item in assistant_items:
                blocks.extend(self._render_ask_item_with_trunc(a_item))
        if turn_active:
            blocks.append(
                Padding(
                    self._shimmer_text(
                        "Working", self._shimmer_frame, dots=True, palette="purple"
                    ),
                    (0, 2, 0, 0),
                )
            )
        if self._ask_poll_error:
            warn = Text("⚠ ", style="#fbbf24")
            warn.append(f"Live poll degraded: {self._ask_poll_error}", style="#a1a1aa")
            blocks.append(Padding(warn, (1, 2, 0, 0)))
        return Group(*blocks)

    async def _dispatch_ask_thread(
        self,
        title: str,
        prompt_text: str,
        *,
        existing_thread_id: str | None = None,
    ) -> str:
        if self._injected_t3_launcher is not None:
            return str(await self._injected_t3_launcher(self.repo_path, title, prompt_text))
        dispatch_fn = tui_attr("dispatch_t3_prompt", dispatch_t3_prompt)
        shutil_mod = tui_attr("shutil", shutil)
        subproc_mod = tui_attr("subprocess", subprocess)
        prov = self._t3_provider
        model = self._t3_model
        think_option_id, think_value = self._thinking_dispatch_option(prov, model)
        result = await asyncio.to_thread(
            dispatch_fn,
            repo_path=self.repo_path,
            title=title,
            prompt_text=prompt_text,
            existing_thread_id=existing_thread_id,
            provider=prov,
            model=model,
            thought_option_id=think_option_id,
            thought_level=think_value,
            timeout=30,
            which_fn=shutil_mod.which,
            run_fn=subproc_mod.run,
        )
        return str(result.thread_id)

    def _set_local_ask_item_status(self, local_user_id: str, status: str) -> None:
        self._ask_activity_items = [
            replace(it, status=status) if it.item_id == local_user_id else it
            for it in self._ask_activity_items
        ]

    def _begin_optimistic_ask_turn(
        self,
        question: str,
        formatted_question: str,
        *,
        force_new: bool,
    ) -> tuple[str | None, bool, str, str, str]:
        if force_new:
            self._stop_ask_polling()
            self._reset_ask_session(clear_thread_id=True)
        reuse_id = None if force_new else (self._t3_ask_thread_id or None)
        is_follow_up = bool(
            self._injected_t3_launcher is None
            and reuse_id is not None
            and self._ask_session_active
        )
        if is_follow_up:
            title = self._ask_thread_title or build_ask_title(question)
            prompt_text = formatted_question
        else:
            title = build_ask_title(question)
            prompt_text = build_ask_prompt(
                repo_path=str(self.repo_path), question=formatted_question
            )
        self._ask_local_seq += 1
        next_pos = max((it.position for it in self._ask_activity_items), default=-1) + 1
        local_user_id = f"local-user-{self._ask_local_seq}"
        optimistic = T3ActivityItem(
            item_id=local_user_id,
            position=next_pos,
            kind="user",
            text=formatted_question,
            status="sending",
        )
        self._ask_activity_items = merge_t3_activity_items(self._ask_activity_items, [optimistic])
        if not self._ask_thread_title or not is_follow_up:
            self._ask_thread_title = title
        self._ask_session_active = True
        self._ask_poll_error = None
        self._ask_thread_status = "starting"
        self._new_run_page = False
        self.active_tab = "conversation"
        self._set_ask_mode(False)
        self._sync_guided_bar()
        self._sync_ask_tab_chrome()
        self._update_agent_thread_status()
        self._render_live_board(force=True)
        return reuse_id, is_follow_up, local_user_id, title, prompt_text

    def _finalize_ask_turn_success(
        self,
        local_user_id: str,
        thread_id: str,
        title: str,
        *,
        is_follow_up: bool,
    ) -> None:
        self._t3_ask_thread_id = thread_id
        self._persist_t3_thread("ask", thread_id)
        self._ask_thread_title = title
        self._ask_thread_status = "running"
        self._ask_session_active = True
        self._new_run_page = False
        self.active_tab = "conversation"
        self._set_local_ask_item_status(local_user_id, "sent")
        self._set_ask_mode(False)
        self._sync_guided_bar()
        msg = (
            f"✓ Sent follow-up to Ask thread {thread_id}"
            if is_follow_up
            else f"✓ Started Ask thread {thread_id} in T3 Code (read-only)"
        )
        self._show(Text(msg, style="#a6e3a1"))
        self._update_agent_thread_status()
        self._render_live_board(force=True)
        self._ensure_ask_poll_timer()

    async def _start_ask_thread(self, question: str, *, force_new: bool = False) -> None:
        if not question.strip():
            self._show(
                Text("⚠ Input box is empty — enter a question for Ask mode.", style="#fbbf24"),
                ttl=6.0,
            )
            self._focus_prompt()
            return

        formatted_question = format_intent_with_attachments(question, self._attached_images)
        self._attached_images.clear()
        await self._refresh_attachments_bar()

        reuse_id, is_follow_up, local_user_id, title, prompt_text = self._begin_optimistic_ask_turn(
            question, formatted_question, force_new=force_new
        )
        sending = Text("✦ ", style=f"bold {_BRAND_PURPLE}")
        sending.append(
            f"Sending follow-up to Ask thread {reuse_id}..."
            if is_follow_up
            else "Starting Ask thread in T3 Code (read-only)...",
            style="bold #c4b5fd",
        )
        self._show(sending)

        try:
            thread_id = await self._dispatch_ask_thread(
                title, prompt_text, existing_thread_id=reuse_id
            )
        except (FileNotFoundError, RuntimeError, OSError) as exc:
            self._ask_thread_status = "error"
            self._ask_active_run_id = None
            self._set_local_ask_item_status(local_user_id, "error")
            self._show(Text(f"✗ Could not start Ask thread: {exc}", style="#f38ba8"))
            self._update_agent_thread_status()
            self._render_live_board(force=True)
            return

        self._finalize_ask_turn_success(
            local_user_id, thread_id, title, is_follow_up=is_follow_up
        )
        if self._injected_ask_activity_reader is not None:
            await self._poll_ask_activity()
        else:
            self.run_worker(self._poll_ask_activity(), exclusive=False)
