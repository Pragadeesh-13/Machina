"""Minimal interactive Terminal UI for Machina (`machina` / `machina tui`)."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
import webbrowser
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

import psycopg
from rich import box
from rich.cells import cell_len
from rich.console import Group, RenderableType
from rich.markdown import Markdown
from rich.padding import Padding
from rich.rule import Rule
from rich.style import Style
from rich.table import Table
from rich.text import Text

os.environ.setdefault("ESCDELAY", "15")
if os.environ.get("TERM_PROGRAM") == "t3code":
    # T3 Code's Ghostty terminal advertises mode 2048 (in-band resize), which
    # triggers Textual to switch to mode 1016 (SGR-Pixels) and divide mouse
    # coordinates by pixel cell size. Stay in standard SGR cell mode (1006).
    os.environ.setdefault("TEXTUAL_SMOOTH_SCROLL", "0")

from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Input, Static, TextArea

from machina import __version__
from machina.attachments import (
    dedupe_attachments,
    extract_pasted_image_paths,
    format_intent_with_attachments,
    is_probably_image_path,
    read_clipboard_image_paths,
    remove_attachment,
    validate_image_path,
)
from machina.config import DockerConfig, demos_dir, detect_repo_config, load_config, save_config
from machina.db.store import MachinaStore, get_database_url
from machina.engine import MachinaEngine, is_orchestrator_worker_label, worker_lane
from machina.git_sync import (
    GitSyncStatus,
    format_git_sync_label,
    get_git_sync_status,
    sync_git_branch,
)
from machina.models import (
    BEYONDER_WORKER_ROLES,
    CheckResult,
    EventRecord,
    GateRunRecord,
    GateType,
    RunProfile,
    RunRecord,
    RunStatus,
    Story,
    TaskRecord,
    TaskStatus,
    get_run_mode_policy,
    reset_round_metrics,
)
from machina.postgres_bootstrap import find_compose_dir, start_postgres_service
from machina.repo_setup import ensure_repo_config, ensure_t3_selection
from machina.sandbox.docker_runner import (
    DockerRunner,
    DockerUnavailableError,
    invalidate_db_probe_cache,
    probe_postgres_ready,
)
from machina.sixel_preview import (
    LIVE_PREVIEW_FILENAME,
    LivePreviewFrame,
    SixelCapability,
    compute_preview_box_size,
    detect_sixel_support,
    load_live_preview_frame,
)
from machina.t3_catalog import T3ModelOption, T3ProviderOption, load_t3_catalog
from machina.t3_runtime import T3ThreadRuntime, T3ThreadSnapshot
from machina.t3_threads import (
    T3ActivityItem,
    T3ActivityPage,
    interrupt_t3_threads,
    merge_t3_activity_items,
    read_t3_thread_activity,
)
from machina.workers.planner import LLMPlanner, dispatch_t3_prompt
from machina.workers.t3_orchestrator import (
    resume_t3_sprint,
    run_t3_sprint,
    sprint_thread_id,
)
from machina.workers.t3_prompts import build_ask_prompt, build_ask_title

LOGO_FULL = [
    "███╗   ███╗ █████╗  ██████╗██╗  ██╗██╗███╗   ██╗ █████╗ ",
    "████╗ ████║██╔══██╗██╔════╝██║  ██║██║████╗  ██║██╔══██╗",
    "██╔████╔██║███████║██║     ███████║██║██╔██╗ ██║███████║",
    "██║╚██╔╝██║██╔══██║██║     ██╔══██║██║██║╚██╗██║██╔══██║",
    "██║ ╚═╝ ██║██║  ██║╚██████╗██║  ██║██║██║ ╚████║██║  ██║",
    "╚═╝     ╚═╝╚═╝  ╚═╝ ╚═════╝╚═╝  ╚═╝╚═╝╚═╝  ╚═══╝╚═╝  ╚═╝",
]

LOGO_MEDIUM = [
    "█▄ ▄█ ▄▀▄ ▄▀▀ █ █ █ █▄ █ ▄▀▄",
    "█ ▀ █ █▀█ █   █▀█ █ █ ▀█ █▀█",
    "▀   ▀ ▀ ▀  ▀▀ ▀ ▀ ▀ ▀  ▀ ▀ ▀",
]

_BRAND_PURPLE = "#8b5cf6"
_BRAND_SHADOW = "#2e1065"
_SIDEBAR_DELETE_ICON = "×"
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")


def _sidebar_run_display_label(r: RunRecord, *, is_fast: bool) -> str:
    """Return the normalized single-line display title for a sidebar run row."""
    title_pending = (
        r.status in (RunStatus.PLANNING, RunStatus.RUNNING)
        and not bool((r.baseline_metrics or {}).get("title_generated"))
        and (r.status == RunStatus.PLANNING or is_fast)
    )
    raw_label = "Generating title…" if title_pending else (r.title or r.id)
    return re.sub(r"\s+", " ", raw_label).strip() or r.id


def _truncate_to_cells(text: str, max_cols: int, ellipsis: str = "…") -> str:
    """Truncate `text` to at most `max_cols` terminal cells, appending `ellipsis`."""
    if max_cols <= 0:
        return ""
    if cell_len(text) <= max_cols:
        return text
    ellipsis_cols = cell_len(ellipsis)
    if max_cols <= ellipsis_cols:
        return ellipsis if max_cols == ellipsis_cols else ""
    target_cols = max_cols - ellipsis_cols
    out: list[str] = []
    used = 0
    for ch in text:
        ch_w = cell_len(ch)
        if used + ch_w > target_cols:
            break
        out.append(ch)
        used += ch_w
    return "".join(out).rstrip() + ellipsis


def _strip_ansi(text: str) -> str:
    """Remove ANSI escape sequences and carriage returns from terminal output."""
    return _ANSI_ESCAPE_RE.sub("", text).replace("\r", "")


def _render_logo(available_width: int = 80) -> Text:
    txt = Text(no_wrap=True, overflow="crop")
    ver = f"v{__version__}"
    if available_width >= 60:
        lines = LOGO_FULL
    elif available_width >= 30:
        lines = LOGO_MEDIUM
    else:
        txt.append("M A C H I N A", style=f"bold {_BRAND_PURPLE}")
        if available_width >= 20:
            txt.append(f" {ver}", style="#52525b")
        return txt

    shadow_chars = {"╔", "╗", "╚", "╝", "═", "║"}
    last_idx = len(lines) - 1
    for i, line in enumerate(lines):
        for ch in line:
            if ch == " ":
                txt.append(" ")
            elif ch in shadow_chars:
                txt.append(ch, style=_BRAND_SHADOW)
            else:
                txt.append(ch, style=_BRAND_PURPLE)
        if i == last_idx:
            txt.append(f"  {ver}", style="#52525b")
        txt.append("\n")
    return txt


_KNOWN_SLASH_COMMANDS: frozenset[str] = frozenset(
    {
        "/quit",
        "/exit",
        "/q",
        "/clear",
        "/new",
        "/ask",
        "/overview",
        "/status",
        "/stories",
        "/ac",
        "/acs",
        "/gates",
        "/dor",
        "/dod",
        "/events",
        "/report",
        "/pull",
        "/open-pr",
        "/provider",
        "/help",
        "/runs",
        "/use",
        "/stop",
        "/approve",
        "/resume",
        "/attach",
        "/detach",
        "/doctor",
        "/init",
        "/model",
        "/threads",
        "/thread",
        "/fast",
    }
)

_T3_PROVIDER_SLOTS: int = 12
_T3_MODEL_SLOTS: int = 24
_T3_THOUGHT_SLOTS: int = 10

_THINKING_VALUE_LABELS: dict[str, str] = {
    "t3:default": "Default",
    "default": "Default",
    "off": "Off",
    "minimal": "Minimal",
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "xhigh": "Extra High",
    "max": "Max",
    "ultrathink": "Ultrathink",
    "auto": "Auto",
    "none": "None",
}
_THINKING_OPTION_LABELS: dict[str, str] = {
    "variant": "reasoning",
    "thought_level": "level",
    "reasoningEffort": "reasoning",
    "effort": "effort",
}


def _thinking_value_label(value: str) -> str:
    raw = (value or "").strip()
    if not raw:
        return "—"
    return _THINKING_VALUE_LABELS.get(raw, _THINKING_VALUE_LABELS.get(raw.lower(), raw))


def _match_thinking_value(values: tuple[str, ...] | list[str], candidate: str) -> str:
    raw = (candidate or "").strip()
    if not raw:
        return ""
    for value in values:
        if value == raw:
            return value
    lowered = raw.lower()
    for value in values:
        if value.lower() == lowered:
            return value
    return ""


def _model_brand_icon(model: str, provider: str = "") -> tuple[str, str]:
    """Return a crisp terminal-safe (glyph, color) brand marker for a model."""
    m = model.strip().lower()
    p = provider.strip().lower()
    if "gemini" in m or "palm" in m or "google" in p:
        return ("✦", "#60a5fa")
    if "claude" in m or "anthropic" in p:
        return ("✳", "#fb923c")
    if "gpt" in m or "o1" in m or "o3" in m or "o4" in m or "codex" in p or "openai" in p:
        return ("⬡", "#34d399")
    return ("◆", "#c4b5fd")


def _fetch_github_pr_details(pr_url: str) -> tuple[dict[str, Any] | None, str]:
    """Fetch live Pull Request metadata from GitHub via `gh pr view --json`."""
    gh = shutil.which("gh")
    if not gh:
        return None, "`gh` CLI not found on PATH."
    fields = (
        "number,title,state,isDraft,url,body,author,baseRefName,headRefName,"
        "additions,deletions,changedFiles,mergeable,mergeStateStatus,mergedAt,"
        "reviewDecision,statusCheckRollup,reviews,labels,createdAt,updatedAt"
    )
    try:
        proc = subprocess.run(
            [gh, "pr", "view", pr_url, "--json", fields],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        return None, detail[-1][:300] if detail else f"gh exited {proc.returncode}"
    # Some environments force colour output globally; strip ANSI before JSON parsing.
    raw_json = _strip_ansi(proc.stdout or "").strip()
    if not raw_json:
        return None, "`gh pr view` returned no output."
    try:
        data = json.loads(raw_json)
    except ValueError as exc:
        return None, f"Invalid PR JSON: {exc}"
    return (data if isinstance(data, dict) else None), ""


def _looks_like_explicit_image_path(raw: str) -> bool:
    """Return True when input uses explicit path syntax plus a supported image extension."""
    if not is_probably_image_path(raw):
        return False
    s = raw.strip()
    quoted = len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"')
    if quoted:
        s = s[1:-1].strip()
    if s.startswith(("file://", "~/", "/", "./", "../")):
        return True
    if "/" in s or "\\" in s:
        return quoted or " " not in s.replace(r"\ ", "")
    return False


class _PromptInput(TextArea):
    """Self-expanding multi-line prompt composer (1 line -> grows up to 6 lines, then scrolls).

    - `Enter` submits the prompt (via `_PromptInput.Submitted`).
    - `Shift+Enter` / `Ctrl+J` inserts a newline.
    - Multi-line pastes stay natively inline inside the box and expand it automatically.
    - Exposes `.value`, `.cursor_position`, `.action_submit()`, `.expand_pasted()`, and
      `.clear_pasted()` for seamless compatibility with Machina handlers and tests.
    """

    class Submitted(Message):
        def __init__(self, input_widget: _PromptInput, value: str) -> None:
            self.input = input_widget
            self.value = value
            super().__init__()

    class ImagePasteRequested(Message):
        def __init__(self, input_widget: _PromptInput, paths: list[Path] | None = None) -> None:
            self.input = input_widget
            self.paths = paths
            super().__init__()

    def __init__(
        self,
        *,
        placeholder: str = "",
        id: str | None = None,
        select_on_focus: bool = False,
        **kwargs: Any,
    ) -> None:
        del select_on_focus
        super().__init__(
            "",
            placeholder=placeholder,
            soft_wrap=True,
            compact=True,
            show_line_numbers=False,
            highlight_cursor_line=False,
            tab_behavior="focus",
            id=id,
            **kwargs,
        )

    @property
    def value(self) -> str:
        return self.text

    @value.setter
    def value(self, val: str) -> None:
        self.load_text(val or "")
        self.move_cursor(self.document.end)
        self._sync_height()

    @property
    def cursor_position(self) -> int:
        return len(self.text)

    @cursor_position.setter
    def cursor_position(self, pos: int) -> None:
        text = self.text
        clamped = max(0, min(len(text), int(pos)))
        prefix = text[:clamped]
        row = prefix.count("\n")
        col = len(prefix.rsplit("\n", 1)[-1])
        self.move_cursor((row, col))

    def _sync_height(self) -> None:
        avail_w = max(20, (self.content_size.width or self.size.width or 80) - 1)
        lines = (self.text or "").split("\n")
        wrapped = sum(max(1, (len(ln) + avail_w - 1) // avail_w) for ln in lines)
        target_h = max(1, min(6, wrapped))
        self.styles.height = target_h

    async def _on_key(self, event: events.Key) -> None:
        if event.key == "enter":
            event.prevent_default()
            event.stop()
            await self.action_submit()
            return
        if event.key in ("shift+enter", "ctrl+j"):
            event.prevent_default()
            event.stop()
            self.insert("\n")
            self._sync_height()
            return
        if event.key == "ctrl+v":
            event.prevent_default()
            event.stop()
            self.post_message(self.ImagePasteRequested(self, paths=None))
            return
        await super()._on_key(event)

    def _on_paste(self, event: events.Paste) -> None:
        raw = event.text or ""
        if not raw:
            event.prevent_default()
            event.stop()
            self.post_message(self.ImagePasteRequested(self, paths=None))
            return
        base_dir: Path | None = None
        with contextlib.suppress(Exception):
            candidate = getattr(self.app, "repo_path", None)
            if isinstance(candidate, Path):
                base_dir = candidate
        matched = extract_pasted_image_paths(raw, base_dir=base_dir)
        if matched:
            event.prevent_default()
            event.stop()
            self.post_message(self.ImagePasteRequested(self, paths=matched))
            return
        normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
        self.insert(normalized)
        self._sync_height()
        event.prevent_default()
        event.stop()

    def on_resize(self) -> None:
        self._sync_height()

    async def action_submit(self) -> None:
        self.post_message(self.Submitted(self, self.text))

    def expand_pasted(self, text: str | None = None) -> str:
        return self.text if text is None else text

    def clear_pasted(self) -> None:
        self._sync_height()


class _SixelLivePreview(Widget):
    """Strict native Sixel live PR video preview widget (no half-block fallback)."""

    DEFAULT_CSS = """
    _SixelLivePreview {
        display: none;
        margin: 1 0 0 2;
        background: #08070c;
    }
    """

    def __init__(self, *, id: str | None = None) -> None:
        super().__init__(id=id)
        self._frame: LivePreviewFrame | None = None
        self._box_size: tuple[int, int] = (64, 18)
        self._sixel_widget: Any = None
        self._render_error: str | None = None

    @property
    def frame(self) -> LivePreviewFrame | None:
        return self._frame

    @property
    def box_size(self) -> tuple[int, int]:
        return self._box_size

    @property
    def render_error(self) -> str | None:
        return self._render_error

    def set_box_size(self, cols: int, rows: int) -> bool:
        target = (max(1, int(cols)), max(1, int(rows)))
        if target == self._box_size and self.styles.width is not None:
            return False
        self._box_size = target
        self.styles.width = target[0]
        self.styles.height = target[1]
        if self._sixel_widget is not None:
            self._sixel_widget.styles.width = target[0]
            self._sixel_widget.styles.height = target[1]
        return True

    def _open_pillow_image(self, png_bytes: bytes) -> Any:
        import io

        from PIL import Image

        with Image.open(io.BytesIO(png_bytes)) as img:
            img.load()
            return img.copy()

    def _mount_sixel_image(self, frame: LivePreviewFrame) -> None:
        from textual_image.widget import SixelImage

        pil_img = self._open_pillow_image(frame.png_bytes)
        if self._sixel_widget is not None:
            self._sixel_widget.image = pil_img
            return
        widget = SixelImage(pil_img)
        widget.styles.width = self._box_size[0]
        widget.styles.height = self._box_size[1]
        self._sixel_widget = widget
        if self.is_mounted:
            self.mount(widget)

    def set_frame(self, frame: LivePreviewFrame) -> bool:
        """Render a validated PNG frame strictly via native Sixel."""
        if self._frame is not None and self._frame.mtime_ns == frame.mtime_ns:
            return False
        self._frame = frame
        self._render_error = None
        try:
            self._mount_sixel_image(frame)
        except ImportError as exc:
            self._render_error = (
                f"Missing required Sixel dependency ({exc}). "
                "Install Pillow and textual-image (half-block fallback is disabled)."
            )
        except Exception as exc:  # noqa: BLE001
            self._render_error = f"Sixel preview render failed: {exc}"
        self.refresh()
        return True

    def clear_frame(self) -> bool:
        """Clear cached frame and remove any mounted Sixel image to avoid ghosting."""
        had_state = (
            self._frame is not None
            or self._sixel_widget is not None
            or self._render_error is not None
            or bool(self.display)
        )
        self._frame = None
        self._render_error = None
        if self._sixel_widget is not None:
            with contextlib.suppress(Exception):
                self._sixel_widget.remove()
            self._sixel_widget = None
        if had_state:
            self.refresh()
        return had_state

    def render(self) -> RenderableType:
        # Strict Sixel mode: never render half-block, quadrant, ASCII, or Braille art.
        return Text("")


class MachinaTUI(App[None]):
    """Clean, anchored interactive Terminal UI for Machina."""

    TITLE = "Machina"
    AUTO_FOCUS = "#prompt-input"
    CSS = """
    Screen {
        background: #08070c;
        color: #e4e4e7;
        layout: horizontal;
        padding: 0;
    }

    #sidebar {
        width: 32;
        height: 1fr;
        background: #08070c;
        border-left: solid #2e1065;
        padding: 1 1;
        layout: vertical;
    }

    #sidebar-content {
        width: 1fr;
        height: auto;
        margin: 0 0 1 0;
        padding: 0 1;
    }

    .sb-section-title {
        width: 1fr;
        height: 1;
        padding: 0 1;
        margin: 0;
        color: #a78bfa;
        text-style: bold;
    }

    #sidebar-top-row {
        width: 1fr;
        height: 1;
        padding: 0 1;
        margin: 0 0 1 0;
        align: left middle;
    }

    #sb-new-run-btn {
        width: 1fr;
        height: 1;
        padding: 0 1;
        margin: 0 1 0 0;
        color: #f4f4f5;
        background: #4c1d95;
        text-style: bold;
        content-align: center middle;
    }

    #sb-new-run-btn:hover {
        background: #6d28d9;
    }

    #sb-hide-btn {
        width: auto;
        height: 1;
        padding: 0 1;
        margin: 0;
        color: #a1a1aa;
        background: #14111f;
        content-align: center middle;
    }

    #sb-hide-btn:hover {
        color: #f4f4f5;
        background: #2e1065;
    }

    #settings-group {
        width: 1fr;
        height: auto;
        padding: 0 1;
        margin: 0 0 1 0;
        layout: vertical;
    }

    .sb-chip {
        width: 1fr;
        height: 1;
        padding: 0 1;
        margin: 0 0 1 0;
        color: #c4b5fd;
        background: #1e1635;
        content-align: left middle;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }

    .sb-chip:hover {
        color: #f4f4f5;
        background: #4c1d95;
    }

    #agent-thread-status {
        width: 1fr;
        height: auto;
        padding: 0 1;
        margin: 0 0 1 0;
        color: #a1a1aa;
    }

    #sidebar-keys {
        width: 1fr;
        height: auto;
        padding: 0 1;
        margin: 0;
        color: #71717a;
        border-top: solid #1e1635;
    }

    #main {
        width: 1fr;
        height: 1fr;
        background: #08070c;
        layout: vertical;
        padding: 1 2 1 2;
    }

    #stream {
        height: 1fr;
        background: #08070c;
        scrollbar-color: #2e1065;
        scrollbar-background: #08070c;
        padding: 0 1 1 0;
    }

    #logo-row {
        width: 1fr;
        height: auto;
        margin: 0 0 1 0;
        background: #08070c;
        align: left top;
    }

    #logo {
        width: 1fr;
        margin: 0;
        background: #08070c;
        text-wrap: nowrap;
        text-overflow: clip;
    }

    #top-actions {
        width: auto;
        height: 1;
        align: right top;
    }

    #tab-row {
        height: 1;
        margin: 0 0 1 0;
        background: #08070c;
        align: left middle;
    }

    #tab-row.-narrow {
        layout: vertical;
        height: auto;
    }

    #tab-row.-narrow #tab-bar {
        width: 1fr;
        height: 1;
    }

    #tab-row.-narrow #top-actions {
        width: 1fr;
        height: 1;
        align: right middle;
    }

    #act-merge-pr {
        margin: 0 0 0 1;
        padding: 0 1;
        display: none;
    }

    #tab-bar {
        width: 1fr;
        height: 1;
        margin: 0;
        background: #08070c;
    }

    .top-util-btn {
        width: auto;
        height: 1;
        padding: 0 1;
        margin: 0 0 0 1;
        color: #a1a1aa;
        background: #14111f;
    }

    .top-util-btn:hover {
        color: #f4f4f5;
        background: #221b38;
    }

    .tab-item {
        width: auto;
        height: 1;
        padding: 0 1;
        color: #71717a;
        background: #08070c;
    }

    .tab-item:hover {
        background: #14121b;
    }

    .tab-item.-active {
        color: #f4f4f5;
        background: #1e1b29;
        text-style: bold;
    }

    .tab-item.-diff-ready {
        color: #22d3ee;
        text-style: bold;
    }

    .tab-item.-pr-ready {
        color: #a6e3a1;
        text-style: bold;
    }

    .tab-item.-diff-ready.-active,
    .tab-item.-diff-ready:hover {
        color: #22d3ee;
        background: #141e24;
    }

    .tab-item.-pr-ready.-active,
    .tab-item.-pr-ready:hover {
        color: #a6e3a1;
        background: #142018;
    }

    #live-board {
        margin: 0 0 1 0;
        background: #08070c;
    }

    #live-video-preview {
        display: none;
        margin: 1 0 0 2;
        background: #08070c;
    }

    #live-board-tail {
        display: none;
        margin: 0 0 1 0;
        background: #08070c;
    }

    #command-log {
        margin: 1 0 0 0;
        background: #08070c;
    }

    #action-bar {
        height: auto;
        margin: 0 0 1 0;
        padding: 0;
        background: #08070c;
        align: left middle;
        display: none;
    }

    #action-label {
        width: auto;
        height: 1;
        margin: 0 2 0 0;
        color: #c4b5fd;
        text-style: bold;
    }

    .action-btn {
        width: auto;
        height: 1;
        padding: 0 2;
        margin: 0 1 0 0;
        background: #14111f;
        color: #f4f4f5;
        text-style: bold;
    }

    .action-btn.-approve {
        color: #a6e3a1;
        background: #102418;
    }

    .action-btn.-approve:hover {
        background: #166534;
        color: #f4f4f5;
    }

    .action-btn.-danger {
        color: #f38ba8;
        background: #2a121a;
    }

    .action-btn.-danger:hover {
        background: #9f1239;
        color: #f4f4f5;
    }

    .action-btn.-neutral {
        color: #c4b5fd;
        background: #1e1635;
    }

    .action-btn.-neutral:hover {
        background: #4c1d95;
        color: #f4f4f5;
    }

    .action-btn.-disabled {
        color: #52525b;
        background: #14111f;
        text-style: none;
    }

    .action-btn.-disabled:hover {
        color: #52525b;
        background: #14111f;
    }

    #handoff-box {
        height: auto;
        border: round #8b5cf6;
        background: #0e0b18;
        padding: 0 1;
        margin: 0 0 1 0;
        display: none;
    }

    #handoff-title {
        height: 1;
        color: #c4b5fd;
        text-style: bold;
    }

    #handoff-prompt {
        height: auto;
        max-height: 6;
        overflow-y: auto;
        color: #d4d4d8;
        margin: 0 0 1 0;
    }

    #handoff-models,
    #handoff-thread {
        height: 1;
        margin: 0 0 1 0;
        align: left middle;
    }

    .ho-field-label {
        width: auto;
        height: 1;
        color: #71717a;
        margin: 0 1 0 0;
    }

    .ho-input {
        width: 1fr;
        height: 1;
        border: none;
        background: #14111f;
        color: #f4f4f5;
        padding: 0 1;
        margin: 0 2 0 0;
    }

    .ho-input:focus {
        border: none;
        background: #221b38;
        background-tint: transparent;
    }

    #handoff-actions {
        height: 1;
        align: left middle;
    }

    #guided-bar {
        height: 1;
        margin: 0 0 1 0;
        background: #08070c;
        align: left middle;
        display: none;
    }

    #guided-label {
        width: auto;
        height: 1;
        margin: 0 1 0 1;
        color: #c4b5fd;
        text-style: bold;
    }

    .btn-group {
        width: auto;
        height: 1;
        align: left middle;
    }

    .bar-sep {
        width: auto;
        height: 1;
        padding: 0;
        margin: 0 1 0 0;
        color: #3f3f46;
    }

    #fast-mode-btn {
        width: auto;
        height: 1;
        padding: 0 1;
        margin: 0 1 0 0;
        color: #a1a1aa;
        background: #14111f;
    }

    #fast-mode-btn:hover {
        color: #fbbf24;
        background: #2b210e;
    }

    #fast-mode-btn.-fast-on {
        color: #fbbf24;
        background: #2b210e;
        text-style: bold;
    }

    .profile-chip {
        width: auto;
        height: 1;
        padding: 0 1;
        margin: 0 1 0 0;
        color: #a1a1aa;
        background: #14111f;
    }

    .profile-chip:hover {
        color: #f4f4f5;
        background: #221b38;
    }

    .profile-chip.-selected {
        color: #f4f4f5;
        background: #4c1d95;
        text-style: bold;
    }

    #provider-picker-box,
    #model-picker-box,
    #thought-picker-box,
    #threads-picker-box,
    #actions-menu-box {
        width: 1fr;
        height: auto;
        max-height: 14;
        border: round #8b5cf6;
        background: #0e0b18;
        padding: 0 1;
        margin: 0 0 1 0;
        display: none;
    }

    #provider-picker-box,
    #model-picker-box,
    #thought-picker-box {
        max-height: 14;
    }

    .picker-scroll {
        width: 1fr;
        height: auto;
        max-height: 8;
        overflow-y: auto;
        scrollbar-size: 1 1;
        scrollbar-color: #8b5cf6;
        scrollbar-color-hover: #c4b5fd;
        scrollbar-background: #181326;
    }

    #provider-picker-header,
    #model-picker-header,
    #thought-picker-header,
    #threads-picker-header,
    #actions-menu-header {
        height: 1;
        color: #c4b5fd;
        text-style: bold;
    }

    #threads-picker-box {
        width: 1fr;
        height: auto;
        max-height: 12;
        overflow-y: auto;
        border: round #8b5cf6;
        background: #0e0b18;
        padding: 0 1;
        margin: 0 0 1 0;
        display: none;
    }

    #threads-picker-header {
        height: 1;
        margin: 0 0 1 0;
        color: #c4b5fd;
        text-style: bold;
    }

    .tp-row {
        height: 1;
        margin: 0;
        align: left middle;
    }

    #tab-conversation {
        display: none;
    }

    #tp-plan-actions,
    #tp-exec-actions,
    #tp-tester-actions,
    #tp-review-actions,
    #tp-ask-actions {
        height: 1;
        margin: 1 0 1 0;
        align: left middle;
    }

    #tp-footer-actions {
        height: auto;
        margin: 0;
        padding: 0;
        border-top: solid #2e1065;
        align: left middle;
    }

    #tp-plan-save,
    #tp-exec-save,
    #tp-tester-save,
    #tp-review-save,
    #tp-ask-save,
    #tp-clear-both {
        width: 1fr;
        padding: 0 1;
        margin: 0 1 0 0;
        content-align: center middle;
    }

    #tp-plan-new,
    #tp-exec-new,
    #tp-tester-new,
    #tp-review-new,
    #tp-ask-new,
    #tp-close {
        width: 1fr;
        padding: 0 1;
        margin: 0;
        content-align: center middle;
    }

    #sidebar-resizer {
        width: 1;
        height: 1fr;
        background: #1e1633;
        color: #4c1d95;
        content-align: center middle;
    }

    #sidebar-resizer:hover,
    #sidebar-resizer.-hover,
    #sidebar-resizer.-dragging {
        background: #8b5cf6;
        color: #f4f4f5;
        text-style: bold;
    }

    .tp-label {
        width: 6;
        height: 1;
        color: #a1a1aa;
    }

    .tp-input {
        width: 1fr;
        height: 1;
        border: none;
        background: #14111f;
        color: #f4f4f5;
        padding: 0 1;
        margin: 0;
    }

    .tp-input:focus {
        border: none;
        background: #221b38;
        background-tint: transparent;
    }

    .tp-actions {
        height: 1;
        align: left middle;
    }

    .model-opt {
        width: 1fr;
        height: 1;
        padding: 0 1;
        color: #a1a1aa;
        background: #0e0b18;
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }

    .model-opt:hover {
        background: #1e1635;
        color: #f4f4f5;
    }

    .model-opt.-selected {
        background: #2e1065;
        color: #f4f4f5;
        text-style: bold;
    }

    #guided-hint {
        width: auto;
        height: 1;
        color: #52525b;
    }

    #slash-menu {
        height: auto;
        max-height: 10;
        border: round #8b5cf6;
        background: #0e0b18;
        padding: 0 1;
        margin: 0;
        display: none;
    }

    .slash-item {
        width: 1fr;
        height: 1;
        padding: 0 1;
        color: #a1a1aa;
        background: #0e0b18;
    }

    .slash-item:hover {
        background: #1e1635;
        color: #f4f4f5;
    }

    .slash-item.-selected {
        background: #2e1065;
        color: #f4f4f5;
        text-style: bold;
    }

    #attachments-bar {
        height: auto;
        margin: 0 0 1 1;
        background: #08070c;
        align: left middle;
        display: none;
    }

    .att-chip {
        width: auto;
        height: 1;
        padding: 0 1;
        margin: 0 1 0 0;
        color: #e4e4e7;
        background: #1e1635;
    }

    .att-chip:hover {
        color: #f4f4f5;
        background: #4c1d95;
    }

    #prompt-box {
        height: auto;
        min-height: 3;
        max-height: 8;
        border: round #2e1065;
        background: #08070c;
        padding: 0 1;
        align: left top;
    }

    #prompt-box:focus-within {
        border: round #8b5cf6;
    }

    #prompt-input {
        width: 1fr;
        height: 1;
        min-height: 1;
        max-height: 6;
        border: none;
        background: #08070c;
        color: #f4f4f5;
        padding: 0;
        scrollbar-size: 1 1;
        scrollbar-color: #8b5cf6;
        scrollbar-color-hover: #c4b5fd;
        scrollbar-background: #181326;
    }

    #prompt-input:focus {
        border: none;
        background: #08070c;
        background-tint: transparent;
    }

    #prompt-input > .text-area--cursor {
        background: #8b5cf6;
        color: #08070c;
        text-style: bold;
    }

    #prompt-input > .text-area--placeholder {
        color: #52525b;
    }

    #prompt-send {
        width: 2;
        height: 1;
        color: #8b5cf6;
        content-align: left middle;
    }

    #prompt-send:hover {
        color: #c4b5fd;
    }

    #prompt-send.-stop {
        color: #f38ba8;
    }

    #prompt-send.-stop:hover {
        color: #fda4af;
    }

    #setup-gate {
        display: none;
        width: 1fr;
        height: 1fr;
        padding: 2 5;
        background: #08070c;
    }

    #setup-gate-body {
        width: 1fr;
        height: auto;
    }
    """

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("tab", "cycle_tab(1)", "Next tab", show=False, priority=True),
        Binding("shift+tab", "cycle_tab(-1)", "Previous tab", show=False, priority=True),
        Binding("ctrl+n", "cycle_run", "Cycle active run", show=False, priority=True),
        Binding("f1", "set_tab('overview')", "Overview", show=False, priority=True),
        Binding("f2", "set_tab('stories')", "Stories & ACs", show=False, priority=True),
        Binding("f3", "set_tab('gates')", "DoR & DoD", show=False, priority=True),
        Binding("f4", "set_tab('events')", "Events", show=False, priority=True),
        Binding("f5", "set_tab('report')", "Report", show=False, priority=True),
        Binding("f6", "set_tab('pr')", "Pull Request", show=False, priority=True),
        Binding("ctrl+b", "toggle_sidebar", "Toggle sidebar", show=False, priority=True),
        Binding("ctrl+l", "clear_log", "Clear output", show=False, priority=True),
        Binding("ctrl+c", "quit", "Quit", show=False, priority=True),
    ]

    _SLASH_COMMANDS: ClassVar[list[tuple[str, str, bool]]] = [
        ("/new", "Start a guided run (feature / bugfix / optimize)", False),
        ("/ask", "Start a read-only Ask conversation thread in T3 Code", False),
        (
            "/fast",
            "Toggle Fast Mode (Beyonder fast-split, no approval wait, 1-pass review)",
            False,
        ),
        ("/overview", "Pipeline progress, stages, agents & tasks (F1)", False),
        ("/stories", "User stories & Given/When/Then ACs (F2)", False),
        ("/gates", "DoR & DoD criteria, exit codes & traces (F3)", False),
        ("/dor", "Jump to Definition of Ready & Done checks", False),
        ("/dod", "Jump to Definition of Ready & Done checks", False),
        ("/events", "Live audit event table (F4)", False),
        ("/diff", "Inline git diff viewer for the active run", False),
        ("/report", "Rendered Markdown delivery report (F5)", False),
        ("/pull", "View the linked GitHub Pull Request (F6)", False),
        ("/open-pr", "Open the linked Pull Request in your browser", False),
        ("/provider", "Pick or set T3 Code provider (/provider [<instance>])", False),
        ("/runs", "List ONGOING & COMPLETED runs", False),
        ("/done", "Mark the active run as completed", False),
        ("/pause", "Stop the active turn without deleting the run", False),
        ("/pr", "Create a GitHub Pull Request for the active run", False),
        ("/merge-pr", "Merge the active run's GitHub Pull Request", False),
        ("/approve", "Approve DoR gate and unlock Wave 0", False),
        ("/stop", "Stop and clear the active ongoing run", False),
        ("/use", "Switch active run (/use <run-id>)", True),
        ("/resume", "Resolve escalated task (/resume <task> <action>)", True),
        ("/attach", "Attach an image file path (/attach <path>)", True),
        ("/detach", "Remove attached image(s) (/detach [index|name])", False),
        ("/model", "Pick or set T3 Code model (/model [<provider> <model>|clear])", False),
        (
            "/threads",
            "Manage reusable T3 threads (/threads [plan|exec|ask <id|new|clear>|clear])",
            False,
        ),
        ("/doctor", "Check git, gh, Docker, and PostgreSQL", False),
        ("/start-postgres", "Start Postgres via Docker Compose & init schema", False),
        ("/init", "Initialize .machina/config.yaml in current repo", False),
        ("/help", "Show all slash commands", False),
        ("/clear", "Clear command output (^l)", False),
        ("/quit", "Exit Machina (^c)", False),
    ]

    def _init_setup_state(self, setup_prober: Any, countdown_seconds: int) -> None:
        self._setup_prober = setup_prober
        self._setup_gate_countdown_seconds = max(0, int(countdown_seconds))
        self._setup_gate_active: bool = False
        self._setup_checks: list[Any] = []
        self._setup_auto_started: bool = False
        self._setup_auto_busy: set[str] = set()
        self._setup_build_progress: dict[str, Any] = {}
        self._setup_countdown: int | None = None
        self._setup_spinner_idx: int = 0
        self._setup_tick_count: int = 0
        self._setup_timer: Any | None = None

    def _init_runtime_caches(self) -> None:
        self._orchestrator_tasks: dict[str, asyncio.Task[Any]] = {}
        self._pr_details_cache: dict[str, tuple[float, dict[str, Any] | None, str]] = {}
        self._pr_fetch_inflight: set[str] = set()
        self._diff_cache: dict[str, tuple[float, str, str]] = {}
        self._diff_fetch_inflight: set[str] = set()
        self._intervals_started: bool = False
        self._refresh_lock = asyncio.Lock()
        self._store_lock = asyncio.Lock()
        self._revealed_turns: dict[str, int] = {}
        self.runs: list[RunRecord] = []
        self.active_run_id: str | None = None
        self.active_stories: list[Story] = []
        self.active_tasks: list[TaskRecord] = []
        self.active_gates: list[GateRunRecord] = []
        self.active_events: list[EventRecord] = []
        self.active_tab: str = "overview"
        self.pg_online: bool = False
        self.docker_version: str | None = None
        self._shimmer_frame: int = 0
        self._last_detail_key: tuple[Any, ...] | None = None
        self._last_sidebar_key: tuple[Any, ...] | None = None
        self._last_board_key: tuple[Any, ...] | None = None
        self._refresh_gen: int = 0
        self._sidebar_run_lines: list[tuple[int, int, str]] = []
        self._sidebar_delete_lines: list[tuple[int, int, int, str]] = []
        self._sidebar_start_pg_line: int | None = None
        self._sidebar_git_sync_line: int | None = None
        self._sidebar_ongoing_header_line: int | None = None
        self._sidebar_completed_header_line: int | None = None
        self._ongoing_expanded: bool = True
        self._completed_expanded: bool = False
        self._starting_postgres: bool = False
        self._git_sync_status: GitSyncStatus | None = None
        self._git_syncing: bool = False
        self._slash_matches: list[tuple[str, str, bool]] = []
        self._slash_idx: int = 0
        self._action_context: tuple[str, str | None] = ("", None)
        self._selected_profile: RunProfile | None = None
        self._fast_mode: bool = False
        self._planning_in_progress: bool = False
        self._plan_started_at: float | None = None
        self._display_pct: dict[str, float] = {}
        self._pending_handoff: tuple[RunProfile, str, str] | None = None
        self._pending_handoff_fast: bool = False
        self._pending_handoff_run_id: str | None = None
        self._pending_plan_revision_run_id: str | None = None
        self._new_run_page: bool = True
        self._attached_images: list[Path] = []
        self._show_gen: int = 0
        self._demo_video_enabled: bool = False
        self._resizing_sidebar: bool = False
        self._plan_decision_in_flight: set[str] = set()
        self._live_preview_mtime_ns: int | None = None
        self._live_preview_frame: LivePreviewFrame | None = None
        self._live_preview_cap: SixelCapability | None = None
        self._live_preview_error: str | None = None
        self._live_preview_size: tuple[int, int] | None = None
        self._live_preview_run_id: str | None = None

    def _init_t3_and_ask_state(self) -> None:
        self._t3_catalog: list[T3ProviderOption] = []
        self._visible_model_options: list[tuple[T3ProviderOption, T3ModelOption]] = []
        self._t3_selection_auto: bool = False
        self._t3_provider: str = ""
        self._t3_model: str = ""
        self._t3_thought_level: str = ""
        self._t3_thought_option_id: str = ""
        self._t3_thought_values: tuple[str, ...] = ()
        self._t3_thought_default: str = ""
        self._t3_plan_thread_id: str = ""
        self._t3_tester_thread_id: str = ""
        self._t3_exec_thread_id: str = ""
        self._t3_review_thread_id: str = ""
        self._t3_ask_thread_id: str = ""
        self._ask_mode: bool = False
        self._ask_session_active: bool = False
        self._ask_thread_title: str = ""
        self._ask_activity_items: list[T3ActivityItem] = []
        self._ask_activity_cursor: int = -1
        self._ask_settled_cursor: int = -1
        self._ask_expanded_work_turns: set[int] = set()
        self._ask_thread_status: str = "idle"
        self._ask_active_run_id: str | None = None
        self._ask_waiting_for_input: bool = False
        self._ask_poll_error: str | None = None
        self._ask_poll_inflight: bool = False
        self._ask_poll_timer: Any = None
        self._ask_local_seq: int = 0

    def __init__(
        self,
        *,
        repo_path: Path | None = None,
        store: MachinaStore | None = None,
        planner: LLMPlanner | None = None,
        t3_launcher: Any = None,
        t3_runtime: Any = None,
        t3_catalog: list[T3ProviderOption] | None = None,
        ask_activity_reader: Callable[..., Any] | None = None,
        sixel_capability_checker: Callable[[], SixelCapability] | None = None,
        setup_prober: Any = None,
        setup_gate_countdown_seconds: int = 5,
    ) -> None:
        super().__init__()
        self.repo_path = (repo_path or Path.cwd()).resolve()
        self._injected_store = store
        self._managed_store: MachinaStore | None = None
        self._injected_planner = planner
        self._injected_t3_launcher = t3_launcher
        self._injected_t3_runtime = t3_runtime
        self._injected_t3_catalog = t3_catalog
        self._injected_ask_activity_reader: Callable[..., Any] | None = ask_activity_reader
        self._injected_sixel_capability_checker: Callable[[], SixelCapability] | None = (
            sixel_capability_checker
        )
        self._init_setup_state(setup_prober, setup_gate_countdown_seconds)
        self._init_runtime_caches()
        self._init_t3_and_ask_state()

    _THREAD_PICKER_SLOTS: ClassVar[tuple[tuple[str, str], ...]] = (
        ("plan", "Plan:"),
        ("exec", "Exec:"),
        ("tester", "Test:"),
        ("review", "Bynd:"),
        ("ask", "Ask:"),
    )

    def _compose_stream_area(self) -> ComposeResult:
        with VerticalScroll(id="stream"):
            with Horizontal(id="logo-row"):
                yield Static(_render_logo(), id="logo")
                with Horizontal(id="top-actions", classes="btn-group"):
                    yield Static("◫ Open", id="top-sidebar-btn", classes="top-util-btn")
            with Horizontal(id="tab-row"), Horizontal(id="tab-bar"):
                yield Static("Overview", id="tab-overview", classes="tab-item -active")
                yield Static("Stories & ACs", id="tab-stories", classes="tab-item")
                yield Static("DoR & DoD", id="tab-gates", classes="tab-item")
                yield Static("Events", id="tab-events", classes="tab-item")
                yield Static("Diff", id="tab-diff", classes="tab-item")
                yield Static("Report", id="tab-report", classes="tab-item")
                yield Static("PR", id="tab-pr", classes="tab-item")
                yield Static("Conversation", id="tab-conversation", classes="tab-item")
            yield Static("", id="live-board")
            yield _SixelLivePreview(id="live-video-preview")
            yield Static("", id="live-board-tail")
            yield Static("", id="command-log")

    def _compose_prompt_overlays(self) -> ComposeResult:
        with Horizontal(id="action-bar"):
            yield Static("", id="action-label")
            yield Static("Confirm", id="act-approve", classes="action-btn -approve")
            yield Static("Reject", id="act-reject", classes="action-btn -danger")
            yield Static("Grant Retries", id="act-grant-retries", classes="action-btn -approve")
            yield Static("Manual Fix", id="act-manual-fix", classes="action-btn -neutral")
            yield Static("Abort", id="act-abort", classes="action-btn -danger")
            yield Static("✓ Mark Run Done", id="act-mark-done", classes="action-btn -approve")
            yield Static("Open PR", id="act-open-pr", classes="action-btn -neutral")
            yield Static("Merge PR", id="act-merge-pr", classes="action-btn -approve")
            yield Static("■ Stop", id="act-stop-run", classes="action-btn -danger")
        with Vertical(id="handoff-box"):
            yield Static("", id="handoff-title")
            yield Static("", id="handoff-prompt", markup=False)
            with Horizontal(id="handoff-models"):
                yield Static("Provider:", classes="ho-field-label")
                yield Input(
                    value=os.environ.get("MACHINA_T3_PROVIDER", ""),
                    placeholder="optional (project default)",
                    id="ho-provider",
                    classes="ho-input",
                    select_on_focus=False,
                )
                yield Static("Model:", classes="ho-field-label")
                yield Input(
                    value=os.environ.get("MACHINA_T3_MODEL", ""),
                    placeholder="optional (project default)",
                    id="ho-model",
                    classes="ho-input",
                    select_on_focus=False,
                )
            with Horizontal(id="handoff-thread"):
                yield Static("Thread:", classes="ho-field-label")
                yield Input(
                    value=os.environ.get("MACHINA_T3_EXEC_THREAD_ID", ""),
                    placeholder="saved id, custom id, or 'new' for fresh thread",
                    id="ho-thread",
                    classes="ho-input",
                    select_on_focus=False,
                )
            with Horizontal(id="handoff-actions"):
                yield Static("Send to T3 Code", id="ho-send-t3", classes="action-btn -approve")
                yield Static("Copy", id="ho-copy", classes="action-btn -neutral")
                yield Static("Cancel", id="ho-cancel", classes="action-btn -danger")
        with Vertical(id="slash-menu"):
            for idx in range(8):
                yield Static("", id=f"slash-opt-{idx}", classes="slash-item")
        with Vertical(id="actions-menu-box"):
            yield Static("Quick Actions & Commands", id="actions-menu-header")
            yield Static("  Refresh state", id="menu-act-refresh", classes="model-opt")
            yield Static("  Toggle sidebar", id="menu-act-sidebar", classes="model-opt")
            yield Static("  Clear output log", id="menu-act-clear", classes="model-opt")
            yield Static("  Run status (/status)", id="menu-act-status", classes="model-opt")
            yield Static("  Environment check (/doctor)", id="menu-act-doctor", classes="model-opt")
            yield Static("  Manage threads…", id="menu-act-threads", classes="model-opt")
            yield Static("  Show help (/help)", id="menu-act-help", classes="model-opt")

    def _compose_threads_picker(self) -> ComposeResult:
        with Vertical(id="threads-picker-box"):
            yield Static("Threads", id="threads-picker-header")
            for role, label in self._THREAD_PICKER_SLOTS:
                with Horizontal(classes="tp-row"):
                    yield Static(label, classes="tp-label")
                    yield Input(
                        value="",
                        placeholder="fresh (or id)",
                        id=f"tp-{role}-input",
                        classes="tp-input",
                        select_on_focus=False,
                    )
                with Horizontal(id=f"tp-{role}-actions", classes="tp-actions"):
                    yield Static("Save", id=f"tp-{role}-save", classes="action-btn -approve")
                    yield Static("New", id=f"tp-{role}-new", classes="action-btn -neutral")
            with Horizontal(id="tp-footer-actions", classes="tp-actions"):
                yield Static("Clear", id="tp-clear-both", classes="action-btn -danger")
                yield Static("Close", id="tp-close", classes="action-btn -neutral")

    def _compose_option_picker(
        self,
        prefix: str,
        button_label: str,
        header_label: str,
        slot_count: int,
    ) -> ComposeResult:
        yield Static(button_label, id=f"{prefix}-picker-btn", classes="sb-chip")
        with Vertical(id=f"{prefix}-picker-box"):
            yield Static(header_label, id=f"{prefix}-picker-header")
            with VerticalScroll(classes="picker-scroll"):
                for idx in range(slot_count):
                    yield Static("", id=f"{prefix}-opt-{idx}", classes="model-opt", markup=False)

    def _compose_sidebar(self) -> ComposeResult:
        with VerticalScroll(id="sidebar"):
            with Horizontal(id="sidebar-top-row"):
                yield Static("+ New Run", id="sb-new-run-btn")
                yield Static("◫ Hide", id="sb-hide-btn")
            yield Static("", id="sidebar-content")
            yield Static("AGENT", classes="sb-section-title")
            with Vertical(id="settings-group"):
                yield from self._compose_option_picker(
                    "provider", "Provider: pick…", "Select provider", _T3_PROVIDER_SLOTS
                )
                yield from self._compose_option_picker(
                    "model", "Model: pick…", "Select model", _T3_MODEL_SLOTS
                )
                yield from self._compose_option_picker(
                    "thought", "Think: —", "Thinking mode", _T3_THOUGHT_SLOTS
                )
                yield Static("Threads: new", id="threads-picker-btn", classes="sb-chip")
                yield from self._compose_threads_picker()
                yield Static("○ PR Video: OFF", id="demo-video-btn", classes="sb-chip")
            yield Static("", id="agent-thread-status")
            yield Static(
                "tab tabs · ^n run · ^b hide\n^l clear · ^c quit",
                id="sidebar-keys",
            )

    def compose(self) -> ComposeResult:
        with Vertical(id="main"):
            yield from self._compose_stream_area()
            yield from self._compose_prompt_overlays()
            with Horizontal(id="guided-bar"):
                yield Static("What's on your mind:", id="guided-label")
                with Horizontal(id="profile-group", classes="btn-group"):
                    yield Static("Feature", id="prof-feature", classes="profile-chip")
                    yield Static("Bugfix", id="prof-bugfix", classes="profile-chip")
                    yield Static("Optimize", id="prof-optimize", classes="profile-chip")
                    yield Static("Ask", id="prof-ask", classes="profile-chip")
                yield Static("│", classes="bar-sep")
                yield Static("⚡ Fast", id="fast-mode-btn", classes="profile-chip")
                yield Static("", id="guided-hint")
            with Horizontal(id="attachments-bar"):
                pass
            with Horizontal(id="prompt-box"):
                yield Static("▶ ", id="prompt-send")
                yield _PromptInput(
                    placeholder="Pick Feature / Bugfix / Optimize / Ask, or type / for commands",
                    id="prompt-input",
                    select_on_focus=False,
                )
        yield Static("", id="sidebar-resizer")
        yield from self._compose_sidebar()
        with VerticalScroll(id="setup-gate"):
            yield Static("", id="setup-gate-body")

    def _render_setup_gate(self) -> None:
        """Render the blocking first-run setup checklist and MCP instructions."""
        frames = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
        spin = frames[self._setup_spinner_idx % len(frames)]
        out = Text()
        out.append_text(_render_logo(80))
        out.append("\n")
        out.append("First-Time Setup Gate\n", style="bold #f4f4f5")
        out.append(
            "Machina configures Docker, PostgreSQL, and your sandbox automatically. "
            "Complete every item below to unlock the workspace.\n\n",
            style="#a1a1aa",
        )

        from machina.sandbox.demo_sandbox import format_build_progress_bar

        needs_mcp = False
        needs_docker = False
        any_image_building = False
        for item in self._setup_checks:
            build_prog = self._setup_build_progress.get(item.name)
            if item.ok:
                out.append("  ✓  ", style="bold #a6e3a1")
                out.append(f"{item.name:<16}", style="bold #f4f4f5")
                out.append(f"  {item.detail}\n", style="#71717a")
            elif item.name in self._setup_auto_busy or (
                build_prog is not None and not getattr(build_prog, "done", False)
            ):
                any_image_building = True
                out.append(f"  {spin}  ", style=f"bold {_BRAND_PURPLE}")
                out.append(f"{item.name:<16}", style="bold #c4b5fd")
                if build_prog is not None and not getattr(build_prog, "done", False):
                    out.append(f"  {format_build_progress_bar(build_prog)}\n", style="#fbbf24")
                else:
                    out.append(f"  {item.detail}\n", style="#a1a1aa")
            else:
                # Show an animated loading spinner for every pending item until
                # Machina automatically detects it is ready.
                spin_color = "#f38ba8" if item.status == "failed" else "#fbbf24"
                out.append(f"  {spin}  ", style=f"bold {spin_color}")
                out.append(f"{item.name:<16}", style="bold #f4f4f5")
                out.append(f"  {item.detail}\n", style=spin_color)
                if item.name == "Docker":
                    needs_docker = True
                elif item.name == "T3 Code & MCP":
                    needs_mcp = True

        out.append("\n")
        if any_image_building:
            out.append(
                "⏳ Please wait — Docker image is building.\n",
                style="bold #fbbf24",
            )
            out.append(
                "  Machina will unlock automatically once the image build completes. "
                "Start your runs after the build finishes.\n\n",
                style="#a1a1aa",
            )
        if needs_docker:
            out.append("Docker is offline — start Docker Desktop\n", style="bold #f38ba8")
            out.append(
                "  Machina requires Docker to be online (no fallbacks). Start Docker Desktop / "
                "Docker Engine, and Machina will automatically start PostgreSQL and build the "
                "sandbox & demo images.\n\n",
                style="#a1a1aa",
            )

        if needs_mcp:
            out.append("Connect Machina MCP in T3 Code (takes 5 seconds)\n", style=f"bold {_BRAND_PURPLE}")
            out.append("  1. Fastest — paste this into any T3 Code chat:\n", style="#a1a1aa")
            out.append(
                '     Add an MCP server named "machina" with command "machina" and args ["mcp"]\n',
                style="bold #e4e4e7",
            )
            out.append(
                "  2. Or in T3 Code: Settings -> MCP Servers -> Add Server\n",
                style="#a1a1aa",
            )
            out.append(
                f"     Name: machina   Command: {sys.executable}   Args: [\"-m\", \"machina.mcp_server\"]\n\n",
                style="#c4b5fd",
            )

        if self._setup_countdown is not None:
            out.append(
                f"✓ All setup checks passed — opening Machina in {self._setup_countdown}s...",
                style="bold #a6e3a1",
            )
        else:
            out.append(
                f"{spin} Watching for setup completion automatically (Ctrl+C to quit)...",
                style="#71717a",
            )

        with contextlib.suppress(Exception):
            self.query_one("#setup-gate-body", Static).update(out)

    def _enter_setup_gate(
        self,
        checks: list[Any],
        *,
        start_auto_tasks: bool = True,
    ) -> None:
        self._setup_gate_active = True
        self._setup_checks = list(checks)
        if checks and all(c.ok for c in checks):
            self._setup_countdown = self._setup_gate_countdown_seconds
        else:
            self._setup_countdown = None
        with contextlib.suppress(Exception):
            self.query_one("#main").display = False
            self.query_one("#sidebar").display = False
            self.query_one("#setup-gate").display = True
        self._render_setup_gate()
        if start_auto_tasks and not self._setup_auto_started and self._setup_prober is None:
            self._setup_auto_started = True
            self.run_worker(self._run_auto_setup_tasks(), exclusive=False)
        if self._setup_timer is None:
            self._setup_timer = self.set_interval(1.0, self._tick_setup_gate)

    async def _exit_setup_gate(self) -> None:
        self._setup_gate_active = False
        self._setup_countdown = None
        if self._setup_timer is not None:
            with contextlib.suppress(Exception):
                self._setup_timer.stop()
            self._setup_timer = None
        with contextlib.suppress(Exception):
            self.query_one("#setup-gate").display = False
            self.query_one("#main").display = True
            self.query_one("#sidebar").display = True
        self._ensure_intervals_started()
        self._focus_prompt()
        await self._refresh_state(force=True)

    def _ensure_intervals_started(self) -> None:
        if self._intervals_started:
            return
        self._intervals_started = True
        self.set_interval(1.0, self._poll_live)
        self.set_interval(0.30, self._tick_shimmer)
        self.set_interval(0.55, self._advance_turn_reveal)
        self.set_interval(60.0, self._schedule_git_sync_refresh)

    async def _run_auto_setup_tasks(self) -> None:
        """Automatically start PostgreSQL and build the mandatory sandbox & demo Docker images."""
        from machina.setup import (
            build_demo_sandbox_image,
            build_dev_sandbox_image,
            check_docker_ready,
            ensure_postgres_running,
        )

        docker_ok = await asyncio.to_thread(lambda: check_docker_ready().ok)
        if not docker_ok:
            # Allow re-triggering automatically as soon as Docker Desktop comes online.
            self._setup_auto_started = False
            return

        if any(c.name == "PostgreSQL" and not c.ok for c in self._setup_checks):
            self._setup_auto_busy.add("PostgreSQL")
            self._render_setup_gate()
            try:
                pg_res = await asyncio.to_thread(ensure_postgres_running, self.repo_path)
                if pg_res.ok:
                    with contextlib.suppress(Exception):
                        async with MachinaStore():
                            pass
                else:
                    self._setup_checks = [
                        pg_res if c.name == "PostgreSQL" else c
                        for c in self._setup_checks
                    ]
                    self._render_setup_gate()
            finally:
                self._setup_auto_busy.discard("PostgreSQL")

        if any(c.name == "Sandbox image" and not c.ok for c in self._setup_checks):
            self._setup_auto_busy.add("Sandbox image")
            self._render_setup_gate()
            try:
                await asyncio.to_thread(build_dev_sandbox_image, repo_root=self.repo_path)
            finally:
                self._setup_auto_busy.discard("Sandbox image")

        if any(c.name == "Demo image" and not c.ok for c in self._setup_checks):
            self._setup_auto_busy.add("Demo image")
            self._render_setup_gate()

            def _on_demo_progress(prog: Any) -> None:
                self._setup_build_progress["Demo image"] = prog
                with contextlib.suppress(Exception):
                    self.call_from_thread(self._render_setup_gate)

            try:
                await asyncio.to_thread(
                    build_demo_sandbox_image,
                    repo_root=self.repo_path,
                    on_progress=_on_demo_progress,
                )
            finally:
                self._setup_auto_busy.discard("Demo image")
                self._setup_build_progress.pop("Demo image", None)

        await self._refresh_setup_checks()

    async def _refresh_setup_checks(self) -> None:
        if not self._setup_gate_active:
            return
        if self._setup_prober is not None:
            checks = list(self._setup_prober())
        else:
            from machina.setup import probe_setup_checks

            checks = await asyncio.to_thread(probe_setup_checks)
        self._setup_checks = checks
        # If Docker just came online after initial mount, kick off auto-setup immediately.
        docker_now_ok = any(c.name == "Docker" and c.ok for c in checks)
        pending_docker_tasks = any(
            c.name in ("PostgreSQL", "Sandbox image", "Demo image") and not c.ok
            for c in checks
        )
        if (
            docker_now_ok
            and pending_docker_tasks
            and not self._setup_auto_started
            and self._setup_prober is None
        ):
            self._setup_auto_started = True
            self.run_worker(self._run_auto_setup_tasks(), exclusive=False)
        if checks and all(c.ok for c in checks):
            if self._setup_countdown is None:
                self._setup_countdown = self._setup_gate_countdown_seconds
                if self._setup_countdown <= 0:
                    await self._exit_setup_gate()
                    return
        else:
            self._setup_countdown = None
        self._render_setup_gate()

    async def _tick_setup_gate(self) -> None:
        if not self._setup_gate_active:
            return
        self._setup_spinner_idx += 1
        self._setup_tick_count += 1
        if self._setup_countdown is not None:
            if self._setup_countdown <= 1:
                await self._exit_setup_gate()
                return
            self._setup_countdown -= 1
            self._render_setup_gate()
            return
        # Re-probe every 2 seconds while waiting for user / background tasks
        if self._setup_tick_count % 2 == 0:
            await self._refresh_setup_checks()
        else:
            self._render_setup_gate()

    async def on_mount(self) -> None:
        self.query_one("#stream").can_focus = False
        self.query_one("#sidebar").can_focus = False
        with contextlib.suppress(Exception):
            ensure_repo_config(self.repo_path)
        if self._injected_t3_catalog is not None:
            self._t3_catalog = list(self._injected_t3_catalog)
        elif self._injected_store is not None:
            try:
                self._t3_catalog = load_t3_catalog()
            except Exception:  # noqa: BLE001
                self._t3_catalog = []
        else:
            # Defer network/CLI catalog probe to `_bootstrap_on_mount` so frame 1 paints instantly.
            self._t3_catalog = []
        self._t3_provider, self._t3_model = self._resolve_initial_t3_model()
        self._load_thinking_spec()
        self._t3_thought_level = self._resolve_initial_t3_thought_level()
        (
            self._t3_plan_thread_id,
            self._t3_tester_thread_id,
            self._t3_exec_thread_id,
            self._t3_review_thread_id,
            self._t3_ask_thread_id,
        ) = self._resolve_initial_t3_threads()
        self._demo_video_enabled = self._resolve_initial_demo_video()
        self._sync_model_widgets()
        self._sync_thought_widgets()
        self._sync_thread_widgets()
        self._sync_demo_video_widget()
        self._sync_guided_bar()
        self._sync_sidebar_toggle_btn()
        self._update_agent_thread_status()
        self._update_responsive_logo()
        for inp in self.query(Input):
            inp.cursor_blink = False
        self._focus_prompt()
        if self._setup_prober is not None:
            checks = list(self._setup_prober())
            if checks and all(c.ok for c in checks) and self._setup_gate_countdown_seconds <= 0:
                self._ensure_intervals_started()
            else:
                # Always run the startup checklist + countdown before unlocking the workspace.
                self._enter_setup_gate(checks, start_auto_tasks=False)
                return
        elif self._injected_store is None:
            # Always lock the workspace behind the startup checklist on every launch
            # (1st, 2nd, 3rd run…) until every check is ticked green + 5s countdown finishes.
            from machina.setup import StepResult

            initial_checks = [
                StepResult("Git", False, "warn", "Checking Git…"),
                StepResult("Docker", False, "warn", "Checking Docker…"),
                StepResult("PostgreSQL", False, "warn", "Checking PostgreSQL…"),
                StepResult("Sandbox image", False, "warn", "Checking machina-dev:latest…"),
                StepResult("Demo image", False, "warn", "Checking machina-demo:latest…"),
                StepResult("T3 Code & MCP", False, "warn", "Checking T3 Code & MCP…"),
            ]
            self._enter_setup_gate(initial_checks, start_auto_tasks=False)
            self.run_worker(self._bootstrap_on_mount(), exclusive=False)
        else:
            await self._refresh_state()
        self._schedule_git_sync_refresh()
        if os.environ.get("TERM_PROGRAM") == "t3code":
            self._reassert_t3_terminal_mouse_mode()
        else:
            # Hide hardware cursor (prevents stray white block/bar on hover & repaint)
            # and disable blink; Input renders its own software cursor.
            with contextlib.suppress(Exception):
                self._driver.write("\x1b[?25l\x1b[?12l")

    async def _bootstrap_on_mount(self) -> None:
        """Non-blocking startup probe so the first TUI frame paints immediately."""
        from machina.setup import probe_setup_checks

        if self._injected_t3_catalog is None and not self._t3_catalog:
            with contextlib.suppress(Exception):
                loaded = await asyncio.to_thread(load_t3_catalog)
                if self.is_mounted:
                    self._t3_catalog = list(loaded)
                    self._t3_provider, self._t3_model = self._resolve_initial_t3_model()
                    self._load_thinking_spec()
                    self._t3_thought_level = self._resolve_initial_t3_thought_level()
                    self._sync_model_widgets()
                    self._sync_thought_widgets()
                    self._update_sidebar(force=True)

        checks = await asyncio.to_thread(probe_setup_checks)
        if not self.is_mounted:
            return
        self._setup_checks = checks
        if checks and all(c.ok for c in checks):
            if self._setup_countdown is None:
                self._setup_countdown = self._setup_gate_countdown_seconds
            if self._setup_countdown <= 0:
                await self._exit_setup_gate()
            else:
                self._render_setup_gate()
            return
        self._setup_countdown = None
        self._render_setup_gate()
        if not self._setup_auto_started and self._setup_prober is None:
            self._setup_auto_started = True
            self.run_worker(self._run_auto_setup_tasks(), exclusive=False)

    def _reassert_t3_terminal_mouse_mode(self) -> None:
        """Keep Textual's SGR cell mouse-tracking active in T3 Code's terminal.

        Disables mode 2048 / 1016 (in-band resize / SGR-Pixels) in case a prior
        session left them enabled, emits idempotent SGR cell mouse-enable sequences,
        and hides the stray hardware text cursor (DEC ?25l / ?12l).
        """
        if os.environ.get("TERM_PROGRAM") != "t3code":
            return
        with contextlib.suppress(Exception):
            self._driver.write(
                "\x1b[?2048l\x1b[?1016l\x1b[?1000h\x1b[?1003h\x1b[?1006h"
                "\x1b[?25l\x1b[?12l"
            )

    async def on_unmount(self) -> None:
        self._stop_ask_polling()
        tasks = [
            task
            for task in list(self._orchestrator_tasks.values())
            if not task.done()
        ]
        for rid in list(self._orchestrator_tasks):
            self._cancel_orchestrator_task(rid)
        if tasks:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True),
                    timeout=3.0,
                )
        with contextlib.suppress(Exception):
            self._driver.write("\x1b[?25h\x1b[0 q")
        await self._close_managed_store()

    async def _close_managed_store(self) -> None:
        if self._managed_store is not None:
            managed = self._managed_store
            self._managed_store = None
            with contextlib.suppress(Exception):
                await managed.close()

    def _resolve_initial_t3_model(self) -> tuple[str, str]:
        env_prov = os.environ.get("MACHINA_T3_PROVIDER", "").strip()
        env_model = os.environ.get("MACHINA_T3_MODEL", "").strip()
        prior_prov = ""
        prior_model = ""
        with contextlib.suppress(Exception):
            prior_cfg = load_config(self.repo_path)
            prior_prov = (prior_cfg.defaults.t3_provider or "").strip()
            prior_model = (prior_cfg.defaults.t3_model or "").strip()
        with contextlib.suppress(Exception):
            resolved = ensure_t3_selection(self.repo_path, self._t3_catalog)
            self._t3_selection_auto = not (
                env_prov or env_model or prior_prov or prior_model
            )
            return resolved
        cfg_prov = ""
        cfg_model = ""
        try:
            cfg = load_config(self.repo_path)
            cfg_prov = (cfg.defaults.t3_provider or "").strip()
            cfg_model = (cfg.defaults.t3_model or "").strip()
        except Exception:  # noqa: BLE001
            cfg_prov = ""
            cfg_model = ""
        self._t3_selection_auto = False
        return (env_prov or cfg_prov, env_model or cfg_model)

    def _resolve_initial_demo_video(self) -> bool:
        try:
            return bool(load_config(self.repo_path).demo.enabled)
        except Exception:  # noqa: BLE001
            return False

    def _sync_demo_video_widget(self) -> None:
        with contextlib.suppress(Exception):
            btn = self.query_one("#demo-video-btn", Static)
            txt = Text()
            if self._demo_video_enabled:
                txt.append("● ", style="#a6e3a1")
                txt.append("PR Video: ON", style="#a6e3a1")
            else:
                txt.append("○ ", style="#71717a")
                txt.append("PR Video: OFF", style="#71717a")
            btn.update(txt)

    def _toggle_demo_video(self) -> None:
        self._demo_video_enabled = not self._demo_video_enabled
        self._sync_demo_video_widget()
        state_label = "ON" if self._demo_video_enabled else "OFF"
        try:
            try:
                cfg = load_config(self.repo_path)
            except FileNotFoundError:
                cfg = detect_repo_config(self.repo_path)
            cfg.demo.enabled = self._demo_video_enabled
            save_config(self.repo_path, cfg)
            self._show(
                Text(
                    f"✓ PR video recording {state_label} (saved)",
                    style="#a6e3a1" if self._demo_video_enabled else "#a1a1aa",
                ),
                ttl=4.5,
            )
        except Exception:  # noqa: BLE001
            self._show(
                Text(
                    f"✓ PR video recording {state_label}",
                    style="#a6e3a1" if self._demo_video_enabled else "#a1a1aa",
                ),
                ttl=4.5,
            )

    def _resolve_initial_t3_threads(self) -> tuple[str, str, str, str, str]:
        env_plan = os.environ.get("MACHINA_T3_PLAN_THREAD_ID", "").strip()
        env_tester = os.environ.get("MACHINA_T3_TESTER_THREAD_ID", "").strip()
        env_exec = os.environ.get("MACHINA_T3_EXEC_THREAD_ID", "").strip()
        env_review = os.environ.get("MACHINA_T3_REVIEW_THREAD_ID", "").strip()
        env_ask = os.environ.get("MACHINA_T3_ASK_THREAD_ID", "").strip()
        cfg_plan = ""
        cfg_tester = ""
        cfg_exec = ""
        cfg_review = ""
        cfg_ask = ""
        try:
            cfg = load_config(self.repo_path)
            cfg_plan = (cfg.defaults.t3_plan_thread_id or "").strip()
            cfg_tester = (cfg.defaults.t3_tester_thread_id or "").strip()
            cfg_exec = (cfg.defaults.t3_exec_thread_id or "").strip()
            cfg_review = (cfg.defaults.t3_review_thread_id or "").strip()
            cfg_ask = (cfg.defaults.t3_ask_thread_id or "").strip()
        except Exception:  # noqa: BLE001
            cfg_plan = cfg_tester = cfg_exec = cfg_review = cfg_ask = ""
        return (
            env_plan or cfg_plan,
            env_tester or cfg_tester,
            env_exec or cfg_exec,
            env_review or cfg_review,
            env_ask or cfg_ask,
        )

    def _thinking_spec_for_selected_model(self) -> tuple[str, tuple[str, ...], str]:
        if not self._t3_catalog:
            return "", (), ""
        prov: T3ProviderOption | None = None
        if self._t3_provider:
            prov = next(
                (p for p in self._t3_catalog if p.instance_id == self._t3_provider),
                None,
            )
            if prov is None:
                prov = next(
                    (p for p in self._t3_catalog if p.driver == self._t3_provider),
                    None,
                )
        elif self._t3_model:
            prov = next(
                (p for p in self._t3_catalog if any(m.slug == self._t3_model for m in p.models)),
                None,
            )
        elif self._t3_catalog:
            prov = self._t3_catalog[0]
        if prov is None:
            return "", (), ""
        target = next((m for m in prov.models if m.slug == self._t3_model), None)
        if target is None and not self._t3_model and prov.models:
            target = prov.models[0]
        if target is None or not target.thinking_option_id or not target.thinking_values:
            return "", (), ""
        return (
            target.thinking_option_id,
            target.thinking_values,
            target.thinking_default,
        )

    def _load_thinking_spec(self) -> None:
        option_id, values, default = self._thinking_spec_for_selected_model()
        self._t3_thought_option_id = option_id
        self._t3_thought_values = values
        self._t3_thought_default = default

    def _normalize_thinking_selection(self, preferred: str) -> str:
        if not self._t3_thought_values:
            return ""
        matched = _match_thinking_value(self._t3_thought_values, preferred)
        if matched:
            return matched
        default = _match_thinking_value(self._t3_thought_values, self._t3_thought_default)
        if default:
            return default
        return self._t3_thought_values[0]

    def _resolve_initial_t3_thought_level(self) -> str:
        if not self._t3_thought_values:
            return ""
        env_level = os.environ.get("MACHINA_T3_THOUGHT_LEVEL", "").strip()
        if env_level:
            matched = _match_thinking_value(self._t3_thought_values, env_level)
            if matched:
                return matched
        with contextlib.suppress(Exception):
            cfg = load_config(self.repo_path)
            cfg_level = (cfg.defaults.t3_thought_level or "").strip()
            if cfg_level:
                matched = _match_thinking_value(self._t3_thought_values, cfg_level)
                if matched:
                    return matched
        return self._normalize_thinking_selection("")

    def _thought_picker_label(self) -> str:
        if not self._t3_thought_values or not self._t3_thought_level:
            return "Think: —"
        return f"Think: {_thinking_value_label(self._t3_thought_level)}"

    def _sync_thought_widgets(self) -> None:
        with contextlib.suppress(Exception):
            self.query_one("#thought-picker-btn", Static).update(self._thought_picker_label())
        if self._t3_thought_values:
            source = _THINKING_OPTION_LABELS.get(
                self._t3_thought_option_id, self._t3_thought_option_id or "T3"
            )
            header = f"Thinking mode · {source}"
        else:
            header = "Thinking mode · none from T3"
        with contextlib.suppress(Exception):
            self.query_one("#thought-picker-header", Static).update(header)
        for idx in range(_T3_THOUGHT_SLOTS):
            with contextlib.suppress(Exception):
                opt = self.query_one(f"#thought-opt-{idx}", Static)
                if idx < len(self._t3_thought_values):
                    value = self._t3_thought_values[idx]
                    is_active = value == self._t3_thought_level
                    prefix = "✓ " if is_active else "  "
                    opt.update(f"{prefix}{_thinking_value_label(value)}")
                    opt.display = True
                    opt.set_class(is_active, "-selected")
                else:
                    opt.update("")
                    opt.display = False
                    opt.set_class(False, "-selected")

    def _thinking_dispatch_option(self, provider: str, model: str) -> tuple[str, str | None]:
        if not self._t3_catalog or not provider or not model:
            return "", None
        prov = next((p for p in self._t3_catalog if p.instance_id == provider), None)
        if prov is None:
            prov = next((p for p in self._t3_catalog if p.driver == provider), None)
        if prov is None:
            return "", None
        option = next((m for m in prov.models if m.slug == model), None)
        if option is None or not option.thinking_option_id or not option.thinking_values:
            return "", None
        value = ""
        if provider == self._t3_provider and model == self._t3_model:
            value = _match_thinking_value(option.thinking_values, self._t3_thought_level)
        if not value:
            value = _match_thinking_value(option.thinking_values, option.thinking_default)
        if not value and option.thinking_values:
            value = option.thinking_values[0]
        return option.thinking_option_id, value or None

    def _toggle_actions_menu(self) -> None:
        box = self.query_one("#actions-menu-box", Vertical)
        if not box.display:
            if self._slash_matches:
                self._hide_slash_menu()
            self.query_one("#provider-picker-box", Vertical).display = False
            self.query_one("#model-picker-box", Vertical).display = False
            self.query_one("#thought-picker-box", Vertical).display = False
            self.query_one("#threads-picker-box", Vertical).display = False
            box.display = True
        else:
            box.display = False

    def _toggle_thought_picker(self) -> None:
        box = self.query_one("#thought-picker-box", Vertical)
        if not box.display:
            if self._slash_matches:
                self._hide_slash_menu()
            self.query_one("#provider-picker-box", Vertical).display = False
            self.query_one("#model-picker-box", Vertical).display = False
            self.query_one("#threads-picker-box", Vertical).display = False
            self.query_one("#actions-menu-box", Vertical).display = False
            self._sync_thought_widgets()
            box.display = True
        else:
            box.display = False

    def _apply_t3_thought_level(self, level: str) -> None:
        matched = _match_thinking_value(self._t3_thought_values, level)
        if not matched:
            if not self._t3_thought_values:
                self._show(
                    Text("No thinking modes reported by T3 for this model.", style="#f38ba8")
                )
            else:
                choices = ", ".join(
                    _thinking_value_label(value) for value in self._t3_thought_values
                )
                self._show(
                    Text(f"Thinking mode must be one of: {choices}.", style="#f38ba8")
                )
            return
        self._t3_thought_level = matched
        self._sync_thought_widgets()
        self.query_one("#thought-picker-box", Vertical).display = False
        display = _thinking_value_label(matched)
        saved_ok = True
        try:
            try:
                cfg = load_config(self.repo_path)
            except FileNotFoundError:
                cfg = detect_repo_config(self.repo_path)
            cfg.defaults.t3_thought_level = matched
            save_config(self.repo_path, cfg)
        except Exception:  # noqa: BLE001
            saved_ok = False

        live_threads = [
            (label, tid)
            for label, tid in (
                ("Plan", self._t3_plan_thread_id),
                ("Exec", self._t3_exec_thread_id),
            )
            if tid
        ]
        if saved_ok and live_threads and self._t3_provider and self._t3_model:
            names = " & ".join(label for label, _ in live_threads)
            self._show(
                Text(
                    f"✓ Thinking mode set to {display} (saved)\n"
                    f"↻ Context handoff: applying thinking mode {display} to "
                    f"{names} thread(s) — takes effect after the current turn if busy.",
                    style="#c4b5fd",
                ),
                ttl=6.5,
            )
            with contextlib.suppress(Exception):
                self.run_worker(
                    self._configure_t3_threads_for_model(self._t3_provider, self._t3_model),
                    exclusive=False,
                )
        elif saved_ok:
            self._show(
                Text(f"✓ Thinking mode set to {display} (saved)", style="#a6e3a1"),
                ttl=4.5,
            )
        else:
            self._show(Text(f"✓ Thinking mode set to {display}", style="#a6e3a1"), ttl=4.5)
        self._update_sidebar()

    def _threads_picker_label(self) -> str:
        saved = (
            int(bool(self._t3_plan_thread_id))
            + int(bool(self._t3_tester_thread_id))
            + int(bool(self._t3_exec_thread_id))
            + int(bool(self._t3_review_thread_id))
            + int(bool(self._t3_ask_thread_id))
        )
        if saved == 0:
            return "Threads: new"
        return f"Threads {saved}/5"

    def _toggle_threads_picker(self) -> None:
        box = self.query_one("#threads-picker-box", Vertical)
        if not box.display:
            if self._slash_matches:
                self._hide_slash_menu()
            self.query_one("#model-picker-box", Vertical).display = False
            self.query_one("#thought-picker-box", Vertical).display = False
            self.query_one("#actions-menu-box", Vertical).display = False
            self._sync_thread_widgets()
            box.display = True
        else:
            box.display = False

    def _sync_thread_widgets(self) -> None:
        with contextlib.suppress(Exception):
            self.query_one("#ho-thread", Input).value = self._t3_exec_thread_id
        with contextlib.suppress(Exception):
            self.query_one("#tp-plan-input", Input).value = self._t3_plan_thread_id
        with contextlib.suppress(Exception):
            self.query_one("#tp-tester-input", Input).value = self._t3_tester_thread_id
        with contextlib.suppress(Exception):
            self.query_one("#tp-exec-input", Input).value = self._t3_exec_thread_id
        with contextlib.suppress(Exception):
            self.query_one("#tp-review-input", Input).value = self._t3_review_thread_id
        with contextlib.suppress(Exception):
            self.query_one("#tp-ask-input", Input).value = self._t3_ask_thread_id
        with contextlib.suppress(Exception):
            self.query_one("#threads-picker-btn", Static).update(self._threads_picker_label())
        with contextlib.suppress(Exception):
            self._update_agent_thread_status()

    def _persist_t3_thread(self, role: str, thread_id: str | None) -> bool:
        clean = (thread_id or "").strip() or None
        if clean and clean.lower() in ("new", "fresh", "clear", "reset"):
            clean = None
        if role == "plan":
            self._t3_plan_thread_id = clean or ""
        elif role == "tester":
            self._t3_tester_thread_id = clean or ""
        elif role == "review":
            self._t3_review_thread_id = clean or ""
        elif role == "ask":
            self._t3_ask_thread_id = clean or ""
        else:
            self._t3_exec_thread_id = clean or ""
        self._sync_thread_widgets()
        with contextlib.suppress(Exception):
            self._update_sidebar()
        try:
            try:
                cfg = load_config(self.repo_path)
            except FileNotFoundError:
                cfg = detect_repo_config(self.repo_path)
            if role == "plan":
                cfg.defaults.t3_plan_thread_id = clean
            elif role == "tester":
                cfg.defaults.t3_tester_thread_id = clean
            elif role == "review":
                cfg.defaults.t3_review_thread_id = clean
            elif role == "ask":
                cfg.defaults.t3_ask_thread_id = clean
            else:
                cfg.defaults.t3_exec_thread_id = clean
            save_config(self.repo_path, cfg)
            return True
        except Exception:  # noqa: BLE001
            return False

    def _apply_t3_thread(self, role: str, thread_id: str | None) -> None:
        clean = (thread_id or "").strip() or None
        if clean and clean.lower() in ("new", "fresh", "clear", "reset"):
            clean = None
        saved = self._persist_t3_thread(role, clean)
        label = {
            "plan": "Planning",
            "tester": "Tester",
            "exec": "Execution",
            "review": "Beyonder",
            "ask": "Ask",
        }.get(role, "Execution")
        if clean:
            suffix = " (saved)" if saved else ""
            self._show(
                Text(f"✓ {label} thread set to {clean}{suffix}", style="#a6e3a1")
            )
        else:
            self._show(
                Text(
                    f"✓ {label} thread cleared — next ask starts a fresh thread."
                    if role == "ask"
                    else f"✓ {label} thread cleared — next run starts a fresh thread.",
                    style="#a6e3a1",
                )
            )

    def _format_threads_status(self) -> Text:
        txt = Text()
        txt.append("Reusable T3 Code threads\n", style="bold #c4b5fd")
        txt.append("  plan : ", style="#71717a")
        txt.append(
            self._t3_plan_thread_id or "(none — next plan starts fresh)",
            style="#f4f4f5" if self._t3_plan_thread_id else "#71717a",
        )
        txt.append("\n  exec : ", style="#71717a")
        txt.append(
            self._t3_exec_thread_id or "(none — next run starts fresh)",
            style="#f4f4f5" if self._t3_exec_thread_id else "#71717a",
        )
        txt.append("\n  ask  : ", style="#71717a")
        txt.append(
            self._t3_ask_thread_id or "(none — next ask starts fresh)",
            style="#f4f4f5" if self._t3_ask_thread_id else "#71717a",
        )
        txt.append(
            "\n\nUsage: /threads plan <id|new|clear>  |  /threads exec <id|new|clear>  |  /threads ask <id|new|clear>  |  /threads clear",
            style="#71717a",
        )
        return txt

    def _selected_provider_option(self) -> T3ProviderOption | None:
        if not self._t3_catalog:
            return None
        for prov in self._t3_catalog:
            if prov.instance_id == self._t3_provider:
                return prov
        if self._t3_provider:
            for prov in self._t3_catalog:
                if prov.driver == self._t3_provider:
                    return prov
        return self._t3_catalog[0]

    def _provider_picker_label(self) -> Text:
        txt = Text()
        if self._t3_provider:
            prov = next(
                (p for p in self._t3_catalog if p.instance_id == self._t3_provider),
                None,
            )
            label = prov.display_name if prov is not None else self._t3_provider
            txt.append("Provider: ", style="#a1a1aa")
            txt.append(label)
            return txt
        txt.append("Provider: pick…")
        return txt

    def _model_picker_label(self) -> Text:
        txt = Text()
        if self._t3_model:
            glyph, color = _model_brand_icon(self._t3_model, self._t3_provider)
            txt.append(f"{glyph} ", style=f"bold {color}")
            txt.append(f"Model: {self._t3_model}")
            return txt
        txt.append("Model: pick…")
        return txt

    def _sync_model_widgets(self) -> None:
        with contextlib.suppress(Exception):
            self.query_one("#ho-provider", Input).value = self._t3_provider
            self.query_one("#ho-model", Input).value = self._t3_model
            self.query_one("#provider-picker-btn", Static).update(self._provider_picker_label())
            self.query_one("#model-picker-btn", Static).update(self._model_picker_label())

            for idx in range(_T3_PROVIDER_SLOTS):
                opt = self.query_one(f"#provider-opt-{idx}", Static)
                if idx < len(self._t3_catalog):
                    prov = self._t3_catalog[idx]
                    is_active = (
                        self._t3_provider == prov.instance_id
                        or self._t3_provider == prov.driver
                    )
                    line = Text()
                    line.append("✓ " if is_active else "  ", style="#a6e3a1" if is_active else "#71717a")
                    line.append(prov.display_name, style="#f4f4f5" if is_active else "#e4e4e7")
                    line.append(f" · {prov.instance_id}", style="#71717a")
                    line.append(f"  ({len(prov.models)})", style="#52525b")
                    opt.update(line)
                    opt.display = True
                    opt.set_class(is_active, "-selected")
                else:
                    opt.update("")
                    opt.display = False
                    opt.set_class(False, "-selected")

            active_prov = self._selected_provider_option()
            if active_prov is not None and not self._t3_provider:
                self._visible_model_options = [
                    (active_prov, model) for model in active_prov.models
                ]
                header_txt = (
                    f"Models · {active_prov.display_name} ({active_prov.instance_id})"
                )
            else:
                self._visible_model_options = (
                    [(active_prov, model) for model in active_prov.models]
                    if active_prov is not None
                    else []
                )
                header_txt = (
                    f"Models · {active_prov.display_name} ({active_prov.instance_id})"
                    if active_prov is not None
                    else "Select model"
                )
            self.query_one("#model-picker-header", Static).update(header_txt)

            for idx in range(_T3_MODEL_SLOTS):
                opt = self.query_one(f"#model-opt-{idx}", Static)
                if idx < len(self._visible_model_options):
                    prov, model = self._visible_model_options[idx]
                    is_active = (
                        self._t3_provider in (prov.instance_id, prov.driver)
                        and self._t3_model == model.slug
                    )
                    glyph, color = _model_brand_icon(model.slug, prov.driver or prov.instance_id)
                    line = Text()
                    line.append("✓ " if is_active else "  ", style="#a6e3a1" if is_active else "#71717a")
                    line.append(f"{glyph} ", style=f"bold {color}")
                    if model.label != model.slug:
                        line.append(model.label, style="#f4f4f5" if is_active else "#e4e4e7")
                        line.append(f" · {model.slug}", style="#71717a")
                    else:
                        line.append(model.slug, style="#f4f4f5" if is_active else "#e4e4e7")
                    opt.update(line)
                    opt.display = True
                    opt.set_class(is_active, "-selected")
                else:
                    opt.update("")
                    opt.display = False
                    opt.set_class(False, "-selected")

    def _toggle_provider_picker(self) -> None:
        box = self.query_one("#provider-picker-box", Vertical)
        if not box.display:
            if self._slash_matches:
                self._hide_slash_menu()
            self.query_one("#model-picker-box", Vertical).display = False
            self.query_one("#thought-picker-box", Vertical).display = False
            self.query_one("#threads-picker-box", Vertical).display = False
            self.query_one("#actions-menu-box", Vertical).display = False
            self._sync_model_widgets()
            box.display = True
        else:
            box.display = False

    def _toggle_model_picker(self) -> None:
        box = self.query_one("#model-picker-box", Vertical)
        if not box.display:
            if self._slash_matches:
                self._hide_slash_menu()
            self.query_one("#provider-picker-box", Vertical).display = False
            self.query_one("#thought-picker-box", Vertical).display = False
            self.query_one("#threads-picker-box", Vertical).display = False
            self.query_one("#actions-menu-box", Vertical).display = False
            self._sync_model_widgets()
            box.display = True
        else:
            box.display = False

    def _apply_t3_provider(self, instance_id: str) -> None:
        clean = (instance_id or "").strip()
        prov = next((p for p in self._t3_catalog if p.instance_id == clean), None)
        if prov is None:
            self._apply_t3_model(clean, self._t3_model)
            self.query_one("#provider-picker-box", Vertical).display = False
            return
        chosen = self._t3_model
        if not chosen or all(model.slug != chosen for model in prov.models):
            chosen = prov.models[0].slug if prov.models else ""
        self._apply_t3_model(prov.instance_id, chosen)

    def _apply_t3_model(self, provider: str | None, model: str | None) -> None:
        clean_prov = (provider or "").strip()
        clean_model = (model or "").strip()
        self._t3_provider = clean_prov
        self._t3_model = clean_model
        self._load_thinking_spec()
        self._t3_thought_level = self._normalize_thinking_selection(self._t3_thought_level)
        self._sync_model_widgets()
        self._sync_thought_widgets()
        self.query_one("#provider-picker-box", Vertical).display = False
        self.query_one("#model-picker-box", Vertical).display = False

        if clean_prov and clean_model:
            saved_ok = True
            try:
                try:
                    cfg = load_config(self.repo_path)
                except FileNotFoundError:
                    cfg = detect_repo_config(self.repo_path)
                cfg.defaults.t3_provider = clean_prov
                cfg.defaults.t3_model = clean_model
                cfg.defaults.t3_thought_level = self._t3_thought_level or None
                save_config(self.repo_path, cfg)
            except Exception as exc:  # noqa: BLE001
                saved_ok = False
                self._show(
                    Text(
                        f"Model set to {clean_prov} / {clean_model} (save failed: {exc})",
                        style="#f9e2af",
                    )
                )
            think_note = (
                f" · thinking {_thinking_value_label(self._t3_thought_level)}"
                if self._t3_thought_level
                else ""
            )
            thread_ids = [
                ("Plan", self._t3_plan_thread_id),
                ("Exec", self._t3_exec_thread_id),
            ]
            live_threads = [(lbl, tid) for lbl, tid in thread_ids if tid]
            if saved_ok and live_threads:
                names = " & ".join(lbl for lbl, _ in live_threads)
                self._show(
                    Text(
                        f"✓ Model set to {clean_prov} / {clean_model} (saved)\n"
                        f"↻ Context handoff: switching {names} thread(s) to "
                        f"{clean_prov} / {clean_model}{think_note} — "
                        "takes effect after the current turn if busy.",
                        style="#c4b5fd",
                    ),
                    ttl=6.5,
                )
                with contextlib.suppress(Exception):
                    self.run_worker(
                        self._configure_t3_threads_for_model(clean_prov, clean_model),
                        exclusive=False,
                    )
            elif saved_ok:
                self._show(
                    Text(
                        f"✓ Model set to {clean_prov} / {clean_model}{think_note} (saved)",
                        style="#a6e3a1",
                    )
                )
        else:
            try:
                cfg = load_config(self.repo_path)
                cfg.defaults.t3_provider = None
                cfg.defaults.t3_model = None
                cfg.defaults.t3_thought_level = None
                save_config(self.repo_path, cfg)
            except FileNotFoundError:
                pass
            except Exception as exc:  # noqa: BLE001
                self._show(Text(f"Cleared model (save failed: {exc})", style="#f9e2af"))
                self._update_sidebar()
                return
            self._show(Text("✓ Cleared saved T3 Code model.", style="#a6e3a1"))

        self._update_sidebar()

    async def _configure_t3_threads_for_model(self, provider: str, model: str) -> None:
        """Apply the selected provider/model/thinking mode to existing Plan & Exec T3 threads."""
        t3_bin = shutil.which("t3")
        threads = [
            ("Plan", self._t3_plan_thread_id),
            ("Exec", self._t3_exec_thread_id),
        ]
        live_threads = [(lbl, tid) for lbl, tid in threads if tid]
        if not live_threads:
            return
        if not t3_bin:
            self._show(
                Text(
                    "Model saved, but `t3` CLI is not on PATH — existing threads were not updated.",
                    style="#f9e2af",
                ),
                ttl=6.0,
            )
            return

        option_id = (self._t3_thought_option_id or "").strip()
        option_value = _match_thinking_value(
            self._t3_thought_values, self._t3_thought_level or ""
        )
        if not option_id or not option_value:
            option_id = ""
            option_value = ""

        def _configure() -> list[tuple[str, bool, str]]:
            results: list[tuple[str, bool, str]] = []
            for label, tid in live_threads:
                cmd = [
                    t3_bin,
                    "thread",
                    "configure",
                    tid,
                    "--provider",
                    provider,
                    "--model",
                    model,
                ]
                if option_id and option_value:
                    cmd.extend(["--option", f"{option_id}={option_value}"])
                cmd.append("--json")
                try:
                    proc = subprocess.run(
                        cmd,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        check=False,
                        timeout=15,
                    )
                    detail = (proc.stderr or proc.stdout or "").strip()
                    if proc.returncode != 0 and any(
                        tok in detail.lower()
                        for tok in ("unknown option", "rejected options")
                    ) and "--option" in cmd:
                        idx = cmd.index("--option")
                        retry_cmd = [*cmd[:idx], *cmd[idx + 2 :]]
                        proc = subprocess.run(
                            retry_cmd,
                            stdin=subprocess.DEVNULL,
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            check=False,
                            timeout=15,
                        )
                        detail = (proc.stderr or proc.stdout or "").strip()
                    results.append((label, proc.returncode == 0, detail[:160]))
                except (OSError, subprocess.SubprocessError) as exc:
                    results.append((label, False, str(exc)[:160]))
            return results

        results = await asyncio.to_thread(_configure)
        ok_labels = [label for label, ok, _ in results if ok]
        failed = [(label, detail) for label, ok, detail in results if not ok]
        if ok_labels:
            joined = " & ".join(ok_labels)
            self._show(
                Text(
                    f"✓ Context handoff ready — {joined} thread(s) now use "
                    f"{provider} / {model} (current turn finishes on the old model).",
                    style="#a6e3a1",
                ),
                ttl=6.5,
            )
        if failed and not ok_labels:
            label, detail = failed[0]
            self._show(
                Text(
                    f"Could not switch {label} thread to {provider} / {model}: {detail or 'unknown error'}",
                    style="#f9e2af",
                ),
                ttl=6.5,
            )

    def _update_responsive_logo(self, total_width: int | None = None) -> None:
        sidebar = self.query_one("#sidebar")
        sidebar_width = 28 if sidebar.display else 0
        width = total_width if total_width is not None else self.size.width
        main_width = max(1, width - sidebar_width - 7)
        self.query_one("#logo", Static).update(_render_logo(main_width))
        with contextlib.suppress(Exception):
            self.query_one("#tab-row").set_class(main_width < 84, "-narrow")

    def on_resize(self, event: events.Resize) -> None:
        if not self.is_mounted:
            return
        self._reassert_t3_terminal_mouse_mode()
        self._update_responsive_logo(total_width=event.size.width)
        self._update_sidebar()
        self._resize_live_video_preview(
            total_width=event.size.width,
            total_height=event.size.height,
        )
        if self._active_run() is not None:
            self._render_live_board(force=True)

    def _sync_prompt_preview(self) -> None:
        """Auto-resize the self-expanding `#prompt-input` box (1 -> 6 lines)."""
        with contextlib.suppress(Exception):
            prompt = self.query_one("#prompt-input", _PromptInput)
            prompt._sync_height()

    def _focus_prompt(self) -> None:
        prompt = self.query_one("#prompt-input", _PromptInput)
        self.screen.set_focus(prompt, scroll_visible=False)
        with contextlib.suppress(Exception):
            prompt._pause_blink(visible=True)

    def _is_recording_active(self, run: RunRecord | None) -> bool:
        if run is None or self._is_completed_run(run):
            return False
        ind = self._activity_indicator(run)
        return bool(ind is not None and ind[1] == "#fbbf24")

    def _preview_board_width(
        self,
        total_width: int | None = None,
        total_height: int | None = None,
    ) -> int:
        with contextlib.suppress(Exception):
            stream = self.query_one("#stream")
            board = self.query_one("#live-board")
            if total_width is not None:
                sidebar = self.query_one("#sidebar")
                sb_w = (sidebar.size.width or 29) if sidebar.display else 0
                chrome = sb_w + 9 if sidebar.display else 9
                est_stream_w = max(24, int(total_width) - chrome)
                est_rows = compute_preview_box_size(est_stream_w - 6)[1]
                eff_h = total_height if total_height is not None else self.size.height
                will_scroll = (est_rows + 18) > max(1, int(eff_h) - 8)
                vbar = 2 if will_scroll else 0
                return max(24, est_stream_w - vbar - 4)
            if board.size.width > 0:
                if stream.show_vertical_scrollbar:
                    # Handle race where flag flipped True before board width shrank.
                    effective_w = min(board.size.width, max(24, stream.size.width - 2))
                    return max(24, effective_w - 4)
                return max(24, board.size.width - 4)
        return max(24, (total_width or self.size.width) - 42)

    def _should_show_live_preview(self, active: RunRecord | None) -> bool:
        return bool(
            active is not None
            and self.active_tab == "overview"
            and not self._new_run_page
            and not self._ask_session_active
            and self._is_recording_active(active)
            and self._live_preview_frame is not None
            and not self._live_preview_error
        )

    def _resize_live_video_preview(
        self,
        *,
        total_width: int | None = None,
        total_height: int | None = None,
    ) -> None:
        if self._live_preview_frame is None or self.active_tab != "overview":
            return
        cols, rows = compute_preview_box_size(
            self._preview_board_width(total_width, total_height)
        )
        if (cols, rows) == self._live_preview_size:
            return
        self._live_preview_size = (cols, rows)
        with contextlib.suppress(Exception):
            self.query_one("#live-video-preview", _SixelLivePreview).set_box_size(cols, rows)

    def _clear_live_video_preview(self) -> bool:
        had_state = any(
            (
                self._live_preview_mtime_ns is not None,
                self._live_preview_frame is not None,
                self._live_preview_cap is not None,
                self._live_preview_error is not None,
                self._live_preview_size is not None,
                self._live_preview_run_id is not None,
            )
        )
        self._live_preview_mtime_ns = None
        self._live_preview_frame = None
        self._live_preview_cap = None
        self._live_preview_error = None
        self._live_preview_size = None
        self._live_preview_run_id = None
        with contextlib.suppress(Exception):
            preview = self.query_one("#live-video-preview", _SixelLivePreview)
            if preview.clear_frame():
                had_state = True
            preview.display = False
        with contextlib.suppress(Exception):
            tail = self.query_one("#live-board-tail", Static)
            if tail.display:
                had_state = True
            tail.update("")
            tail.display = False
        return had_state

    def _hide_preview_widgets_keep_error(self, error_msg: str) -> bool:
        changed = self._live_preview_error != error_msg
        self._live_preview_error = error_msg
        self._live_preview_frame = None
        self._live_preview_mtime_ns = None
        self._live_preview_size = None
        with contextlib.suppress(Exception):
            preview = self.query_one("#live-video-preview", _SixelLivePreview)
            if preview.clear_frame():
                changed = True
            preview.display = False
        with contextlib.suppress(Exception):
            tail = self.query_one("#live-board-tail", Static)
            if tail.display:
                changed = True
            tail.update("")
            tail.display = False
        return changed

    async def _sync_live_video_preview(self, active: RunRecord | None) -> None:
        if (
            active is None
            or self.active_tab != "overview"
            or self._new_run_page
            or self._ask_session_active
            or not self._is_recording_active(active)
        ):
            if self._clear_live_video_preview():
                self._render_live_board(force=True)
            return

        if self._live_preview_run_id != active.id:
            self._clear_live_video_preview()
            self._live_preview_run_id = active.id

        if self._live_preview_cap is None:
            checker = self._injected_sixel_capability_checker or detect_sixel_support
            self._live_preview_cap = checker()

        if not self._live_preview_cap.supported:
            if self._hide_preview_widgets_keep_error(self._live_preview_cap.reason):
                self._render_live_board(force=True)
            return

        preview_path = (
            demos_dir(Path(active.repo_path or self.repo_path), active.id)
            / LIVE_PREVIEW_FILENAME
        )
        frame = await asyncio.to_thread(
            load_live_preview_frame,
            preview_path,
            last_mtime_ns=self._live_preview_mtime_ns,
        )
        if frame is None or not self.is_mounted or self.active_tab != "overview":
            return

        cols, rows = compute_preview_box_size(self._preview_board_width())
        preview = self.query_one("#live-video-preview", _SixelLivePreview)
        if (cols, rows) != self._live_preview_size:
            self._live_preview_size = (cols, rows)
            preview.set_box_size(cols, rows)
        preview.set_frame(frame)
        if preview.render_error:
            if self._hide_preview_widgets_keep_error(preview.render_error):
                self._render_live_board(force=True)
            return

        first_frame = self._live_preview_frame is None or not preview.display
        self._live_preview_mtime_ns = frame.mtime_ns
        self._live_preview_frame = frame
        self._live_preview_error = None
        preview.display = True
        if first_frame:
            self._render_live_board(force=True)
            # Re-measure after layout settles in case a vertical scrollbar appears,
            # and scroll the full 16:9 Sixel preview box into view so it isn't clipped.
            def _after_first_frame() -> None:
                self._resize_live_video_preview()
                with contextlib.suppress(Exception):
                    self.query_one("#live-video-preview", _SixelLivePreview).scroll_visible(
                        animate=False
                    )

            self.call_after_refresh(_after_first_frame)

    async def _poll_live(self) -> None:
        if self._setup_gate_active or not self.is_mounted:
            return
        await self._refresh_state()
        await self._sync_live_video_preview(self._active_run())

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
            self._ask_session_active
            and not self._new_run_page
            and self._is_ask_turn_active()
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
            pr_tab.update(
                self._shimmer_text("PR", self._shimmer_frame, dots=False, palette=palette)
            )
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

    def _click_hits_prompt(self, event: events.MouseEvent) -> bool:
        """Check whether absolute screen coordinates fall anywhere inside `#prompt-box`."""
        prompt_box = self.query_one("#prompt-box")
        return prompt_box.region.contains(int(event.screen_x), int(event.screen_y))

    def _click_hits_tab(self, event: events.MouseEvent) -> str | None:
        tab_bar = self.query_one("#tab-bar")
        if not tab_bar.display or not tab_bar.region.contains(int(event.screen_x), int(event.screen_y)):
            return None
        if self._ask_session_active and not self._new_run_page:
            conv_tab = self.query_one("#tab-conversation")
            if conv_tab.display and conv_tab.region.contains(int(event.screen_x), int(event.screen_y)):
                return "conversation"
            return None
        for name in self._TAB_ORDER:
            tab = self.query_one(f"#tab-{name}")
            if tab.display and tab.region.contains(int(event.screen_x), int(event.screen_y)):
                return name
        return None

    def _click_hits_sidebar_run(self, event: events.MouseEvent) -> str | None:
        sidebar_content = self.query_one("#sidebar-content", Static)
        if not sidebar_content.display:
            return None
        sidebar = self.query_one("#sidebar")
        if not sidebar.display:
            return None
        if not sidebar_content.region.contains(int(event.screen_x), int(event.screen_y)):
            return None
        line_idx = int(event.screen_y) - sidebar_content.region.y
        for start_line, end_line, run_id in self._sidebar_run_lines:
            if start_line <= line_idx <= end_line:
                return run_id
        return None

    def _click_hits_sidebar_delete(self, event: events.MouseEvent) -> str | None:
        sidebar_content = self.query_one("#sidebar-content", Static)
        if not sidebar_content.display:
            return None
        sidebar = self.query_one("#sidebar")
        if not sidebar.display:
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
                Text(
                    "⚡ Fast Mode ON — planning disabled, 1 anti-slop pass.",
                    style="#fbbf24",
                ),
                ttl=5.0,
            )
        else:
            self._show(
                Text("Fast Mode OFF — full Machina planning, DoR & DoD gates enabled.", style="#a1a1aa"),
                ttl=5.0,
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

    def _set_guided_profile(self, profile: RunProfile | None) -> None:
        self._selected_profile = profile
        if profile is not None:
            self._ask_mode = False
            with contextlib.suppress(Exception):
                self.query_one("#prof-ask", Static).set_class(False, "-selected")
        prompt = self.query_one("#prompt-input", _PromptInput)
        hint = self.query_one("#guided-hint", Static)
        for prof in (RunProfile.FEATURE, RunProfile.BUGFIX, RunProfile.OPTIMIZE):
            chip = self.query_one(f"#prof-{prof.value}", Static)
            chip.set_class(prof == profile, "-selected")
        if profile is None:
            hint.update("⚡ skips DoR/DoD" if self._fast_mode else "")
            prompt.placeholder = (
                "⚡ Pick Feature / Bugfix / Optimize for a fast burst..."
                if self._fast_mode
                else "Pick Feature / Bugfix / Optimize / Ask, or type / for commands"
            )
        else:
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
        matches = [
            item for item in self._SLASH_COMMANDS if item[0].startswith(needle)
        ]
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

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "prompt-input":
            self._slash_idx = 0
            self._update_slash_menu(event.value)
            self._sync_prompt_preview()

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        if event.text_area.id == "prompt-input":
            self._slash_idx = 0
            self._update_slash_menu(event.text_area.text)
            self._sync_prompt_preview()

    def _click_hits_handoff_input(self, event: events.MouseEvent) -> Input | None:
        box = self.query_one("#handoff-box", Vertical)
        if box.display:
            for iid in ("#ho-provider", "#ho-model", "#ho-thread"):
                inp = self.query_one(iid, Input)
                if inp.region.contains(int(event.screen_x), int(event.screen_y)):
                    return inp
        tbox = self.query_one("#threads-picker-box", Vertical)
        if tbox.display:
            for iid in (
                "#tp-plan-input",
                "#tp-exec-input",
                "#tp-tester-input",
                "#tp-review-input",
                "#tp-ask-input",
            ):
                inp = self.query_one(iid, Input)
                if inp.region.contains(int(event.screen_x), int(event.screen_y)):
                    return inp
        return None

    def _click_hits_sidebar_header(self, event: events.MouseEvent) -> str | None:
        sidebar_content = self.query_one("#sidebar-content", Static)
        sidebar = self.query_one("#sidebar")
        if not sidebar_content.display or not sidebar.display:
            return None
        if not sidebar_content.region.contains(int(event.screen_x), int(event.screen_y)):
            return None
        line_idx = int(event.screen_y) - sidebar_content.region.y
        if self._sidebar_ongoing_header_line is not None and line_idx == self._sidebar_ongoing_header_line:
            return "ongoing"
        if self._sidebar_completed_header_line is not None and line_idx == self._sidebar_completed_header_line:
            return "completed"
        return None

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

    async def on_mouse_down(self, event: events.MouseDown) -> None:
        """Focus the input when clicking `#prompt-box`, handle tabs, resizer & sidebar runs."""
        if self._handle_resizer_mouse_down(event):
            return
        tab_name = self._click_hits_tab(event)
        if tab_name is not None:
            self.action_set_tab(tab_name)
            return
        ho_inp = self._click_hits_handoff_input(event)
        if ho_inp is not None:
            self.screen.set_focus(ho_inp, scroll_visible=False)
            return
        if await self._handle_sidebar_click(event):
            return
        if self._click_hits_prompt(event):
            self._focus_prompt()
        else:
            self.screen.set_focus(None)

    def on_mouse_up(self, event: events.MouseUp) -> None:
        """Finish sidebar drag-resize or keep focus active after releasing a click inside `#prompt-box`."""
        if self._resizing_sidebar:
            self._resizing_sidebar = False
            with contextlib.suppress(Exception):
                resizer = self.query_one("#sidebar-resizer", Static)
                resizer.set_class(False, "-dragging")
                resizer.set_class(False, "-hover")
                resizer.update("")
                self.capture_mouse(None)
            event.stop()
            return
        if self._click_hits_prompt(event):
            self._focus_prompt()

    async def _run_contextual_action(self, widget_id: str) -> bool:
        if widget_id == "act-stop-run" and self._ask_session_active and not self._new_run_page:
            await self._stop_ask_turn()
            return True

        active = self._active_run()
        if active is None:
            return False
        if widget_id == "act-approve":
            if active.id in self._plan_decision_in_flight:
                return True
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
            with contextlib.suppress(Exception):
                btn_approve = self.query_one("#act-approve", Static)
                btn_reject = self.query_one("#act-reject", Static)
                btn_approve.set_class(True, "-disabled")
                btn_reject.set_class(True, "-disabled")
                btn_approve.display = False
                btn_reject.display = False
                self.query_one("#action-label", Static).update("Starting sprint:")
            try:
                await self._confirm_plan_via_langgraph(active)
            finally:
                self._plan_decision_in_flight.discard(active.id)
            return True
        if widget_id == "act-reject":
            if active.id in self._plan_decision_in_flight:
                return True
            has_feedback = False
            with contextlib.suppress(Exception):
                prompt = self.query_one("#prompt-input", _PromptInput)
                expanded = prompt.expand_pasted(prompt.value)
                has_feedback = bool(expanded.strip())
            if has_feedback:
                self._plan_decision_in_flight.add(active.id)
                with contextlib.suppress(Exception):
                    btn_approve = self.query_one("#act-approve", Static)
                    btn_reject = self.query_one("#act-reject", Static)
                    btn_approve.set_class(True, "-disabled")
                    btn_reject.set_class(True, "-disabled")
                    btn_approve.display = False
                    btn_reject.display = False
                    self.query_one("#action-label", Static).update("Revising plan:")
            try:
                await self._reject_plan_via_langgraph(active)
            finally:
                self._plan_decision_in_flight.discard(active.id)
            return True
        if widget_id == "act-stop-run":
            await self._stop_turn_only(active)
            return True
        if widget_id == "act-open-pr":
            await self._open_pr_in_browser(active)
            return True
        if widget_id == "act-mark-done":
            await self._complete_fast_run(active)
            return True
        if widget_id == "act-create-pr":
            await self._create_pr_for_run(active)
            return True
        if widget_id == "act-merge-pr":
            await self._merge_pr_for_run(active)
            return True
        if widget_id == "act-stop-clear":
            await self._stop_and_clear_run(active)
            return True
        if widget_id in ("act-grant-retries", "act-manual-fix", "act-abort"):
            _, task_id = self._action_context
            if not task_id:
                return False
            action_map = {
                "act-grant-retries": "grant_retries",
                "act-manual-fix": "manual_fix",
                "act-abort": "abort",
            }
            await self._resume_escalation_via_langgraph(
                active, task_id, action=action_map[widget_id]
            )
            return True
        return False

    _THREAD_ROLES: ClassVar[tuple[str, ...]] = ("plan", "tester", "exec", "review", "ask")

    @staticmethod
    def _parse_indexed_widget_id(wid: str, prefix: str) -> int | None:
        if not wid.startswith(prefix):
            return None
        try:
            return int(wid.removeprefix(prefix))
        except ValueError:
            return None

    async def _handle_attachment_chip_click(self, wid: str) -> bool:
        idx = self._parse_indexed_widget_id(wid, "att-chip-")
        if idx is None:
            return False
        if 0 <= idx < len(self._attached_images):
            removed = self._attached_images[idx]
            self._attached_images = remove_attachment(self._attached_images, str(idx + 1))
            await self._refresh_attachments_bar()
            self._show(Text(f"Detached {removed.name}", style="#a1a1aa"))
        self._focus_prompt()
        return True

    async def _handle_slash_opt_click(self, wid: str) -> bool:
        idx = self._parse_indexed_widget_id(wid, "slash-opt-")
        if idx is None:
            return False
        if 0 <= idx < len(self._slash_matches):
            cmd, _, needs_args = self._slash_matches[idx]
            prompt = self.query_one("#prompt-input", _PromptInput)
            self._hide_slash_menu()
            if needs_args:
                prompt.value = f"{cmd} "
                prompt.cursor_position = len(prompt.value)
            else:
                prompt.value = ""
                await self._handle_slash_command(cmd)
            self._focus_prompt()
        return True

    async def _handle_actions_menu_click(self, wid: str) -> bool:
        handlers: dict[str, Callable[[], Any]] = {
            "menu-act-refresh": lambda: self._refresh_state(force=True),
            "menu-act-sidebar": self.action_toggle_sidebar,
            "menu-act-clear": self.action_clear_log,
            "menu-act-status": lambda: self._handle_slash_command("/status"),
            "menu-act-doctor": lambda: self._handle_slash_command("/doctor"),
            "menu-act-threads": self._toggle_threads_picker,
            "menu-act-help": lambda: self._handle_slash_command("/help"),
        }
        handler = handlers.get(wid)
        if handler is None:
            return False
        self.query_one("#actions-menu-box", Vertical).display = False
        result = handler()
        if inspect.isawaitable(result):
            await result
        return True

    def _handle_threads_picker_click(self, wid: str) -> bool:
        if wid == "tp-clear-both":
            for role in self._THREAD_ROLES:
                self._persist_t3_thread(role, None)
            self._show(
                Text("✓ Cleared all 5 saved threads — next runs start fresh.", style="#a6e3a1")
            )
            return True
        if wid == "tp-close":
            self.query_one("#threads-picker-box", Vertical).display = False
            return True
        for role in self._THREAD_ROLES:
            if wid == f"tp-{role}-save":
                val = self.query_one(f"#tp-{role}-input", Input).value.strip()
                self._apply_t3_thread(role, val or None)
                return True
            if wid == f"tp-{role}-new":
                self._apply_t3_thread(role, None)
                return True
            if wid == f"tp-{role}-input":
                return True
        return False

    def _handle_picker_option_click(self, wid: str) -> bool:
        if (idx := self._parse_indexed_widget_id(wid, "thought-opt-")) is not None:
            if 0 <= idx < len(self._t3_thought_values):
                self._apply_t3_thought_level(self._t3_thought_values[idx])
            return True
        if (idx := self._parse_indexed_widget_id(wid, "provider-opt-")) is not None:
            if 0 <= idx < len(self._t3_catalog):
                self._apply_t3_provider(self._t3_catalog[idx].instance_id)
            return True
        if (idx := self._parse_indexed_widget_id(wid, "model-opt-")) is not None:
            if 0 <= idx < len(self._visible_model_options):
                prov, model = self._visible_model_options[idx]
                self._apply_t3_model(prov.instance_id, model.slug)
            return True
        return False

    def _handle_guided_chip_click(self, wid: str) -> bool:
        if wid == "fast-mode-btn":
            self._toggle_fast_mode()
            self._focus_prompt()
            return True
        if not wid.startswith("prof-"):
            return False
        if wid == "prof-ask":
            self._set_ask_mode(True)
            return True
        try:
            self._set_guided_profile(RunProfile(wid.removeprefix("prof-")))
        except ValueError:
            pass
        return True

    async def _handle_simple_button_click(self, wid: str) -> bool:
        if wid == "prompt-send":
            await self.query_one("#prompt-input", _PromptInput).action_submit()
            self._focus_prompt()
            return True
        if wid == "top-refresh-btn":
            await self._refresh_state(force=True)
            return True
        sync_buttons: dict[str, Callable[[], Any]] = {
            "sb-new-run-btn": self._open_new_run_page,
            "top-sidebar-btn": self.action_toggle_sidebar,
            "sb-hide-btn": self.action_toggle_sidebar,
            "top-menu-btn": self._toggle_actions_menu,
            "actions-menu-btn": self._toggle_actions_menu,
            "provider-picker-btn": self._toggle_provider_picker,
            "model-picker-btn": self._toggle_model_picker,
            "thought-picker-btn": self._toggle_thought_picker,
            "demo-video-btn": self._toggle_demo_video,
            "threads-picker-btn": self._toggle_threads_picker,
        }
        handler = sync_buttons.get(wid)
        if handler is None:
            return False
        handler()
        return True

    async def on_click(self, event: events.Click) -> None:
        """Handle `#prompt-send`, slash menu clicks, contextual buttons, and focus."""
        wid = event.widget.id if event.widget is not None else None
        if wid is None:
            if self._click_hits_prompt(event):
                self._focus_prompt()
            return
        if (
            await self._handle_simple_button_click(wid)
            or await self._handle_attachment_chip_click(wid)
            or await self._handle_slash_opt_click(wid)
            or await self._handle_actions_menu_click(wid)
        ):
            return
        if (
            self._handle_threads_picker_click(wid)
            or self._handle_picker_option_click(wid)
            or self._handle_guided_chip_click(wid)
        ):
            return
        if wid.startswith("ho-"):
            if wid not in ("ho-provider", "ho-model", "ho-thread"):
                await self._handle_handoff_action(wid)
            return
        if wid.startswith("act-"):
            await self._run_contextual_action(wid)
            return
        if self._click_hits_prompt(event):
            self._focus_prompt()

    def _handle_slash_menu_key(self, key: str) -> bool:
        if key == "down":
            self._slash_idx = (self._slash_idx + 1) % len(self._slash_matches)
            self._render_slash_menu()
            return True
        if key == "up":
            self._slash_idx = (self._slash_idx - 1) % len(self._slash_matches)
            self._render_slash_menu()
            return True
        if key == "escape":
            self._hide_slash_menu()
            return True
        return False

    def _dismiss_active_overlay(self) -> bool:
        for picker_id in (
            "#provider-picker-box",
            "#model-picker-box",
            "#thought-picker-box",
            "#threads-picker-box",
            "#actions-menu-box",
        ):
            with contextlib.suppress(Exception):
                picker = self.query_one(picker_id, Vertical)
                if picker.display:
                    picker.display = False
                    return True
        if self._pending_handoff is not None:
            self._hide_handoff()
            return True
        if self._ask_mode:
            self._set_ask_mode(False)
            return True
        if self._selected_profile is not None:
            self._set_guided_profile(None)
            return True
        return False

    async def on_event(self, event: events.Event) -> None:
        """Handle slash-menu navigation, Esc cancel, and auto-focus `#prompt-input`."""
        if not self.is_mounted:
            await super().on_event(event)
            return
        if self._setup_gate_active:
            if isinstance(event, events.Key) and event.key not in ("ctrl+c", "ctrl+q"):
                event.stop()
                event.prevent_default()
                return
            await super().on_event(event)
            return
        if not isinstance(event, events.Key) or event.is_forwarded:
            await super().on_event(event)
            return
        handled = (
            self._handle_slash_menu_key(event.key)
            if self._slash_matches
            else event.key == "escape" and self._dismiss_active_overlay()
        )
        if handled:
            event.stop()
            event.prevent_default()
            return
        if self.focused is None and event.is_printable and event.character:
            self._focus_prompt()
        await super().on_event(event)

    def _active_run(self) -> RunRecord | None:
        if self._new_run_page:
            return None
        if not self.runs:
            return None
        if self.active_run_id is not None:
            for r in self.runs:
                if r.id == self.active_run_id:
                    return r
        self.active_run_id = self.runs[0].id
        return self.runs[0]

    @staticmethod
    def _is_aborted_run(run: RunRecord) -> bool:
        return run.is_aborted

    @staticmethod
    def _is_completed_run(run: RunRecord) -> bool:
        return run.is_terminal

    @staticmethod
    def _is_fast_run(run: RunRecord) -> bool:
        return run.mode_policy.is_fast

    @staticmethod
    def _is_recording_video(run: RunRecord) -> bool:
        """Return True while the run's PR demo video is being recorded."""
        ind = MachinaTUI._activity_indicator(run)
        return ind is not None and ind[1] == "#fbbf24"

    @staticmethod
    def _activity_indicator(run: RunRecord) -> tuple[str, str] | None:
        """Return `(label, color)` for an in-progress PR recording / PR creation phase."""
        if MachinaTUI._is_completed_run(run):
            return None
        metrics = run.baseline_metrics or {}
        status_msg = str(metrics.get("status_message") or "").strip()
        workers = metrics.get("planning_workers")
        pr_vid_worker = (
            str(workers.get("pr-video") or "").strip()
            if isinstance(workers, dict)
            else ""
        )
        pr_vid_active = bool(pr_vid_worker and not pr_vid_worker.startswith("✓"))
        demo_msg = str(
            (pr_vid_worker if pr_vid_active else "")
            or metrics.get("demo_status")
            or (status_msg if "recording" in status_msg.lower() else "")
        ).strip()
        combined_demo = demo_msg.lower()
        if metrics.get("demo_recording") or pr_vid_active or (
            "recording" in combined_demo and "video" in combined_demo
        ):
            label = demo_msg or "Verifying feature & recording demo…"
            return (label, "#fbbf24")
        pr_msg = str(
            metrics.get("pr_status")
            or (
                status_msg
                if ("creating pr" in status_msg.lower() or "preparing pr" in status_msg.lower())
                else ""
            )
        ).strip()
        if (
            metrics.get("pr_creating")
            or "creating pr" in pr_msg.lower()
            or "preparing pr" in pr_msg.lower()
        ):
            return (pr_msg or "Preparing PR…", "#c4b5fd")
        return None

    def _partition_runs(self) -> tuple[list[RunRecord], list[RunRecord]]:
        ongoing = [r for r in self.runs if not self._is_completed_run(r)]
        completed = [r for r in self.runs if self._is_completed_run(r)]
        return ongoing, completed

    def _click_hits_sidebar_start_pg(self, event: events.MouseEvent) -> bool:
        if self._sidebar_start_pg_line is None or self.pg_online or self._starting_postgres:
            return False
        sidebar_content = self.query_one("#sidebar-content", Static)
        sidebar = self.query_one("#sidebar")
        if not sidebar_content.display or not sidebar.display:
            return False
        if not sidebar_content.region.contains(int(event.screen_x), int(event.screen_y)):
            return False
        line_idx = int(event.screen_y) - sidebar_content.region.y
        return line_idx == self._sidebar_start_pg_line

    def _click_hits_sidebar_git_sync(self, event: events.MouseEvent) -> bool:
        if self._sidebar_git_sync_line is None or self._git_syncing:
            return False
        sidebar_content = self.query_one("#sidebar-content", Static)
        sidebar = self.query_one("#sidebar")
        if not sidebar_content.display or not sidebar.display:
            return False
        if not sidebar_content.region.contains(int(event.screen_x), int(event.screen_y)):
            return False
        line_idx = int(event.screen_y) - sidebar_content.region.y
        return line_idx == self._sidebar_git_sync_line

    def _schedule_git_sync_refresh(self) -> None:
        if not self.is_mounted:
            return
        self.run_worker(self._refresh_git_sync(fetch=True), exclusive=False)

    async def _refresh_git_sync(self, *, fetch: bool = True) -> None:
        try:
            status = await asyncio.to_thread(
                get_git_sync_status, self.repo_path, fetch=fetch
            )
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
        try:
            result = await asyncio.to_thread(sync_git_branch, self.repo_path)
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

    def _find_compose_dir(self) -> Path | None:
        return find_compose_dir(self.repo_path)

    async def _start_postgres(self, *, auto: bool = False) -> None:
        if self._starting_postgres:
            return
        if self.pg_online:
            if not auto:
                self._show(Text("Postgres is already online.", style="#a6e3a1"))
            return

        db_url = get_database_url()
        self._starting_postgres = True
        self._update_sidebar()
        try:
            reachable = await asyncio.to_thread(
                probe_postgres_ready, db_url, force_refresh=True, timeout=0.5
            )
            if not reachable:
                if not self.docker_version:
                    if not auto:
                        self._show(
                            Text(
                                "Docker is offline. Start Docker Desktop first, then click Start Postgres.",
                                style="#f38ba8",
                            )
                        )
                    return
                self._show(Text("Starting Postgres via Docker…", style="#a1a1aa"))
                try:
                    await asyncio.to_thread(
                        start_postgres_service, self.repo_path, database_url=db_url
                    )
                except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    self._show(Text(f"Failed to start Postgres: {exc}", style="#f38ba8"))
                    return

                ready = False
                for _ in range(30):
                    if await asyncio.to_thread(
                        probe_postgres_ready, db_url, force_refresh=True, timeout=0.5
                    ):
                        ready = True
                        break
                    await asyncio.sleep(0.5)
                if not ready:
                    self._show(
                        Text(
                            "Postgres container started, but port is not accepting connections yet.",
                            style="#f9e2af",
                        )
                    )
                    return

            async with MachinaStore() as store:
                await store.setup()
            self._show(
                Text(
                    "Postgres is online and schema/checkpointer initialized.",
                    style="#a6e3a1",
                )
            )
        except (psycopg.Error, OSError, RuntimeError, subprocess.SubprocessError) as exc:
            self._show(Text(f"Failed to start Postgres: {exc}", style="#f38ba8"))
        finally:
            self._starting_postgres = False
            await self._refresh_state(force=True)

    @staticmethod
    def _sidebar_profile_style(profile: RunProfile) -> str:
        """Return the sidebar accent color for a run profile."""
        if profile == RunProfile.FEATURE:
            return "#a78bfa"
        if profile == RunProfile.BUGFIX:
            return "#fbbf24"
        if profile == RunProfile.OPTIMIZE:
            return "#2dd4bf"
        return "#71717a"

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
            tuple(
                (
                    r.id,
                    r.title,
                    r.profile.value,
                    r.status.value,
                    self._is_fast_run(r),
                    self._activity_indicator(r),
                )
                for r in ongoing[:6]
            ),
            len(completed),
            tuple(
                (
                    r.id,
                    r.title,
                    r.profile.value,
                    r.status.value,
                    self._is_fast_run(r),
                    self._activity_indicator(r),
                )
                for r in completed[:6]
            ),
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
        """Return `(glyph_prefix, rich_style)` for a sidebar run row."""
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
        max_git_cols = max(12, sb_width - 6)
        git_label = _truncate_to_cells(git_label, max_git_cols)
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

    def on_mouse_move(self, event: events.MouseMove) -> None:
        if not self._resizing_sidebar:
            with contextlib.suppress(Exception):
                resizer = self.query_one("#sidebar-resizer", Static)
                if resizer.display:
                    over = resizer.region.contains(int(event.screen_x), int(event.screen_y))
                    if over != resizer.has_class("-hover"):
                        resizer.set_class(over, "-hover")
                        resizer.update("↔" if over else "")
            return
        with contextlib.suppress(Exception):
            sidebar = self.query_one("#sidebar")
            max_w = max(30, min(64, int(self.size.width * 0.55)))
            new_w = max(22, min(max_w, self.size.width - int(event.screen_x) - 1))
            if sidebar.styles.width is None or sidebar.styles.width.value != new_w:
                sidebar.styles.width = new_w
                self._update_sidebar(force=True)
        event.stop()

    def _sync_sidebar_toggle_btn(self) -> None:
        with contextlib.suppress(Exception):
            sb_open = self.query_one("#sidebar").display
            self.query_one("#top-sidebar-btn").display = not sb_open
            self.query_one("#sidebar-resizer").display = sb_open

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
        metrics = (active_exec.baseline_metrics or {}) if active_exec else {}
        workers = metrics.get("orchestrator_workers")
        orch_workers = workers if isinstance(workers, dict) else {}
        tester_running = bool(
            active_exec is not None
            and str((orch_workers.get("tester") or {}).get("status") or "") == "running"
        )
        review_running = bool(
            active_exec is not None
            and any(
                isinstance(w, dict)
                and str(w.get("role") or "") in BEYONDER_WORKER_ROLES
                and str(w.get("status") or "") == "running"
                for w in orch_workers.values()
            )
        )
        beyonder_splitting = bool(
            active_exec is not None
            and str((orch_workers.get("beyonder") or {}).get("status") or "") == "running"
            and str(metrics.get("orchestrator_state") or "") == "beyonder_split"
        )
        exec_running = active_exec is not None and not beyonder_splitting
        exec_elapsed = (
            self._elapsed_since(active_exec.updated_at or active_exec.created_at)
            if active_exec is not None and exec_running
            else None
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

    _TAB_ORDER: ClassVar[tuple[str, ...]] = (
        "overview",
        "stories",
        "gates",
        "events",
        "diff",
        "report",
        "pr",
    )

    def action_set_tab(self, tab: str) -> None:
        if tab == "conversation":
            if not self._ask_session_active:
                return
            self._clear_live_video_preview()
            self._new_run_page = False
            self.active_tab = "conversation"
            self._sync_ask_tab_chrome()
            self._sync_guided_bar()
            self._update_sidebar()
            self._render_live_board(force=True)
            return
        if tab not in self._TAB_ORDER:
            return
        was_new = self._new_run_page
        self._new_run_page = False
        self._ask_session_active = False
        self._stop_ask_polling()
        if tab != "overview":
            self._clear_live_video_preview()
        self.active_tab = tab
        for name in self._TAB_ORDER:
            widget = self.query_one(f"#tab-{name}", Static)
            widget.set_class(name == tab, "-active")
        self._sync_guided_bar()
        self._sync_tab_shimmer(self._active_run())
        self._update_sidebar()
        self._render_live_board()
        if was_new and self._active_run() is not None:
            self.run_worker(self._refresh_state(force=True), exclusive=False)

    def action_cycle_tab(self, step: int = 1) -> None:
        if self._new_run_page:
            items: tuple[RunProfile | str, ...] = (
                RunProfile.FEATURE,
                RunProfile.BUGFIX,
                RunProfile.OPTIMIZE,
                "ask",
            )
            current: RunProfile | str | None = "ask" if self._ask_mode else self._selected_profile
            if current in items:
                next_idx = (items.index(current) + step) % len(items)
            else:
                next_idx = 0 if step >= 0 else len(items) - 1
            nxt = items[next_idx]
            if nxt == "ask":
                self._set_ask_mode(True)
            else:
                self._set_guided_profile(nxt)  # type: ignore[arg-type]
            return
        if self._ask_session_active:
            return
        idx = self._TAB_ORDER.index(self.active_tab) if self.active_tab in self._TAB_ORDER else 0
        self.action_set_tab(self._TAB_ORDER[(idx + step) % len(self._TAB_ORDER)])

    def action_toggle_sidebar(self) -> None:
        if self._setup_gate_active or not self.is_mounted:
            return
        sb = self.query_one("#sidebar")
        sb.display = not sb.display
        self._sync_sidebar_toggle_btn()
        self._update_responsive_logo()

    async def _with_store(self, fn: Any, *, retry: bool = True) -> Any:
        if self._injected_store is not None:
            return await fn(self._injected_store)
        attempts = 2 if retry else 1
        for attempt in range(attempts):
            async with self._store_lock:
                if self._managed_store is None:
                    managed = MachinaStore()
                    try:
                        await managed.open()
                    except Exception:
                        with contextlib.suppress(Exception):
                            await managed.close()
                        raise
                    self._managed_store = managed
                store = self._managed_store
            try:
                return await fn(store)
            except Exception as exc:
                low_err = str(exc).lower()
                is_pool_err = isinstance(exc, psycopg.Error) or any(
                    tok in low_err for tok in ("is closed", "pool", "connection")
                )
                if is_pool_err:
                    async with self._store_lock:
                        if self._managed_store is store:
                            await self._close_managed_store()
                    if retry and attempt == 0 and "is closed" in low_err:
                        continue
                raise
        raise RuntimeError("PostgreSQL connection pool unavailable")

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
        """Ease displayed progress smoothly & monotonically toward target_pct like a live loading bar."""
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
            # Continued run re-entered planning from a completed 100% state: reset bar cleanly.
            prev = None
        if prev is None:
            self._display_pct[rid] = clamped
            return round(clamped)
        # Never go backwards while a run is actively progressing
        goal = max(prev, min(99.0, clamped))
        nxt = goal if goal - prev <= 0.2 else min(goal, prev + max(0.4, (goal - prev) * 0.25))
        self._display_pct[rid] = nxt
        return min(99, max(0, round(nxt)))

    def _pipeline_stages(self, active: RunRecord) -> tuple[int, list[tuple[str, str]]]:
        """Return (overall_pct, [(stage_label, state)]) where state is done|active|fail|pending."""
        now_utc = datetime.now(UTC)
        metrics_for_clock = active.baseline_metrics or {}
        created = active.created_at or now_utc
        if (
            int(metrics_for_clock.get("iteration") or 1) > 1
            and metrics_for_clock.get("round_started_at")
        ):
            with contextlib.suppress(ValueError, TypeError):
                created = datetime.fromisoformat(str(metrics_for_clock["round_started_at"]))
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        elapsed_s = max(0.0, (now_utc - created).total_seconds())

        if self._is_fast_run(active):
            if active.status == RunStatus.COMPLETED:
                return self._smooth_progress_pct(active, 100.0), [
                    ("BURST", "done"),
                    ("DONE", "done"),
                ]
            if active.status == RunStatus.FAILED:
                return self._smooth_progress_pct(active, 0.0), [
                    ("BURST", "fail"),
                    ("DONE", "fail"),
                ]
            if active.status == RunStatus.ABORTED:
                return self._smooth_progress_pct(active, 0.0), [
                    ("BURST", "fail"),
                    ("DONE", "pending"),
                ]
            metrics = active.baseline_metrics or {}
            raw_turns = [t for t in (metrics.get("turns") or []) if isinstance(t, dict)]
            last_div = -1
            for i, t in enumerate(raw_turns):
                if str(t.get("role") or "").lower() == "divider":
                    last_div = i
            round_turns = raw_turns[last_div + 1 :] if last_div >= 0 else raw_turns
            turns = [
                t
                for t in round_turns
                if str(t.get("role") or "").lower() == "status"
            ]
            done_turns = sum(
                1 for t in turns if str(t.get("text") or "").lstrip().startswith("✓") or "✓" in str(t.get("text") or "")
            )
            title_bonus = 6.0 if bool(metrics.get("title_generated")) else 0.0
            ev_types = [str(getattr(ev, "event_type", "")) for ev in self.active_events]
            dispatched_bonus = 6.0 if "fast_burst_dispatched" in ev_types else 2.0
            # Real milestone progress + smooth asymptotic creep while the worker is live
            milestone_pct = min(
                86.0,
                dispatched_bonus
                + title_bonus
                + len(turns) * 9.0
                + done_turns * 11.0,
            )
            time_creep = 72.0 * (1.0 - math.exp(-elapsed_s / 48.0))
            target = min(94.0, max(milestone_pct, time_creep * 0.55 + milestone_pct * 0.65))
            return self._smooth_progress_pct(active, target), [
                ("BURST", "active"),
                ("DONE", "pending"),
            ]

        dor_gates = [g for g in self.active_gates if g.gate_type == GateType.DOR]
        dod_gates = [g for g in self.active_gates if g.gate_type == GateType.DOD]
        metrics = active.baseline_metrics or {}
        total = len(self.active_tasks)
        merged = sum(1 for t in self.active_tasks if t.status == TaskStatus.MERGED)
        all_merged = total > 0 and merged == total
        verified_or_merged = sum(
            1 for t in self.active_tasks if t.status in (TaskStatus.VERIFIED, TaskStatus.MERGED)
        )
        in_flight = any(
            t.status in (TaskStatus.IN_PROGRESS, TaskStatus.VERIFIED, TaskStatus.MERGED)
            for t in self.active_tasks
        )
        any_failed = any(
            t.status in (TaskStatus.ESCALATED, TaskStatus.FAILED) for t in self.active_tasks
        )
        is_verifying = self._is_verifying_now()
        is_merging = self._is_merging_now(active) and not all_merged

        # PLAN only flips to done once the user clicks Confirm (run leaves planning/approval)
        plan_completed = bool(
            active.status in (RunStatus.RUNNING, RunStatus.INTEGRATING, RunStatus.COMPLETED)
            or (
                active.status in (RunStatus.FAILED, RunStatus.ABORTED)
                and (
                    in_flight
                    or any_failed
                    or bool(dod_gates)
                    or bool(metrics.get("exec_thread_id"))
                    or bool(metrics.get("tester_thread_id"))
                    or bool(metrics.get("holdouts_ready_tasks"))
                )
            )
        )
        if plan_completed:
            plan_st = "done"
        elif active.status in (RunStatus.DOR_FAILED, RunStatus.ABORTED, RunStatus.FAILED) or (
            dor_gates and not dor_gates[0].passed
        ):
            plan_st = "fail"
        else:
            plan_st = "active"

        # EXEC dispatches the Executor Agent on the Exec thread right after Confirm
        exec_dispatched = bool(metrics.get("exec_thread_id")) or in_flight
        if plan_st != "done":
            exec_st = "pending"
        elif active.status in (RunStatus.INTEGRATING, RunStatus.COMPLETED) or exec_dispatched:
            exec_st = "done"
        elif str(metrics.get("exec_status") or "").startswith("✗"):
            exec_st = "fail"
        else:
            exec_st = "active"

        if total > 0 and verified_or_merged == total:
            sprint_st = "done"
        elif any_failed:
            sprint_st = "fail"
        elif active.status == RunStatus.COMPLETED:
            sprint_st = "done"
        elif exec_st == "done":
            sprint_st = "active"
        else:
            sprint_st = "pending"

        if total > 0 and verified_or_merged == total:
            dod_st = "done"
        elif dod_gates and not dod_gates[0].passed:
            dod_st = "fail"
        elif active.status == RunStatus.COMPLETED:
            dod_st = "done"
        elif dod_gates:
            dod_st = "active"
        else:
            dod_st = "pending"

        any_merge_failed = any(
            t.status == TaskStatus.FAILED
            and "merge" in (t.status_message or "").lower()
            for t in self.active_tasks
        )
        run_terminal_fail = active.status in (RunStatus.FAILED, RunStatus.ABORTED)
        if all_merged or active.status == RunStatus.COMPLETED:
            merge_st = "done"
        elif any_merge_failed or (
            active.status == RunStatus.FAILED and merged > 0 and not all_merged
        ):
            merge_st = "fail"
        elif (merged > 0 or active.status == RunStatus.INTEGRATING) and not run_terminal_fail:
            merge_st = "active"
        else:
            merge_st = "pending"

        if active.status == RunStatus.COMPLETED:
            plan_st = "done"
            exec_st = "done"
        elif is_verifying and not run_terminal_fail:
            sprint_st = "done"
            dod_st = "active"
            merge_st = "pending"
        elif is_merging and not run_terminal_fail:
            sprint_st = "done"
            dod_st = "done"
            merge_st = "active"

        report_st = "done" if active.status == RunStatus.COMPLETED else "pending"

        stages = [
            ("PLAN", plan_st),
            ("EXEC", exec_st),
            ("SPRINT", sprint_st),
            ("DoD", dod_st),
            ("MERGE", merge_st),
            ("DONE", report_st),
        ]

        if active.status == RunStatus.COMPLETED:
            target_pct = 100.0
        elif active.status in (RunStatus.FAILED, RunStatus.ABORTED) and total == 0:
            target_pct = 0.0
        else:
            # Monotonic, stage-weighted dynamic progress (0..99%) driven by real
            # live events plus smooth asymptotic intra-stage creep while active.
            turns = [
                t
                for t in (metrics.get("turns") or [])
                if isinstance(t, dict) and str(t.get("role") or "").lower() == "status"
            ]
            planned_tasks = metrics.get("planned_tasks")
            drafted_count = len(planned_tasks) if isinstance(planned_tasks, list) else 0
            event_types = [str(getattr(ev, "event_type", "")) for ev in self.active_events]
            ev_set = set(event_types)

            # Stage 1: Planning (0% -> 24%, 25% once approved)
            if active.status == RunStatus.PLANNING:
                plan_milestones = (
                    (2.0 if "orchestrator_plan_dispatched" in ev_set else 1.0)
                    + (4.0 if bool(metrics.get("title_generated")) or "title_updated" in ev_set else 0.0)
                    + min(10.0, drafted_count * 4.0)
                    + min(6.0, len(turns) * 1.5)
                )
                plan_creep = 19.0 * (1.0 - math.exp(-elapsed_s / 38.0))
                target_pct = min(22.0, max(plan_milestones, plan_creep))
            elif active.status in (RunStatus.AWAITING_APPROVAL, RunStatus.DOR_PENDING):
                target_pct = 24.0
            else:
                # Stage 2..5: Approved execution, holdouts, verification, slop gate & merge (25% -> 99%)
                base_pct = 25.0

                # Holdouts sub-band (0..12 pts)
                holdout_events = sum(1 for et in event_types if et == "holdouts_submitted")
                tester_done = "orchestrator_tester_completed" in ev_set
                if tester_done:
                    holdout_pts = 12.0
                elif total > 0 and holdout_events > 0:
                    holdout_pts = min(11.0, 12.0 * (holdout_events / total))
                elif "orchestrator_tester_dispatched" in ev_set:
                    holdout_pts = 8.0 * (1.0 - math.exp(-elapsed_s / 45.0))
                else:
                    holdout_pts = 0.0

                # Per-task execution, verification, slop check & merge sub-band (0..58 pts)
                slop_checked_tasks = {
                    getattr(ev, "task_id", None)
                    for ev in self.active_events
                    if str(getattr(ev, "event_type", "")) == "orchestrator_slop_checked"
                }
                if total > 0:
                    task_sum = 0.0
                    for t in self.active_tasks:
                        if t.status == TaskStatus.MERGED:
                            task_sum += 1.0
                        elif t.status == TaskStatus.VERIFIED:
                            task_sum += 0.90 if t.id in slop_checked_tasks else 0.80
                        elif t.status == TaskStatus.IN_PROGRESS:
                            t_created = t.updated_at or active.updated_at or created
                            if t_created.tzinfo is None:
                                t_created = t_created.replace(tzinfo=UTC)
                            t_el = max(0.0, (now_utc - t_created).total_seconds())
                            msg_boost = 0.12 if (t.status_message or "").strip() else 0.0
                            in_prog = 0.18 + msg_boost + 0.34 * (1.0 - math.exp(-t_el / 40.0))
                            task_sum += min(0.64, in_prog)
                        elif t.status == TaskStatus.READY:
                            task_sum += 0.06
                    task_pts = 58.0 * (task_sum / total)
                else:
                    task_pts = 0.0

                # Integration & PR finalization sub-band (0..4 pts)
                final_pts = 0.0
                if active.status == RunStatus.INTEGRATING or "pr_creating" in ev_set:
                    final_pts += 2.5
                if active.pr_url or "pr_created" in ev_set or "run_completed" in ev_set:
                    final_pts = 4.0

                target_pct = min(99.0, base_pct + holdout_pts + task_pts + final_pts)
        pct = self._smooth_progress_pct(active, target_pct)
        return pct, stages

    @staticmethod
    def _ask_items_snapshot(items: list[T3ActivityItem]) -> tuple[Any, ...]:
        return tuple(
            (
                it.item_id,
                it.position,
                it.kind,
                it.title,
                it.text,
                it.tool_name,
                it.status,
                it.truncated,
            )
            for it in items
        )

    @staticmethod
    def _sorted_kv_tuple(mapping: Any, val_fn: Callable[[Any], Any]) -> tuple[tuple[str, Any], ...]:
        if not isinstance(mapping, dict):
            return ()
        return tuple(sorted((str(k), val_fn(v)) for k, v in mapping.items()))

    def _baseline_metrics_render_key(self, metrics: dict[str, Any]) -> tuple[Any, ...]:
        turns = tuple(
            (
                str(t.get("role") or ""),
                str(t.get("agent") or ""),
                str(t.get("task_id") or ""),
                str(t.get("text") or ""),
            )
            for t in (metrics.get("turns") or [])
            if isinstance(t, dict)
        )[-12:]
        planned_tasks = tuple(
            (
                str(d.get("id") or ""),
                str(d.get("title") or ""),
                str(d.get("description") or ""),
                tuple(str(x) for x in (d.get("depends_on") or [])),
                tuple(str(x) for x in (d.get("allowed_files") or [])),
            )
            for d in (metrics.get("planned_tasks") or [])
            if isinstance(d, dict)
        )
        return (
            metrics.get("t3_thread_id"),
            metrics.get("model"),
            metrics.get("status_message"),
            bool(metrics.get("demo_recording")),
            metrics.get("demo_status"),
            bool(metrics.get("pr_creating")),
            metrics.get("pr_status"),
            metrics.get("plan_status"),
            self._sorted_kv_tuple(metrics.get("planning_workers"), str),
            self._sorted_kv_tuple(metrics.get("orchestrator_status"), str),
            self._sorted_kv_tuple(metrics.get("orchestrator_status_seq"), int),
            self._sorted_kv_tuple(metrics.get("worker_status_seq"), int),
            metrics.get("plan_thread_id"),
            metrics.get("exec_status"),
            metrics.get("exec_thread_id"),
            metrics.get("summary"),
            tuple(metrics.get("files_changed") or ()),
            turns,
            tuple(metrics.get("definition_of_ready") or ()),
            tuple(metrics.get("definition_of_done") or ()),
            planned_tasks,
            bool(metrics.get("pr_merged")),
        )

    def _active_run_render_key(self, active: RunRecord) -> tuple[Any, ...]:
        return (
            active.id,
            active.title,
            active.profile.value,
            active.status.value,
            active.pr_url,
            active.created_at,
            active.updated_at,
            self._baseline_metrics_render_key(active.baseline_metrics),
        )

    def _collections_render_key(self) -> tuple[Any, ...]:
        stories_key = tuple(
            (
                s.id,
                s.title,
                s.story_text,
                tuple((ac.id, ac.given, ac.when, ac.then) for ac in s.acceptance_criteria),
            )
            for s in self.active_stories
        )
        tasks_key = tuple(
            (
                t.id,
                t.title,
                t.status.value,
                t.attempts,
                t.max_retries,
                t.claimed_by,
                t.model_name,
                t.platform,
                t.status_message,
                t.started_at,
                t.updated_at,
            )
            for t in self.active_tasks
        )
        gates_key = tuple(
            (
                g.id,
                g.task_id,
                g.gate_type.value,
                g.passed,
                g.duration_ms,
                g.created_at,
                g.sanitized_trace,
                tuple(g.scope_warnings),
                tuple(
                    (c.name, c.command, c.exit_code, c.passed, c.stdout, c.stderr, c.duration_ms)
                    for c in g.checks
                ),
            )
            for g in self.active_gates
        )
        events_key = tuple(
            (
                getattr(ev, "id", None),
                getattr(ev, "task_id", None),
                getattr(ev, "event_type", None),
                getattr(ev, "created_at", None),
                json.dumps(getattr(ev, "payload", None) or {}, sort_keys=True, default=str),
            )
            for ev in self.active_events
        )
        return stories_key, tasks_key, gates_key, events_key

    def _overview_shimmer_key(self, active: RunRecord) -> int | None:
        easing_complete = (
            active.status == RunStatus.COMPLETED
            and self._display_pct.get(active.id, 100.0) < 100.0
        )
        if self.active_tab == "overview" and (
            not self._is_completed_run(active) or easing_complete
        ):
            return self._shimmer_frame
        if self.active_tab in ("stories", "gates") and not self._is_completed_run(active):
            return self._shimmer_frame
        return None

    def _board_render_key(self) -> tuple[Any, ...]:
        if self._pending_handoff is not None and self._pending_handoff_run_id is None:
            return ("handoff_new_run", self._pending_handoff[0].value, self._pending_handoff[1])
        if self._new_run_page:
            return ("new_run_page",)
        if self._ask_session_active:
            return (
                "ask_conversation",
                self._t3_ask_thread_id,
                self._ask_thread_title,
                self._ask_thread_status,
                self._ask_active_run_id,
                self._ask_waiting_for_input,
                self._ask_poll_error,
                self._shimmer_frame if self._is_ask_turn_active() else 0,
                tuple(sorted(self._ask_expanded_work_turns)),
                self._ask_items_snapshot(self._ask_activity_items),
            )
        active = self._active_run()
        if active is None:
            return ("empty",)
        stories_key, tasks_key, gates_key, events_key = self._collections_render_key()
        return (
            "board",
            self.active_tab,
            self._active_run_render_key(active),
            stories_key,
            tasks_key,
            gates_key,
            events_key,
            self._overview_shimmer_key(active),
        )

    def _hide_tab_bar(self) -> None:
        self.query_one("#tab-bar").display = False
        self._sync_ask_tab_chrome()

    @staticmethod
    def _render_static_board_notice(board: Static, title: str, body: str) -> None:
        fresh = Text()
        fresh.append(f"{title}\n", style="bold #f4f4f5")
        fresh.append(body, style="#71717a")
        board.update(fresh)

    def _render_run_tab_content(self, board: Static, active: RunRecord) -> None:
        if self.active_tab == "overview" and self._should_show_live_preview(active):
            top, bottom = self._build_overview_parts(active)
            board.update(top)
            tail_widget = self.query_one("#live-board-tail", Static)
            if bottom is not None:
                tail_widget.update(bottom)
                tail_widget.display = True
            else:
                tail_widget.update("")
                tail_widget.display = False
            return
        if self.active_tab != "overview" or not self._is_recording_active(active):
            self._clear_live_video_preview()
        else:
            with contextlib.suppress(Exception):
                tail_widget = self.query_one("#live-board-tail", Static)
                tail_widget.update("")
                tail_widget.display = False
        builders = {
            "stories": self._build_stories_tab,
            "gates": self._build_gates_tab,
            "events": self._build_events_tab,
            "diff": self._build_diff_tab,
            "report": self._build_report_tab,
            "pr": self._build_pr_tab,
        }
        builder = builders.get(self.active_tab, self._build_overview_tab)
        board.update(builder(active))

    def _render_live_board(self, *, force: bool = False) -> None:
        """Render the active inspection tab (`overview`, `stories`, `gates`, `events`, `report`)."""
        if not self.is_mounted:
            return
        render_key = self._board_render_key()
        if not force and render_key == self._last_board_key:
            return
        self._last_board_key = render_key

        board = self.query_one("#live-board", Static)
        if self._new_run_page:
            self._clear_live_video_preview()
            self._hide_tab_bar()
            self._action_context = ("", None)
            self.query_one("#action-bar", Horizontal).display = False
            self.query_one("#act-open-pr", Static).display = False
            self.query_one("#act-merge-pr", Static).display = False
            self._sync_prompt_send_btn(None)
            self._render_static_board_notice(
                board,
                "New run",
                "Pick Feature, Bugfix, Optimize, or Ask below, then describe what you want to build.",
            )
            return
        if self._pending_handoff is not None and self._pending_handoff_run_id is None:
            self._clear_live_video_preview()
            self._hide_tab_bar()
            self._update_action_bar(None)
            self.query_one("#act-open-pr", Static).display = False
            self.query_one("#act-merge-pr", Static).display = False
            self._render_static_board_notice(
                board,
                "Ready to launch",
                "Review the prompt below and click Send to T3 Code to start this run.",
            )
            return
        if self._ask_session_active:
            self._clear_live_video_preview()
            self._sync_ask_tab_chrome()
            board.update(self._build_ask_conversation_tab())
            self._update_ask_action_bar()
            return
        active = self._active_run()
        if active is None:
            self._clear_live_video_preview()
            self._hide_tab_bar()
            board.update("")
            self._update_action_bar(None)
            return
        self.query_one("#tab-bar").display = True
        self._sync_tab_shimmer(active)
        self._render_run_tab_content(board, active)
        self._update_action_bar(active)

    def _interruptible_thread_ids(self, run: RunRecord) -> list[str]:
        metrics = run.baseline_metrics or {}
        ids: list[str] = []
        for key in (
            "plan_thread_id",
            "exec_thread_id",
            "t3_thread_id",
            "tester_thread_id",
        ):
            value = str(metrics.get(key) or "").strip()
            if value and value not in ids:
                ids.append(value)
        workers = metrics.get("orchestrator_workers")
        if isinstance(workers, dict):
            for worker in workers.values():
                if not isinstance(worker, dict):
                    continue
                for key in ("thread_id",):
                    value = str(worker.get(key) or "").strip()
                    if value and value not in ids:
                        ids.append(value)
                for value in worker.get("thread_ids") or []:
                    clean = str(value or "").strip()
                    if clean and clean not in ids:
                        ids.append(clean)
        if not ids:
            for value in (self._t3_plan_thread_id, self._t3_exec_thread_id):
                clean = str(value or "").strip()
                if clean and clean not in ids:
                    ids.append(clean)
        return ids

    @staticmethod
    def _abort_helper_prompt(thread_ids: list[str]) -> str:
        """Build the message for a fresh T3 Code thread that stops aborted threads."""
        clean_ids = [str(tid).strip() for tid in thread_ids if str(tid).strip()]
        id_lines = "\n".join(f"- {tid}" for tid in clean_ids)
        return (
            "A Machina run was aborted by the user. Stop its active T3 Code thread(s) "
            "immediately using the T3 orchestration tools.\n\n"
            "Call `t3_thread_interrupt` for each thread id below with:\n"
            '  {"threadId": "<thread-id>", "reason": "User aborted run", "stop": true}\n\n'
            "Thread IDs to stop:\n"
            f"{id_lines}\n\n"
            "If `t3_thread_interrupt` fails for a thread, call `t3_thread_force_stop` for "
            "that same threadId (passing its active runId if available). Do not read or "
            "modify repository files, do not run shell commands, and do not start any other "
            "work. Reply DONE once every stop call has returned."
        )

    async def _launch_abort_helper_thread(
        self, run: RunRecord, thread_ids: list[str]
    ) -> tuple[str, str]:
        """Start a fresh T3 Code thread and ask its agent to stop the aborted threads.

        Returns `(helper_thread_id, error_detail)`. A new thread is always created
        (`existing_thread_id=None`); it is never attached to reusable plan/exec slots.
        """
        clean_ids = [str(tid).strip() for tid in thread_ids if str(tid).strip()]
        if not clean_ids:
            return "", ""
        repo = Path(run.repo_path) if run.repo_path else self.repo_path
        title = f"Stop aborted {run.id}"
        prompt_text = self._abort_helper_prompt(clean_ids)
        try:
            if self._injected_t3_launcher is not None:
                helper_id = await self._injected_t3_launcher(repo, title, prompt_text)
            else:
                prov = (self._t3_provider or "").strip()
                model = (self._t3_model or "").strip()
                think_option_id, think_value = self._thinking_dispatch_option(prov, model)
                result = await asyncio.to_thread(
                    dispatch_t3_prompt,
                    repo_path=repo,
                    title=title,
                    prompt_text=prompt_text,
                    existing_thread_id=None,
                    provider=prov,
                    model=model,
                    thought_option_id=think_option_id,
                    thought_level=think_value,
                    timeout=20,
                    which_fn=shutil.which,
                    run_fn=subprocess.run,
                )
                helper_id = result.thread_id
            return str(helper_id or ""), ""
        except Exception as exc:  # noqa: BLE001
            return "", str(exc)

    def _retire_aborted_threads(self, thread_ids: list[str]) -> None:
        """Detach aborted threads from reusable slots so future runs start fresh."""
        aborted_set = {tid.strip() for tid in thread_ids if tid and tid.strip()}
        if self._t3_plan_thread_id and self._t3_plan_thread_id in aborted_set:
            self._persist_t3_thread("plan", None)
        if self._t3_exec_thread_id and self._t3_exec_thread_id in aborted_set:
            self._persist_t3_thread("exec", None)
        self._planning_in_progress = False
        self._plan_started_at = None
        self._update_agent_thread_status()

    async def _stop_and_clear_run(self, run: RunRecord) -> None:
        label = run.title or run.id
        repo = Path(run.repo_path) if run.repo_path else None

        def _cleanup_git() -> None:
            if repo is None or not repo.exists():
                return
            runs_dir = repo / ".machina" / "runs" / run.id
            wt_dir = runs_dir / "worktrees"
            if wt_dir.exists():
                for child in wt_dir.iterdir():
                    subprocess.run(
                        ["git", "worktree", "remove", "--force", str(child)],
                        cwd=str(repo),
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        check=False,
                    )
            subprocess.run(
                ["git", "worktree", "prune"],
                cwd=str(repo),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=False,
            )
            if runs_dir.exists():
                shutil.rmtree(runs_dir, ignore_errors=True)
            prefix = f"refs/heads/machina/{run.id}/"
            res = subprocess.run(
                ["git", "for-each-ref", "--format=%(refname:short)", prefix],
                cwd=str(repo),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
            )
            for branch in res.stdout.splitlines():
                branch = branch.strip()
                if branch:
                    subprocess.run(
                        ["git", "branch", "-D", branch],
                        cwd=str(repo),
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        check=False,
                    )

        try:
            self._cancel_orchestrator_task(run.id)
            thread_ids = self._interruptible_thread_ids(run)
            self._retire_aborted_threads(thread_ids)
            interrupt_task = (
                asyncio.to_thread(
                    interrupt_t3_threads, thread_ids, reason="User aborted run"
                )
                if thread_ids
                else None
            )
            await asyncio.to_thread(_cleanup_git)

            async def _delete(s: MachinaStore) -> None:
                await s.delete_run(run.id)

            await self._with_store(_delete)
            interrupt_result: dict[str, bool] = {}
            if interrupt_task is not None:
                raw_result = await interrupt_task
                if isinstance(raw_result, dict):
                    interrupt_result = raw_result
            failed_ids = [tid for tid, ok in interrupt_result.items() if not ok]
            helper_id = ""
            helper_error = ""
            if failed_ids:
                helper_id, helper_error = await self._launch_abort_helper_thread(
                    run, failed_ids
                )
            self.active_run_id = None
            await self._refresh_state()
            if failed_ids:
                ids_text = ", ".join(failed_ids[:3])
                if helper_id:
                    self._show(
                        Text(
                            f"✓ Stopped & cleared {label} — new T3 thread {helper_id} "
                            f"asked to stop: {ids_text}",
                            style="#a6e3a1",
                        ),
                        ttl=12.0,
                    )
                else:
                    detail = f" (helper launch failed: {helper_error})" if helper_error else ""
                    self._show(
                        Text(
                            f"✓ Stopped & cleared {label} — stop T3 thread(s): "
                            f"{ids_text}{detail}",
                            style="#fbbf24",
                        ),
                        ttl=12.0,
                    )
            else:
                self._show(Text(f"✓ Stopped & cleared {label}", style="#a6e3a1"))
        except Exception as exc:  # noqa: BLE001
            self._show(Text(f"Stop & Clear failed: {exc}", style="#f38ba8"))

    async def _complete_fast_run(self, run: RunRecord) -> None:
        label = run.title or run.id
        try:
            async def _mark_done(s: MachinaStore) -> None:
                await s.update_run_status(run.id, RunStatus.COMPLETED)

            await self._with_store(_mark_done)
            await self._refresh_state()
            self._show(Text(f"✓ Completed run: {label}", style="#a6e3a1"), ttl=4.5)
        except Exception as exc:  # noqa: BLE001
            self._show(Text(f"Mark Run Done failed: {exc}", style="#f38ba8"))

    async def _stop_turn_only(self, run: RunRecord) -> None:
        """Stop the active T3 thread immediately and permanently mark the run aborted."""
        label = run.title or run.id
        metrics = dict(run.baseline_metrics or {})
        metrics["status_message"] = "User aborted run"
        metrics["aborted_by_user"] = True
        metrics["abort_reason"] = "User aborted run"
        metrics["demo_recording"] = False
        metrics.pop("demo_status", None)
        metrics["pr_creating"] = False
        metrics.pop("pr_status", None)
        turns = [
            dict(turn)
            for turn in (metrics.get("turns") or [])
            if isinstance(turn, dict)
        ]
        if not any(
            str(turn.get("role") or "") == "abort" for turn in turns
        ):
            turns.append({"role": "abort", "text": "User aborted run"})
        metrics["turns"] = turns[-30:]

        async def _abort(s: MachinaStore) -> None:
            await s.update_run_metrics(run.id, metrics)
            await s.update_run_status(run.id, RunStatus.ABORTED)
            await s.append_event(
                run.id,
                "run_aborted_by_user",
                {"message": "User aborted run"},
            )

        self._cancel_orchestrator_task(run.id)
        thread_ids = self._interruptible_thread_ids(run)
        self._retire_aborted_threads(thread_ids)
        try:
            coros: list[Any] = [self._with_store(_abort)]
            if thread_ids:
                coros.append(
                    asyncio.to_thread(
                        interrupt_t3_threads,
                        thread_ids,
                        reason="User aborted run",
                    )
                )
            results = await asyncio.gather(*coros, return_exceptions=True)
            store_result = results[0]
            if isinstance(store_result, BaseException):
                raise store_result
            interrupt_failed: list[str] = []
            if len(results) > 1:
                ir = results[1]
                if isinstance(ir, BaseException):
                    interrupt_failed = list(thread_ids)
                elif isinstance(ir, dict):
                    interrupt_failed = [tid for tid, ok in ir.items() if not ok]
            if interrupt_failed:
                full_ids = ", ".join(interrupt_failed[:3])
                self._show(
                    Text(
                        f"⏹ Run aborted — launching T3 helper thread to stop: {full_ids}…",
                        style="#fbbf24",
                    ),
                    ttl=30.0,
                )
            helper_id = ""
            helper_error = ""
            if interrupt_failed:
                helper_id, helper_error = await self._launch_abort_helper_thread(
                    run, interrupt_failed
                )
            await self._refresh_state()
            self._sync_guided_bar()
            self._focus_prompt()
            if interrupt_failed:
                full_ids = ", ".join(interrupt_failed[:3])
                if helper_id:
                    self._show(
                        Text(
                            f"⏹ Run aborted — new T3 thread {helper_id} asked to stop: {full_ids}",
                            style="#fbbf24",
                        ),
                        ttl=12.0,
                    )
                else:
                    detail = f" (helper launch failed: {helper_error})" if helper_error else ""
                    self._show(
                        Text(
                            f"⏹ Run aborted — stop T3 thread(s): {full_ids}{detail}",
                            style="#fbbf24",
                        ),
                        ttl=12.0,
                    )
            else:
                self._show(
                    Text(
                        f"⏹ User aborted run: {label} — T3 thread & subagents stopped; run permanently closed.",
                        style="#f38ba8",
                    ),
                    ttl=6.0,
                )
        except Exception as exc:  # noqa: BLE001
            self._show(Text(f"Abort failed: {exc}", style="#f38ba8"))

    async def _create_pr_for_run(self, run: RunRecord) -> None:
        """Create a GitHub Pull Request for the active run via `gh pr create`."""
        repo = run.repo_path or str(self.repo_path)
        if not shutil.which("gh"):
            self._show(Text("✗ `gh` CLI not found on PATH.", style="#f38ba8"))
            return
        title = (run.title or run.id)[:72]
        summary = str((run.baseline_metrics or {}).get("summary") or "").strip()
        body = (
            f"## Machina Run `{run.id}`\n\n"
            f"- **Profile:** `{run.profile.value}`\n"
            f"- **Mode:** `{'fast' if self._is_fast_run(run) else 'full'}`\n\n"
            + (f"### Summary\n{summary}\n" if summary else "")
        )
        self._show(Text("✦ Creating Pull Request via gh…", style="bold #c4b5fd"))

        def _run_gh() -> subprocess.CompletedProcess[str]:
            branch = (run.integration_branch or "").strip()
            cmd = ["gh", "pr", "create", "--title", title, "--body", body]
            if branch and branch not in ("pending", "fast"):
                with contextlib.suppress(Exception):
                    base_branch = load_config(Path(repo)).defaults.base_branch
                    subprocess.run(
                        ["git", "push", "-u", "origin", branch],
                        cwd=repo,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        check=False,
                        timeout=45,
                    )
                    cmd.extend(["--head", branch, "--base", base_branch])
            return subprocess.run(
                cmd,
                cwd=repo,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=30,
            )

        try:
            res = await asyncio.to_thread(_run_gh)
            if res.returncode != 0:
                detail = (res.stderr or res.stdout).strip() or f"exit {res.returncode}"
                self._show(Text(f"✗ Create PR failed: {detail}", style="#f38ba8"))
                return
            pr_url = ""
            for line in reversed(res.stdout.splitlines()):
                if line.strip().startswith("http"):
                    pr_url = line.strip()
                    break
            if not pr_url:
                pr_url = res.stdout.strip()

            async def _save_pr(s: MachinaStore) -> None:
                await s.set_run_pr_url(run.id, pr_url)
                await s.append_event(run.id, "pr_created", {"pr_url": pr_url})

            await self._with_store(_save_pr)
            await self._refresh_state()
            self._show(Text(f"✓ Created PR: {pr_url}", style="#a6e3a1"), ttl=6.0)
        except Exception as exc:  # noqa: BLE001
            self._show(Text(f"✗ Create PR failed: {exc}", style="#f38ba8"))

    async def _merge_pr_for_run(self, run: RunRecord) -> None:
        """Squash-merge the active run's GitHub Pull Request via `gh pr merge`."""
        if not run.pr_url:
            self._show(Text("No PR linked to this run yet.", style="#f38ba8"))
            return
        repo = run.repo_path or str(self.repo_path)
        if not shutil.which("gh"):
            self._show(Text("✗ `gh` CLI not found on PATH.", style="#f38ba8"))
            return
        self._show(Text(f"✦ Merging PR {run.pr_url}…", style="bold #c4b5fd"))

        def _run_merge() -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["gh", "pr", "merge", run.pr_url or "", "--squash", "--delete-branch"],
                cwd=repo,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=45,
            )

        try:
            res = await asyncio.to_thread(_run_merge)
            if res.returncode != 0:
                detail = (res.stderr or res.stdout).strip() or f"exit {res.returncode}"
                self._show(Text(f"✗ Merge PR failed: {detail}", style="#f38ba8"))
                return
            self._pr_details_cache.pop(run.pr_url or "", None)
            metrics = dict(run.baseline_metrics or {})
            metrics["pr_merged"] = True
            metrics["status_message"] = "PR merged"

            async def _mark_merged(s: MachinaStore) -> None:
                await s.update_run_metrics(run.id, metrics)
                await s.update_run_status(run.id, RunStatus.COMPLETED)
                await s.append_event(run.id, "pr_merged", {"pr_url": run.pr_url})

            await self._with_store(_mark_merged)
            await self._refresh_state()
            self._show(Text(f"✓ Merged PR: {run.pr_url}", style="#a6e3a1"), ttl=6.0)
        except Exception as exc:  # noqa: BLE001
            self._show(Text(f"✗ Merge PR failed: {exc}", style="#f38ba8"))

    def _sync_prompt_send_btn(self, active: RunRecord | None) -> None:
        """Keep `#prompt-send` permanently as ▶ Send (stop lives in dedicated `#act-stop-run`)."""
        _ = active
        with contextlib.suppress(Exception):
            send_btn = self.query_one("#prompt-send", Static)
            send_btn.set_class(False, "-stop")
            send_btn.update("▶ ")

    def _update_action_bar(self, active: RunRecord | None) -> None:
        self._sync_prompt_send_btn(active)
        bar = self.query_one("#action-bar", Horizontal)
        label = self.query_one("#action-label", Static)
        btn_approve = self.query_one("#act-approve", Static)
        btn_reject = self.query_one("#act-reject", Static)
        btn_open_pr = self.query_one("#act-open-pr", Static)
        btn_grant = self.query_one("#act-grant-retries", Static)
        btn_manual = self.query_one("#act-manual-fix", Static)
        btn_abort = self.query_one("#act-abort", Static)
        btn_mark_done = self.query_one("#act-mark-done", Static)
        btn_merge_pr = self.query_one("#act-merge-pr", Static)
        btn_stop = self.query_one("#act-stop-run", Static)

        def _hide_all() -> None:
            for b in (
                btn_approve,
                btn_reject,
                btn_grant,
                btn_manual,
                btn_abort,
                btn_mark_done,
                btn_open_pr,
                btn_merge_pr,
                btn_stop,
            ):
                b.display = False

        pr_merged = bool((active.baseline_metrics or {}).get("pr_merged")) if active else False
        has_pr = bool(
            active is not None
            and not self._new_run_page
            and not (self._pending_handoff is not None and self._pending_handoff_run_id is None)
            and active.pr_url
        )

        is_active_ongoing = bool(
            active is not None
            and not self._new_run_page
            and active.is_ongoing
        )
        is_plan_state = (
            active is not None
            and active.status == RunStatus.AWAITING_APPROVAL
            and active.id not in self._plan_decision_in_flight
        )
        is_pr_tab = active is not None and self.active_tab == "pr" and has_pr and not is_plan_state
        if active is None or (
            self.active_tab != "overview"
            and not is_plan_state
            and not is_pr_tab
            and not is_active_ongoing
        ):
            self._action_context = ("", None)
            _hide_all()
            bar.display = False
            return

        escalated = next(
            (t for t in self.active_tasks if t.status == TaskStatus.ESCALATED),
            None,
        )
        if is_plan_state:
            new_ctx = ("approval", active.id)
        elif is_pr_tab:
            can_merge_flag = "1" if (active.status == RunStatus.COMPLETED and not pr_merged) else "0"
            new_ctx = ("pr", f"{active.id}:{can_merge_flag}")
        elif is_active_ongoing and self._is_fast_run(active):
            new_ctx = ("fast_ongoing", active.id)
        elif escalated is not None:
            new_ctx = ("escalated", escalated.id)
        elif is_active_ongoing:
            new_ctx = ("ongoing", f"{active.id}:{active.status.value}")
        else:
            new_ctx = ("", None)

        if new_ctx == self._action_context:
            return
        self._action_context = new_ctx
        kind, ref_id = new_ctx
        _hide_all()
        btn_approve.set_class(False, "-disabled")
        btn_reject.set_class(False, "-disabled")

        if kind == "fast_ongoing":
            label.update("⚡ Fast run:")
            btn_stop.display = True
            bar.display = True
        elif kind == "pr":
            label.update("Pull request:")
            btn_open_pr.display = True
            btn_merge_pr.display = bool(active.status == RunStatus.COMPLETED and not pr_merged)
            btn_stop.display = is_active_ongoing
            bar.display = True
        elif kind == "approval":
            label.update("Plan ready:")
            btn_approve.display = True
            btn_reject.display = True
            btn_stop.display = True
            bar.display = True
        elif kind == "escalated" and ref_id is not None:
            label.update(f"{ref_id} escalated:")
            btn_grant.display = True
            btn_manual.display = True
            btn_abort.display = True
            btn_stop.display = is_active_ongoing
            bar.display = True
        elif kind == "ongoing":
            if active.status in (RunStatus.PLANNING, RunStatus.DOR_PENDING):
                label.update("Planning:")
            elif active.status == RunStatus.INTEGRATING:
                label.update("Integrating:")
            else:
                label.update("Running:")
            btn_stop.display = True
            bar.display = True
        else:
            bar.display = False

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

    _SHIMMER_PALETTES: ClassVar[dict[str, tuple[str, str, str, str, str]]] = {
        "purple": ("#f4f4f5", "#ddd6fe", "#a78bfa", _BRAND_PURPLE, "#71717a"),
        "cyan": ("#ecfeff", "#a5f3fc", "#22d3ee", "#0e7490", "#155e75"),
        "amber": ("#fffbeb", "#fde68a", "#fbbf24", "#b45309", "#78350f"),
    }

    @classmethod
    def _shimmer_text(
        cls, label: str, frame: int, *, dots: bool = True, palette: str = "purple"
    ) -> Text:
        """Render an active label with a smooth, even shimmer sweep."""
        clean_label = label.rstrip(".…") if dots else label
        suffix = "." * ((frame // 4) % 3 + 1) if dots else ""
        full = f"{clean_label}{suffix}"
        # Keep sweep length constant (independent of dot count) so the wave never jumps
        base_len = len(clean_label) + (3 if dots else 0)
        span = base_len + 8
        peak = (frame % span) - 3
        peak_c, d1, d2, d3, far_c = cls._SHIMMER_PALETTES.get(
            palette, cls._SHIMMER_PALETTES["purple"]
        )
        txt = Text()
        for i, ch in enumerate(full):
            dist = abs(i - peak)
            if dist == 0:
                style = peak_c
            elif dist == 1:
                style = d1
            elif dist == 2:
                style = d2
            elif dist == 3:
                style = d3
            else:
                style = far_c
            txt.append(ch, style=style)
        return txt

    @staticmethod
    def _format_elapsed(
        start: datetime | None,
        end: datetime | None = None,
    ) -> str:
        if start is None:
            return "—"
        if end is None:
            now = datetime.now(UTC) if start.tzinfo is not None else datetime.now()
            end = now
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

    def _stage_seconds(self, active: RunRecord) -> dict[str, int | None]:
        """Estimate per-stage duration in seconds from gates, events, and task timestamps."""
        events_asc = list(reversed(self.active_events))

        def _first_ts(types: tuple[str, ...]) -> datetime | None:
            for ev in events_asc:
                ts = getattr(ev, "created_at", None)
                if getattr(ev, "event_type", None) in types and ts is not None:
                    return ts
            return None

        def _last_ts(types: tuple[str, ...]) -> datetime | None:
            for ev in self.active_events:
                ts = getattr(ev, "created_at", None)
                if getattr(ev, "event_type", None) in types and ts is not None:
                    return ts
            return None

        def _diff_secs(start: datetime | None, end: datetime | None) -> int | None:
            if start is None:
                return None
            if end is None:
                end = datetime.now(UTC) if start.tzinfo is not None else datetime.now()
            return max(0, int((end - start).total_seconds()))

        dod_ms = sum(g.duration_ms for g in self.active_gates if g.gate_type == GateType.DOD)
        int_ms = sum(g.duration_ms for g in self.active_gates if g.gate_type == GateType.INTEGRATION)

        t_approve = _first_ts(("run_approved", "dor_approved"))
        t_exec = _first_ts(("exec_dispatched",))
        t_claim = _first_ts(("task_claimed",))
        t_merge = _last_ts(("task_merged",))
        t_done = _last_ts(("run_completed",)) or (
            active.updated_at if self._is_completed_run(active) else None
        )

        task_secs = 0
        for t in self.active_tasks:
            if t.started_at is not None:
                end_t = None if t.status == TaskStatus.IN_PROGRESS else t.updated_at
                d = _diff_secs(t.started_at, end_t)
                if d is not None:
                    task_secs += d
        sprint_secs: int | None
        if task_secs > 0:
            sprint_secs = task_secs
        elif t_claim is not None:
            sprint_secs = _diff_secs(t_claim, t_merge)
        elif dod_ms > 0:
            sprint_secs = max(1, round(dod_ms / 1000))
        else:
            sprint_secs = None

        if self._is_fast_run(active):
            end_ts = active.updated_at if self._is_completed_run(active) else None
            return {
                "BURST": _diff_secs(active.created_at, end_ts),
                "DONE": 0 if active.status == RunStatus.COMPLETED else None,
            }

        plan_end = t_approve or (
            active.updated_at if active.status in (RunStatus.RUNNING, RunStatus.COMPLETED) else None
        )
        return {
            "PLAN": _diff_secs(active.created_at, plan_end),
            "EXEC": _diff_secs(t_approve, t_exec) if t_approve and t_exec else None,
            "SPRINT": sprint_secs,
            "DoD": max(1, round(dod_ms / 1000)) if dod_ms > 0 else None,
            "MERGE": max(1, round(int_ms / 1000)) if int_ms > 0 else _diff_secs(t_merge, t_done),
            "DONE": _diff_secs(t_merge or active.created_at, t_done),
        }

    @staticmethod
    def _split_user_turn_attachments(text: str) -> tuple[str, list[str]]:
        """Split a user turn into prompt body text and attached image basenames."""
        if not text:
            return "", []
        match = re.search(r"(?:^|\n\n)Attached images:\s*\n", text, flags=re.IGNORECASE)
        if match is None:
            return text.strip(), []
        body = text[: match.start()].strip()
        attachments_raw = text[match.end() :]
        names: list[str] = []
        for line in attachments_raw.splitlines():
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
        """Load, fall back from legacy fields, cap, and filter conversation turns."""
        metrics = active.baseline_metrics or {}
        raw_turns = metrics.get("turns")
        turns = (
            [t for t in raw_turns if isinstance(t, dict)]
            if isinstance(raw_turns, list)
            else []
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
        """Render a right-aligned user turn including any attached image filenames."""
        items: list[RenderableType] = [
            Padding(Text("You ◂", style="bold #c4b5fd", justify="right"), (0, 2, 0, 0))
        ]
        body, attachment_names = self._split_user_turn_attachments(text)
        if body:
            items.append(
                Padding(Text(body, style="#e4e4e7", justify="right"), (0, 2, 0, 8))
            )
        for att_name in attachment_names:
            items.append(
                Padding(
                    Text(f"🖼 {att_name}", style="#c4b5fd", justify="right"),
                    (0, 2, 0, 8),
                )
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
        """Render a single status bullet line with state-aware color and shimmer."""
        low = shown_text.lower()
        failure_tokens = ("failed", "failure", "failing", "error", "escalat")
        success_tokens = (
            "verified",
            "passed",
            "passing",
            "merged",
            "complete",
            "completed",
        )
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
        """Append planner or executor assistant turn blocks and return the new section."""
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
        """Append shimmering 'Working' placeholder blocks for live orchestrator lanes."""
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
                self._shimmer_text(
                    "Working", self._shimmer_frame, dots=True, palette=palette
                )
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
            if active.status in (RunStatus.PLANNING, RunStatus.DOR_PENDING):
                _append_lane("planner")
            else:
                _append_lane("executor")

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
        """Append a status turn (header, task/worker sub-header, bullet) and return state."""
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
        """Append a planner-worker or task sub-header if changed; return cleaned text."""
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
        """Dispatch a single conversation turn to its role-specific renderer."""
        role = str(turn.get("role") or "assistant").lower()
        text = str(turn.get("text") or "").strip()
        if role == "divider":
            if blocks:
                blocks.append(Text(""))
            blocks.append(Rule(title=f" {text or 'New Round'} ", style="#22d3ee"))
            return None, None
        if role == "abort":
            blocks.append(Text(""))
            abort_txt = Text()
            abort_txt.append("⏹ ", style="bold #f38ba8")
            abort_txt.append(text or "User aborted run", style="bold #f38ba8")
            blocks.append(abort_txt)
            return None, None
        if role == "user":
            if blocks and (
                not isinstance(blocks[-1], Text) or blocks[-1].plain.strip()
            ):
                blocks.append(Text(""))
            blocks.extend(self._render_user_turn_blocks(text))
            return None, None
        task_id = str(turn.get("task_id") or "").strip()
        agent_raw = str(turn.get("agent") or "").strip().lower()
        if role == "status":
            return self._render_status_turn_blocks(
                blocks=blocks,
                section=section,
                current_task_id=current_task_id,
                agent_raw=agent_raw,
                text=text,
                task_id=task_id,
                task_titles=task_titles,
                task_status_by_id=task_status_by_id,
                seen_status_lanes=seen_status_lanes,
                is_live_tail=is_live_tail,
            )
        model_lbl = str(turn.get("model") or "").strip()
        next_section = self._render_assistant_turn_blocks(
            blocks=blocks,
            section=section,
            is_planner=(agent_raw == "planner" or model_lbl.lower() == "planner"),
            text=text,
            model_lbl=model_lbl,
            task_id=task_id,
            files_changed=turn.get("files_changed"),
        )
        return next_section, current_task_id

    def _build_conversation_blocks(self, active: RunRecord) -> list[RenderableType]:
        """Render persistent multi-turn conversation: Planner review, then Executor milestones & summary.

        Executor status updates are appended sequentially as separate lines (never replaced by
        only the latest update), grouped under an Executor section.
        """
        turns = self._load_visible_conversation_turns(active)
        if not turns:
            return []

        blocks: list[RenderableType] = [Text("Conversation", style="bold #71717a")]
        run_live = (
            not self._is_completed_run(active)
            and active.status
            not in (RunStatus.FAILED, RunStatus.ABORTED, RunStatus.AWAITING_APPROVAL)
            and not any(t.status == TaskStatus.ESCALATED for t in self.active_tasks)
        )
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
                blocks=blocks,
                turn=turn,
                section=section,
                current_task_id=current_task_id,
                task_titles=task_titles,
                task_status_by_id=task_status_by_id,
                seen_status_lanes=seen_status_lanes,
                is_live_tail=run_live and idx == last_status_idx,
            )
        if run_live:
            self._append_live_placeholder_blocks(blocks, active, seen_status_lanes, section)
        return blocks

    def _build_diff_tab(self, active: RunRecord) -> RenderableType:
        """Render an inline git diff viewer (stat + syntax-colored unified diff)."""
        repo = Path(active.repo_path or self.repo_path)
        hdr = Text()
        hdr.append("Diff  ·  ", style="bold #a78bfa")
        hdr.append(active.title or active.id, style="bold #f4f4f5")
        if active.pr_url:
            hdr.append("  ·  ", style="#52525b")
            hdr.append(active.pr_url, style="#60a5fa")

        if not repo.exists():
            return Group(hdr, Rule(style="#3f3f46"), Text("Repository path not found.", style="#71717a"))

        def _compute_diff_sync() -> tuple[str, str]:
            def _git(*args: str) -> str:
                try:
                    res = subprocess.run(
                        ["git", *args],
                        cwd=str(repo),
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        check=False,
                        timeout=5,
                    )
                    return res.stdout if res.returncode == 0 else ""
                except (OSError, subprocess.SubprocessError):
                    return ""

            diff_range = ""
            branch = (active.integration_branch or "").strip()
            base = (active.base_commit or "").strip()
            if (
                branch
                and branch not in ("fast", "pending")
                and base
                and base != "pending"
                and _git("rev-parse", "--verify", branch).strip()
            ):
                diff_range = f"{base}..{branch}"

            if diff_range:
                return _git("diff", diff_range), f"range {diff_range[:18]}"
            out = _git("diff", "HEAD")
            lbl = "working tree vs HEAD"
            if not out.strip() and base and base != "pending":
                out = _git("diff", f"{base}..HEAD")
                lbl = f"{base[:7]}..HEAD"
            return out, lbl

        diff_key = f"{active.id}:{active.integration_branch}:{active.base_commit}"
        now_diff = time.monotonic()
        cached_diff = self._diff_cache.get(diff_key)
        if self._injected_store is not None:
            patch_out, scope_lbl = _compute_diff_sync()
        elif cached_diff is not None and now_diff - cached_diff[0] <= 5.0:
            _, patch_out, scope_lbl = cached_diff
        else:
            if diff_key not in self._diff_fetch_inflight:
                self._diff_fetch_inflight.add(diff_key)

                async def _load_diff_async(k: str = diff_key) -> None:
                    try:
                        p_out, s_lbl = await asyncio.to_thread(_compute_diff_sync)
                        self._diff_cache[k] = (time.monotonic(), p_out, s_lbl)
                    finally:
                        self._diff_fetch_inflight.discard(k)
                        if self.is_mounted and self.active_tab == "diff":
                            self._render_live_board(force=True)

                self.run_worker(_load_diff_async(), exclusive=False)
            if cached_diff is not None:
                _, patch_out, scope_lbl = cached_diff
            else:
                return Group(
                    hdr,
                    Rule(style="#3f3f46"),
                    Padding(Text("Loading git diff…", style="#71717a"), (1, 0, 0, 2)),
                )

        blocks: list[RenderableType] = [
            hdr,
            Text(f"  Scope: {scope_lbl}", style="#71717a"),
            Rule(style="#3f3f46"),
        ]
        if not patch_out.strip():
            blocks.append(Text("  No diff changes detected for this run.", style="#71717a"))
            return Group(*blocks)

        files: list[dict[str, Any]] = []
        current_file: dict[str, Any] | None = None
        current_hunk: dict[str, Any] | None = None
        hunk_pat = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)$")
        for ln in patch_out.splitlines():
            if ln.startswith("diff --git "):
                parts = ln.split(" b/", 1)
                path = parts[1].strip() if len(parts) > 1 else ln[len("diff --git ") :].strip()
                current_file = {"path": path, "hunks": [], "add": 0, "del": 0}
                files.append(current_file)
                current_hunk = None
            elif ln.startswith("@@") and current_file is not None:
                m = hunk_pat.match(ln)
                old_ln = int(m.group(1)) if m else 1
                new_ln = int(m.group(2)) if m else 1
                current_hunk = {"header": ln, "old": old_ln, "new": new_ln, "lines": []}
                current_file["hunks"].append(current_hunk)
            elif ln.startswith(("+++ ", "--- ", "index ", "new file", "deleted file", "similarity ", "rename ")):
                if ln.startswith("+++ ") and not ln.startswith("+++ /dev/null"):
                    p = ln[4:].strip().removeprefix("b/")
                    if current_file is not None:
                        current_file["path"] = p
            elif current_hunk is not None and current_file is not None:
                if ln.startswith("+"):
                    current_hunk["lines"].append(("+", "", current_hunk["new"], ln[1:]))
                    current_hunk["new"] += 1
                    current_file["add"] += 1
                elif ln.startswith("-"):
                    current_hunk["lines"].append(("-", current_hunk["old"], "", ln[1:]))
                    current_hunk["old"] += 1
                    current_file["del"] += 1
                elif ln.startswith(" "):
                    current_hunk["lines"].append(
                        (" ", current_hunk["old"], current_hunk["new"], ln[1:])
                    )
                    current_hunk["old"] += 1
                    current_hunk["new"] += 1

        if not files:
            blocks.append(Text("  No diff changes detected for this run.", style="#71717a"))
            return Group(*blocks)

        total_add = sum(int(f["add"]) for f in files)
        total_del = sum(int(f["del"]) for f in files)
        sum_hdr = Text()
        sum_hdr.append("Changes", style="bold #f4f4f5")
        sum_hdr.append(f"  ·  {len(files)} file(s)  ", style="#71717a")
        sum_hdr.append(f"+{total_add}", style="bold #a6e3a1")
        sum_hdr.append("  ", style="#52525b")
        sum_hdr.append(f"-{total_del}", style="bold #f38ba8")
        blocks.append(sum_hdr)
        for fobj in files:
            row = Text()
            row.append("  ▎ ", style=_BRAND_PURPLE)
            row.append(str(fobj["path"]), style="#e4e4e7")
            row.append(f"   +{fobj['add']}", style="#a6e3a1")
            row.append(f"  -{fobj['del']}", style="#f38ba8")
            blocks.append(row)
        blocks.append(Rule(style="#3f3f46"))

        max_lines = 260
        rendered = 0
        total_lines = sum(
            len(hunk["lines"]) for fobj in files for hunk in fobj["hunks"]
        )
        for fobj in files:
            blocks.append(Text(""))
            file_hdr = Text()
            file_hdr.append("  ▎ ", style="bold #a78bfa")
            file_hdr.append(str(fobj["path"]), style="bold #f4f4f5")
            file_hdr.append(f"   +{fobj['add']}", style="#a6e3a1")
            file_hdr.append(f"  -{fobj['del']}", style="#f38ba8")
            blocks.append(file_hdr)
            for hunk in fobj["hunks"]:
                if rendered >= max_lines:
                    break
                blocks.append(Text(f"    {hunk['header']}", style="#60a5fa"))
                for marker, old_no, new_no, content in hunk["lines"]:
                    if rendered >= max_lines:
                        break
                    rendered += 1
                    old_str = f"{old_no:>4}" if old_no != "" else "    "
                    new_str = f"{new_no:>4}" if new_no != "" else "    "
                    if marker == "+":
                        line_txt = Text(no_wrap=True, overflow="ellipsis")
                        line_txt.append(f"  {old_str} {new_str} ", style="#3f6b55 on #102a1b")
                        line_txt.append(f"+{content}", style="#d1fae5 on #102a1b")
                    elif marker == "-":
                        line_txt = Text(no_wrap=True, overflow="ellipsis")
                        line_txt.append(f"  {old_str} {new_str} ", style="#7a3b47 on #2b1218")
                        line_txt.append(f"-{content}", style="#fecaca on #2b1218")
                    else:
                        line_txt = Text(no_wrap=True, overflow="ellipsis")
                        line_txt.append(f"  {old_str} {new_str} ", style="#3f3f46")
                        line_txt.append(f" {content}", style="#a1a1aa")
                    blocks.append(line_txt)
        if total_lines > max_lines:
            blocks.append(
                Text(
                    f"\n  … truncated ({total_lines - max_lines} more lines)",
                    style="#71717a",
                )
            )
        return Group(*blocks)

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
            st = self._shimmer_text(
                raw_status.rstrip(".…"),
                self._shimmer_frame,
                dots=True,
            )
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

    def _build_orchestrator_grid(
        self,
        active: RunRecord,
        avail_w: int,
    ) -> RenderableType | None:
        """Build the 3-column parallel Orchestrator view for Planning and Exec ∥ Tester."""
        metrics = active.baseline_metrics or {}
        is_fast = self._is_fast_run(active)
        cols = 3 if avail_w >= 90 else (2 if avail_w >= 58 else 1)
        blocks: list[RenderableType] = []

        # --- Fast Mode with no DAG tasks yet: show Beyonder Supreme Orchestrator splitting tasks ---
        if is_fast and not self.active_tasks:
            t_done = active.status == RunStatus.COMPLETED
            t_aborted = active.status in (RunStatus.ABORTED, RunStatus.FAILED)
            raw_hw = (
                metrics.get("holdouts_workers")
                if isinstance(metrics.get("holdouts_workers"), dict)
                else {}
            )
            raw_pw = (
                metrics.get("planning_workers")
                if isinstance(metrics.get("planning_workers"), dict)
                else {}
            )
            beyonder_msg = ""
            for k, v in raw_pw.items():
                if "beyonder" in str(k).lower() or "dag" in str(k).lower():
                    msg_s = str(v or "").strip()
                    if msg_s:
                        beyonder_msg = msg_s
            if not beyonder_msg and not raw_hw:
                beyonder_msg = (
                    "Stopped"
                    if t_aborted
                    else (
                        "Completed"
                        if t_done
                        else "Splitting request into parallel tasks for Tester ∥ Exec"
                    )
                )
            if beyonder_msg and not raw_hw:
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
                        self._shimmer_text(
                            beyonder_msg,
                            self._shimmer_frame,
                            dots=True,
                            palette="amber",
                        )
                    )
                blocks.append(b_hdr)
                blocks.append(Rule(style="#3f3f46"))
                t_idle = Text(justify="center")
                t_idle.append("○ ", style="#71717a")
                t_idle.append("Tester Orchestrator", style="bold #22d3ee")
                t_idle.append("  ·  ", style="#52525b")
                t_idle.append("Idle", style="#71717a")
                blocks.append(t_idle)
                blocks.append(Rule(style="#27272a"))
                e_idle = Text(justify="center")
                e_idle.append("○ ", style="#71717a")
                e_idle.append("Exec Orchestrator", style="bold #c4b5fd")
                e_idle.append("  ·  ", style="#52525b")
                e_idle.append("Idle", style="#71717a")
                blocks.append(e_idle)
                blocks.append(Rule(style="#3f3f46"))
                return Group(*blocks)
            post_phase = self._activity_indicator(active) is not None
            holdouts_status = str(metrics.get("holdouts_status") or "").strip().lower()
            orch_status: dict[str, str] = {}
            raw_orch = metrics.get("orchestrator_status")
            if isinstance(raw_orch, dict):
                for k, v in raw_orch.items():
                    lane = str(k).strip().lower()
                    msg = str(v or "").strip()
                    if lane in ("tester", "exec") and msg:
                        orch_status[lane] = msg
            orch_seq: dict[str, int] = {}
            raw_orch_seq = metrics.get("orchestrator_status_seq")
            if isinstance(raw_orch_seq, dict):
                for k, v in raw_orch_seq.items():
                    with contextlib.suppress(TypeError, ValueError):
                        orch_seq[str(k).strip().lower()] = int(v)
            worker_seq: dict[str, int] = {}
            raw_wseq = metrics.get("worker_status_seq")
            if isinstance(raw_wseq, dict):
                for k, v in raw_wseq.items():
                    with contextlib.suppress(TypeError, ValueError):
                        worker_seq[str(k)] = int(v)

            tester_map: dict[str, str] = {}
            exec_map: dict[str, str] = {}

            def _classify_worker(label: Any, value: Any) -> None:
                key = str(label).strip()
                low = key.lower()
                msg = str(value or "").strip()
                if not key or "title" in low or not msg:
                    return
                if is_orchestrator_worker_label(key):
                    lane = worker_lane(key)
                    orch_status.setdefault(lane, msg)
                    if lane not in orch_seq and key in worker_seq:
                        orch_seq[lane] = worker_seq[key]
                    return
                if worker_lane(key) == "tester":
                    tester_map[key] = msg
                else:
                    exec_map[key] = msg

            for k, v in raw_hw.items():
                _classify_worker(k, v)
            for k, v in raw_pw.items():
                _classify_worker(k, v)
            tester_items = list(tester_map.items())
            exec_items = list(exec_map.items())

            drafts = [
                d
                for d in (metrics.get("planned_tasks") or [])
                if isinstance(d, dict) and str(d.get("id") or "").strip()
            ]

            def _worker_is_done(msg: str) -> bool:
                if t_done or post_phase:
                    return True
                low_m = msg.lower()
                if "✓" in msg:
                    return True
                return bool(
                    re.search(
                        r"^\s*(?:done|passed|completed|finished|merged)\b|\b(?:tests?\s+passed|all\s+passed)\b",
                        low_m,
                    )
                )

            def _lane_status(
                lane: str,
                items: list[tuple[str, str]],
                lane_color: str,
                done_msg: str,
                *,
                allow_orch_when_empty: bool,
            ) -> tuple[str, str, str, bool]:
                """Derive lane header state dynamically from live worker/agent progress."""
                if t_aborted:
                    return "■", "#f38ba8", "Stopped", False
                if t_done or post_phase:
                    return "✓", "#a6e3a1", done_msg, False
                if items:
                    done_flags = [_worker_is_done(v) for _, v in items]
                    if all(done_flags):
                        return "✓", "#a6e3a1", done_msg, False
                    active_pairs = [
                        (k, v.strip(), worker_seq.get(k, 0))
                        for (k, v), is_done in zip(items, done_flags, strict=True)
                        if not is_done and v.strip()
                    ]
                    latest_worker = (
                        max(active_pairs, key=lambda item: item[2]) if active_pairs else None
                    )
                    orch_msg = orch_status.get(lane, "")
                    orch_order = orch_seq.get(lane, 0)
                    if orch_msg and (latest_worker is None or orch_order > latest_worker[2]):
                        return "●", lane_color, orch_msg, True
                    if latest_worker is not None:
                        return "●", lane_color, latest_worker[1], True
                    return "●", lane_color, "Working", True
                if lane == "tester":
                    # Shimmering fake Working state until the Tester Orchestrator spawns an agent.
                    return "●", lane_color, "Working", True
                orch_msg = orch_status.get(lane, "")
                if allow_orch_when_empty and orch_msg:
                    return "●", lane_color, orch_msg, True
                return "●", lane_color, "Working", True

            t_glyph, t_col, t_msg, t_shimmer = _lane_status(
                "tester",
                tester_items,
                "#22d3ee",
                "Tests passed",
                allow_orch_when_empty=False,
            )
            if holdouts_status == "ready" and not tester_items and not t_aborted and not t_done:
                t_glyph, t_col, t_msg, t_shimmer = "✓", "#a6e3a1", "Tests passed", False
            t_hdr = Text(justify="center")
            t_hdr.append(f"{t_glyph} ", style=f"bold {t_col}")
            t_hdr.append("Tester Orchestrator", style="bold #22d3ee")
            t_hdr.append(" · ", style="#52525b")
            if t_shimmer:
                t_hdr.append_text(
                    self._shimmer_text(
                        t_msg.rstrip(".…"), self._shimmer_frame, dots=True, palette="cyan"
                    )
                )
            else:
                t_hdr.append(t_msg, style=t_col)
            blocks.append(t_hdr)
            if tester_items:
                t_cards = [
                    self._orchestrator_card(
                        self._format_worker_label(str(k)),
                        "✓" if _worker_is_done(str(v)) else ("■" if t_aborted else "●"),
                        "#a6e3a1" if _worker_is_done(str(v)) else ("#f38ba8" if t_aborted else "#22d3ee"),
                        str(v),
                        title_color="#22d3ee",
                    )
                    for k, v in tester_items[-6:]
                ]
                blocks.append(Text(""))
                blocks.append(self._orchestrator_row(t_cards, min(cols, max(1, len(t_cards)))))

            blocks.append(Rule(style="#3f3f46"))
            e_glyph, e_col, e_msg, e_shimmer = _lane_status(
                "exec",
                exec_items,
                "#c4b5fd",
                "Completed",
                allow_orch_when_empty=True,
            )
            e_hdr = Text(justify="center")
            e_hdr.append(f"{e_glyph} ", style=f"bold {e_col}")
            e_hdr.append("Exec Orchestrator", style="bold #c4b5fd")
            e_hdr.append(" · ", style="#52525b")
            if e_shimmer:
                e_hdr.append_text(
                    self._shimmer_text(
                        e_msg.rstrip(".…"), self._shimmer_frame, dots=True, palette="purple"
                    )
                )
            else:
                e_hdr.append(e_msg, style=e_col)
            blocks.append(e_hdr)
            if exec_items:
                e_cards = [
                    self._orchestrator_card(
                        self._format_worker_label(str(k)),
                        "✓" if _worker_is_done(str(v)) else ("■" if t_aborted else "●"),
                        "#a6e3a1" if _worker_is_done(str(v)) else ("#f38ba8" if t_aborted else "#c4b5fd"),
                        str(v),
                        title_color="#c4b5fd",
                    )
                    for k, v in exec_items[-6:]
                ]
                blocks.append(Text(""))
                blocks.append(self._orchestrator_row(e_cards, min(cols, max(1, len(e_cards)))))
            elif drafts:
                e_cards = [
                    self._orchestrator_card(
                        f"Task {d.get('id')} agent",
                        "✓" if t_done else ("■" if t_aborted else "●"),
                        "#a6e3a1" if t_done else ("#f38ba8" if t_aborted else "#c4b5fd"),
                        str(d.get("title") or "Working"),
                        title_color="#c4b5fd",
                    )
                    for d in drafts[:6]
                ]
                blocks.append(Text(""))
                blocks.append(self._orchestrator_row(e_cards, min(cols, max(1, len(e_cards)))))
            return Group(*blocks)

        # --- Phase 1: Planning streaming pipeline (3 parallel lanes) ---
        is_aborted_plan = (
            active.status == RunStatus.ABORTED and not self.active_tasks
        )
        if active.status in (RunStatus.PLANNING, RunStatus.DOR_PENDING) or is_aborted_plan:
            raw_workers = metrics.get("planning_workers")
            workers = raw_workers if isinstance(raw_workers, dict) else {}

            def _find_worker(*needles: str) -> tuple[str, str]:
                for k, v in workers.items():
                    tokens = set(re.findall(r"[a-z]+", str(k).lower()))
                    if any(n in tokens for n in needles):
                        return str(k), str(v).strip()
                return "", ""

            _, story_msg = _find_worker("story")
            _, ac_msg = _find_worker("ac")
            _, dor_msg = _find_worker("dor", "dod")
            _, contract_msg = _find_worker("contract", "dag")
            _, lead_msg = _find_worker("lead")

            planned = [
                d
                for d in (metrics.get("planned_tasks") or [])
                if isinstance(d, dict) and str(d.get("id") or "").strip()
            ]
            fallback_msg = str(metrics.get("status_message") or metrics.get("plan_status") or "").strip()

            story_active = not is_aborted_plan and (
                bool(story_msg) or (not workers and active.status == RunStatus.PLANNING)
            )
            ac_active = not is_aborted_plan and bool(ac_msg)
            downstream_msg = dor_msg or contract_msg or (
                f"{len(planned)} task(s) drafted" if planned else ""
            )
            downstream_active = not is_aborted_plan and bool(dor_msg or contract_msg or planned)

            lead_active = active.status == RunStatus.PLANNING and not is_aborted_plan
            lead_txt = (
                "User aborted"
                if is_aborted_plan
                else (lead_msg or ("Coordinating stories, ACs & DAG" if lead_active else "Plan submitted"))
            )
            parent_hdr = Text(justify="center")
            lead_glyph = "■ " if is_aborted_plan else ("● " if lead_active else "✓ ")
            lead_style = (
                "bold #f38ba8"
                if is_aborted_plan
                else ("bold #c4b5fd" if lead_active else "bold #a6e3a1")
            )
            parent_hdr.append(lead_glyph, style=lead_style)
            parent_hdr.append("Plan Orchestrator", style=lead_style)
            parent_hdr.append(" · ", style="#52525b")
            if lead_active:
                parent_hdr.append_text(
                    self._shimmer_text(lead_txt.rstrip(".…"), self._shimmer_frame, dots=True)
                )
            else:
                parent_hdr.append(lead_txt, style="#f38ba8" if is_aborted_plan else "#a1a1aa")
            blocks.append(Text(""))

            cards = [
                self._orchestrator_card(
                    "Story agent",
                    "●" if story_active else "◌",
                    "#c4b5fd" if story_active else "#71717a",
                    story_msg or (fallback_msg if story_active and fallback_msg else "Inspecting repo…"),
                ),
                self._orchestrator_card(
                    "AC agent",
                    "●" if ac_active else "◌",
                    "#22d3ee" if ac_active else "#71717a",
                    ac_msg or "Waiting for story…",
                ),
                self._orchestrator_card(
                    "DoR & DAG agent",
                    "●" if downstream_active else "◌",
                    "#fbbf24" if downstream_active else "#71717a",
                    downstream_msg or "Waiting for ACs…",
                    detail=(
                        f"DAG: {', '.join(str(d.get('id')) for d in planned[:5])}"
                        if planned
                        else ""
                    ),
                ),
            ]
            blocks.append(self._orchestrator_row(cards, cols))
            return Group(parent_hdr, *blocks)

        # --- Phase 2: Post-approval parallel Exec ∥ Tester (up to 3 cards/row) ---
        if not self.active_tasks:
            return None

        ready_holdouts = {
            str(tid) for tid in (metrics.get("holdouts_ready_tasks") or []) if str(tid)
        }
        holdouts_status = str(metrics.get("holdouts_status") or "").strip().lower()
        holdouts_workers = (
            metrics.get("holdouts_workers")
            if isinstance(metrics.get("holdouts_workers"), dict)
            else {}
        )
        total_tasks = len(self.active_tasks)
        holdouts_ready_count = sum(1 for t in self.active_tasks if t.id in ready_holdouts)
        show_tester_lane = (
            holdouts_status in ("pending", "writing", "ready")
            or bool(holdouts_workers)
            or bool(ready_holdouts)
        )

        # Tester Orchestrator box (warm Plan thread)
        if show_tester_lane:
            tester_blocks: list[RenderableType] = []
            t_all_done = holdouts_ready_count == total_tasks and total_tasks > 0
            t_writing = holdouts_status in ("pending", "writing") and active.status in (
                RunStatus.RUNNING,
                RunStatus.INTEGRATING,
            )
            t_hdr = Text(justify="center")
            t_glyph = "✓" if t_all_done else ("●" if t_writing else "◌")
            t_col = "#a6e3a1" if t_all_done else ("#22d3ee" if t_writing else "#71717a")
            t_hdr.append(f"{t_glyph} ", style=f"bold {t_col}")
            t_hdr.append("Tester Orchestrator", style="bold #22d3ee")
            t_hdr.append(" · ", style="#52525b")
            t_summary = f"{holdouts_ready_count}/{total_tasks} holdouts ready"
            if t_writing:
                t_hdr.append_text(
                    self._shimmer_text(t_summary, self._shimmer_frame, dots=True)
                )
            else:
                t_hdr.append(t_summary, style="#a6e3a1" if t_all_done else "#a1a1aa")
            tester_blocks.append(t_hdr)
            tester_blocks.append(Text(""))

            tester_cards: list[RenderableType] = []
            for task in self.active_tasks[:9]:
                w_key = f"holdouts {task.id}"
                w_msg = str(holdouts_workers.get(w_key) or "").strip()
                if task.id in ready_holdouts:
                    glyph, color = "✓", "#a6e3a1"
                    st_line = w_msg or "Holdout tests ready"
                    badge = "ready ✓"
                    badge_col = "#a6e3a1"
                elif t_writing:
                    glyph, color = "●", "#22d3ee"
                    st_line = w_msg or f"Writing holdouts for {task.id}"
                    badge = ""
                    badge_col = "#22d3ee"
                else:
                    glyph, color = "◌", "#71717a"
                    st_line = w_msg or "Starts after approval"
                    badge = ""
                    badge_col = "#52525b"
                tester_cards.append(
                    self._orchestrator_card(
                        f"Holdouts {task.id} agent",
                        glyph,
                        color,
                        st_line,
                        badge=badge,
                        badge_color=badge_col,
                    )
                )
            tester_blocks.append(self._orchestrator_row(tester_cards, cols))
            blocks.append(Group(*tester_blocks))

        # Exec Orchestrator box (isolated Exec thread)
        exec_blocks: list[RenderableType] = []
        active_exec = sum(
            1 for t in self.active_tasks if t.status == TaskStatus.IN_PROGRESS
        )
        merged_exec = sum(1 for t in self.active_tasks if t.status == TaskStatus.MERGED)
        e_all_done = merged_exec == total_tasks and total_tasks > 0
        e_lead_msg = (
            f"{merged_exec}/{total_tasks} tasks merged"
            if e_all_done
            else (
                f"{active_exec} active · {merged_exec}/{total_tasks} merged"
            )
        )
        e_hdr = Text(justify="center")
        e_glyph = "✓" if e_all_done else ("●" if active_exec else "◌")
        e_col = "#a6e3a1" if e_all_done else ("#c4b5fd" if active_exec else "#71717a")
        e_hdr.append(f"{e_glyph} Exec Orchestrator", style=f"bold {e_col}")
        e_hdr.append(" · ", style="#52525b")
        if active_exec and not e_all_done:
            e_hdr.append_text(
                self._shimmer_text(e_lead_msg, self._shimmer_frame, dots=True)
            )
        else:
            e_hdr.append(e_lead_msg, style="#a6e3a1" if e_all_done else "#a1a1aa")
        exec_blocks.append(e_hdr)
        exec_blocks.append(Text(""))

        exec_cards: list[RenderableType] = []
        for task in self.active_tasks[:9]:
            msg = (task.status_message or "").strip()
            waiting_h = "waiting for holdout" in msg.lower()
            if task.status == TaskStatus.MERGED:
                glyph, color = "✓", "#a6e3a1"
                st_line = msg or "Merged"
                badge, badge_col = "merged ✓", "#a6e3a1"
            elif task.status == TaskStatus.VERIFIED:
                glyph, color = "✓", "#22d3ee"
                st_line = msg or "Verified — ready to merge"
                badge, badge_col = "verified ✓", "#a6e3a1"
            elif task.status == TaskStatus.ESCALATED:
                glyph, color = "✗", "#f38ba8"
                st_line = msg or "Escalated for fix"
                badge, badge_col = "needs fix", "#f38ba8"
            elif waiting_h:
                glyph, color = "◌", "#fbbf24"
                st_line = msg
                badge, badge_col = "waiting on holdouts", "#fbbf24"
            elif task.status == TaskStatus.IN_PROGRESS:
                glyph, color = "●", "#c4b5fd"
                st_line = msg or (task.title or "Implementing")
                badge, badge_col = "working", "#c4b5fd"
            elif task.status == TaskStatus.READY:
                glyph, color = "◌", "#c4b5fd"
                st_line = task.title or "Ready to claim"
                badge, badge_col = "READY", "#c4b5fd"
            else:
                glyph, color = "·", "#52525b"
                st_line = task.title or task.status.value
                badge, badge_col = task.status.value, "#52525b"
            exec_cards.append(
                self._orchestrator_card(
                    f"Task {task.id} agent",
                    glyph,
                    color,
                    st_line,
                    badge=badge,
                    badge_color=badge_col,
                )
            )
        exec_blocks.append(self._orchestrator_row(exec_cards, cols))
        if blocks:
            blocks.append(Rule(style="#3f3f46"))
        blocks.append(Group(*exec_blocks))
        return Group(*blocks)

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

    def _build_overview_parts(
        self, active: RunRecord
    ) -> tuple[RenderableType, RenderableType | None]:
        pct, stages = self._pipeline_stages(active)
        run_heading = active.title or active.id
        stage_secs = self._stage_seconds(active)

        metrics = active.baseline_metrics or {}
        pr_merged = bool(metrics.get("pr_merged"))
        aborted_by_user = bool(
            metrics.get("aborted_by_user") or active.status == RunStatus.ABORTED
        )
        activity_indicator = self._activity_indicator(active)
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
            stages = [
                (stage_key, ("fail" if stage_st == "active" else stage_st))
                for stage_key, stage_st in stages
            ]
            for stage_key, copy in list(stage_copy.items()):
                pending_lbl, active_lbl, done_lbl, _fail_lbl = copy
                stage_copy[stage_key] = (
                    pending_lbl,
                    active_lbl,
                    done_lbl,
                    "Aborted by user",
                )
        current_stage_lbl = (
            "User aborted"
            if aborted_by_user
            else ("Completed" if active.status == RunStatus.COMPLETED else "Pending")
        )
        current_stage_style = (
            "#f38ba8"
            if aborted_by_user
            else ("#a6e3a1" if active.status == RunStatus.COMPLETED else "#71717a")
        )
        if not aborted_by_user:
            for key, st in stages:
                _, active_lbl, _, fail_lbl = stage_copy.get(
                    key, (key, key, key, f"{key} failed")
                )
                if st == "fail":
                    current_stage_lbl = fail_lbl
                    current_stage_style = "#f38ba8"
                    break
                if st == "active":
                    dots = "." * ((self._shimmer_frame // 2) % 3 + 1)
                    current_stage_lbl = f"{active_lbl}{dots}"
                    current_stage_style = "#c4b5fd"
                    break

        if activity_indicator is not None and not aborted_by_user:
            current_stage_lbl = activity_indicator[0]
            current_stage_style = activity_indicator[1]

        is_fast = self._is_fast_run(active)
        bar_color = (
            "#f38ba8"
            if aborted_by_user or active.status == RunStatus.FAILED
            else (
                "#a6e3a1"
                if active.status == RunStatus.COMPLETED
                else ("#fbbf24" if is_fast else _BRAND_PURPLE)
            )
        )
        title_line = Text(no_wrap=False)
        if is_fast:
            title_line.append("⚡ ", style="bold #fbbf24")
        title_pending = (
            not bool(metrics.get("title_generated"))
            and (
                active.status == RunStatus.PLANNING
                or (is_fast and active.status == RunStatus.RUNNING)
            )
        )
        if title_pending:
            title_line.append_text(
                self._shimmer_text(
                    "Generating title",
                    self._shimmer_frame,
                    dots=True,
                )
            )
        else:
            title_line.append(run_heading, style="bold #f4f4f5")
        iteration = max(1, int(metrics.get("iteration") or 1))
        if iteration > 1:
            title_line.append("  ·  ", style="#52525b")
            title_line.append(f"Round {iteration}", style="bold #22d3ee")
        if is_fast:
            title_line.append("  ·  ", style="#52525b")
            title_line.append("FAST", style="bold #fbbf24")
        title_line.append("  ·  ", style="#52525b")
        title_line.append(current_stage_lbl, style=current_stage_style)

        try:
            board_w = self.query_one("#live-board").size.width
            avail_w = max(24, board_w - 4) if board_w > 0 else max(24, self.size.width - 28)
        except Exception:  # noqa: BLE001
            avail_w = 100
        bar_w = max(16, min(40, avail_w - 16))
        filled = max(0, min(bar_w, round(bar_w * (pct / 100.0))))
        elapsed_start = active.created_at
        if iteration > 1 and metrics.get("round_started_at"):
            with contextlib.suppress(ValueError, TypeError):
                elapsed_start = datetime.fromisoformat(str(metrics["round_started_at"]))
        run_elapsed = self._format_elapsed(
            elapsed_start,
            active.updated_at if self._is_completed_run(active) else None,
        )
        bar_line = Text(no_wrap=True)
        is_active_bar = (
            not aborted_by_user
            and active.status not in (RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.ABORTED)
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
        bar_line.append(
            run_elapsed,
            style="#a1a1aa" if not self._is_completed_run(active) else "#52525b",
        )
        if aborted_by_user:
            bar_line.append("  ·  ", style="#3f3f46")
            bar_line.append("⏹ aborted", style="bold #f38ba8")
        header_txt = Group(title_line, bar_line)
        activity_hdr = Text()
        activity_hdr.append("Activity", style="bold #71717a")
        activity_hdr.append("  ·  ", style="#3f3f46")
        activity_hdr.append(
            run_elapsed,
            style="#a1a1aa" if not self._is_completed_run(active) else "#52525b",
        )
        pipeline_lines: list[RenderableType] = [activity_hdr]
        if aborted_by_user:
            abort_line = Text()
            abort_line.append("  ⏹ ", style="bold #f38ba8")
            abort_line.append("User aborted run", style="bold #f38ba8")
            pipeline_lines.append(abort_line)
        col_w = 24
        for key, st in stages:
            pending_lbl, active_lbl, done_lbl, fail_lbl = stage_copy.get(
                key, (key, f"{key}", key, f"{key} failed")
            )
            secs = stage_secs.get(key)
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
                pad = max(1, col_w - len(shimmer.plain))
                if sec_str:
                    line.append(" " * pad + sec_str, style="#a1a1aa")
            elif st == "fail":
                line.append("  ✗ ", style="bold #f38ba8")
                line.append(fail_lbl.ljust(col_w), style="bold #f38ba8")
                if sec_str:
                    line.append(sec_str, style="#52525b")
            else:
                line.append("  · ", style="#3f3f46")
                line.append(pending_lbl, style="#52525b")
            pipeline_lines.append(line)
            if key == "SPRINT":
                workers = [
                    t
                    for t in self.active_tasks
                    if t.status
                    in (TaskStatus.IN_PROGRESS, TaskStatus.VERIFIED, TaskStatus.ESCALATED)
                ]
                if workers:
                    worker_hdr = Text()
                    worker_hdr.append("    ⚡ ", style="bold #c4b5fd")
                    noun = "subagent" if len(workers) == 1 else "subagents"
                    shimmer = self._shimmer_text(
                        f"{len(workers)} {noun} active", self._shimmer_frame, dots=False
                    )
                    worker_hdr.append_text(shimmer)
                    pipeline_lines.append(worker_hdr)
                    for worker in workers[:6]:
                        if worker.status == TaskStatus.VERIFIED:
                            glyph, w_color = "✓", "#22d3ee"
                        elif worker.status == TaskStatus.ESCALATED:
                            glyph, w_color = "!", "#f38ba8"
                        else:
                            glyph, w_color = "●", "#c4b5fd"
                        w_line = Text(no_wrap=True, overflow="ellipsis")
                        w_line.append(f"      {glyph} ", style=f"bold {w_color}")
                        w_line.append(worker.id, style="bold #e4e4e7")
                        title_txt = (worker.title or "").strip()
                        if title_txt:
                            w_line.append(f" · {title_txt}", style="#e4e4e7")
                        w_msg = (worker.status_message or "").strip()
                        if w_msg:
                            w_line.append(" — ", style="#52525b")
                            w_line.append(w_msg, style="#a1a1aa")
                        pipeline_lines.append(w_line)
            if key == "PLAN" and st in ("active", "fail"):
                live_plan_msg = str(
                    metrics.get("status_message") or metrics.get("plan_status") or ""
                ).strip()
                plan_tid = str(metrics.get("plan_thread_id") or "").strip()
                if live_plan_msg or plan_tid:
                    sub = Text()
                    sub.append("    ╰ ", style="#3f3f46")
                    if live_plan_msg:
                        if st == "active":
                            sub.append_text(
                                self._shimmer_text(live_plan_msg, self._shimmer_frame, dots=False)
                            )
                        else:
                            sub.append(
                                live_plan_msg,
                                style="#f38ba8",
                            )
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
                        wline.append(
                            f"[{self._format_worker_label(str(wlabel))}] ",
                            style="bold #c4b5fd",
                        )
                        wline.append(str(wmsg), style="#a1a1aa")
                        pipeline_lines.append(wline)
            elif key == "EXEC" and (st in ("active", "fail") or (st == "done" and active.status == RunStatus.RUNNING)):
                live_exec_msg = str(metrics.get("exec_status") or "").strip()
                exec_tid = str(metrics.get("exec_thread_id") or "").strip()
                if live_exec_msg or exec_tid:
                    sub = Text()
                    sub.append("    ╰ ", style="#3f3f46")
                    if live_exec_msg:
                        if st == "fail":
                            sub.append(live_exec_msg, style="#f38ba8")
                        else:
                            sub.append_text(
                                self._shimmer_text(live_exec_msg, self._shimmer_frame, dots=False)
                            )
                    if exec_tid and exec_tid[:12] not in live_exec_msg:
                        if live_exec_msg:
                            sub.append(" · ", style="#52525b")
                        short_tid = exec_tid if len(exec_tid) <= 18 else f"{exec_tid[:15]}…"
                        sub.append(f"Exec thread {short_tid}", style="#71717a")
                    pipeline_lines.append(sub)

        event_types = {str(getattr(ev, "event_type", "")) for ev in self.active_events}
        recording_active = bool(
            activity_indicator is not None and activity_indicator[1] == "#fbbf24"
        )
        creating_pr_active = bool(
            activity_indicator is not None and "Creating PR" in activity_indicator[0]
        )
        demo_recorded = bool(
            metrics.get("demo_recorded")
            or "demos_recorded" in event_types
            or "demo_recorded" in event_types
        )
        pr_created = bool(
            active.pr_url
            or "run_completed" in event_types
            or "pr_created" in event_types
        )
        show_video_activity = bool(
            demo_recorded
            or recording_active
            or (
                not aborted_by_user
                and (
                    self._demo_video_enabled
                    or "pr_video_recording" in event_types
                    or "demos_recorded" in event_types
                )
            )
        )
        show_pr_activity = bool(
            pr_created
            or creating_pr_active
            or (
                not aborted_by_user
                and (
                    "pr_creating" in event_types
                    or active.status in (RunStatus.INTEGRATING, RunStatus.COMPLETED)
                )
            )
        )
        pr_activity_lines: list[Text] = []
        if show_video_activity and not recording_active:
            video_line = Text()
            if demo_recorded:
                video_line.append("  ✓ ", style="#a6e3a1")
                video_line.append("Recorded PR video".ljust(col_w), style="#d4d4d8")
            elif active.status == RunStatus.COMPLETED:
                video_line.append("  · ", style="#3f3f46")
                video_line.append("No PR video", style="#52525b")
            else:
                video_line.append("  · ", style="#3f3f46")
                video_line.append("Record PR video", style="#52525b")
            pr_activity_lines.append(video_line)
        if show_pr_activity:
            pr_line = Text()
            if creating_pr_active:
                pr_line.append("  ● ", style="bold #c4b5fd")
                pr_line.append("Creating PR…", style="bold #c4b5fd")
            elif pr_created:
                pr_line.append("  ✓ ", style="#a6e3a1")
                pr_line.append("Created PR".ljust(col_w), style="#d4d4d8")
            elif active.status == RunStatus.COMPLETED:
                pr_line.append("  ✗ ", style="bold #f38ba8")
                pr_line.append("PR not created", style="bold #f38ba8")
            else:
                pr_line.append("  · ", style="#3f3f46")
                pr_line.append("Create PR", style="#52525b")
            pr_activity_lines.append(pr_line)
        if pr_activity_lines:
            if len(pipeline_lines) > 1:
                final_stage_line = pipeline_lines.pop()
                pipeline_lines.extend(pr_activity_lines)
                pipeline_lines.append(final_stage_line)
            else:
                pipeline_lines.extend(pr_activity_lines)

        orchestrator_view = self._build_orchestrator_grid(active, avail_w)
        rail_tbl: RenderableType = (
            orchestrator_view if orchestrator_view is not None else Group(*pipeline_lines)
        )
        workers_map = metrics.get("planning_workers")
        pr_vid_worker = (
            str(workers_map.get("pr-video") or "").strip()
            if isinstance(workers_map, dict)
            else ""
        )
        pr_vid_active = bool(pr_vid_worker and not pr_vid_worker.startswith("✓"))
        demo_caption = str(
            (pr_vid_worker if pr_vid_active else "") or metrics.get("demo_status") or ""
        ).strip()
        recording_blocks = (
            self._build_recording_status_blocks(demo_caption) if recording_active else []
        )

        if is_fast and not self.active_tasks:
            fast_task_blocks: list[RenderableType] = [
                Rule(style="#3f3f46"),
                Text("Tasks", style="bold #71717a"),
            ]
            metrics_fast = active.baseline_metrics or {}
            post_phase_fast = self._activity_indicator(active) is not None
            run_done_fast = self._is_completed_run(active) and active.status == RunStatus.COMPLETED
            raw_workers_fast = metrics_fast.get("planning_workers") or {}

            def _is_tester_key(val: str) -> bool:
                low = val.lower()
                return any(tok in low for tok in ("test", "holdout", "qa"))

            def _task_msg_done(msg: str) -> bool:
                if run_done_fast or post_phase_fast or "✓" in msg:
                    return True
                return bool(
                    re.search(
                        r"^\s*(?:done|passed|completed|finished|merged)\b|\b(?:tests?\s+passed|all\s+passed)\b",
                        msg.lower(),
                    )
                )

            drafts = [
                d
                for d in (metrics_fast.get("planned_tasks") or [])
                if isinstance(d, dict) and str(d.get("id") or "").strip()
            ]
            worker_status_by_key: dict[tuple[str, str], str] = {}
            if isinstance(raw_workers_fast, dict):
                for wk, wv in raw_workers_fast.items():
                    wk_str = str(wk).strip()
                    if not wk_str:
                        continue
                    if is_orchestrator_worker_label(wk_str):
                        continue
                    grp = "tester" if _is_tester_key(wk_str) else "exec"
                    m_tid = re.search(r"\b(T\d+)\b", wk_str, flags=re.IGNORECASE)
                    row_id = m_tid.group(1).upper() if m_tid else self._format_worker_label(wk_str)
                    worker_status_by_key[(grp, row_id)] = str(wv or "").strip()

            tester_rows: list[tuple[str, str, bool]] = []
            exec_rows: list[tuple[str, str, bool]] = []
            seen_row_keys: set[tuple[str, str]] = set()

            for draft in drafts:
                d_agent = str(draft.get("agent") or "exec").strip().lower()
                grp = "tester" if _is_tester_key(d_agent) else "exec"
                row_id = str(draft.get("id") or "").strip().upper()
                if (grp, row_id) in seen_row_keys:
                    continue
                seen_row_keys.add((grp, row_id))
                d_title = str(draft.get("title") or "").strip()
                live_msg = worker_status_by_key.get((grp, row_id), d_title)
                row = (row_id, d_title or row_id, _task_msg_done(live_msg))
                if grp == "tester":
                    tester_rows.append(row)
                else:
                    exec_rows.append(row)

            for (grp, row_id), wv_str in worker_status_by_key.items():
                if "beyonder" in row_id.lower():
                    continue
                if (grp, row_id) in seen_row_keys:
                    continue
                seen_row_keys.add((grp, row_id))
                row = (row_id, wv_str or row_id, _task_msg_done(wv_str))
                if grp == "tester":
                    tester_rows.append(row)
                else:
                    exec_rows.append(row)

            def _append_task_group(heading: str, color: str, rows: list[tuple[str, str, bool]]) -> None:
                if not rows:
                    return
                fast_task_blocks.append(Text(heading, style=f"bold {color}"))
                for rid, rtitle, rdone in rows:
                    d_row = Table.grid(expand=True)
                    d_row.add_column(ratio=1, justify="left", no_wrap=True)
                    d_row.add_column(justify="right", no_wrap=True)
                    d_left = Text()
                    d_left.append("  ")
                    d_left.append("✓ " if rdone else "● ", style="#a6e3a1" if rdone else color)
                    clean_rtitle = rtitle.lstrip("✓ ").strip() or rtitle
                    d_left.append(f"{rid} ", style=f"bold {color}")
                    d_left.append(clean_rtitle, style="#f4f4f5")
                    d_right = Text(no_wrap=True, overflow="ellipsis")
                    d_right.append("  done" if rdone else "  working", style="#a6e3a1" if rdone else color)
                    d_row.add_row(d_left, d_right)
                    fast_task_blocks.append(d_row)

            if tester_rows or exec_rows:
                _append_task_group("Tester", "#22d3ee", tester_rows)
                if tester_rows and exec_rows:
                    fast_task_blocks.append(Text(""))
                _append_task_group("Exec", "#c4b5fd", exec_rows)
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
                fast_task_blocks.append(ph)
            convo_blocks = self._build_conversation_blocks(active)
            tail_fast: list[RenderableType] = []
            if convo_blocks:
                tail_fast.extend([Rule(style="#3f3f46"), *convo_blocks])
            top_fast = Group(header_txt, Text(""), rail_tbl, *recording_blocks)
            bottom_fast = Group(*fast_task_blocks, *tail_fast)
            return top_fast, bottom_fast

        gate_ms_by_task: dict[str, int] = {}
        for g in self.active_gates:
            if g.task_id:
                gate_ms_by_task[g.task_id] = gate_ms_by_task.get(g.task_id, 0) + g.duration_ms

        task_blocks: list[RenderableType] = [Text("Tasks", style="bold #71717a")]
        planned_drafts = [
            draft
            for draft in ((active.baseline_metrics or {}).get("planned_tasks") or [])
            if isinstance(draft, dict) and str(draft.get("id") or "").strip()
        ]
        show_planned_drafts = (
            active.status in (RunStatus.PLANNING, RunStatus.DOR_PENDING)
            and (bool(planned_drafts) or not self.active_tasks)
        )
        if show_planned_drafts:
            if not planned_drafts:
                placeholder = Text()
                placeholder.append("  ✦ ", style="#c4b5fd")
                placeholder.append_text(
                    self._shimmer_text(
                        "Plan Orchestrator is drafting tasks",
                        self._shimmer_frame,
                        dots=True,
                        palette="purple",
                    )
                )
                task_blocks.append(placeholder)
            for idx_d, draft in enumerate(planned_drafts):
                draft_id = str(draft.get("id") or "").strip()
                draft_title = str(draft.get("title") or "").strip()
                draft_row = Table.grid(expand=True)
                draft_row.add_column(ratio=1, justify="left", no_wrap=True)
                draft_row.add_column(justify="right", no_wrap=True)
                d_left = Text()
                d_left.append("◐ ", style="#c4b5fd")
                d_left.append(f"{draft_id} ", style="bold #e4e4e7")
                d_left.append(draft_title, style="#f4f4f5")
                d_right = Text(no_wrap=True, overflow="ellipsis")
                d_right.append("drafted", style="#c4b5fd")
                draft_row.add_row(d_left, d_right)
                task_blocks.append(draft_row)
                if idx_d < len(planned_drafts) - 1:
                    task_blocks.append(Text(""))
        display_tasks = [] if show_planned_drafts else self.active_tasks
        if display_tasks:
            ready_holdouts = {
                str(t)
                for t in (metrics.get("holdouts_ready_tasks") or [])
                if str(t)
            }
            holdouts_all_ready = (
                str(metrics.get("holdouts_status") or "").strip().lower() == "ready"
            )
            tester_done = bool(metrics.get("orchestrator_tester_done"))
            tester_ok = bool(metrics.get("orchestrator_tester_ok"))
            tester_active = bool(
                metrics.get("tester_thread_id")
                or (
                    isinstance(metrics.get("orchestrator_workers"), dict)
                    and "tester" in (metrics.get("orchestrator_workers") or {})
                )
            )
            show_tester_group = active.status in (
                RunStatus.RUNNING,
                RunStatus.INTEGRATING,
                RunStatus.COMPLETED,
                RunStatus.FAILED,
                RunStatus.ABORTED,
            ) and (
                tester_active
                or bool(ready_holdouts)
                or holdouts_all_ready
                or tester_done
            )
            if show_tester_group:
                task_blocks.append(Text("Tester", style="bold #22d3ee"))
                for idx_h, task in enumerate(display_tasks):
                    h_ready = holdouts_all_ready or task.id in ready_holdouts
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
                            self._shimmer_text(
                                h_msg.rstrip(".…"),
                                self._shimmer_frame,
                                dots=True,
                                palette="cyan",
                            )
                        )
                    else:
                        h_right.append(h_msg, style=h_color)
                    h_row.add_row(h_left, h_right)
                    task_blocks.append(h_row)
                    if idx_h < len(display_tasks) - 1:
                        task_blocks.append(Text(""))
                task_blocks.append(Text(""))
                task_blocks.append(Text("Exec", style="bold #c4b5fd"))
            else:
                task_blocks.append(Text("Exec", style="bold #c4b5fd"))

        for idx_t, task in enumerate(display_tasks):
            if task.status == TaskStatus.MERGED:
                glyph, color, state_label = "✓", "#a6e3a1", "merged"
            elif task.status == TaskStatus.VERIFIED:
                glyph, color, state_label = "✓", _BRAND_PURPLE, "verified"
            elif task.status == TaskStatus.IN_PROGRESS:
                glyph, color, state_label = "●", "#c4b5fd", "working"
            elif task.status == TaskStatus.READY:
                glyph, color, state_label = "◐", "#c4b5fd", "ready"
            elif task.status in (TaskStatus.ESCALATED, TaskStatus.FAILED):
                glyph, color, state_label = "!", "#f38ba8", task.status.value
            else:
                glyph, color, state_label = "○", "#52525b", task.status.value

            if task.started_at is not None:
                end_ts = None if task.status == TaskStatus.IN_PROGRESS else task.updated_at
                elapsed_str = self._format_elapsed(task.started_at, end_ts)
            elif task.id in gate_ms_by_task:
                elapsed_str = f"{max(1, round(gate_ms_by_task[task.id] / 1000))}s"
            else:
                elapsed_str = "—"

            row_tbl = Table.grid(expand=True)
            row_tbl.add_column(ratio=1, justify="left", no_wrap=True)
            row_tbl.add_column(justify="right", no_wrap=True)

            t_left = Text()
            t_left.append("  ")
            t_left.append(f"{glyph} ", style=color)
            t_left.append(f"{task.id} ", style="bold #c4b5fd")
            t_left.append(task.title, style="#f4f4f5")

            status_msg = task.status_message.strip()
            if not status_msg:
                if task.status == TaskStatus.MERGED:
                    status_msg = "Merged"
                elif task.status == TaskStatus.VERIFIED:
                    status_msg = "Passed checks"
                elif task.status == TaskStatus.IN_PROGRESS:
                    status_msg = "Working…"
                elif task.status == TaskStatus.READY:
                    status_msg = "Ready"
                else:
                    status_msg = state_label
            elif not pr_merged and status_msg.lower() == "completed & merged":
                status_msg = "Merged"

            t_right = Text(no_wrap=True, overflow="ellipsis")
            if task.status == TaskStatus.IN_PROGRESS:
                t_right.append_text(
                    self._shimmer_text(
                        status_msg.rstrip(".…"),
                        self._shimmer_frame,
                        dots=True,
                    )
                )
            else:
                t_right.append(
                    status_msg,
                    style=color if task.status != TaskStatus.PENDING else "#71717a",
                )
            if elapsed_str and elapsed_str != "—":
                t_right.append(f"  {elapsed_str}", style="#52525b")
            row_tbl.add_row(t_left, t_right)
            task_blocks.append(row_tbl)
            if task.depends_on:
                dep_line = Text(no_wrap=True, overflow="ellipsis")
                dep_line.append("  ↳ ", style="#3f3f46")
                dep_line.append("depends on ", style="#71717a")
                dep_line.append(", ".join(task.depends_on), style="#a1a1aa")
                task_blocks.append(dep_line)
            if idx_t < len(display_tasks) - 1:
                task_blocks.append(Text(""))

        convo_blocks = self._build_conversation_blocks(active)
        tail: list[RenderableType] = []
        if convo_blocks:
            tail.extend([Rule(style="#3f3f46"), *convo_blocks])
        top = Group(header_txt, Text(""), rail_tbl, *recording_blocks)
        bottom = Group(Rule(style="#8b5cf6"), *task_blocks, *tail)
        return top, bottom

    @staticmethod
    def _format_worker_label(raw_label: str) -> str:
        """Format planning/exec worker labels (renaming 'lead' -> 'Plan Orchestrator')."""
        label = " ".join(str(raw_label or "").strip().split())
        if not label:
            return ""
        low = label.lower()
        if low in ("lead", "lead agent", "plan lead", "planner lead"):
            return "Plan Orchestrator"
        if low in ("tester", "tester lead"):
            return "Tester Orchestrator"
        if low in ("exec", "executor", "exec lead"):
            return "Exec Orchestrator"
        if low.endswith("agent"):
            return label[0].upper() + label[1:]
        return f"{label[0].upper() + label[1:]} agent"

    @staticmethod
    def _humanize_text(text: str) -> str:
        """Strip ANSI escape sequences, markdown inline backticks, pytest separator bars, and extra whitespace."""
        cleaned = _strip_ansi(text)
        cleaned = re.sub(r"={3,}", " ", cleaned)
        cleaned = cleaned.replace("`", "")
        cleaned = re.sub(r"\s+", " ", cleaned)
        return cleaned.strip()

    @staticmethod
    def _humanize_check_result(chk: CheckResult) -> str:
        """Return a plain-English single-line result with no banners or exit-code jargon."""
        passed_messages = {
            "dag_validation": "Task plan is ordered cleanly with no conflicts",
            "parallel_file_overlap": "Parallel tasks work on separate areas without overlap",
            "holdouts_present": "Acceptance checks are ready",
            "bugfix_red_first": "Confirmed the issue reproduces before applying the fix",
            "lint": "Code quality checks passed",
        }
        if chk.passed and chk.name in passed_messages:
            return passed_messages[chk.name]

        raw = (
            (_strip_ansi(chk.stdout).strip() or _strip_ansi(chk.stderr).strip())
            if chk.passed
            else (_strip_ansi(chk.stdout).strip() + "\n" + _strip_ansi(chk.stderr).strip()).strip()
        )
        meaningful = [
            ln.strip()
            for ln in raw.splitlines()
            if ln.strip() and not set(ln.strip()) <= {"=", "-", "^", "."}
        ]
        if not meaningful:
            return "Passed" if chk.passed else "Check did not pass"

        chosen: str | None = None
        if chk.passed:
            for ln in reversed(meaningful):
                if re.search(r"\b\d+\s+passed\b", ln, re.IGNORECASE):
                    chosen = ln
                    break
            if chosen is None:
                chosen = meaningful[-1]
        else:
            for ln in reversed(meaningful):
                low = ln.lower()
                if any(tok in low for tok in ("failed", "error", "fail:", "exception")):
                    chosen = ln
                    break
            if chosen is None:
                chosen = meaningful[-1]

        result = MachinaTUI._humanize_text(chosen)
        if not result:
            return "Passed" if chk.passed else "Check did not pass"
        max_len = 90 if chk.passed else 100
        if len(result) > max_len:
            result = result[: max_len - 1] + "…"
        return result

    def _live_check_states(
        self, gate_type: GateType, task_id: str | None = None
    ) -> dict[str, tuple[str, bool | None]]:
        """Derive real per-check running/done states from audit events (oldest first)."""
        indexed = list(enumerate(self.active_events))
        if any(ev.id is not None for _, ev in indexed):
            ordered = sorted(
                indexed,
                key=lambda pair: (
                    pair[1].id is None,
                    pair[1].id if pair[1].id is not None else 0,
                    pair[0],
                ),
            )
        elif any(ev.created_at is not None for _, ev in indexed):
            ordered = sorted(
                indexed,
                key=lambda pair: (
                    pair[1].created_at is None,
                    pair[1].created_at.timestamp() if pair[1].created_at is not None else 0.0,
                    pair[0],
                ),
            )
        else:
            ordered = indexed

        states: dict[str, tuple[str, bool | None]] = {}
        for _, ev in ordered:
            if ev.event_type not in ("gate_check_started", "gate_check_finished"):
                continue
            payload = ev.payload or {}
            if payload.get("gate_type") != gate_type.value:
                continue
            if task_id is not None and ev.task_id != task_id:
                continue
            check_name = payload.get("check") or payload.get("name")
            if not check_name:
                continue
            if ev.event_type == "gate_check_started":
                states[str(check_name)] = ("running", None)
            else:
                states[str(check_name)] = ("done", bool(payload.get("passed", True)))
        return states

    @staticmethod
    def _sort_gates_oldest_first(gates: list[GateRunRecord]) -> list[GateRunRecord]:
        """Sort gates chronologically (oldest first) by `created_at` when present; preserve order otherwise."""
        if not any(g.created_at is not None for g in gates):
            return list(gates)
        return [
            g
            for _, g in sorted(
                enumerate(gates),
                key=lambda item: (
                    item[1].created_at is not None,
                    item[1].created_at.timestamp() if item[1].created_at is not None else 0.0,
                    item[0],
                ),
            )
        ]

    def _resolve_ac_proofs(
        self, active: RunRecord | None = None
    ) -> dict[str, tuple[str, str]]:
        """Map each AC id to `(status, proof_text)` from live agent updates + DoD/holdout checks."""
        if active is not None and active.status in (
            RunStatus.PLANNING,
            RunStatus.DOR_PENDING,
            RunStatus.AWAITING_APPROVAL,
        ):
            return {
                ac.id: ("pending", "Waiting for verification")
                for story in self.active_stories
                for ac in story.acceptance_criteria
            }
        live_ac: dict[str, tuple[str, str]] = {}
        if active is not None:
            turns = [
                t
                for t in ((active.baseline_metrics or {}).get("turns") or [])
                if isinstance(t, dict)
            ]
            ac_ids = [
                ac.id for story in self.active_stories for ac in story.acceptance_criteria
            ]
            failed_ac_by_task: dict[str, set[str]] = {}

            def _verified_proof(clean_text: str) -> str:
                if clean_text.lower().startswith("verified"):
                    return clean_text
                return f"Verified — {clean_text}" if clean_text else "Verified"

            for turn in turns:
                if str(turn.get("role") or "").lower() != "status":
                    continue
                if str(turn.get("agent") or "").lower() == "planner":
                    continue
                turn_text = str(turn.get("text") or "").strip()
                if not turn_text:
                    continue
                turn_task = str(turn.get("task_id") or "").strip()
                low = turn_text.lower()
                clean = self._humanize_text(turn_text)
                matched_any = False
                for ac_id in ac_ids:
                    pat = re.compile(
                        rf"(?<![a-z0-9]){re.escape(ac_id.lower())}(?![a-z0-9])"
                    )
                    if not pat.search(low):
                        continue
                    matched_any = True
                    if any(
                        tok in low
                        for tok in ("failed", "failure", "failing", "error", "not verified")
                    ):
                        live_ac[ac_id] = ("failed", f"Failed — {clean}")
                        if turn_task:
                            failed_ac_by_task.setdefault(turn_task, set()).add(ac_id)
                    elif any(
                        tok in low
                        for tok in (
                            "verified",
                            "passed",
                            "passing",
                            "complete",
                            "completed",
                            "confirmed",
                        )
                    ):
                        live_ac[ac_id] = ("passed", _verified_proof(clean))
                        failed_ac_by_task.get(turn_task, set()).discard(ac_id)
                    elif any(
                        tok in low for tok in ("verifying", "checking", "validating", "testing")
                    ):
                        live_ac[ac_id] = ("verifying", clean)
                turn_has_failure = any(
                    tok in low for tok in ("failed", "failure", "failing", "error")
                )
                retrying_turn = any(
                    tok in low
                    for tok in (
                        "retrying",
                        "fixing",
                        "reviewing feedback",
                        "checking quality",
                        "re-verify",
                        "attempt",
                    )
                )
                if not turn_has_failure and retrying_turn and failed_ac_by_task:
                    task_keys = [turn_task] if turn_task else list(failed_ac_by_task)
                    for task_key in task_keys:
                        for failed_id in list(failed_ac_by_task.get(task_key, set())):
                            live_ac[failed_id] = ("verifying", f"Retrying — {clean}")
                if (
                    turn_task
                    and not matched_any
                    and not turn_has_failure
                    and any(
                        tok in low
                        for tok in ("verified", "passed", "ready to merge", "complete", "completed")
                    )
                ):
                    for failed_id in list(failed_ac_by_task.pop(turn_task, set())):
                        live_ac[failed_id] = ("passed", _verified_proof(clean))

        dod_by_task: dict[str, list[GateRunRecord]] = {}
        int_gates: list[GateRunRecord] = []
        for g in self.active_gates:
            if g.gate_type == GateType.DOD:
                dod_by_task.setdefault(g.task_id or "", []).append(g)
            elif g.gate_type == GateType.INTEGRATION:
                int_gates.append(g)

        latest_gates: list[GateRunRecord] = []
        superseded_gates: list[GateRunRecord] = []
        for task_gates in dod_by_task.values():
            ordered = self._sort_gates_oldest_first(task_gates)
            latest_gates.append(ordered[-1])
            superseded_gates.extend(ordered[:-1])
        if int_gates:
            ordered_int = self._sort_gates_oldest_first(int_gates)
            latest_gates.append(ordered_int[-1])
            superseded_gates.extend(ordered_int[:-1])

        latest_gates = list(reversed(self._sort_gates_oldest_first(latest_gates)))
        holdout_checks = [
            chk for g in latest_gates for chk in g.checks if chk.name == "holdout"
        ]
        superseded_holdout_checks = [
            chk for g in superseded_gates for chk in g.checks if chk.name == "holdout"
        ]

        dod_live = self._live_check_states(GateType.DOD)
        has_any_check_started = any(
            ev.event_type == "gate_check_started" for ev in self.active_events
        )
        holdout_live = dod_live.get("holdout")
        verifying_now = not holdout_checks and (
            (holdout_live is not None and holdout_live[0] == "running")
            or (not has_any_check_started and self._is_verifying_now())
        )

        def _match_ac_in_check(chk: CheckResult, pattern: re.Pattern[str]) -> tuple[str, str] | None:
            lines = (chk.stdout + "\n" + chk.stderr).splitlines()
            matched_passed: str | None = None
            matched_failed: str | None = None
            for raw_ln in lines:
                ln = raw_ln.strip()
                if not ln or not pattern.search(ln.lower()):
                    continue
                upper = ln.upper()
                clean_ln = self._humanize_text(ln)
                if "FAILED" in upper or "ERROR" in upper:
                    matched_failed = f"Failed — {clean_ln}" if clean_ln else "Failed acceptance check"
                    break
                if "PASSED" in upper and matched_passed is None:
                    matched_passed = f"Verified — {clean_ln}" if clean_ln else "Verified by acceptance check"
            if matched_failed is not None:
                return ("failed", matched_failed)
            if matched_passed is not None:
                return ("passed", matched_passed)
            return None

        proofs: dict[str, tuple[str, str]] = {}
        fallback_verifying_used = False
        for story in self.active_stories:
            for ac in story.acceptance_criteria:
                pattern = re.compile(rf"(?<![a-z0-9]){re.escape(ac.id.lower())}(?![a-z0-9])")
                resolved: tuple[str, str] | None = None

                for chk in holdout_checks:
                    resolved = _match_ac_in_check(chk, pattern)
                    if resolved is not None:
                        break

                live = live_ac.get(ac.id)
                if resolved is None:
                    if live is not None:
                        resolved = live
                    elif verifying_now and not fallback_verifying_used:
                        resolved = ("verifying", "Checking acceptance criteria…")
                        fallback_verifying_used = True
                    elif holdout_checks:
                        latest = holdout_checks[0]
                        if latest.passed:
                            summary_lines = [
                                ln.strip()
                                for ln in latest.stdout.splitlines()
                                if ln.strip() and not set(ln.strip()) <= {"=", "-", "^", "."}
                            ]
                            summary = ""
                            for ln in reversed(summary_lines):
                                if re.search(r"\b\d+\s+passed\b", ln, re.IGNORECASE):
                                    summary = self._humanize_text(ln)
                                    break
                            if not summary and summary_lines:
                                summary = self._humanize_text(summary_lines[-1])
                            if summary:
                                resolved = ("passed", f"Verified — {summary}")
                            else:
                                resolved = ("passed", "Verified by acceptance check")
                        else:
                            reason = self._humanize_check_result(latest)
                            resolved = (
                                "failed",
                                f"Failed — {reason}" if reason != "Check did not pass" else "Failed acceptance check",
                            )
                    else:
                        resolved = ("pending", "Waiting for verification")
                elif (
                    resolved[0] == "failed"
                    and live is not None
                    and live[0] == "passed"
                ):
                    resolved = live

                if resolved[0] == "passed" and superseded_holdout_checks:
                    previously_failed = any(
                        (match := _match_ac_in_check(chk, pattern)) is not None
                        and match[0] == "failed"
                        for chk in superseded_holdout_checks
                    )
                    if previously_failed:
                        resolved = ("passed", f"{resolved[1]} (previously failed)")

                proofs[ac.id] = resolved
        return proofs

    def _build_stories_tab(self, active: RunRecord) -> RenderableType:
        if self._is_fast_run(active) and not self.active_stories:
            return Text(
                "⚡ Fast Mode burst — planning and user stories were skipped.",
                style="#fbbf24",
            )
        blocks: list[RenderableType] = []
        if not self.active_stories:
            return Text("No user stories recorded for this run.", style="#52525b")

        proofs = self._resolve_ac_proofs(active)
        for idx, story in enumerate(self.active_stories):
            story_states = [
                proofs.get(ac.id, ("pending", ""))[0] for ac in story.acceptance_criteria
            ]
            if story_states and all(st == "passed" for st in story_states):
                story_status = "passed"
            elif any(st == "failed" for st in story_states):
                story_status = "failed"
            elif any(st in ("passed", "verifying") for st in story_states):
                story_status = "verifying"
            else:
                story_status = "pending"

            s_hdr = Text()
            s_hdr.append(f"{story.id}  ", style=f"bold {_BRAND_PURPLE}")
            s_hdr.append(self._humanize_text(story.title), style="bold #f4f4f5")
            if story_status == "passed":
                s_hdr.append("   ✓ Verified", style="bold #a6e3a1")
            elif story_status == "failed":
                s_hdr.append("   ✗ Failed", style="bold #f38ba8")
            elif story_status == "verifying":
                s_hdr.append("   ")
                s_hdr.append_text(
                    self._shimmer_text(
                        "✦ Verifying…", self._shimmer_frame, dots=False, palette="cyan"
                    )
                )
            else:
                s_hdr.append("   ○ Pending", style="#71717a")
            blocks.append(s_hdr)
            blocks.append(
                Padding(Text(self._humanize_text(story.story_text), style="#a1a1aa"), (0, 0, 1, 4))
            )

            if story.acceptance_criteria:
                tbl = Table(
                    box=box.ROUNDED,
                    border_style="#8b5cf6",
                    header_style="bold #c4b5fd",
                    show_lines=True,
                    pad_edge=True,
                    padding=(0, 1),
                    expand=True,
                )
                tbl.add_column("AC", no_wrap=True)
                tbl.add_column("Given", ratio=1, style="#d4d4d8")
                tbl.add_column("When", ratio=1, style="#d4d4d8")
                tbl.add_column("Then", ratio=2, style="#f4f4f5")
                tbl.add_column("Proof", ratio=1, style="#a1a1aa")
                for ac in story.acceptance_criteria:
                    status, proof = proofs.get(ac.id, ("pending", "Waiting for verification"))
                    if status == "passed":
                        ac_cell = Text(f"✓ {ac.id}", style="bold #a6e3a1")
                        proof_cell = Text(proof, style="#a6e3a1")
                    elif status == "failed":
                        ac_cell = Text(f"✗ {ac.id}", style="bold #f38ba8")
                        proof_cell = Text(proof, style="#f38ba8")
                    elif status == "verifying":
                        ac_cell = Text()
                        ac_cell.append_text(
                            self._shimmer_text(
                                f"✦ {ac.id}", self._shimmer_frame, dots=False, palette="cyan"
                            )
                        )
                        proof_cell = self._shimmer_text(
                            proof, self._shimmer_frame, dots=False, palette="cyan"
                        )
                    else:
                        ac_cell = Text(f"○ {ac.id}", style="#71717a")
                        proof_cell = Text(proof, style="#71717a")
                    tbl.add_row(
                        ac_cell,
                        self._humanize_text(ac.given),
                        self._humanize_text(ac.when),
                        self._humanize_text(ac.then),
                        proof_cell,
                    )
                blocks.append(tbl)
            if idx < len(self.active_stories) - 1:
                blocks.append(Rule(style="#7c3aed"))

        return Group(*blocks)

    @staticmethod
    def _fmt_ms(ms: int) -> str:
        if ms < 1000:
            return f"{ms}ms"
        return f"{ms / 1000:.1f}s"

    @staticmethod
    def _extract_failure_lines(trace: str) -> list[str]:
        clean_trace = _strip_ansi(trace)
        useful = [
            ln.strip()
            for ln in clean_trace.splitlines()
            if ln.strip()
            and not set(ln.strip()) <= {"=", "-", "^", "."}
            and not ln.strip().startswith("===")
            and not ln.strip().startswith("Traceback (most recent call last)")
        ]
        summary_lines = [
            ln for ln in useful if ln.startswith(("FAIL:", "ERROR:", "FAILED "))
        ]
        for ln in useful:
            if (
                "Error:" in ln
                or ln.startswith(("E ", "AssertionError"))
                or "Exception:" in ln
            ) and ln not in summary_lines:
                summary_lines.append(ln)
        return (summary_lines or useful[-3:])[:4]

    @staticmethod
    def _check_statement(name: str, command: str) -> str:
        """Return a concise human-readable DoR/DoD statement for a check."""
        statements = {
            "dag_validation": "Task DAG is acyclic with valid dependencies",
            "parallel_file_overlap": "Parallel tasks have no overlapping allowed_files",
            "holdouts_present": "Hidden holdout tests exist for verification",
            "bugfix_red_first": "Holdout tests reproduce the bug before the fix is applied",
            "baseline_test": "Baseline repo tests pass inside Docker before work starts",
            "test": "Repository test suite passes inside Docker",
            "holdout": "Hidden :ro holdout acceptance tests pass inside Docker",
            "lint": "Linter checks pass with zero errors",
            "typecheck": "Static type checks pass",
            "build": "Project builds cleanly",
        }
        return statements.get(name, command.strip() if command.strip() else name.replace("_", " "))

    @staticmethod
    def _format_check_command(command: str) -> str:
        cmd = command.strip()
        if not cmd or cmd == "validate_dag":
            return ""
        normalized = cmd.replace("\\", "/")
        if cmd.startswith("ls ") and "/holdouts" in normalized:
            return "ls .machina/runs/<id>/holdouts"
        return cmd

    @staticmethod
    def _summarize_check_proof(chk: CheckResult) -> str:
        raw = _strip_ansi(chk.stdout).strip() or _strip_ansi(chk.stderr).strip()
        if not raw:
            return ""
        meaningful = [
            ln.strip()
            for ln in raw.splitlines()
            if ln.strip() and not set(ln.strip()) <= {"=", "-", "^", "."}
        ]
        if not meaningful:
            return ""
        last_line = meaningful[-1]
        if len(last_line) > 90:
            last_line = last_line[:89] + "…"
        if chk.exit_code is not None:
            return f"{last_line} (exit {chk.exit_code})"
        return last_line

    _GATE_STATEMENTS: ClassVar[dict[str, str]] = {
        "dag_validation": "Work is broken into clear, ordered tasks with no conflicts",
        "parallel_file_overlap": "Parallel tasks cover separate areas (no collisions)",
        "holdouts_present": "Acceptance criteria have verification checks ready",
        "baseline_test": "The app is healthy before changes begin",
        "bugfix_red_first": "The issue is confirmed to reproduce before fixing",
        "lint": "Quality & style standards are met",
        "test": "Existing behavior is unbroken",
        "holdout": "Every acceptance criterion is verified",
        "typecheck": "Static checks are clean",
        "build": "The project builds cleanly",
    }

    @staticmethod
    def _expected_dor_checks(profile: RunProfile) -> list[str]:
        """Return the planned Definition of Ready check names for a run profile."""
        checks = [
            "dag_validation",
            "parallel_file_overlap",
            "holdouts_present",
            "baseline_test",
        ]
        if profile == RunProfile.BUGFIX:
            checks.append("bugfix_red_first")
        return checks

    @staticmethod
    def _expected_dod_checks() -> list[str]:
        """Return the planned Definition of Done check names for a task."""
        return ["lint", "test", "holdout"]

    @classmethod
    def _gate_plain_statement(cls, chk: CheckResult) -> str:
        """Return a plain-English checklist statement for a DoR/DoD gate check."""
        stmt = cls._GATE_STATEMENTS.get(chk.name)
        if stmt:
            return stmt
        humanized = cls._humanize_text(chk.name.replace("_", " "))
        if humanized:
            return humanized[0].upper() + humanized[1:]
        return "Verification check"

    def _build_gates_tab(self, active: RunRecord) -> RenderableType:
        if self._is_fast_run(active) and not self.active_gates:
            return Text(
                "⚡ Fast Mode burst — DoR & DoD verification gates were skipped.",
                style="#fbbf24",
            )
        blocks: list[RenderableType] = []

        dor_gates = [g for g in self.active_gates if g.gate_type == GateType.DOR]
        dod_gates = [g for g in self.active_gates if g.gate_type == GateType.DOD]
        int_gates = [g for g in self.active_gates if g.gate_type == GateType.INTEGRATION]
        task_titles = {t.id: t.title for t in self.active_tasks}

        def _append_checklist_items(gate: GateRunRecord, *, is_previous: bool = False) -> None:
            for chk in gate.checks:
                c_glyph = "✓" if chk.passed else "✗"
                if is_previous:
                    c_style = "#86efac" if chk.passed else "#f38ba8"
                    stmt_style = "#a1a1aa" if chk.passed else "#e4e4e7"
                    note_style = "#71717a" if chk.passed else "#fca5a5"
                else:
                    c_style = "#a6e3a1" if chk.passed else "#f38ba8"
                    stmt_style = "#e4e4e7" if chk.passed else "bold #f4f4f5"
                    note_style = "#71717a" if chk.passed else "#f38ba8"
                item_line = Text()
                item_line.append(f"{c_glyph} ", style=c_style)
                item_line.append(self._gate_plain_statement(chk), style=stmt_style)
                blocks.append(Padding(item_line, (0, 0, 0, 2)))
                note = self._humanize_check_result(chk)
                if note:
                    blocks.append(Padding(Text(note, style=note_style), (0, 0, 0, 4)))
            if gate.scope_warnings:
                blocks.append(
                    Padding(
                        Text(
                            f"! scope: {', '.join(gate.scope_warnings)}",
                            style="#fbbf24" if is_previous else "#f59e0b",
                        ),
                        (0, 0, 0, 2),
                    )
                )
            if not gate.passed and gate.sanitized_trace:
                trace_style = "#fca5a5" if is_previous else "#f38ba8"
                for ln in self._extract_failure_lines(gate.sanitized_trace):
                    clean_ln = self._humanize_text(ln)
                    if clean_ln:
                        blocks.append(
                            Padding(
                                Text(f"╰ {clean_ln[:100]}", style=trace_style),
                                (0, 0, 0, 4),
                            )
                        )

        def _append_attempts(gates: list[GateRunRecord]) -> GateRunRecord:
            ordered = self._sort_gates_oldest_first(gates)
            total = len(ordered)
            if total == 1:
                _append_checklist_items(ordered[0], is_previous=False)
                return ordered[0]
            for idx in range(total - 1, -1, -1):
                attempt_num = idx + 1
                is_latest = idx == total - 1
                gate = ordered[idx]
                if not is_latest:
                    blocks.append(Padding(Text("─" * 56, style="#27272a"), (1, 0, 0, 2)))
                hdr = Text()
                if is_latest:
                    hdr.append(f"Attempt {attempt_num} — Latest", style="bold #f4f4f5")
                    hdr.append(" · ", style="#52525b")
                    if gate.passed:
                        hdr.append("✓ Passed", style="bold #a6e3a1")
                    else:
                        hdr.append("✗ Failed", style="bold #f38ba8")
                else:
                    hdr.append(
                        f"Attempt {attempt_num} — Previous attempt",
                        style="bold #a1a1aa",
                    )
                    hdr.append(" · ", style="#52525b")
                    if gate.passed:
                        hdr.append("✓ Passed", style="#86efac")
                    else:
                        hdr.append("✗ Failed", style="#f38ba8")
                blocks.append(Padding(hdr, (0, 0, 0, 2)))
                _append_checklist_items(gate, is_previous=not is_latest)
            return ordered[-1]

        metrics = active.baseline_metrics or {}
        dor_items = [
            str(item).strip()
            for item in (metrics.get("definition_of_ready") or [])
            if str(item).strip()
        ]
        dod_items = [
            str(item).strip()
            for item in (metrics.get("definition_of_done") or [])
            if str(item).strip()
        ]
        plan_confirmed = active.status in (
            RunStatus.RUNNING,
            RunStatus.INTEGRATING,
            RunStatus.COMPLETED,
        )
        plan_not_approved = active.status in (
            RunStatus.ABORTED,
            RunStatus.FAILED,
            RunStatus.DOR_FAILED,
        )
        all_done = active.status == RunStatus.COMPLETED or (
            bool(self.active_tasks)
            and all(
                t.status in (TaskStatus.VERIFIED, TaskStatus.MERGED) for t in self.active_tasks
            )
        )

        blocks.append(Text("Definition of Ready", style="bold #f4f4f5"))
        blocks.append(
            Text("Request-specific readiness criteria defined by the Planning Agent:", style="#71717a")
        )
        if dor_items:
            dor_tbl = Table(
                box=box.ROUNDED,
                border_style="#8b5cf6",
                header_style="bold #c4b5fd",
                show_lines=True,
                pad_edge=True,
                padding=(0, 1),
                expand=True,
            )
            dor_tbl.add_column("#", justify="right", style="#71717a", no_wrap=True)
            dor_tbl.add_column("Readiness criterion", ratio=1, style="#e4e4e7")
            dor_tbl.add_column("Status", no_wrap=True)
            for idx, item in enumerate(dor_items, start=1):
                if plan_confirmed:
                    status_cell = Text("✓ Passed", style="bold #a6e3a1")
                elif plan_not_approved:
                    status_cell = Text("✗ Not approved", style="bold #f38ba8")
                else:
                    status_cell = Text("○ Pending", style="#71717a")
                dor_tbl.add_row(str(idx), item, status_cell)
            blocks.append(dor_tbl)
        elif dor_gates:
            _append_attempts(dor_gates)
        else:
            blocks.append(
                Padding(
                    Text("The Planning Agent did not provide Definition of Ready items.", style="#71717a"),
                    (0, 0, 0, 2),
                )
            )
        if plan_confirmed:
            dor_signoff = Text(
                "Sign-off: Passed — plan confirmed by user · stories are ready to be worked on",
                style="#a6e3a1",
            )
        elif plan_not_approved:
            dor_signoff = Text("Sign-off: Not approved — plan was not confirmed", style="#f38ba8")
        elif active.status == RunStatus.AWAITING_APPROVAL:
            dor_signoff = Text(
                "Sign-off: Ready for your review — click Confirm to mark stories ready",
                style="#c4b5fd",
            )
        elif active.status == RunStatus.DOR_PENDING:
            dor_signoff = Text("Sign-off: Preparing plan for review…", style="#c4b5fd")
        else:
            dor_signoff = Text("Sign-off: Waiting for plan review", style="#71717a")
        blocks.append(Padding(dor_signoff, (1, 0, 1, 2)))

        blocks.append(Text("Definition of Done", style="bold #f4f4f5"))
        blocks.append(
            Text("Request-specific completion criteria defined by the Planning Agent:", style="#71717a")
        )
        if dod_items:
            ac_proofs = self._resolve_ac_proofs(active)
            ac_status_by_lower = {
                ac_id.lower(): status for ac_id, (status, _) in ac_proofs.items()
            }
            check_passed: dict[str, bool] = {}
            for gate in self._sort_gates_oldest_first(self.active_gates):
                if gate.gate_type == GateType.DOD:
                    for chk in gate.checks:
                        check_passed[chk.name] = chk.passed
            verifying_now = self._is_verifying_now() or any(
                t.status == TaskStatus.IN_PROGRESS for t in self.active_tasks
            )
            retrying_now = any(
                t.status == TaskStatus.IN_PROGRESS
                and (
                    t.attempts > 0
                    or any(
                        tok in (t.status_message or "").lower()
                        for tok in ("retrying", "fixing", "reviewing feedback")
                    )
                )
                for t in self.active_tasks
            )

            def _dod_item_live_state(item: str) -> str:
                if all_done:
                    return "passed"
                if not plan_confirmed:
                    return "pending"
                refs = re.findall(r"AC-\d+", item, flags=re.IGNORECASE)
                if refs:
                    states = [
                        ac_status_by_lower.get(ref.lower(), "pending") for ref in refs
                    ]
                    if any(s == "failed" for s in states):
                        return "failed"
                    if states and all(s == "passed" for s in states):
                        return "passed"
                    if any(s in ("passed", "verifying") for s in states):
                        return "verifying"
                    return "pending"
                low = item.lower()
                for keyword, check_name in (
                    ("holdout", "holdout"),
                    ("lint", "lint"),
                    ("ruff", "lint"),
                    ("unit test", "test"),
                    ("pytest", "test"),
                    ("typecheck", "typecheck"),
                    ("build", "build"),
                ):
                    if keyword in low and check_name in check_passed:
                        if check_passed[check_name]:
                            return "passed"
                        return "retrying" if retrying_now else "failed"
                if retrying_now:
                    return "retrying"
                if verifying_now:
                    return "verifying"
                return "pending"

            dod_tbl = Table(
                box=box.ROUNDED,
                border_style="#8b5cf6",
                header_style="bold #c4b5fd",
                show_lines=True,
                pad_edge=True,
                padding=(0, 1),
                expand=True,
            )
            dod_tbl.add_column("#", justify="right", style="#71717a", no_wrap=True)
            dod_tbl.add_column("Completion criterion", ratio=1, style="#d4d4d8")
            dod_tbl.add_column("Status", no_wrap=True)
            for idx, item in enumerate(dod_items, start=1):
                st = _dod_item_live_state(item)
                if st == "passed":
                    item_cell = Text(item, style="#e4e4e7")
                    status_cell = Text("✓ Verified", style="bold #a6e3a1")
                elif st == "failed":
                    item_cell = Text(item, style="bold #f4f4f5")
                    status_cell = Text("✗ Failed", style="bold #f38ba8")
                elif st == "verifying":
                    item_cell = Text()
                    item_cell.append_text(
                        self._shimmer_text(
                            item, self._shimmer_frame, dots=False, palette="cyan"
                        )
                    )
                    status_cell = self._shimmer_text(
                        "✦ Verifying", self._shimmer_frame, dots=False, palette="cyan"
                    )
                elif st == "retrying":
                    item_cell = Text()
                    item_cell.append_text(
                        self._shimmer_text(
                            item, self._shimmer_frame, dots=False, palette="cyan"
                        )
                    )
                    status_cell = self._shimmer_text(
                        "↻ Retrying", self._shimmer_frame, dots=False, palette="cyan"
                    )
                else:
                    item_cell = Text(item, style="#a1a1aa")
                    status_cell = Text("○ Pending", style="#71717a")
                dod_tbl.add_row(str(idx), item_cell, status_cell)
            blocks.append(dod_tbl)
        elif not dod_gates:
            blocks.append(
                Padding(
                    Text("The Planning Agent did not provide Definition of Done items.", style="#71717a"),
                    (0, 0, 0, 2),
                )
            )
        if dod_items:
            if all_done:
                blocks.append(
                    Padding(Text("Sign-off: Complete & verified", style="#a6e3a1"), (1, 0, 0, 2))
                )
            elif plan_confirmed:
                blocks.append(
                    Padding(
                        Text(
                            (
                                "Sign-off: Retrying after verification failure — fixes in progress"
                                if retrying_now
                                else "Sign-off: Verification in progress — per-task results appear below"
                            ),
                            style="#c4b5fd",
                        ),
                        (1, 0, 0, 2),
                    )
                )
            else:
                blocks.append(
                    Padding(
                        Text("Sign-off: Waiting for your confirmation", style="#71717a"),
                        (1, 0, 0, 2),
                    )
                )

        grouped: dict[str, list[GateRunRecord]] = {}
        for g in dod_gates:
            key = g.task_id or "Verification"
            grouped.setdefault(key, []).append(g)

        for task_id, gates in grouped.items():
            blocks.append(Text(""))
            title = task_titles.get(task_id)
            heading = f"{task_id} — {title}" if title else task_id
            blocks.append(Padding(Text(heading, style="bold #c4b5fd"), (0, 0, 0, 2)))
            latest_dod = _append_attempts(gates)
            if latest_dod.passed:
                task_signoff = Text("Sign-off: Complete & delivered", style="#a6e3a1")
            else:
                task_signoff = Text("Sign-off: Not ready — resolve items above", style="#f38ba8")
            blocks.append(Padding(task_signoff, (1, 0, 0, 2)))

        blocks.append(Text(""))
        blocks.append(Text("Integration", style="bold #f4f4f5"))
        if int_gates:
            latest_int = _append_attempts(int_gates)
            int_signoff = (
                Text("Sign-off: Integrated cleanly", style="#a6e3a1")
                if latest_int.passed
                else Text("Sign-off: Integration failed", style="#f38ba8")
            )
        elif active.status == RunStatus.COMPLETED:
            int_signoff = Text("Sign-off: Complete & integrated", style="#a6e3a1")
        elif self._is_merging_now(active):
            int_signoff = Text("Sign-off: Merging & verifying…", style="#c4b5fd")
        else:
            int_signoff = Text("Sign-off: Waiting for integration gate", style="#71717a")
        blocks.append(Padding(int_signoff, (1, 0, 0, 2)))

        return Group(*blocks)

    @staticmethod
    def _summarize_event_payload(payload: dict[str, Any]) -> str:
        if not payload:
            return ""
        if "demos" in payload:
            demos = payload["demos"]
            if isinstance(demos, list) and demos:
                notes_parts = [
                    MachinaTUI._humanize_text(str(d["notes"]))
                    for d in demos
                    if isinstance(d, dict) and d.get("notes")
                ]
                if notes_parts:
                    return "; ".join(notes_parts)[:70]
                return "Walkthrough video recorded"
            return "No walkthrough video recorded"
        if payload.get("message"):
            return MachinaTUI._humanize_text(str(payload["message"]))[:70]
        if "merged_sha" in payload:
            sha = str(payload["merged_sha"] or "").strip()
            return f"Merged commit {sha[:7]}" if sha else "Merged into integration branch"
        if "ready_tasks" in payload and isinstance(payload["ready_tasks"], list):
            return f"ready: {', '.join(str(t) for t in payload['ready_tasks'])}"
        if "branch_name" in payload:
            return ""
        if "branch" in payload:
            return str(payload["branch"])
        if "profile" in payload and "task_count" in payload:
            cnt = payload["task_count"]
            noun = "task" if cnt == 1 else "tasks"
            return f"{payload['profile']} · {cnt} {noun}"
        if "report_path" in payload:
            pr = payload.get("pr_url")
            return f"PR {pr}" if pr else "report saved"
        if "attempt" in payload:
            warns = payload.get("scope_warnings") or []
            base = f"attempt {payload['attempt']}"
            if warns:
                base += f" · {len(warns)} scope warn"
            return base
        if "passed" in payload:
            return "passed" if payload["passed"] else "failed"
        if "approved" in payload:
            return "approved" if payload["approved"] else "rejected"
        if "reason" in payload:
            return MachinaTUI._humanize_text(str(payload["reason"]))[:70]
        if "gate_id" in payload:
            return "Verification check recorded"
        parts: list[str] = []
        for k, v in payload.items():
            if len(parts) >= 2:
                break
            if v is None or isinstance(v, (dict, list)):
                continue
            if k == "duration_ms" and isinstance(v, (int, float)) and not isinstance(v, bool):
                parts.append(MachinaTUI._fmt_ms(int(v)))
            else:
                val = MachinaTUI._humanize_text(str(v))
                if val and not any(ch in val for ch in ("{", "[", "}")):
                    parts.append(f"{k}={val}")
        return " · ".join(parts)[:70]

    @staticmethod
    def _format_event_label(event_type: str) -> str:
        label = event_type.replace("_", " ").capitalize()
        for raw, fixed in (
            ("Dor ", "DoR "),
            ("Dod ", "DoD "),
            (" dor ", " DoR "),
            (" dod ", " DoD "),
            (" ac ", " AC "),
        ):
            label = label.replace(raw, fixed)
        return label

    def _build_events_tab(self, active: RunRecord) -> RenderableType:
        del active
        if not self.active_events:
            return Text("No events recorded yet.", style="#52525b")

        tbl = Table(
            box=box.ROUNDED,
            border_style="#8b5cf6",
            header_style="bold #c4b5fd",
            show_lines=False,
            pad_edge=True,
            padding=(0, 1),
            expand=True,
        )
        tbl.add_column("Time", width=9, no_wrap=True, style="#71717a")
        tbl.add_column("Task", width=6, no_wrap=True)
        tbl.add_column("Event", width=20, no_wrap=True, style="#e4e4e7")
        tbl.add_column("Details", ratio=1, style="#a1a1aa")

        reversed_events = list(reversed(self.active_events))
        if any(getattr(ev, "created_at", None) is not None for ev in reversed_events):
            ordered_events = sorted(
                reversed_events,
                key=lambda ev: (
                    getattr(ev, "created_at", None) is not None,
                    getattr(ev, "created_at", None).timestamp()
                    if getattr(ev, "created_at", None) is not None
                    else 0.0,
                ),
                reverse=True,
            )
        else:
            ordered_events = reversed_events

        for ev in ordered_events[:20]:
            created_at = getattr(ev, "created_at", None)
            if created_at is not None:
                if created_at.tzinfo is not None:
                    created_at = created_at.astimezone()
                ts = created_at.strftime("%H:%M:%S")
            else:
                ts = "--:--:--"
            label = self._format_event_label(ev.event_type)
            note = self._summarize_event_payload(ev.payload or {})
            task_txt = (
                Text(ev.task_id, style=f"bold {_BRAND_PURPLE}")
                if ev.task_id
                else Text("—", style="#3f3f46")
            )
            tbl.add_row(ts, task_txt, label, note or "—")

        return tbl

    def _build_report_tab(self, active: RunRecord) -> RenderableType:
        """Render a plain, human-readable Agile delivery report using Rich tables."""
        blocks: list[RenderableType] = []

        hdr = Text()
        hdr.append(self._humanize_text(active.title or active.id), style="bold #f4f4f5")
        hdr.append("  ·  ", style="#52525b")
        hdr.append(active.profile.value.capitalize(), style="bold #c4b5fd")
        hdr.append("  ·  ", style="#52525b")
        status_label = active.status.value.replace("_", " ").capitalize()
        hdr.append(
            status_label,
            style="#a6e3a1" if active.status == RunStatus.COMPLETED else "#a1a1aa",
        )
        blocks.append(hdr)
        blocks.append(Rule(style="#8b5cf6"))

        proofs = self._resolve_ac_proofs(active)
        total_acs = len(proofs)
        passed_acs = sum(1 for st, _ in proofs.values() if st == "passed")
        total_tasks = len(self.active_tasks)
        merged_tasks = sum(1 for t in self.active_tasks if t.status == TaskStatus.MERGED)
        total_gates = len(self.active_gates)
        passed_gates = sum(1 for g in self.active_gates if g.passed)

        summary_tbl = Table(
            box=box.ROUNDED,
            border_style="#8b5cf6",
            header_style="bold #c4b5fd",
            show_lines=False,
            pad_edge=True,
            padding=(0, 1),
            expand=True,
        )
        summary_tbl.add_column("User Stories", justify="center", style="#e4e4e7")
        summary_tbl.add_column("Criteria Verified", justify="center", style="#e4e4e7")
        summary_tbl.add_column("Tasks Delivered", justify="center", style="#e4e4e7")
        summary_tbl.add_column("Quality Checks", justify="center", style="#e4e4e7")
        summary_tbl.add_row(
            str(len(self.active_stories)),
            f"{passed_acs}/{total_acs}" if total_acs else "0",
            f"{merged_tasks}/{total_tasks}" if total_tasks else "0",
            f"{passed_gates}/{total_gates}" if total_gates else "0",
        )
        blocks.append(Text("Delivery Summary", style="bold #c4b5fd"))
        blocks.append(summary_tbl)

        if self.active_stories:
            blocks.append(Text(""))
            blocks.append(Text("User Stories", style="bold #c4b5fd"))
            st_tbl = Table(
                box=box.ROUNDED,
                border_style="#8b5cf6",
                header_style="bold #c4b5fd",
                show_lines=True,
                pad_edge=True,
                padding=(0, 1),
                expand=True,
            )
            st_tbl.add_column("Story", width=8, no_wrap=True, style="bold #e4e4e7")
            st_tbl.add_column("Summary", ratio=2, style="#e4e4e7")
            st_tbl.add_column("Criteria", width=12, no_wrap=True, justify="center", style="#a1a1aa")
            st_tbl.add_column("Status", width=14, no_wrap=True)
            for story in self.active_stories:
                ac_ids = [ac.id for ac in story.acceptance_criteria]
                ac_passed = sum(1 for aid in ac_ids if proofs.get(aid, ("pending", ""))[0] == "passed")
                ac_failed = sum(1 for aid in ac_ids if proofs.get(aid, ("pending", ""))[0] == "failed")
                if ac_ids and ac_passed == len(ac_ids):
                    st_txt = Text("✓ Verified", style="#a6e3a1")
                elif ac_failed:
                    st_txt = Text("✗ Needs attention", style="#f38ba8")
                else:
                    st_txt = Text("○ Pending", style="#a1a1aa")
                st_tbl.add_row(
                    story.id,
                    self._humanize_text(story.title),
                    f"{ac_passed}/{len(ac_ids)}" if ac_ids else "0",
                    st_txt,
                )
            blocks.append(st_tbl)

        if self.active_tasks:
            blocks.append(Text(""))
            blocks.append(Text("Tasks Delivered", style="bold #c4b5fd"))
            t_tbl = Table(
                box=box.ROUNDED,
                border_style="#8b5cf6",
                header_style="bold #c4b5fd",
                show_lines=False,
                pad_edge=True,
                padding=(0, 1),
                expand=True,
            )
            t_tbl.add_column("Task", width=8, no_wrap=True, style="bold #e4e4e7")
            t_tbl.add_column("Title", ratio=2, style="#e4e4e7")
            t_tbl.add_column("Status", width=14, no_wrap=True)
            t_tbl.add_column("Owner", width=18, no_wrap=True, style="#a1a1aa")
            for task in self.active_tasks:
                st_label = task.status.value.replace("_", " ").capitalize()
                if task.status in (TaskStatus.MERGED, TaskStatus.VERIFIED):
                    t_style = "#a6e3a1"
                elif task.status in (TaskStatus.FAILED, TaskStatus.ESCALATED):
                    t_style = "#f38ba8"
                elif task.status == TaskStatus.IN_PROGRESS:
                    t_style = "#c4b5fd"
                else:
                    t_style = "#a1a1aa"
                owner = task.model_name or task.claimed_by or "Unassigned"
                t_tbl.add_row(
                    task.id,
                    self._humanize_text(task.title),
                    Text(st_label, style=t_style),
                    self._humanize_text(owner),
                )
            blocks.append(t_tbl)

        if self.active_gates:
            blocks.append(Text(""))
            blocks.append(Text("Quality Checks", style="bold #c4b5fd"))
            g_tbl = Table(
                box=box.ROUNDED,
                border_style="#8b5cf6",
                header_style="bold #c4b5fd",
                show_lines=False,
                pad_edge=True,
                padding=(0, 1),
                expand=True,
            )
            g_tbl.add_column("Stage", width=12, no_wrap=True, style="bold #e4e4e7")
            g_tbl.add_column("Target", width=10, no_wrap=True, style="#a1a1aa")
            g_tbl.add_column("Result", width=10, no_wrap=True)
            g_tbl.add_column("Outcome", ratio=1, style="#a1a1aa")
            stage_names = {
                GateType.DOR: "Ready",
                GateType.DOD: "Done",
                GateType.INTEGRATION: "Integration",
            }
            for g in self.active_gates:
                stage = stage_names.get(g.gate_type, g.gate_type.value.capitalize())
                target = g.task_id or "Baseline"
                res_txt = Text("✓ Passed", style="#a6e3a1") if g.passed else Text("✗ Failed", style="#f38ba8")
                if g.checks:
                    outcome = self._humanize_check_result(g.checks[-1])
                else:
                    outcome = "Passed" if g.passed else "Check did not pass"
                g_tbl.add_row(stage, target, res_txt, outcome)
            blocks.append(g_tbl)

        return Group(*blocks)

    def _build_pr_tab(self, active: RunRecord) -> RenderableType:
        """Render the linked GitHub Pull Request (live details) with browser/merge actions."""
        hdr = Text()
        hdr.append("Pull Request  ·  ", style="bold #a78bfa")
        hdr.append(active.title or active.id, style="bold #f4f4f5")
        pr_url = (active.pr_url or "").strip()
        blocks: list[RenderableType] = [hdr, Rule(style="#8b5cf6")]
        if not pr_url:
            blocks.append(
                Padding(
                    Text("No pull request is linked to this run yet.", style="#71717a"),
                    (1, 0, 0, 2),
                )
            )
            blocks.append(
                Padding(
                    Text(
                        "Finish verification and merge tasks to open the PR automatically, "
                        "or run /pr to create it.",
                        style="#71717a",
                    ),
                    (0, 0, 0, 2),
                )
            )
            return Group(*blocks)

        url_line = Text()
        url_line.append("  URL  ", style="#71717a")
        url_line.append(pr_url, style="bold #60a5fa")
        blocks.append(url_line)

        now = time.monotonic()
        cached = self._pr_details_cache.get(pr_url)
        if self._injected_store is not None:
            if cached is None or now - cached[0] > 20.0:
                data, err = _fetch_github_pr_details(pr_url)
                self._pr_details_cache[pr_url] = (now, data, err)
            else:
                _, data, err = cached
        elif cached is not None and now - cached[0] <= 20.0:
            _, data, err = cached
        else:
            if pr_url not in self._pr_fetch_inflight:
                self._pr_fetch_inflight.add(pr_url)

                async def _load_pr_async(u: str = pr_url) -> None:
                    try:
                        d_res, e_res = await asyncio.to_thread(_fetch_github_pr_details, u)
                        self._pr_details_cache[u] = (time.monotonic(), d_res, e_res)
                    finally:
                        self._pr_fetch_inflight.discard(u)
                        if self.is_mounted and self.active_tab == "pr":
                            self._render_live_board(force=True)

                self.run_worker(_load_pr_async(), exclusive=False)
            if cached is not None:
                _, data, err = cached
            else:
                blocks.append(
                    Padding(Text("  Loading PR details…", style="#71717a"), (1, 0, 0, 0))
                )
                return Group(*blocks)

        if data is None:
            blocks.append(
                Padding(
                    Text(f"  Could not load PR details: {err or 'unavailable'}", style="#f9e2af"),
                    (1, 0, 0, 0),
                )
            )
            blocks.append(
                Padding(
                    Text("  Use Open PR below to view it in your browser.", style="#71717a"),
                    (0, 0, 0, 0),
                )
            )
            return Group(*blocks)

        state = str(data.get("state") or "").upper()
        is_draft = bool(data.get("isDraft"))
        state_style = (
            "#c4b5fd"
            if state == "MERGED"
            else "#a6e3a1"
            if state == "OPEN"
            else "#f38ba8"
        )
        title_line = Text()
        title_line.append(f"  #{data.get('number', '?')} ", style="bold #c4b5fd")
        title_line.append(str(data.get("title") or ""), style="bold #f4f4f5")
        title_line.append(f"  [{state}{' · DRAFT' if is_draft else ''}]", style=f"bold {state_style}")
        blocks.append(Padding(title_line, (1, 0, 0, 0)))

        author = data.get("author")
        author_name = (
            str(author.get("login") or "")
            if isinstance(author, dict)
            else str(author or "")
        )
        meta = Text()
        meta.append("  ", style="#71717a")
        meta.append(f"{data.get('headRefName') or '?'} → {data.get('baseRefName') or '?'}", style="#a1a1aa")
        if author_name:
            meta.append("  ·  by ", style="#52525b")
            meta.append(author_name, style="#c4b5fd")
        additions = data.get("additions")
        deletions = data.get("deletions")
        changed = data.get("changedFiles")
        if additions is not None or deletions is not None:
            meta.append("  ·  ", style="#52525b")
            meta.append(f"+{additions or 0}", style="#a6e3a1")
            meta.append(f" -{deletions or 0}", style="#f38ba8")
            if changed is not None:
                meta.append(f"  ·  {changed} file(s)", style="#a1a1aa")
        blocks.append(meta)

        mergeable = str(data.get("mergeable") or "").upper()
        merge_state = str(data.get("mergeStateStatus") or "").upper()
        review_decision = str(data.get("reviewDecision") or "").upper()
        status_bits = Text()
        status_bits.append("  Mergeability: ", style="#71717a")
        status_bits.append(
            f"{mergeable or 'UNKNOWN'}" + (f" ({merge_state})" if merge_state else ""),
            style="#a6e3a1" if mergeable == "MERGEABLE" else "#f9e2af",
        )
        if review_decision:
            status_bits.append("  ·  Review: ", style="#71717a")
            status_bits.append(review_decision.replace("_", " ").title(), style="#c4b5fd")
        merged_at = str(data.get("mergedAt") or "").strip()
        if merged_at:
            status_bits.append("  ·  Merged: ", style="#71717a")
            status_bits.append(merged_at[:10], style="#a6e3a1")
        blocks.append(status_bits)

        rollup = data.get("statusCheckRollup")
        if isinstance(rollup, list) and rollup:
            passed = failed = pending = 0
            check_rows: list[Text] = []
            for chk in rollup[:10]:
                if not isinstance(chk, dict):
                    continue
                name = str(
                    chk.get("name")
                    or chk.get("context")
                    or chk.get("workflowName")
                    or "check"
                )
                conclusion = str(
                    chk.get("conclusion") or chk.get("state") or ""
                ).upper()
                if conclusion in ("SUCCESS", "NEUTRAL", "SKIPPED"):
                    passed += 1
                    glyph, g_style = "✓", "#a6e3a1"
                elif conclusion in ("FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED"):
                    failed += 1
                    glyph, g_style = "✗", "#f38ba8"
                else:
                    pending += 1
                    glyph, g_style = "○", "#f9e2af"
                row = Text()
                row.append(f"    {glyph} ", style=g_style)
                row.append(name[:70], style="#e4e4e7")
                row.append(f"  {conclusion.title() or 'Pending'}", style="#71717a")
                check_rows.append(row)
            sum_line = Text()
            sum_line.append("  Checks: ", style="#71717a")
            sum_line.append(f"{passed} passed", style="#a6e3a1")
            sum_line.append(f" · {failed} failed", style="#f38ba8" if failed else "#52525b")
            sum_line.append(f" · {pending} pending", style="#f9e2af" if pending else "#52525b")
            blocks.append(sum_line)
            blocks.extend(check_rows)
            if len(rollup) > 10:
                blocks.append(Text(f"    … +{len(rollup) - 10} more checks", style="#52525b"))

        body = str(data.get("body") or "").strip()
        blocks.append(Rule(style="#3f3f46"))
        if body:
            if len(body) > 6000:
                body = body[:6000].rstrip() + "\n\n… (truncated — use Open PR for the full description)"
            blocks.append(Markdown(body))
        else:
            blocks.append(Text("No pull request description.", style="#71717a"))
        return Group(*blocks)

    async def _open_pr_in_browser(self, active: RunRecord | None = None) -> None:
        run = active or self._active_run()
        pr_url = (run.pr_url if run is not None else "") or ""
        url = pr_url.strip()
        if not url:
            self._show(Text("No PR linked to this run yet.", style="#f38ba8"))
            return

        def _launch() -> bool:
            if sys.platform == "win32":
                opened = False
                with contextlib.suppress(Exception):
                    os.startfile(url)  # type: ignore[attr-defined]
                    opened = True
                if opened:
                    return True
            try:
                return bool(webbrowser.open(url, new=2))
            except Exception:  # noqa: BLE001
                return False

        ok = await asyncio.to_thread(_launch)
        self._show(
            Text(
                (f"✓ Opened in browser: {url}" if ok else f"Could not open browser for: {url}"),
                style="#a6e3a1" if ok else "#f38ba8",
            ),
            ttl=5.0,
        )

    async def _compute_detail_key(
        self, store: Any, active: RunRecord
    ) -> tuple[Any, ...] | None:
        sig_fn = getattr(store, "get_run_state_signature", None)
        if callable(sig_fn):
            sig = await sig_fn(active.id)
            return (
                "sig",
                active.id,
                active.status.value,
                active.title,
                active.pr_url,
                str(active.updated_at or ""),
                sig,
            )
        if self._is_completed_run(active):
            return (
                "completed",
                active.id,
                active.status.value,
                active.title,
                active.pr_url,
                str(active.updated_at or ""),
            )
        return None

    async def _refresh_state(self, force: bool = False) -> None:
        async with self._refresh_lock:
            await self._refresh_state_locked(force)

    async def _refresh_state_locked(self, force: bool = False) -> None:
        self._refresh_gen += 1
        my_gen = self._refresh_gen

        def _probe_docker() -> str | None:
            try:
                runner = DockerRunner(DockerConfig())
                if force:
                    return runner.ensure_available(force_refresh=True)
                return runner.ensure_available()
            except DockerUnavailableError:
                return None

        db_url = get_database_url()

        def _probe_postgres() -> bool:
            if force:
                return probe_postgres_ready(db_url, force_refresh=True)
            return probe_postgres_ready(db_url)

        if self._injected_store is None or force:
            self.docker_version = await asyncio.to_thread(_probe_docker)

        try:
            if self._injected_store is None and not await asyncio.to_thread(_probe_postgres):
                raise OSError("PostgreSQL is not reachable")

            async def _load(s: MachinaStore) -> None:
                loaded_runs = await s.list_runs(limit=20)
                if my_gen != self._refresh_gen:
                    return
                self.runs = loaded_runs
                if self._new_run_page:
                    return
                active = self._active_run()
                if active is not None:
                    detail_key = await self._compute_detail_key(s, active)
                    if my_gen != self._refresh_gen:
                        return
                    if force or detail_key is None or detail_key != self._last_detail_key:
                        stories = await s.list_stories(active.id)
                        tasks = await s.list_tasks(active.id)
                        gates = await s.list_gate_runs(active.id)
                        events_list = await s.list_events(active.id, limit=25)
                        if my_gen != self._refresh_gen:
                            return
                        self.active_stories = stories
                        self.active_tasks = tasks
                        self.active_gates = gates
                        self.active_events = events_list
                        self._last_detail_key = detail_key
                else:
                    self.active_stories = []
                    self.active_tasks = []
                    self.active_gates = []
                    self.active_events = []
                    self._last_detail_key = None

            await self._with_store(_load)
            if my_gen != self._refresh_gen:
                return
            self.pg_online = True
        except (psycopg.Error, OSError, RuntimeError):
            invalidate_db_probe_cache(db_url)
            self.pg_online = False
            self.runs = []
            self.active_stories = []
            self.active_tasks = []
            self.active_gates = []
            self.active_events = []
            self._last_detail_key = None

        if not self.is_mounted:
            return
        self._update_sidebar(force=force)
        self._render_live_board(force=force)

    def _show(self, content: Text | str, *, ttl: float | None = None) -> None:
        if not self.is_mounted:
            return
        self._show_gen += 1
        gen = self._show_gen
        with contextlib.suppress(Exception):
            self.query_one("#command-log", Static).update(content)
            self.query_one("#stream", VerticalScroll).scroll_end(animate=False)
        if ttl is not None and ttl > 0:
            def _auto_clear() -> None:
                if self._show_gen == gen and self.is_mounted:
                    with contextlib.suppress(Exception):
                        self.query_one("#command-log", Static).update("")

            self.set_timer(ttl, _auto_clear)

    def action_clear_log(self) -> None:
        self._show("")

    async def action_cycle_run(self) -> None:
        if len(self.runs) > 1:
            self._new_run_page = False
            ongoing, completed = self._partition_runs()
            ordered_ids = [r.id for r in (*ongoing, *completed)]
            idx = ordered_ids.index(self.active_run_id) if self.active_run_id in ordered_ids else 0
            self.active_run_id = ordered_ids[(idx + 1) % len(ordered_ids)]
            await self._refresh_state()

    async def _refresh_attachments_bar(self) -> None:
        bar = self.query_one("#attachments-bar", Horizontal)
        await bar.remove_children()
        if not self._attached_images:
            bar.display = False
            return
        chips = [
            Static(
                Text(f"🖼 {path.name} ×"),
                id=f"att-chip-{idx}",
                classes="att-chip",
                markup=False,
            )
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
            try:
                paths = await asyncio.to_thread(read_clipboard_image_paths, dest_dir)
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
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
            if len(self._attached_images) > before:
                added.append(path.resolve())
            else:
                skipped.append(path.resolve())
        await self._refresh_attachments_bar()
        if added:
            if len(added) == 1:
                self._show(Text(f"✓ Attached {added[0].name} ({added[0]})", style="#a6e3a1"))
            else:
                names = ", ".join(p.name for p in added)
                self._show(Text(f"✓ Attached {len(added)} images: {names}", style="#a6e3a1"))
        elif skipped:
            names = ", ".join(p.name for p in skipped)
            self._show(Text(f"Already attached: {names}", style="#a1a1aa"))

    async def _attach_image(self, raw_path: str) -> bool:
        try:
            validated = validate_image_path(raw_path, base_dir=self.repo_path)
        except ValueError as exc:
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

    async def _try_auto_attach(self, raw_path: str, *, report_error: bool = False) -> bool:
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
            self._show(
                Text(f"✓ Detached {selector} ({len(updated)} remaining).", style="#a6e3a1")
            )

    def _hide_handoff(self) -> None:
        self._pending_handoff = None
        self._pending_handoff_fast = False
        self._pending_handoff_run_id = None
        self.query_one("#handoff-box", Vertical).display = False
        self._render_live_board(force=True)
        self._focus_prompt()

    async def _handle_handoff_action(
        self,
        widget_id: str,
        *,
        repo_override: str | None = None,
        title_override: str | None = None,
    ) -> None:
        if widget_id == "ho-cancel":
            self._hide_handoff()
            return
        if self._pending_handoff is None:
            return
        profile, intent, prompt_text = self._pending_handoff

        if widget_id == "ho-copy":
            copied = False
            with contextlib.suppress(Exception):
                self.copy_to_clipboard(prompt_text)
                copied = True
            clip_cmd: list[str] | None = None
            if shutil.which("pbcopy"):
                clip_cmd = [shutil.which("pbcopy") or "pbcopy"]
            elif shutil.which("clip"):
                clip_cmd = [shutil.which("clip") or "clip"]
            elif shutil.which("wl-copy"):
                clip_cmd = [shutil.which("wl-copy") or "wl-copy"]
            elif shutil.which("xclip"):
                clip_cmd = [shutil.which("xclip") or "xclip", "-selection", "clipboard"]
            if clip_cmd is not None:
                res_clip = await asyncio.to_thread(
                    subprocess.run,
                    clip_cmd,
                    input=prompt_text.encode("utf-8"),
                    capture_output=True,
                    check=False,
                )
                if res_clip.returncode == 0:
                    copied = True
            if copied:
                self._show(Text("✓ Copied ready prompt to clipboard.", style="#a6e3a1"))
            else:
                self._show(Text("Clipboard tool not available — copy the prompt above.", style="#f38ba8"))
            return

        if widget_id == "ho-send-t3":
            prov = self.query_one("#ho-provider", Input).value.strip()
            model = self.query_one("#ho-model", Input).value.strip()
            thread_raw = self.query_one("#ho-thread", Input).value.strip()
            existing_thread_id: str | None = (
                None if thread_raw.lower() in ("", "new", "fresh") else thread_raw
            )
            dispatch_prov = prov
            dispatch_model = model
            if existing_thread_id and self._t3_selection_auto:
                dispatch_prov = ""
                dispatch_model = ""
            repo = repo_override or str(self.repo_path)
            is_fast = self._pending_handoff_fast
            title = title_override or (
                f"[fast:{profile.value}] {intent[:44]}"
                if is_fast
                else f"[{profile.value}] {intent[:48]}"
            )

            created_run_id: str | None = None
            reuse_run_id = self._pending_handoff_run_id
            if title_override is None and reuse_run_id is not None:
                created_run_id = reuse_run_id
                existing_run = next((r for r in self.runs if r.id == reuse_run_id), None)
                if existing_run is not None and self._is_aborted_run(existing_run):
                    self._show(
                        Text(
                            "⏹ Aborted run cannot be resumed — use /new or + New Run for a fresh run.",
                            style="#f38ba8",
                        ),
                        ttl=6.0,
                    )
                    return
                updated_metrics = dict(existing_run.baseline_metrics or {}) if existing_run else {}
                if is_fast:
                    updated_metrics["mode"] = "fast"
                    updated_metrics["status_message"] = "Running follow-up burst..."
                    if model or self._t3_model:
                        updated_metrics["model"] = model or self._t3_model
                turns = list(updated_metrics.get("turns") or [])
                if intent and (not turns or turns[-1].get("role") != "user" or turns[-1].get("text") != intent):
                    turns.append({"role": "user", "text": intent})
                    updated_metrics["turns"] = turns[-30:]

                try:
                    async def _reopen(
                        s: MachinaStore,
                        rid_val: str = reuse_run_id,
                        m_val: dict[str, Any] = updated_metrics,
                    ) -> None:
                        await s.update_run_metrics(rid_val, m_val)
                        await s.update_run_status(
                            rid_val,
                            RunStatus.RUNNING if is_fast else RunStatus.PLANNING,
                        )

                    await self._with_store(_reopen)
                    if is_fast:
                        prompt_text = (
                            f"{prompt_text}\n\n"
                            f"Stream live status updates via `machina_fast_status("
                            f'run_id="{reuse_run_id}", message="...")`.\n'
                            f"When finished, report your result back to Machina by calling "
                            f'`machina_complete_fast_run(run_id="{reuse_run_id}", '
                            f'summary="<concise result>", files_changed=[...], pr_url="<url>")`.'
                        )
                    else:
                        prompt_text = (
                            f"{prompt_text}\n"
                            f"Reuse this existing run_id when calling machina_submit_plan: "
                            f'run_id="{reuse_run_id}"\n'
                            f"Also report your final model summary via `machina_log_output("
                            f'run_id="{reuse_run_id}", summary="...")`.'
                        )
                    self.active_run_id = reuse_run_id
                    self.active_tab = "overview"
                    self._new_run_page = False
                    await self._refresh_state()
                except (psycopg.Error, OSError, RuntimeError):
                    created_run_id = None
            elif title_override is None:
                rid = f"run-{uuid.uuid4().hex[:8]}"
                created_run_id = rid
                first_line = intent.splitlines()[0].strip() if intent else ""
                run_title = first_line[:60] or rid

                def _resolve_head() -> str:
                    try:
                        res = subprocess.run(
                            ["git", "rev-parse", "HEAD"],
                            cwd=repo,
                            stdin=subprocess.DEVNULL,
                            capture_output=True,
                            text=True,
                            check=False,
                            timeout=5,
                        )
                        if res.returncode == 0 and res.stdout.strip():
                            return res.stdout.strip()
                    except (OSError, subprocess.SubprocessError):
                        pass
                    return "pending"

                base_commit = await asyncio.to_thread(_resolve_head)
                initial_metrics: dict[str, Any] = (
                    {
                        "mode": "fast",
                        "status_message": "Running fast burst...",
                        "model": model or self._t3_model or "",
                        "turns": [{"role": "user", "text": intent}] if intent else [],
                    }
                    if is_fast
                    else ({"turns": [{"role": "user", "text": intent}]} if intent else {})
                )
                run_rec = RunRecord(
                    id=rid,
                    title=run_title,
                    repo_path=str(self.repo_path),
                    profile=profile,
                    base_commit=base_commit,
                    integration_branch="fast" if is_fast else "pending",
                    status=RunStatus.RUNNING if is_fast else RunStatus.PLANNING,
                    baseline_metrics=initial_metrics,
                )
                try:
                    async def _create_stub(s: MachinaStore) -> RunRecord:
                        return await s.create_run(run_rec)

                    await self._with_store(_create_stub)
                    if is_fast:
                        prompt_text = (
                            f"{prompt_text}\n\n"
                            f"Stream live status updates via `machina_fast_status("
                            f'run_id="{rid}", message="...")`.\n'
                            f"When finished, report your result back to Machina by calling "
                            f'`machina_complete_fast_run(run_id="{rid}", summary="<concise result>", '
                            f'files_changed=[...], pr_url="<url>")` via the `machina` MCP server.'
                        )
                    else:
                        prompt_text = (
                            f"{prompt_text}\n"
                            f"Reuse this pre-created run_id when calling machina_submit_plan: "
                            f'run_id="{rid}"\n'
                            f"Also report your final model summary via `machina_log_output("
                            f'run_id="{rid}", summary="...")`.'
                        )
                    self.active_run_id = rid
                    self.active_tab = "overview"
                    self._new_run_page = False
                    await self._refresh_state()
                except (psycopg.Error, OSError, RuntimeError):
                    created_run_id = None

            sending = Text()
            sending.append("✦ ", style=f"bold {_BRAND_PURPLE}")
            sending.append("Sending to T3 Code...", style="bold #c4b5fd")
            self._show(sending)

            try:
                reused_thread = False
                fell_back_thread = False
                if self._injected_t3_launcher is not None:
                    thread_id = await self._injected_t3_launcher(repo, title, prompt_text)
                else:
                    think_option_id, think_value = self._thinking_dispatch_option(
                        dispatch_prov, dispatch_model
                    )
                    result = await asyncio.to_thread(
                        dispatch_t3_prompt,
                        repo_path=repo,
                        title=title,
                        prompt_text=prompt_text,
                        existing_thread_id=existing_thread_id,
                        provider=dispatch_prov,
                        model=dispatch_model,
                        thought_option_id=think_option_id,
                        thought_level=think_value,
                        timeout=30,
                        which_fn=shutil.which,
                        run_fn=subprocess.run,
                    )
                    thread_id = result.thread_id
                    reused_thread = result.reused
                    fell_back_thread = result.fell_back

                if thread_id:
                    self._persist_t3_thread("exec", str(thread_id))

                if is_fast and created_run_id and thread_id:
                    existing_r = next((r for r in self.runs if r.id == created_run_id), None)
                    fast_metrics: dict[str, Any] = dict(
                        existing_r.baseline_metrics or {}
                    ) if existing_r else {}
                    fast_metrics["mode"] = "fast"
                    fast_metrics["t3_thread_id"] = str(thread_id)
                    if model or self._t3_model:
                        fast_metrics["model"] = model or self._t3_model
                    fast_metrics.setdefault("status_message", "Running fast burst...")

                    async def _attach_thread(
                        s: MachinaStore,
                        rid_val: str = created_run_id,
                        m_val: dict[str, Any] = fast_metrics,
                    ) -> None:
                        await s.update_run_metrics(rid_val, m_val)

                    with contextlib.suppress(psycopg.Error, OSError, RuntimeError):
                        await self._with_store(_attach_thread)
                        await self._refresh_state()

                self._hide_handoff()
                ok = Text()
                ok.append("✓ ", style="#a6e3a1")
                if reused_thread:
                    ok.append("Reused T3 Code thread", style="bold #f4f4f5")
                else:
                    ok.append("Started in T3 Code", style="bold #f4f4f5")
                if thread_id:
                    ok.append(f" ({thread_id})", style=_BRAND_PURPLE)
                if fell_back_thread:
                    ok.append(" (previous thread unavailable — started fresh)", style="#71717a")
                ok.append("\n  Live progress will appear under ONGOING automatically.", style="#71717a")
                self._show(ok, ttl=4.5)
            except Exception as exc:  # noqa: BLE001
                err = Text()
                err.append("✗ Could not launch T3 Code thread: ", style="bold #f38ba8")
                err.append(f"{exc}\n", style="#f38ba8")
                err.append(
                    "  Enter Provider & Model above, or click Copy and pick your model in T3 Code.",
                    style="#71717a",
                )
                self._show(err)

    def _build_fast_prompt(self, profile: RunProfile, intent: str) -> str:
        formatted_intent = format_intent_with_attachments(intent, self._attached_images)
        demo_step = (
            "record the PR demo video yourself in this same thread while opening the single "
            "GitHub PR (do NOT spawn a separate/dedicated video-recording subagent). First call "
            '`machina_fast_status` with "Recording PR video…", then actually launch and use the '
            "implemented feature end-to-end (never a synthetic/canned demo tour), record a clean "
            "clip on the currently selected model/thread with no blank/black lead-in frames "
            "(trim with ffmpeg if needed), upload it to the `machina-demos` release, and embed "
            "it in the ONE GitHub PR body with the summary. Before opening the PR, call "
            '`machina_fast_status` with "Creating PR…".'
            if self._demo_video_enabled
            else "skip recording a PR demo video, then push and open ONE GitHub PR with the summary."
        )
        return (
            f"FAST MODE ({profile.value}) in `{self.repo_path}`.\n\n"
            f"Request: {formatted_intent}\n\n"
            "FIRST STEP (Tester Orchestrator — spawn a tiny dedicated Title subagent immediately in parallel): "
            "have the Title subagent ONLY rephrase the user request into a short 3-6 word title "
            'and call `machina_set_title(run_id="<this run_id>", title="...")` right away while '
            "testing & coding start — do not block on it.\n\n"
            "Skip Machina planning, DoR, and human approval — go straight into **Exec + Tester "
            "in parallel**.\n"
            "1. Under THIS thread, orchestrate two parallel lanes using child subagents "
            "and stream EVERY subagent's live status "
            'via `machina_fast_status(run_id="<this run_id>", message="...", worker="<label>")` '
            '(e.g. worker="holdouts T1", worker="holdouts T2", worker="task T1", worker="task T2") '
            "— do NOT report status updates for the silent Title subagent:\n"
            "   - **Exec Orchestrator**: implement the change on a branch; as you start each "
            'task, call `machina_plan_task(run_id="<this run_id>", task_id="T1", title="...")` '
            "so it appears in the **Tasks** section, and report each task progress update via "
            '`worker="exec T1"`, `worker="exec T2"`, etc.\n'
            "   - **Tester Orchestrator**: in parallel, write targeted tests / verification checks "
            'for the requested behavior via `worker="tester T1"` (do NOT wait for coding to '
            "finish before drafting tests). Send a closing update with `✓` whenever each worker "
            'finishes (e.g. `worker="exec T1", message="✓ Done — ..."`, '
            '`worker="tester T1", message="✓ Tests passed"`).\n'
            "2. Once implementation finishes, wait for tests to be ready (if still running), run "
            "them, and fix any failures before proceeding.\n"
            f"3. After tests pass, {demo_step} Report the PR URL back concisely."
        )

    def _guard_docker_ready_for_run(self) -> bool:
        """Block starting any run until Setup Gate, Docker, PostgreSQL, and images are 100% ready."""
        if self._injected_store is not None:
            return True
        if self._setup_gate_active:
            self._show(
                Text(
                    "⏳ Please wait — First-Time Setup is still completing. "
                    "Start your run once all setup checks turn green.",
                    style="bold #fbbf24",
                )
            )
            return False
        from machina.sandbox.demo_sandbox import format_build_progress_bar

        for name, prog in self._setup_build_progress.items():
            if prog is not None and not getattr(prog, "done", False):
                self._show(
                    Text(
                        f"⏳ Please wait — {name} is building ({format_build_progress_bar(prog)}). "
                        "Try starting your run after the image build completes.",
                        style="bold #fbbf24",
                    )
                )
                return False
        if not self.docker_version:
            self._show(
                Text(
                    "✗ Docker is offline — start Docker Desktop and wait for it to come online "
                    "before starting a run (no fallbacks).",
                    style="bold #f38ba8",
                )
            )
            return False
        if not self.pg_online:
            self._show(
                Text(
                    "✗ PostgreSQL is offline — wait for PostgreSQL to come online "
                    "before starting a run (no fallbacks).",
                    style="bold #f38ba8",
                )
            )
            return False
        return True

    async def _start_fast_run(
        self,
        profile: RunProfile,
        intent: str,
        *,
        continue_run_id: str | None = None,
        auto_send: bool = False,
        thread_id_override: str | None = None,
    ) -> None:
        if not self._guard_docker_ready_for_run():
            return
        prompt_text = self._build_fast_prompt(profile, intent)
        self._pending_handoff = (profile, intent, prompt_text)
        self._pending_handoff_fast = True
        self._pending_handoff_run_id = continue_run_id
        self._attached_images.clear()
        await self._refresh_attachments_bar()
        self.query_one("#ho-thread", Input).value = (
            thread_id_override or self._t3_exec_thread_id
        )
        if auto_send:
            self._pending_handoff = None
            self._pending_handoff_fast = False
            self._pending_handoff_run_id = None
            self._set_guided_profile(None)
            rid = continue_run_id or f"run-{uuid.uuid4().hex[:8]}"
            first_line = intent.splitlines()[0].strip() if intent else ""
            run_title = first_line[:60] or rid
            resolved_prompt = (
                f"Run ID: `{rid}`\n\n" + prompt_text.replace("<this run_id>", rid)
            )
            if continue_run_id is None:
                fast_rec = RunRecord(
                    id=rid,
                    title=run_title,
                    repo_path=str(self.repo_path),
                    profile=profile,
                    base_commit="HEAD",
                    integration_branch="fast",
                    status=RunStatus.RUNNING,
                    baseline_metrics={
                        "mode": "fast",
                        "orchestrator_mode": "t3_langgraph_fast",
                        "turns": [{"role": "user", "text": intent}] if intent else [],
                    },
                )
                try:
                    async def _create_fast(s: MachinaStore) -> RunRecord:
                        created = await s.create_run(fast_rec)
                        await s.append_event(
                            rid, "fast_burst_created", {"profile": profile.value}
                        )
                        return created

                    created_fast = await self._with_store(_create_fast)
                    self._refresh_gen += 1
                    self.runs = [created_fast, *(r for r in self.runs if r.id != rid)]
                except Exception as exc:  # noqa: BLE001
                    self._show(
                        Text(f"Could not create Fast Mode run: {exc}", style="#f38ba8"),
                        ttl=6.0,
                    )
                    return
            else:
                # Reopen existing Fast Mode run for a new continuation round.
                existing_fast = next((r for r in self.runs if r.id == rid), None)
                m = dict((existing_fast.baseline_metrics or {}) if existing_fast else {})
                next_iter = (existing_fast.iteration if existing_fast else 1) + 1
                m["iteration"] = next_iter
                m["round_started_at"] = datetime.now(UTC).isoformat()
                m["mode"] = "fast"
                m["orchestrator_mode"] = "t3_langgraph_fast"
                reset_round_metrics(m)
                turns = list(m.get("turns") or [])
                turns.append({"role": "divider", "text": f"Round {next_iter}"})
                if intent:
                    turns.append({"role": "user", "text": intent})
                m["turns"] = turns[-120:]
                self._display_pct.pop(rid, None)

                async def _reopen_fast(
                    s: MachinaStore, rid_val: str = rid, m_val: dict[str, Any] = m
                ) -> None:
                    await s.update_run_metrics(rid_val, m_val)
                    await s.update_run_status(rid_val, RunStatus.RUNNING)
                    await s.append_event(
                        rid_val,
                        "fast_burst_continued",
                        {"iteration": next_iter, "profile": profile.value},
                    )

                with contextlib.suppress(psycopg.Error, OSError, RuntimeError):
                    await self._with_store(_reopen_fast)
                    await self._refresh_state(force=True)
            self._new_run_page = False
            self._show("")
            self.active_run_id = rid
            self.active_stories = []
            self.active_tasks = []
            self.active_gates = []
            self.active_events = []
            self._last_detail_key = None
            self.active_tab = "overview"
            for name in self._TAB_ORDER:
                self.query_one(f"#tab-{name}", Static).set_class(
                    name == "overview", "-active"
                )
            self._sync_guided_bar()
            self._update_sidebar(force=True)
            self._render_live_board(force=True)
            # Always start a fresh T3 thread for a new Fast Mode burst so prior
            # sprint/burst history cannot cause premature completion or skipped
            # subagent orchestration. Only reuse a thread when explicitly
            # continuing an existing run.
            reuse_tid = (
                (thread_id_override or self._t3_exec_thread_id or None)
                if continue_run_id
                else (thread_id_override or None)
            )
            self._launch_langgraph_fast(
                rid,
                repo_path=str(self.repo_path),
                profile=profile.value,
                intent=intent,
                title=run_title,
                prompt_text=resolved_prompt,
                existing_thread_id=reuse_tid,
            )
            return
        title_prefix = (
            f"⚡ Continue {continue_run_id}" if continue_run_id else f"⚡ Fast {profile.value}"
        )
        self.query_one("#handoff-title", Static).update(
            f"{title_prefix} · {self.repo_path.name} (Exec + Tester — skips planning)"
        )
        self.query_one("#handoff-prompt", Static).update(Text(prompt_text))
        self.query_one("#handoff-box", Vertical).display = True
        self._update_agent_thread_status()
        self._render_live_board(force=True)
        self._show(
            Text(
                f"⚡ Fast {profile.value} burst ready — skipping planning, DoR & DoD.",
                style="#fbbf24",
            ),
            ttl=4.5,
        )

    def _cancel_orchestrator_task(self, run_id: str) -> None:
        task = self._orchestrator_tasks.pop(run_id, None)
        if task is not None and not task.done():
            task.cancel()

    def _resolve_tui_t3_options(self) -> tuple[str, str, str, str | None]:
        try:
            prov = self.query_one("#ho-provider", Input).value.strip() or self._t3_provider.strip()
            model = self.query_one("#ho-model", Input).value.strip() or self._t3_model.strip()
        except Exception:  # noqa: BLE001
            prov = self._t3_provider.strip()
            model = self._t3_model.strip()
        think_option_id, think_value = self._thinking_dispatch_option(prov, model)
        return prov, model, think_option_id, think_value

    def _schedule_orchestrator_refresh(self) -> None:
        if not self.is_mounted:
            return
        with contextlib.suppress(Exception):
            asyncio.get_running_loop().create_task(self._refresh_state(force=True))

    def _resolve_t3_runtime(self) -> T3ThreadRuntime | Any:
        if self._injected_t3_runtime is not None:
            return self._injected_t3_runtime
        if self._injected_t3_launcher is not None:
            launcher = self._injected_t3_launcher

            async def _dispatch_via_launcher(
                *,
                repo_path: Any,
                title: str,
                prompt_text: str,
                **_: Any,
            ) -> str:
                tid = await launcher(str(repo_path), title, prompt_text)
                return str(tid or "")

            async def _snap_done(thread_id: str) -> T3ThreadSnapshot:
                return T3ThreadSnapshot(thread_id=thread_id, status="completed")

            return T3ThreadRuntime(
                dispatch_fn=_dispatch_via_launcher,
                snapshot_fn=_snap_done,
            )
        return T3ThreadRuntime()

    def _launch_langgraph_fast(
        self,
        run_id: str,
        *,
        repo_path: str | Path | None = None,
        profile: str | None = None,
        intent: str = "",
        title: str = "",
        prompt_text: str = "",
        existing_thread_id: str | None = None,
    ) -> asyncio.Task[Any]:
        """Run Fast Mode via Beyonder Supreme Orchestrator (fast split → isolated Tester ∥ Exec → 1-pass Beyonder)."""
        _ = prompt_text, existing_thread_id
        self._cancel_orchestrator_task(run_id)
        return self._launch_langgraph_sprint(
            run_id,
            repo_path=repo_path,
            profile=profile,
            intent=intent,
            title=title,
            fast_mode=True,
            auto_approve=True,
        )

    def _launch_langgraph_sprint(
        self,
        run_id: str,
        *,
        repo_path: str | Path | None = None,
        profile: str | None = None,
        intent: str = "",
        title: str = "",
        fast_mode: bool = False,
        auto_approve: bool = False,
        resume_value: Any | None = None,
    ) -> asyncio.Task[Any]:
        """Run or resume the deterministic LangGraph sprint orchestrator in the background."""
        existing = self._orchestrator_tasks.get(run_id)
        if existing is not None and not existing.done():
            if resume_value is None:
                return existing
            existing.cancel()

        prov, model, think_option_id, think_value = self._resolve_tui_t3_options()
        repo = str(Path(repo_path or self.repo_path).resolve())

        def _on_event(event_type: str, payload: dict[str, Any], _task_id: str | None) -> None:
            if event_type == "orchestrator_plan_dispatched":
                tid = str(payload.get("thread_id") or "")
                if tid:
                    self._persist_t3_thread("plan", tid)
            elif event_type == "orchestrator_tester_dispatched":
                tid = str(payload.get("thread_id") or "")
                if tid:
                    self._persist_t3_thread("tester", tid)
            elif event_type == "orchestrator_worker_dispatched":
                tid = str(payload.get("thread_id") or "")
                if tid:
                    self._persist_t3_thread("exec", tid)
            elif event_type in (
                "orchestrator_code_review_dispatched",
                "orchestrator_slop_reviewer_dispatched",
            ):
                tid = str(payload.get("thread_id") or "")
                if tid:
                    self._persist_t3_thread("review", tid)
            self._schedule_orchestrator_refresh()

        async def _runner() -> dict[str, Any]:
            if resume_value is None and not auto_approve:
                self._planning_in_progress = True
                self._plan_started_at = time.monotonic()
                self._update_agent_thread_status()
                self._show(
                    Text("✦ LangGraph orchestrator started — planning…", style="bold #c4b5fd"),
                    ttl=4.5,
                )
            try:
                rt = self._resolve_t3_runtime()

                async def _exec(s: MachinaStore) -> dict[str, Any]:
                    engine_obj = MachinaEngine(s)
                    if resume_value is not None:
                        return await resume_t3_sprint(
                            engine_obj,
                            run_id,
                            resume_value,
                            runtime=rt,
                            event_callback=_on_event,
                        )
                    return await run_t3_sprint(
                        engine_obj,
                        run_id,
                        runtime=rt,
                        repo_path=repo,
                        profile=profile,
                        intent=intent,
                        title=title,
                        provider=prov,
                        model=model,
                        thought_option_id=think_option_id,
                        thought_level=think_value,
                        fast_mode=fast_mode,
                        auto_approve=auto_approve,
                        human_escalation=True,
                        event_callback=_on_event,
                    )

                res = await self._with_store(_exec, retry=False)
                self._planning_in_progress = False
                self._plan_started_at = None
                self._update_agent_thread_status()
                with contextlib.suppress(Exception):
                    await self._refresh_state(force=True)
                status = str(res.get("status") or "")
                if res.get("interrupted"):
                    payloads = res.get("interrupt_payloads") or []
                    kind = payloads[0].get("type") if payloads and isinstance(payloads[0], dict) else ""
                    if kind == "await_plan_approval":
                        self._show(
                            Text("✓ Plan ready — click Confirm or Reject.", style="#a6e3a1"),
                            ttl=6.0,
                        )
                    elif kind == "task_escalation":
                        esc = ", ".join(res.get("escalated_tasks") or []) or "task"
                        self._show(
                            Text(
                                f"⚠ Escalated ({esc}) — click Grant +2 Retries or Abort.",
                                style="#fbbf24",
                            ),
                            ttl=8.0,
                        )
                elif status == "completed":
                    self._show(
                        Text(f"✓ Sprint completed: {title or run_id}", style="#a6e3a1"),
                        ttl=6.0,
                    )
                elif status == "failed":
                    err = str(res.get("error") or "orchestration failed")
                    self._show(Text(f"✗ Sprint failed: {err}", style="#f38ba8"), ttl=8.0)
                return res
            except asyncio.CancelledError:
                self._planning_in_progress = False
                self._plan_started_at = None
                self._update_agent_thread_status()
                raise
            except Exception as exc:  # noqa: BLE001
                self._planning_in_progress = False
                self._plan_started_at = None
                self._update_agent_thread_status()
                user_msg = "✗ Sprint stopped due to an internal error (see Events tab for details)."
                exc_detail = str(exc)[:800]
                with contextlib.suppress(Exception):
                    async def _mark_err(s: MachinaStore) -> None:
                        await s.update_run_status(run_id, RunStatus.FAILED)
                        await s.append_event(
                            run_id,
                            "orchestrator_error",
                            {"error": exc_detail},
                        )
                        await MachinaEngine(s).record_run_output(
                            run_id,
                            user_msg,
                            role="status",
                            agent="executor",
                        )

                    await self._with_store(_mark_err, retry=False)
                    await self._refresh_state(force=True)
                self._show(Text(user_msg, style="#f38ba8"), ttl=8.0)
                return {"run_id": run_id, "status": "failed", "error": str(exc)}
            finally:
                if self._orchestrator_tasks.get(run_id) is asyncio.current_task():
                    self._orchestrator_tasks.pop(run_id, None)

        task = asyncio.create_task(_runner())
        self._orchestrator_tasks[run_id] = task
        return task

    async def _has_sprint_interrupt(self, run_id: str) -> bool:
        from machina.graphs.sprint_graph import build_sprint_graph

        async def _check(s: MachinaStore) -> bool:
            run = await s.get_run(run_id)
            iteration = max(
                1,
                int(((run.baseline_metrics or {}).get("iteration") or 1) if run else 1),
            )
            eng = MachinaEngine(s)
            graph = build_sprint_graph(s, eng.checkpointer)
            snap = await graph.aget_state(
                {"configurable": {"thread_id": sprint_thread_id(run_id, iteration)}}
            )
            return bool(getattr(snap, "next", None))

        try:
            return bool(await self._with_store(_check))
        except Exception:  # noqa: BLE001
            return False

    async def _confirm_plan_via_langgraph(self, active: RunRecord) -> None:
        """Confirm the plan and run the deterministic LangGraph sprint."""
        self._pending_plan_revision_run_id = None
        run_label = active.title or active.id
        # Persist user_approved immediately so even if the user clicks Confirm while
        # `prepare_plan_node` is still finishing its last second, `approve_plan_node`
        # proceeds straight into execution instead of stalling on `interrupt()`.
        with contextlib.suppress(Exception):
            async def _mark_approved(s: MachinaStore) -> None:
                await MachinaEngine(s)._mutate_metrics(
                    active.id, lambda m: m.__setitem__("user_approved", True)
                )

            await self._with_store(_mark_approved)

        has_interrupt = await self._has_sprint_interrupt(active.id)
        self._show(
            Text(
                f"✓ Confirmed {run_label} — starting LangGraph sprint (Tester ∥ Exec)…",
                style="#a6e3a1",
            ),
            ttl=4.5,
        )
        if has_interrupt:
            self._launch_langgraph_sprint(
                active.id,
                repo_path=active.repo_path or str(self.repo_path),
                profile=active.profile.value,
                title=active.title,
                resume_value={"approved": True},
            )
            return

        existing = self._orchestrator_tasks.get(active.id)
        if existing is not None and not existing.done():
            # `prepare_plan_node` is finishing; guard the microsecond race where it hits
            # `interrupt()` just before `user_approved` was committed.
            async def _resume_if_interrupted() -> None:
                for _ in range(20):
                    await asyncio.sleep(0.5)
                    if not self.is_mounted:
                        return
                    if await self._has_sprint_interrupt(active.id):
                        self._launch_langgraph_sprint(
                            active.id,
                            repo_path=active.repo_path or str(self.repo_path),
                            profile=active.profile.value,
                            title=active.title,
                            resume_value={"approved": True},
                        )
                        return
                    task_now = self._orchestrator_tasks.get(active.id)
                    if task_now is None or task_now.done():
                        return

            self.run_worker(_resume_if_interrupted(), exclusive=False)
            return

        self._launch_langgraph_sprint(
            active.id,
            repo_path=active.repo_path or str(self.repo_path),
            profile=active.profile.value,
            title=active.title,
            auto_approve=True,
        )

    async def _steer_active_plan(self, active: RunRecord, feedback: str) -> None:
        """Send a live steering update to the active Planner thread without restarting or bumping rounds."""
        from machina.t3_runtime import T3ThreadRuntime
        from machina.workers.t3_prompts import build_plan_steer_prompt

        formatted = format_intent_with_attachments(feedback, self._attached_images)
        self._attached_images.clear()
        await self._refresh_attachments_bar()

        metrics = dict(active.baseline_metrics or {})
        raw_turns = metrics.get("turns")
        turns = (
            [t for t in raw_turns if isinstance(t, dict)]
            if isinstance(raw_turns, list)
            else []
        )
        turns.append({"role": "divider", "text": "Plan Steer"})
        turns.append({"role": "user", "text": formatted})
        metrics["turns"] = turns[-120:]

        plan_tid = str(
            metrics.get("plan_thread_id") or self._t3_plan_thread_id or ""
        ).strip()

        async def _save_steer(
            s: MachinaStore,
            rid_val: str = active.id,
            m_val: dict[str, Any] = metrics,
            tid_val: str = plan_tid,
            fb_val: str = formatted,
        ) -> None:
            await s.update_run_metrics(rid_val, m_val)
            await s.append_event(
                rid_val,
                "orchestrator_plan_steered",
                {"thread_id": tid_val, "feedback": fb_val[:500]},
            )

        with contextlib.suppress(psycopg.Error, OSError, RuntimeError):
            await self._with_store(_save_steer)
        self.runs = [
            r.model_copy(update={"baseline_metrics": metrics}) if r.id == active.id else r
            for r in self.runs
        ]
        self._last_detail_key = None
        if self.is_mounted:
            self._render_live_board(force=True)
            self._update_sidebar(force=True)

        if not plan_tid:
            self._show(
                Text(
                    "↳ Steering note recorded — Planner thread is still starting…",
                    style="#fbbf24",
                ),
                ttl=4.5,
            )
            return

        rt = self._injected_t3_runtime or T3ThreadRuntime()
        steer_prompt = build_plan_steer_prompt(run_id=active.id, feedback=formatted)
        try:
            await rt.dispatch(
                repo_path=Path(active.repo_path or str(self.repo_path)).resolve(),
                title=f"[plan:{active.profile.value}] {(active.title or active.id)[:38]}",
                prompt_text=steer_prompt,
                existing_thread_id=plan_tid,
                provider=self._t3_provider or "",
                model=self._t3_model or "",
                thought_option_id=self._t3_thought_option_id or "thought_level",
                thought_level=self._t3_thought_level or None,
            )
            self._show(
                Text(
                    f"↳ Sent live steering update to Planner ({active.title or active.id})…",
                    style="#c4b5fd",
                ),
                ttl=4.5,
            )
        except Exception as exc:  # noqa: BLE001
            self._show(
                Text(f"✗ Live steer failed: {exc}", style="#f38ba8"),
                ttl=6.0,
            )

    async def _submit_plan_revision(self, active: RunRecord, feedback: str) -> None:
        """Send proposed plan changes back to the Planner via LangGraph."""
        self._pending_plan_revision_run_id = None
        with contextlib.suppress(Exception):
            self.query_one("#prompt-input", _PromptInput).placeholder = (
                "Describe what you want to build, fix, or optimize…"
            )
        formatted = format_intent_with_attachments(feedback, self._attached_images)
        self._attached_images.clear()
        await self._refresh_attachments_bar()
        self._show(
            Text(
                f"↻ Sending requested changes back to Planner for {active.title or active.id}…",
                style="#c4b5fd",
            ),
            ttl=4.5,
        )
        has_interrupt = await self._has_sprint_interrupt(active.id)
        if has_interrupt:
            metrics = dict(active.baseline_metrics or {})
            raw_turns = metrics.get("turns")
            turns = (
                [t for t in raw_turns if isinstance(t, dict)]
                if isinstance(raw_turns, list)
                else []
            )
            turns.append({"role": "divider", "text": "Plan Revision"})
            turns.append({"role": "user", "text": formatted})
            metrics["turns"] = turns[-120:]

            async def _save_revision_turn(
                s: MachinaStore, rid_val: str = active.id, m_val: dict[str, Any] = metrics
            ) -> None:
                await s.update_run_metrics(rid_val, m_val)

            with contextlib.suppress(psycopg.Error, OSError, RuntimeError):
                await self._with_store(_save_revision_turn)
            self.runs = [
                r.model_copy(update={"baseline_metrics": metrics}) if r.id == active.id else r
                for r in self.runs
            ]
            self._last_detail_key = None
            if self.is_mounted:
                self._render_live_board(force=True)
                self._update_sidebar(force=True)
            self._launch_langgraph_sprint(
                active.id,
                repo_path=active.repo_path or str(self.repo_path),
                profile=active.profile.value,
                title=active.title,
                resume_value={"action": "revise", "feedback": formatted},
            )
        else:
            await self._continue_active_run(active, formatted)

    async def _reject_plan_via_langgraph(self, active: RunRecord) -> None:
        """Require user feedback on Reject and route proposed changes back to the Planner."""
        try:
            prompt = self.query_one("#prompt-input", _PromptInput)
            raw_val = prompt.value
            expanded = (
                prompt.expand_pasted(raw_val)
                if isinstance(prompt, _PromptInput)
                else raw_val
            )
            feedback = expanded.strip()
        except Exception:  # noqa: BLE001
            prompt = None
            feedback = ""

        if not feedback:
            self._pending_plan_revision_run_id = active.id
            if prompt is not None:
                prompt.placeholder = "Describe what to change in the plan, then hit Send…"
            self._focus_prompt()
            self._show(
                Text(
                    "✎ Plan rejected — type the changes you want in the input box and hit Send.",
                    style="#fbbf24",
                ),
                ttl=8.0,
            )
            return

        if prompt is not None:
            if isinstance(prompt, _PromptInput):
                prompt.clear_pasted()
            prompt.value = ""
            self._sync_prompt_preview()
        await self._submit_plan_revision(active, feedback)

    async def _resume_escalation_via_langgraph(
        self,
        active: RunRecord,
        task_id: str,
        *,
        action: str,
    ) -> None:
        """Resolve an escalated task through the deterministic LangGraph sprint."""
        clean_action = action.strip().lower()
        try:
            has_interrupt = await self._has_sprint_interrupt(active.id)
            if clean_action in ("grant_retries", "retry"):
                if has_interrupt:
                    self._show(
                        Text(
                            f"↻ Granting retries for {task_id} — resuming LangGraph sprint…",
                            style="#a6e3a1",
                        ),
                        ttl=4.5,
                    )
                    self._launch_langgraph_sprint(
                        active.id,
                        repo_path=active.repo_path or str(self.repo_path),
                        profile=active.profile.value,
                        title=active.title,
                        resume_value={"action": "retry", "extra_retries": 2},
                    )
                    return
                async def _grant(s: MachinaStore) -> dict[str, Any]:
                    return await MachinaEngine(s).resume_escalated_task(
                        active.id, task_id, action="grant_retries", extra_retries=2
                    )

                await self._with_store(_grant)
                self._launch_langgraph_sprint(
                    active.id,
                    repo_path=active.repo_path or str(self.repo_path),
                    profile=active.profile.value,
                    title=active.title,
                    auto_approve=True,
                )
                return

            if clean_action == "abort":
                self._cancel_orchestrator_task(active.id)
                if has_interrupt:
                    task = self._launch_langgraph_sprint(
                        active.id,
                        repo_path=active.repo_path or str(self.repo_path),
                        profile=active.profile.value,
                        title=active.title,
                        resume_value={"action": "abort"},
                    )
                    await task
                else:
                    async def _abort_task(s: MachinaStore) -> dict[str, Any]:
                        return await MachinaEngine(s).resume_escalated_task(
                            active.id, task_id, action="abort"
                        )

                    await self._with_store(_abort_task)
                await self._refresh_state(force=True)
                self._show(Text(f"✗ Aborted escalated task {task_id}", style="#f38ba8"))
                return

            if clean_action == "manual_fix":
                async def _manual(s: MachinaStore) -> dict[str, Any]:
                    return await MachinaEngine(s).resume_escalated_task(
                        active.id, task_id, action="manual_fix"
                    )

                res = await self._with_store(_manual)
                await self._refresh_state(force=True)
                self._show(Text(f"✓ Resumed {task_id} · {res['status']}", style="#a6e3a1"))
                if res.get("dod_passed"):
                    self._launch_langgraph_sprint(
                        active.id,
                        repo_path=active.repo_path or str(self.repo_path),
                        profile=active.profile.value,
                        title=active.title,
                        auto_approve=True,
                    )
                return

            self._show(Text(f"Unknown resume action: {action}", style="#f38ba8"))
        except Exception as exc:  # noqa: BLE001
            self._show(Text(f"Resume failed: {exc}", style="#f38ba8"))

    async def _continue_active_run(self, active: RunRecord, follow_up: str) -> None:
        """Continue iterating inside the active run (fast burst or Plan-thread revision)."""
        if self._is_aborted_run(active):
            self._show(
                Text(
                    "⏹ Aborted run cannot be resumed — use /new or + New Run for a fresh run.",
                    style="#f38ba8",
                ),
                ttl=6.0,
            )
            return
        if self._is_fast_run(active):
            saved_tid = str((active.baseline_metrics or {}).get("t3_thread_id") or "").strip()
            await self._start_fast_run(
                active.profile,
                follow_up,
                continue_run_id=active.id,
                auto_send=True,
                thread_id_override=saved_tid or None,
            )
            return

        metrics = dict(active.baseline_metrics or {})
        next_iteration = active.iteration + 1
        metrics["iteration"] = next_iteration
        metrics["round_started_at"] = datetime.now(UTC).isoformat()
        reset_round_metrics(metrics)

        formatted_follow_up = format_intent_with_attachments(follow_up, self._attached_images)
        turns = list(metrics.get("turns") or [])
        turns.append({"role": "divider", "text": f"Round {next_iteration}"})
        turns.append({"role": "user", "text": formatted_follow_up})
        metrics["turns"] = turns[-120:]

        # Reset UI progress, stale diff/PR caches, and jump back to Overview for the new round
        self._display_pct.pop(active.id, None)
        self._action_context = ("", None)
        self.active_tab = "overview"
        for name in self._TAB_ORDER:
            with contextlib.suppress(Exception):
                self.query_one(f"#tab-{name}", Static).set_class(
                    name == "overview", "-active"
                )
        for _dk in [k for k in self._diff_cache if k[0] == active.id]:
            self._diff_cache.pop(_dk, None)
        if active.pr_url:
            self._pr_details_cache.pop(active.pr_url, None)

        async def _reopen_for_plan(
            s: MachinaStore, rid_val: str = active.id, m_val: dict[str, Any] = metrics
        ) -> None:
            await s.update_run_metrics(rid_val, m_val)
            await s.update_run_status(rid_val, RunStatus.PLANNING)

        self._cancel_orchestrator_task(active.id)
        with contextlib.suppress(psycopg.Error, OSError, RuntimeError):
            await self._with_store(_reopen_for_plan)
            await self._refresh_state(force=True)

        self._attached_images.clear()
        await self._refresh_attachments_bar()
        self._launch_langgraph_sprint(
            active.id,
            repo_path=active.repo_path or str(self.repo_path),
            profile=active.profile.value,
            intent=formatted_follow_up,
            title=active.title,
            auto_approve=False,
        )

    @staticmethod
    def _resolve_git_head(repo_path: Path) -> str:
        """Resolve the current git HEAD SHA or fall back to `'pending'`."""
        try:
            res = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(repo_path),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
        return "pending"

    def _warn_postgres_starting(self, intent: str) -> None:
        """Restore draft text and warn when Postgres is still starting."""
        with contextlib.suppress(Exception):
            inp = self.query_one("#prompt-input", _PromptInput)
            inp.value = intent
            inp.cursor_position = len(intent)
        self._show(
            Text(
                "⏳ PostgreSQL is still starting — wait a few seconds until "
                "'Postgres online' appears in the sidebar, then press Enter.",
                style="#fbbf24",
            ),
            ttl=8.0,
        )

    def _activate_new_run_state(self, created: RunRecord) -> None:
        """Select a newly created run and reset active tabs/lists/board."""
        self._refresh_gen += 1
        self.runs = [created, *(r for r in self.runs if r.id != created.id)]
        self.active_run_id = created.id
        self.active_stories = []
        self.active_tasks = []
        self.active_gates = []
        self.active_events = []
        self._last_detail_key = None
        self.active_tab = "overview"
        for name in self._TAB_ORDER:
            self.query_one(f"#tab-{name}", Static).set_class(name == "overview", "-active")
        self._new_run_page = False
        self._sync_guided_bar()
        self._update_sidebar(force=True)
        self._render_live_board(force=True)

    def _build_guided_run_record(
        self,
        *,
        rid: str,
        profile: RunProfile,
        intent: str,
        base_commit: str,
        formatted_intent: str,
    ) -> RunRecord:
        """Build the initial planning RunRecord with formatted user turn metrics."""
        first_line = intent.splitlines()[0].strip() if intent else ""
        return RunRecord(
            id=rid,
            title=first_line[:60] or rid,
            repo_path=str(self.repo_path),
            profile=profile,
            base_commit=base_commit,
            integration_branch="pending",
            status=RunStatus.PLANNING,
            baseline_metrics=(
                {"turns": [{"role": "user", "text": formatted_intent}]}
                if formatted_intent
                else {}
            ),
        )

    _ASK_ACTIVE_STATUSES: ClassVar[frozenset[str]] = frozenset(
        {"preparing", "queued", "starting", "running", "waiting", "busy"}
    )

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
            with contextlib.suppress(Exception):
                await asyncio.to_thread(
                    interrupt_t3_threads,
                    [tid],
                    reason="User stopped Ask turn",
                )
        self._ask_active_run_id = None
        self._ask_waiting_for_input = False
        self._ask_thread_status = "interrupted"
        self._show(Text("⏹ Stopped Ask turn", style="#fbbf24"))
        self._update_agent_thread_status()
        self._render_live_board(force=True)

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
    def _reconcile_optimistic_ask_items(
        cls,
        existing: list[T3ActivityItem],
        incoming: tuple[T3ActivityItem, ...] | list[T3ActivityItem],
    ) -> list[T3ActivityItem]:
        """Drop optimistic `local-user-*` entries once echoed back by the server."""
        existing_ids = {it.item_id for it in existing}
        new_user_texts = [
            cls._strip_ask_prompt_wrapper(it.text or it.title)
            for it in incoming
            if it.kind == "user"
            and it.item_id not in existing_ids
            and not it.item_id.startswith("local-user-")
            and cls._strip_ask_prompt_wrapper(it.text or it.title)
        ]
        if not new_user_texts:
            return existing
        remaining = list(new_user_texts)
        kept: list[T3ActivityItem] = []
        for it in existing:
            if (
                it.kind == "user"
                and it.item_id.startswith("local-user-")
                and it.status in ("sending", "sent")
                and cls._strip_ask_prompt_wrapper(it.text or it.title) in remaining
            ):
                remaining.remove(cls._strip_ask_prompt_wrapper(it.text or it.title))
                continue
            kept.append(it)
        return kept

    def _is_ask_poll_current(self, tid: str) -> bool:
        return bool(
            self.is_mounted
            and self._ask_session_active
            and self._t3_ask_thread_id == tid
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
        # Only advance the settled cursor once the current turn is terminal; while running,
        # T3 updates reasoning/command/assistant items in-place at the same position.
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
                page = await asyncio.to_thread(
                    read_t3_thread_activity, tid, after_position=cursor
                )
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
        if low in {"running", "starting", "in_progress", "queued", "pending", "sending", "preparing", "waiting", "busy"}:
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
            (user_item.timestamp if user_item else "") or (work_items[0].timestamp if work_items else "")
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
    ) -> list[tuple[T3ActivityItem | None, list[T3ActivityItem], list[T3ActivityItem], list[T3ActivityItem]]]:
        """Group flat Ask activity items into `(user, work, errors, assistant)` turns."""
        turns: list[
            tuple[T3ActivityItem | None, list[T3ActivityItem], list[T3ActivityItem], list[T3ActivityItem]]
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
                cur_work = []
                cur_errors = []
                cur_assistant = []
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
            out.append(
                Padding(Text("… (truncated)", style="dim italic #71717a"), (0, 2, 0, 4))
            )
        return out

    def _build_ask_conversation_tab(self) -> RenderableType:
        blocks: list[RenderableType] = [self._build_ask_header(), Rule(style="#2e1065")]
        if not self._ask_activity_items:
            blocks.append(Text("Waiting for response…", style="dim #71717a"))
        turns = self._group_ask_turns(self._ask_activity_items)
        turn_active = self._is_ask_turn_active()
        for idx, (user_item, work_items, error_items, assistant_items) in enumerate(turns):
            is_last_turn = idx == len(turns) - 1
            if user_item is not None:
                blocks.extend(
                    self._render_user_turn_blocks(
                        self._strip_ask_prompt_wrapper(user_item.text or user_item.title)
                    )
                )
            if work_items:
                # Auto-collapse thinking/command/tool steps once the assistant responds & turn settles
                # (like T3 Code's "Worked for 23s >"), while keeping active in-progress turns expanded.
                can_collapse = bool(assistant_items) and (not is_last_turn or not turn_active)
                is_expanded = (not can_collapse) or (idx in self._ask_expanded_work_turns)
                if can_collapse:
                    dur = self._format_ask_work_duration(user_item, work_items, assistant_items)
                    step_n = len(work_items)
                    step_lbl = f"{step_n} step" if step_n == 1 else f"{step_n} steps"
                    arrow = "▾" if is_expanded else "▸"
                    title = f"{arrow} Worked for {dur} ({step_lbl})" if dur else f"{arrow} Worked ({step_lbl})"
                    toggle_style = Style(
                        color="#a1a1aa",
                        meta={"@click": f"app.toggle_ask_work({idx})"},
                    )
                    blocks.append(Padding(Text(title, style=toggle_style), (0, 2, 0, 2)))
                if is_expanded:
                    for w_item in work_items:
                        blocks.extend(self._render_ask_item_with_trunc(w_item))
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
        prov = self._t3_provider
        model = self._t3_model
        think_option_id, think_value = self._thinking_dispatch_option(prov, model)
        result = await asyncio.to_thread(
            dispatch_t3_prompt,
            repo_path=self.repo_path,
            title=title,
            prompt_text=prompt_text,
            existing_thread_id=existing_thread_id,
            provider=prov,
            model=model,
            thought_option_id=think_option_id,
            thought_level=think_value,
            timeout=30,
            which_fn=shutil.which,
            run_fn=subprocess.run,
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
        self._ask_activity_items = merge_t3_activity_items(
            self._ask_activity_items, [optimistic]
        )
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

    async def _start_guided_run(
        self,
        profile: RunProfile,
        intent: str,
        *,
        continue_run_id: str | None = None,
    ) -> None:
        if self._fast_mode and continue_run_id is None:
            await self._start_fast_run(profile, intent, auto_send=True)
            return
        if (
            continue_run_id is None
            and (self._injected_planner is not None or os.environ.get("MACHINA_LLM_BASE_URL"))
        ):
            await self._start_llm_run(profile, intent)
            return
        if self._injected_store is None and not self.pg_online:
            self._warn_postgres_starting(intent)
            return
        if not self._guard_docker_ready_for_run():
            return

        self._show("")
        self._set_guided_profile(None)
        rid = continue_run_id or f"run-{uuid.uuid4().hex[:8]}"
        base_commit = await asyncio.to_thread(self._resolve_git_head, self.repo_path)
        formatted_intent = format_intent_with_attachments(intent, self._attached_images)
        run_rec = self._build_guided_run_record(
            rid=rid,
            profile=profile,
            intent=intent,
            base_commit=base_commit,
            formatted_intent=formatted_intent,
        )
        try:
            async def _create(s: MachinaStore) -> RunRecord:
                return await s.create_run(run_rec)

            created = await self._with_store(_create)
            self._activate_new_run_state(created)
            await self._refresh_state(force=True)
        except (psycopg.Error, OSError, RuntimeError) as exc:
            self._show(Text(f"✗ Could not create run: {exc}", style="#f38ba8"))
            return

        self._attached_images.clear()
        await self._refresh_attachments_bar()
        self._launch_langgraph_sprint(
            created.id,
            repo_path=created.repo_path or str(self.repo_path),
            profile=created.profile.value,
            intent=formatted_intent,
            title=created.title,
            auto_approve=False,
        )

    async def _start_llm_run(self, profile: RunProfile, intent: str) -> None:
        if self._planning_in_progress:
            return
        self._planning_in_progress = True
        self._plan_started_at = time.monotonic()
        self._update_agent_thread_status()
        self._set_guided_profile(None)
        self.query_one("#guided-bar", Horizontal).display = False

        formatted_intent = format_intent_with_attachments(intent, self._attached_images)
        self._attached_images.clear()
        await self._refresh_attachments_bar()

        status = Text()
        status.append("✦ ", style=f"bold {_BRAND_PURPLE}")
        status.append(f"Planning {profile.value}: ", style="bold #c4b5fd")
        status.append(f"{intent}\n", style="#e4e4e7")
        status.append("  Generating stories, ACs, task DAG & holdouts...", style="#71717a")
        self._show(status)

        try:
            model = os.environ.get("MACHINA_LLM_MODEL", "local-model")
            planner = self._injected_planner or LLMPlanner(model=model)
            bundle = await planner.generate_plan(
                repo_path=self.repo_path,
                profile=profile,
                intent=formatted_intent,
            )

            async def _submit(s: MachinaStore) -> dict[str, Any]:
                return await MachinaEngine(s).submit_plan(
                    repo_path=self.repo_path,
                    profile=profile,
                    intent=formatted_intent,
                    stories=bundle.stories,
                    contract=bundle.contract,
                    tasks=bundle.tasks,
                    holdouts=bundle.holdouts,
                )

            res = await self._with_store(_submit)
            new_run_id = str(res["run_id"])
            self._new_run_page = False
            self.active_run_id = new_run_id
            self.active_tab = "overview"
            await self._refresh_state()
            done_txt = Text()
            done_txt.append("✓ ", style="#a6e3a1")
            done_txt.append(f"Started {new_run_id} ", style="bold #f4f4f5")
            done_txt.append(f"({res.get('status', 'awaiting_approval')})", style=_BRAND_PURPLE)
            self._show(done_txt)
        except Exception as exc:  # noqa: BLE001
            err = Text()
            err.append("✗ Could not start run: ", style="bold #f38ba8")
            err.append(f"{exc}\n", style="#f38ba8")
            err.append(
                "  Set MACHINA_LLM_BASE_URL and MACHINA_LLM_MODEL (or use T3 Code MCP).",
                style="#71717a",
            )
            self._show(err)
        finally:
            self._planning_in_progress = False
            self._plan_started_at = None
            self._update_agent_thread_status()
            self._sync_guided_bar()

    async def on__prompt_input_submitted(self, event: _PromptInput.Submitted) -> None:
        await self._handle_prompt_submitted(event.input, event.value)

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id in ("ho-provider", "ho-model", "ho-thread"):
            await self._handle_handoff_action("ho-send-t3")
            return
        if event.input.id == "tp-plan-input":
            self._apply_t3_thread("plan", event.value.strip() or None)
            return
        if event.input.id == "tp-exec-input":
            self._apply_t3_thread("exec", event.value.strip() or None)
            return
        if event.input.id == "tp-tester-input":
            self._apply_t3_thread("tester", event.value.strip() or None)
            return
        if event.input.id == "tp-review-input":
            self._apply_t3_thread("review", event.value.strip() or None)
            return
        if event.input.id == "tp-ask-input":
            self._apply_t3_thread("ask", event.value.strip() or None)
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
            Text(
                "Usage: /model  |  /model <provider> <model>  |  /model clear",
                style="#f38ba8",
            )
        )

    def _cmd_threads(self, args: list[str]) -> None:
        if not args:
            self._show(self._format_threads_status())
            return
        sub = args[0].lower()
        if sub in ("clear", "reset"):
            self._persist_t3_thread("plan", None)
            self._persist_t3_thread("tester", None)
            self._persist_t3_thread("exec", None)
            self._persist_t3_thread("review", None)
            self._persist_t3_thread("ask", None)
            self._show(
                Text(
                    "✓ Cleared all 5 saved threads — next runs start fresh.",
                    style="#a6e3a1",
                )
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
            if sub == "plan":
                current, label, empty_note = (
                    self._t3_plan_thread_id,
                    "Planning",
                    "(none — next plan starts fresh)",
                )
            elif sub == "ask":
                current, label, empty_note = (
                    self._t3_ask_thread_id,
                    "Ask",
                    "(none — next ask starts fresh)",
                )
            else:
                current, label, empty_note = (
                    self._t3_exec_thread_id,
                    "Execution",
                    "(none — next run starts fresh)",
                )
            self._show(
                Text(
                    f"{label} thread: {current or empty_note}",
                    style=_BRAND_PURPLE if current else "#71717a",
                )
            )
            return
        self._apply_t3_thread(sub, " ".join(args[1:]).strip())

    async def _cmd_doctor(self) -> None:
        await self._refresh_state(force=True)
        txt = Text()
        txt.append(f"git      : {shutil.which('git') or 'MISSING'}\n", style="#bac2de")
        txt.append(f"gh       : {shutil.which('gh') or 'MISSING'}\n", style="#bac2de")
        txt.append(
            f"Docker   : {self.docker_version or 'UNAVAILABLE'}\n",
            style="#a6e3a1" if self.docker_version else "#f38ba8",
        )
        txt.append(
            f"Postgres : {get_database_url() if self.pg_online else 'UNAVAILABLE'}\n",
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
        cfg = detect_repo_config(self.repo_path)
        saved = save_config(self.repo_path, cfg)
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


def _install_windows_webdriver_esc_fix() -> None:
    """Fix Textual WebDriver single-tap Esc hang on Windows.

    On Windows, ``InputReader`` blocks in ``os.read`` ignoring ``timeout``, so
    ``XTermParser.tick()`` never runs after a lone ``0x1b`` byte until another
    key arrives. Pumping ``InputReader`` through a daemon thread + timed
    ``queue.Queue.get(timeout=0.02)`` keeps ``XTermParser`` single-threaded and
    flushes bare ``Esc`` within ~20ms.
    """
    if sys.platform != "win32":
        return
    if "web_driver" not in os.environ.get("TEXTUAL_DRIVER", ""):
        return
    import queue
    import threading
    from codecs import getincrementaldecoder

    from textual._xterm_parser import XTermParser
    from textual.drivers import web_driver as _wd

    if getattr(_wd.WebDriver.run_input_thread, "_machina_esc_fixed", False):
        return

    def _patched_run_input_thread(self: Any) -> None:
        input_reader = self._input_reader
        parser = XTermParser(debug=self._debug)
        decode = getincrementaldecoder("utf-8")().decode
        byte_stream = _wd.ByteStream()
        chunks: queue.Queue[bytes | None] = queue.Queue()

        def _pump() -> None:
            try:
                for raw in input_reader:
                    chunks.put(raw)
            finally:
                chunks.put(None)

        threading.Thread(target=_pump, daemon=True).start()
        try:
            while True:
                try:
                    data = chunks.get(timeout=0.02)
                except queue.Empty:
                    data = b""
                if data is None:
                    break
                if data:
                    for packet_type, payload in byte_stream.feed(data):
                        if packet_type == "D":
                            for ev in parser.feed(decode(payload)):
                                self.process_message(ev)
                        else:
                            self._on_meta(packet_type, payload)
                for ev in parser.tick():
                    self.process_message(ev)
        except _wd._ExitInput:
            pass
        except Exception:  # noqa: BLE001
            import traceback

            _wd.log(traceback.format_exc())
        finally:
            input_reader.close()

    _patched_run_input_thread._machina_esc_fixed = True  # type: ignore[attr-defined]
    _wd.WebDriver.run_input_thread = _patched_run_input_thread  # type: ignore[method-assign]


def _install_t3_terminal_mouse_fix() -> None:
    """Keep Textual in SGR cell mouse mode (`?1006h`) inside T3 Code's terminal.

    T3 Code's embedded Ghostty terminal advertises mode 2048 (in-band window
    resize), which causes Textual's ``LinuxDriver`` to enable mode 1016
    (SGR-Pixels) and scale incoming mouse coordinates by cell pixel dimensions.
    Disabling 2048/1016 keeps both sides on standard SGR cell coordinates so
    clicks hit the right widgets.
    """
    if os.environ.get("TERM_PROGRAM") != "t3code":
        return
    from textual import constants as _textual_constants

    _textual_constants.SMOOTH_SCROLL = False  # type: ignore[misc]
    if sys.platform == "win32":
        return
    from textual.drivers import linux_driver as _ld

    if getattr(_ld.LinuxDriver._query_in_band_window_resize, "_machina_t3_fixed", False):
        return

    def _noop_query_2048(self: Any) -> None:
        return

    def _noop_enable_mouse_pixels(self: Any) -> None:
        return

    _noop_query_2048._machina_t3_fixed = True  # type: ignore[attr-defined]
    _ld.LinuxDriver._query_in_band_window_resize = _noop_query_2048  # type: ignore[method-assign]
    _ld.LinuxDriver._enable_mouse_pixels = _noop_enable_mouse_pixels  # type: ignore[method-assign]


def run_tui(repo_path: Path | None = None) -> None:
    """Launch the interactive Machina TUI."""
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    # Pre-import textual_image before Textual owns stdin so its one-time DA1 Sixel
    # capability query completes cleanly and never leaks escape replies into `#prompt-box`.
    with contextlib.suppress(Exception):
        import textual_image.widget  # noqa: F401
    _install_windows_webdriver_esc_fix()
    _install_t3_terminal_mouse_fix()
    MachinaTUI(repo_path=repo_path).run()
