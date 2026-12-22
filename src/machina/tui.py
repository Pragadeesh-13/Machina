"""Minimal interactive Terminal UI for Machina (`machina` / `machina tui`)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

import psycopg
from rich import box
from rich.console import Group, RenderableType
from rich.markdown import Markdown
from rich.padding import Padding
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

os.environ.setdefault("ESCDELAY", "15")

from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Input, Static

from machina import __version__
from machina.attachments import (
    dedupe_attachments,
    format_intent_with_attachments,
    is_probably_image_path,
    remove_attachment,
    validate_image_path,
)
from machina.config import DockerConfig, detect_repo_config, load_config, save_config
from machina.db.store import MachinaStore, get_database_url
from machina.engine import MachinaEngine
from machina.models import (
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
)
from machina.planning_docs import (
    PlanningSession,
    ReviewDocument,
    apply_document_feedback,
    build_planning_agent_prompt,
    confirm_planning_stage,
    create_planning_session,
    default_dod_document,
    default_dor_document,
    format_review_docs_for_prompt,
    load_planning_session,
    save_planning_session,
    submit_planning_feedback,
)
from machina.sandbox.docker_runner import (
    DockerRunner,
    DockerUnavailableError,
    invalidate_db_probe_cache,
    probe_postgres_ready,
)
from machina.workers.planner import LLMPlanner, dispatch_t3_prompt

# Wide (60 cols): 6-row block-letter MACHINA
LOGO_FULL = [
    "███╗   ███╗ █████╗  ██████╗██╗  ██╗██╗███╗   ██╗ █████╗ ",
    "████╗ ████║██╔══██╗██╔════╝██║  ██║██║████╗  ██║██╔══██╗",
    "██╔████╔██║███████║██║     ███████║██║██╔██╗ ██║███████║",
    "██║╚██╔╝██║██╔══██║██║     ██╔══██║██║██║╚██╗██║██╔══██║",
    "██║ ╚═╝ ██║██║  ██║╚██████╗██║  ██║██║██║ ╚████║██║  ██║",
    "╚═╝     ╚═╝╚═╝  ╚═╝ ╚═════╝╚═╝  ╚═╝╚═╝╚═╝  ╚═══╝╚═╝  ╚═╝",
]

# Medium (29 cols): 3-row compact half-block MACHINA
LOGO_MEDIUM = [
    "█▄ ▄█ ▄▀▄ ▄▀▀ █ █ █ █▄ █ ▄▀▄",
    "█ ▀ █ █▀█ █   █▀█ █ █ ▀█ █▀█",
    "▀   ▀ ▀ ▀  ▀▀ ▀ ▀ ▀ ▀  ▀ ▀ ▀",
]

# Uniform rich violet (`#8b5cf6`) with deep `#2e1065` shadow on obsidian black
_BRAND_PURPLE = "#8b5cf6"
_BRAND_SHADOW = "#2e1065"
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")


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


def _render_tips() -> Text:
    txt = Text()
    txt.append("/runs", style=_BRAND_PURPLE)
    txt.append(" · ", style="#52525b")
    txt.append("/approve", style=_BRAND_PURPLE)
    txt.append(" · ", style="#52525b")
    txt.append("/stories", style=_BRAND_PURPLE)
    txt.append(" · ", style="#52525b")
    txt.append("/gates", style=_BRAND_PURPLE)
    txt.append(" · ", style="#52525b")
    txt.append("/events", style=_BRAND_PURPLE)
    txt.append(" · ", style="#52525b")
    txt.append("/report", style=_BRAND_PURPLE)
    txt.append(" · ", style="#52525b")
    txt.append("/help", style=_BRAND_PURPLE)
    return txt


_KNOWN_SLASH_COMMANDS: frozenset[str] = frozenset(
    {
        "/quit",
        "/exit",
        "/q",
        "/clear",
        "/new",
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

_T3_MODEL_PRESETS: list[tuple[str, str, str]] = [
    ("antigravity", "gemini-4-neon", "Gemini Neon (antigravity)"),
    ("antigravity", "gemini-helium", "Gemini Helium (antigravity)"),
    ("antigravity", "claude-sonnet-5-5", "Claude Sonnet 5.5 (antigravity)"),
    ("antigravity", "claude-opus-5-5", "Claude Opus 5.5 (antigravity)"),
    ("codex", "gpt-6-luna", "GPT-6 Luna (codex)"),
]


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

_T3_THOUGHT_LEVELS: tuple[str, ...] = ("low", "medium", "high")
_DEFAULT_T3_THOUGHT_LEVEL: str = "medium"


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

    #tips {
        margin: 0 0 1 0;
        background: #08070c;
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

    #tab-row-actions {
        width: auto;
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
        color: #e4e4e7;
    }

    .tab-item.-active {
        color: #f4f4f5;
        background: #2e1065;
        text-style: bold;
    }

    #live-board {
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
        margin: 0;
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

    .model-chip {
        width: auto;
        height: 1;
        padding: 0;
        margin: 0 1 0 0;
        color: #c4b5fd;
        background: #1e1635;
    }

    .model-chip:hover {
        color: #f4f4f5;
        background: #4c1d95;
    }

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
        max-height: 20;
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

    #tp-plan-actions {
        height: 1;
        margin: 1 0 1 0;
        align: left middle;
    }

    #tp-exec-actions {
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
    #tp-clear-both {
        width: 1fr;
        padding: 0 1;
        margin: 0 1 0 0;
        content-align: center middle;
    }

    #tp-plan-new,
    #tp-exec-new,
    #tp-close {
        width: 1fr;
        padding: 0 1;
        margin: 0;
        content-align: center middle;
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
        margin: 0 0 0 1;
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
        height: 3;
        border: round #2e1065;
        background: #08070c;
        padding: 0 1;
        align: left middle;
    }

    #prompt-attach {
        width: 2;
        height: 1;
        color: #a1a1aa;
        content-align: left middle;
    }

    #prompt-attach:hover {
        color: #c4b5fd;
    }

    #prompt-box:focus-within {
        border: round #8b5cf6;
    }

    #prompt-input {
        width: 1fr;
        height: 1;
        border: none;
        background: #08070c;
        color: #f4f4f5;
        padding: 0;
    }

    #prompt-input:focus {
        border: none;
        background: #08070c;
        background-tint: transparent;
    }

    #prompt-input > .input--cursor {
        background: #8b5cf6;
        color: #08070c;
        text-style: bold;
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
        Binding("ctrl+b", "toggle_sidebar", "Toggle sidebar", show=False, priority=True),
        Binding("ctrl+l", "clear_log", "Clear output", show=False, priority=True),
        Binding("ctrl+c", "quit", "Quit", show=False, priority=True),
    ]

    _SLASH_COMMANDS: ClassVar[list[tuple[str, str, bool]]] = [
        ("/new", "Start a guided run (feature / bugfix / optimize)", False),
        ("/fast", "Toggle Fast Mode (skip planning, DoR & DoD for fast bursts)", False),
        ("/overview", "Pipeline progress, stages, agents & tasks (F1)", False),
        ("/stories", "User stories & Given/When/Then ACs (F2)", False),
        ("/gates", "DoR & DoD criteria, exit codes & traces (F3)", False),
        ("/dor", "Jump to Definition of Ready & Done checks", False),
        ("/dod", "Jump to Definition of Ready & Done checks", False),
        ("/events", "Live audit event table (F4)", False),
        ("/diff", "Inline git diff viewer for the active run", False),
        ("/report", "Rendered Markdown delivery report (F5)", False),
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
        ("/threads", "Manage reusable plan & exec T3 threads (/threads [plan|exec <id|new|clear>|clear])", False),
        ("/doctor", "Check git, gh, Docker, and PostgreSQL", False),
        ("/start-postgres", "Start Postgres via Docker Compose & init schema", False),
        ("/init", "Initialize .machina/config.yaml in current repo", False),
        ("/help", "Show all slash commands", False),
        ("/clear", "Clear command output (^l)", False),
        ("/quit", "Exit Machina (^c)", False),
    ]

    def __init__(
        self,
        *,
        repo_path: Path | None = None,
        store: MachinaStore | None = None,
        planner: LLMPlanner | None = None,
        t3_launcher: Any = None,
    ) -> None:
        super().__init__()
        self.repo_path = (repo_path or Path.cwd()).resolve()
        self._injected_store = store
        self._managed_store: MachinaStore | None = None
        self._injected_planner = planner
        self._injected_t3_launcher = t3_launcher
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
        self._sidebar_run_lines: list[tuple[int, int, str]] = []
        self._sidebar_start_pg_line: int | None = None
        self._sidebar_ongoing_header_line: int | None = None
        self._sidebar_completed_header_line: int | None = None
        self._ongoing_expanded: bool = True
        self._completed_expanded: bool = False
        self._starting_postgres: bool = False
        self._slash_matches: list[tuple[str, str, bool]] = []
        self._slash_idx: int = 0
        self._action_context: tuple[str, str | None] = ("", None)
        self._selected_profile: RunProfile | None = None
        self._fast_mode: bool = False
        self._planning_in_progress: bool = False
        self._plan_started_at: float | None = None
        self._pending_handoff: tuple[RunProfile, str, str] | None = None
        self._pending_handoff_fast: bool = False
        self._pending_handoff_run_id: str | None = None
        self._new_run_page: bool = True
        self._attached_images: list[Path] = []
        self._show_gen: int = 0
        self._review_active: bool = False
        self._review_stage: str = "dor"
        self._review_profile: RunProfile | None = None
        self._review_intent: str = ""
        self._review_run_id: str | None = None
        self._review_dor: ReviewDocument | None = None
        self._review_dod: ReviewDocument | None = None
        self._review_proposing_change: bool = False
        self._review_draft_id: str | None = None
        self._review_status: str = "ready_for_review"
        self._review_via_agent: bool = False
        self._review_t3_thread_id: str | None = None
        self._t3_provider: str = ""
        self._t3_model: str = ""
        self._t3_thought_level: str = _DEFAULT_T3_THOUGHT_LEVEL
        self._t3_plan_thread_id: str = ""
        self._t3_exec_thread_id: str = ""
        self._demo_video_enabled: bool = True

    def compose(self) -> ComposeResult:
        with Vertical(id="main"):
            with VerticalScroll(id="stream"):
                with Horizontal(id="logo-row"):
                    yield Static(_render_logo(), id="logo")
                    with Horizontal(id="top-actions", classes="btn-group"):
                        yield Static("◫ Open", id="top-sidebar-btn", classes="top-util-btn")
                with Horizontal(id="tab-row"):
                    with Horizontal(id="tab-bar"):
                        yield Static("Overview", id="tab-overview", classes="tab-item -active")
                        yield Static("Stories & ACs", id="tab-stories", classes="tab-item")
                        yield Static("DoR & DoD", id="tab-gates", classes="tab-item")
                        yield Static("Events", id="tab-events", classes="tab-item")
                        yield Static("Diff", id="tab-diff", classes="tab-item")
                        yield Static("Report", id="tab-report", classes="tab-item")
                    with Horizontal(id="tab-row-actions", classes="btn-group"):
                        yield Static("Merge PR", id="act-merge-pr", classes="action-btn -approve")
                yield Static("", id="live-board")
                with Horizontal(id="action-bar"):
                    yield Static("", id="action-label")
                    yield Static("Approve DoR", id="act-approve", classes="action-btn -approve")
                    yield Static("Reject", id="act-reject", classes="action-btn -danger")
                    yield Static("Run in T3 Code", id="act-run-t3", classes="action-btn -approve")
                    yield Static(
                        "Grant Retries", id="act-grant-retries", classes="action-btn -approve"
                    )
                    yield Static("Manual Fix", id="act-manual-fix", classes="action-btn -neutral")
                    yield Static("Abort", id="act-abort", classes="action-btn -danger")
                    yield Static("✓ Mark Run Done", id="act-mark-done", classes="action-btn -approve")
                    yield Static(
                        "Propose Change", id="act-propose-change", classes="action-btn -neutral"
                    )
                    yield Static("Confirm", id="act-confirm-review", classes="action-btn -approve")
                    yield Static("Cancel", id="act-cancel-review", classes="action-btn -danger")
                yield Static("", id="command-log")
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
                yield Static(
                    "  Environment check (/doctor)",
                    id="menu-act-doctor",
                    classes="model-opt",
                )
                yield Static("  Manage threads…", id="menu-act-threads", classes="model-opt")
                yield Static("  Show help (/help)", id="menu-act-help", classes="model-opt")
            with Horizontal(id="guided-bar"):
                yield Static("What's on your mind:", id="guided-label")
                with Horizontal(id="profile-group", classes="btn-group"):
                    yield Static("Feature", id="prof-feature", classes="profile-chip")
                    yield Static("Bugfix", id="prof-bugfix", classes="profile-chip")
                    yield Static("Optimize", id="prof-optimize", classes="profile-chip")
                yield Static("│", classes="bar-sep")
                yield Static("⚡ Fast", id="fast-mode-btn", classes="profile-chip")
                yield Static("", id="guided-hint")
            with Horizontal(id="attachments-bar"):
                pass
            with Horizontal(id="prompt-box"):
                yield Static("+ ", id="prompt-attach")
                yield Static("▶ ", id="prompt-send")
                yield Input(
                    placeholder="Pick Feature / Bugfix / Optimize, or type / for commands",
                    id="prompt-input",
                    select_on_focus=False,
                )
        with VerticalScroll(id="sidebar"):
            with Horizontal(id="sidebar-top-row"):
                yield Static("+ New Run", id="sb-new-run-btn")
                yield Static("◫ Hide", id="sb-hide-btn")
            yield Static("", id="sidebar-content")
            yield Static("AGENT", classes="sb-section-title")
            with Vertical(id="settings-group"):
                yield Static("Model: pick…", id="model-picker-btn", classes="sb-chip")
                with Vertical(id="model-picker-box"):
                    yield Static("Select model", id="model-picker-header")
                    for idx, (_, model, label) in enumerate(_T3_MODEL_PRESETS):
                        yield Static(
                            f"  {label} · {model}",
                            id=f"model-opt-{idx}",
                            classes="model-opt",
                        )
                yield Static("Think: medium", id="thought-picker-btn", classes="sb-chip")
                with Vertical(id="thought-picker-box"):
                    yield Static("Thinking level", id="thought-picker-header")
                    for level in _T3_THOUGHT_LEVELS:
                        yield Static(
                            f"  {level}",
                            id=f"thought-opt-{level}",
                            classes="model-opt",
                        )
                yield Static("Threads: new", id="threads-picker-btn", classes="sb-chip")
                with Vertical(id="threads-picker-box"):
                    yield Static("Threads", id="threads-picker-header")
                    with Horizontal(classes="tp-row"):
                        yield Static("Plan:", classes="tp-label")
                        yield Input(
                            value="",
                            placeholder="fresh (or id)",
                            id="tp-plan-input",
                            classes="tp-input",
                            select_on_focus=False,
                        )
                    with Horizontal(id="tp-plan-actions", classes="tp-actions"):
                        yield Static("Save", id="tp-plan-save", classes="action-btn -approve")
                        yield Static("New", id="tp-plan-new", classes="action-btn -neutral")
                    with Horizontal(classes="tp-row"):
                        yield Static("Exec:", classes="tp-label")
                        yield Input(
                            value="",
                            placeholder="fresh (or id)",
                            id="tp-exec-input",
                            classes="tp-input",
                            select_on_focus=False,
                        )
                    with Horizontal(id="tp-exec-actions", classes="tp-actions"):
                        yield Static("Save", id="tp-exec-save", classes="action-btn -approve")
                        yield Static("New", id="tp-exec-new", classes="action-btn -neutral")
                    with Horizontal(id="tp-footer-actions", classes="tp-actions"):
                        yield Static("Clear", id="tp-clear-both", classes="action-btn -danger")
                        yield Static("Close", id="tp-close", classes="action-btn -neutral")
                yield Static("● Video: ON", id="demo-video-btn", classes="sb-chip")
            yield Static("", id="agent-thread-status")
            yield Static(
                "tab tabs · ^n run · ^b hide\n^l clear · ^c quit",
                id="sidebar-keys",
            )

    async def on_mount(self) -> None:
        self.query_one("#stream").can_focus = False
        self.query_one("#sidebar").can_focus = False
        self._t3_provider, self._t3_model = self._resolve_initial_t3_model()
        self._t3_thought_level = self._resolve_initial_t3_thought_level()
        self._t3_plan_thread_id, self._t3_exec_thread_id = self._resolve_initial_t3_threads()
        self._demo_video_enabled = self._resolve_initial_demo_video()
        self._sync_model_widgets()
        self._sync_thought_widgets()
        self._sync_thread_widgets()
        self._sync_demo_video_widget()
        self._sync_guided_bar()
        self._sync_sidebar_toggle_btn()
        self._update_agent_thread_status()
        self._update_responsive_logo()
        self._focus_prompt()
        await self._refresh_state()
        if self._injected_store is None:
            self.set_interval(1.0, self._poll_live)
            self.set_interval(0.12, self._tick_shimmer)

    async def on_unmount(self) -> None:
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
        cfg_prov = ""
        cfg_model = ""
        try:
            cfg = load_config(self.repo_path)
            cfg_prov = (cfg.defaults.t3_provider or "").strip()
            cfg_model = (cfg.defaults.t3_model or "").strip()
        except Exception:  # noqa: BLE001  # noqa: BLE001
            cfg_prov = ""
            cfg_model = ""
        return (env_prov or cfg_prov, env_model or cfg_model)

    def _resolve_initial_demo_video(self) -> bool:
        try:
            return bool(load_config(self.repo_path).demo.enabled)
        except Exception:  # noqa: BLE001
            return True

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

    def _resolve_initial_t3_threads(self) -> tuple[str, str]:
        env_plan = os.environ.get("MACHINA_T3_PLAN_THREAD_ID", "").strip()
        env_exec = os.environ.get("MACHINA_T3_EXEC_THREAD_ID", "").strip()
        cfg_plan = ""
        cfg_exec = ""
        try:
            cfg = load_config(self.repo_path)
            cfg_plan = (cfg.defaults.t3_plan_thread_id or "").strip()
            cfg_exec = (cfg.defaults.t3_exec_thread_id or "").strip()
        except Exception:  # noqa: BLE001  # noqa: BLE001
            cfg_plan = ""
            cfg_exec = ""
        return (env_plan or cfg_plan, env_exec or cfg_exec)

    def _resolve_initial_t3_thought_level(self) -> str:
        env_level = os.environ.get("MACHINA_T3_THOUGHT_LEVEL", "").strip().lower()
        if env_level in _T3_THOUGHT_LEVELS:
            return env_level
        with contextlib.suppress(Exception):
            cfg = load_config(self.repo_path)
            cfg_level = (cfg.defaults.t3_thought_level or "").strip().lower()
            if cfg_level in _T3_THOUGHT_LEVELS:
                return cfg_level
        return _DEFAULT_T3_THOUGHT_LEVEL

    def _thought_picker_label(self) -> str:
        level = self._t3_thought_level or _DEFAULT_T3_THOUGHT_LEVEL
        return f"Think: {level}"

    def _sync_thought_widgets(self) -> None:
        current = self._t3_thought_level or _DEFAULT_T3_THOUGHT_LEVEL
        with contextlib.suppress(Exception):
            self.query_one("#thought-picker-btn", Static).update(self._thought_picker_label())
        for level in _T3_THOUGHT_LEVELS:
            with contextlib.suppress(Exception):
                opt = self.query_one(f"#thought-opt-{level}", Static)
                is_active = current == level
                prefix = "✓ " if is_active else "  "
                opt.update(f"{prefix}{level}")
                opt.set_class(is_active, "-selected")

    def _toggle_actions_menu(self) -> None:
        box = self.query_one("#actions-menu-box", Vertical)
        if not box.display:
            if self._slash_matches:
                self._hide_slash_menu()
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
            self.query_one("#model-picker-box", Vertical).display = False
            self.query_one("#threads-picker-box", Vertical).display = False
            self.query_one("#actions-menu-box", Vertical).display = False
            self._sync_thought_widgets()
            box.display = True
        else:
            box.display = False

    def _apply_t3_thought_level(self, level: str) -> None:
        clean = level.strip().lower()
        if clean not in _T3_THOUGHT_LEVELS:
            self._show(
                Text("Thinking level must be one of: low, medium, high.", style="#f38ba8")
            )
            return
        self._t3_thought_level = clean
        self._sync_thought_widgets()
        self.query_one("#thought-picker-box", Vertical).display = False
        try:
            try:
                cfg = load_config(self.repo_path)
            except FileNotFoundError:
                cfg = detect_repo_config(self.repo_path)
            cfg.defaults.t3_thought_level = clean
            save_config(self.repo_path, cfg)
            self._show(Text(f"✓ Thinking level set to {clean} (saved)", style="#a6e3a1"))
        except Exception:  # noqa: BLE001  # noqa: BLE001
            self._show(Text(f"✓ Thinking level set to {clean}", style="#a6e3a1"))
        self._update_sidebar()

    def _threads_picker_label(self) -> str:
        saved = int(bool(self._t3_plan_thread_id)) + int(bool(self._t3_exec_thread_id))
        if saved == 0:
            return "Threads: new"
        return f"Threads {saved}/2"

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
            self.query_one("#tp-exec-input", Input).value = self._t3_exec_thread_id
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
            else:
                cfg.defaults.t3_exec_thread_id = clean
            save_config(self.repo_path, cfg)
            return True
        except Exception:  # noqa: BLE001  # noqa: BLE001
            return False

    def _apply_t3_thread(self, role: str, thread_id: str | None) -> None:
        clean = (thread_id or "").strip() or None
        if clean and clean.lower() in ("new", "fresh", "clear", "reset"):
            clean = None
        saved = self._persist_t3_thread(role, clean)
        label = "Planning" if role == "plan" else "Execution"
        if clean:
            suffix = " (saved)" if saved else ""
            self._show(
                Text(f"✓ {label} thread set to {clean}{suffix}", style="#a6e3a1")
            )
        else:
            self._show(
                Text(f"✓ {label} thread cleared — next run starts a fresh thread.", style="#a6e3a1")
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
        txt.append(
            "\n\nUsage: /threads plan <id|new|clear>  |  /threads exec <id|new|clear>  |  /threads clear",
            style="#71717a",
        )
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
        self.query_one("#ho-provider", Input).value = self._t3_provider
        self.query_one("#ho-model", Input).value = self._t3_model
        self.query_one("#model-picker-btn", Static).update(self._model_picker_label())
        for idx, (prov, model, label) in enumerate(_T3_MODEL_PRESETS):
            opt = self.query_one(f"#model-opt-{idx}", Static)
            is_active = self._t3_provider == prov and self._t3_model == model
            prefix = "✓ " if is_active else "  "
            glyph, color = _model_brand_icon(model, prov)
            line = Text()
            line.append(prefix, style="#a6e3a1" if is_active else "#71717a")
            line.append(f"{glyph} ", style=f"bold {color}")
            line.append(f"{label} · {model}")
            opt.update(line)
            opt.set_class(is_active, "-selected")

    def _toggle_model_picker(self) -> None:
        box = self.query_one("#model-picker-box", Vertical)
        if not box.display:
            if self._slash_matches:
                self._hide_slash_menu()
            self.query_one("#thought-picker-box", Vertical).display = False
            self.query_one("#threads-picker-box", Vertical).display = False
            self.query_one("#actions-menu-box", Vertical).display = False
            self._sync_model_widgets()
            box.display = True
        else:
            box.display = False

    def _apply_t3_model(self, provider: str | None, model: str | None) -> None:
        clean_prov = (provider or "").strip()
        clean_model = (model or "").strip()
        self._t3_provider = clean_prov
        self._t3_model = clean_model
        self._sync_model_widgets()
        self.query_one("#model-picker-box", Vertical).display = False

        if clean_prov and clean_model:
            try:
                try:
                    cfg = load_config(self.repo_path)
                except FileNotFoundError:
                    cfg = detect_repo_config(self.repo_path)
                cfg.defaults.t3_provider = clean_prov
                cfg.defaults.t3_model = clean_model
                save_config(self.repo_path, cfg)
                self._show(
                    Text(
                        f"✓ Model set to {clean_prov} / {clean_model} (saved)",
                        style="#a6e3a1",
                    )
                )
            except Exception as exc:  # noqa: BLE001
                self._show(
                    Text(
                        f"Model set to {clean_prov} / {clean_model} (save failed: {exc})",
                        style="#f9e2af",
                    )
                )
        else:
            try:
                cfg = load_config(self.repo_path)
                cfg.defaults.t3_provider = None
                cfg.defaults.t3_model = None
                save_config(self.repo_path, cfg)
            except FileNotFoundError:
                pass
            except Exception as exc:  # noqa: BLE001
                self._show(Text(f"Cleared model (save failed: {exc})", style="#f9e2af"))
                self._update_sidebar()
                return
            self._show(Text("✓ Cleared saved T3 Code model.", style="#a6e3a1"))

        self._update_sidebar()

    def _update_responsive_logo(self, total_width: int | None = None) -> None:
        sidebar = self.query_one("#sidebar")
        sidebar_width = 28 if sidebar.display else 0
        width = total_width if total_width is not None else self.size.width
        main_width = max(1, width - sidebar_width - 7)
        self.query_one("#logo", Static).update(_render_logo(main_width))
        with contextlib.suppress(Exception):
            self.query_one("#tab-row").set_class(main_width < 84, "-narrow")

    def on_resize(self, event: events.Resize) -> None:
        self._update_responsive_logo(total_width=event.size.width)
        if self._active_run() is not None and self.active_tab == "overview":
            self._render_live_board(force=True)

    def _focus_prompt(self) -> None:
        prompt = self.query_one("#prompt-input", Input)
        self.screen.set_focus(prompt, scroll_visible=False)
        prompt.cursor_blink = True
        prompt._restart_blink()

    async def _poll_live(self) -> None:
        await self._refresh_state()

    def _tick_shimmer(self) -> None:
        ongoing, _ = self._partition_runs()
        has_ongoing = bool(ongoing)
        active = self._active_run()
        render_overview = (
            self.active_tab == "overview"
            and active is not None
            and not self._is_completed_run(active)
        )
        render_review = self._review_active and self._review_status in ("drafting", "revising")
        if not has_ongoing and not render_overview and not render_review:
            return
        self._shimmer_frame += 1
        if has_ongoing:
            self._update_sidebar()
        if render_overview or render_review:
            self._render_live_board()

    def _click_hits_prompt(self, event: events.MouseEvent) -> bool:
        """Check whether absolute screen coordinates fall anywhere inside `#prompt-box`."""
        prompt_box = self.query_one("#prompt-box")
        return prompt_box.region.contains(int(event.screen_x), int(event.screen_y))

    def _click_hits_tab(self, event: events.MouseEvent) -> str | None:
        tab_bar = self.query_one("#tab-bar")
        if not tab_bar.display or not tab_bar.region.contains(int(event.screen_x), int(event.screen_y)):
            return None
        for name in self._TAB_ORDER:
            tab = self.query_one(f"#tab-{name}")
            if tab.region.contains(int(event.screen_x), int(event.screen_y)):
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
                    "⚡ Fast Mode ON — bursts skip planning, DoR, and DoD verification.",
                    style="#fbbf24",
                )
            )
        else:
            self._show(
                Text("Fast Mode OFF — full Machina planning, DoR & DoD gates enabled.", style="#a1a1aa")
            )

    def _set_guided_profile(self, profile: RunProfile | None) -> None:
        self._selected_profile = profile
        prompt = self.query_one("#prompt-input", Input)
        hint = self.query_one("#guided-hint", Static)
        for prof in (RunProfile.FEATURE, RunProfile.BUGFIX, RunProfile.OPTIMIZE):
            chip = self.query_one(f"#prof-{prof.value}", Static)
            chip.set_class(prof == profile, "-selected")
        if profile is None:
            hint.update("⚡ skips DoR/DoD" if self._fast_mode else "")
            prompt.placeholder = (
                "⚡ Pick Feature / Bugfix / Optimize for a fast burst..."
                if self._fast_mode
                else "Pick Feature / Bugfix / Optimize, or type / for commands"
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

    def _click_hits_handoff_input(self, event: events.MouseEvent) -> Input | None:
        box = self.query_one("#handoff-box", Vertical)
        if box.display:
            for iid in ("#ho-provider", "#ho-model", "#ho-thread"):
                inp = self.query_one(iid, Input)
                if inp.region.contains(int(event.screen_x), int(event.screen_y)):
                    return inp
        tbox = self.query_one("#threads-picker-box", Vertical)
        if tbox.display:
            for iid in ("#tp-plan-input", "#tp-exec-input"):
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

    def _sync_guided_bar(self) -> None:
        with contextlib.suppress(Exception):
            self.query_one("#guided-bar").display = self._new_run_page
            if not self._new_run_page and not self._review_active:
                active = self._active_run()
                if active is not None:
                    prompt = self.query_one("#prompt-input", Input)
                    if self._is_fast_run(active):
                        prompt.placeholder = (
                            "⚡ Continue this fast run… (or /new for a fresh run)"
                        )
                    else:
                        prompt.placeholder = (
                            "Continue this run (updates DoR & DoD)… (or /new for a fresh run)"
                        )

    def _open_new_run_page(self) -> None:
        self._new_run_page = True
        self._review_active = False
        self._review_stage = "dor"
        self._review_profile = None
        self._review_intent = ""
        self._review_run_id = None
        self._review_dor = None
        self._review_dod = None
        self._review_proposing_change = False
        self._review_draft_id = None
        self._review_status = "ready_for_review"
        self._review_via_agent = False
        self._review_t3_thread_id = None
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

    async def on_mouse_down(self, event: events.MouseDown) -> None:
        """Focus the input when clicking `#prompt-box`, handle tabs & sidebar runs."""
        tab_name = self._click_hits_tab(event)
        if tab_name is not None:
            self.action_set_tab(tab_name)
            return
        ho_inp = self._click_hits_handoff_input(event)
        if ho_inp is not None:
            self.screen.set_focus(ho_inp, scroll_visible=False)
            return
        group_hit = self._click_hits_sidebar_header(event)
        if group_hit == "ongoing":
            self._ongoing_expanded = not self._ongoing_expanded
            self._update_sidebar(force=True)
            return
        if group_hit == "completed":
            self._completed_expanded = not self._completed_expanded
            self._update_sidebar(force=True)
            return
        run_id = self._click_hits_sidebar_run(event)
        if run_id is not None:
            self.screen.set_focus(None)
            if run_id != self.active_run_id or self._new_run_page:
                self._new_run_page = False
                self._sync_guided_bar()
                self.active_run_id = run_id
                await self._refresh_state()
            return
        if self._click_hits_sidebar_start_pg(event):
            await self._start_postgres()
            return
        if self._click_hits_prompt(event):
            self._focus_prompt()
        else:
            self.screen.set_focus(None)

    def on_mouse_up(self, event: events.MouseUp) -> None:
        """Keep focus and blinking active after releasing a click inside `#prompt-box`."""
        if self._click_hits_prompt(event):
            self._focus_prompt()

    def _cancel_planning_review(self) -> None:
        self._review_active = False
        self._review_stage = "dor"
        self._review_profile = None
        self._review_intent = ""
        self._review_run_id = None
        self._review_dor = None
        self._review_dod = None
        self._review_proposing_change = False
        self._review_draft_id = None
        self._review_status = "ready_for_review"
        self._review_via_agent = False
        self._review_t3_thread_id = None
        prompt = self.query_one("#prompt-input", Input)
        prompt.placeholder = "Pick Feature / Bugfix / Optimize, or type / for commands"
        self._render_live_board()

    async def _proceed_after_review(
        self,
        profile: RunProfile,
        intent: str,
        dor: ReviewDocument,
        dod: ReviewDocument,
        *,
        continue_run_id: str | None = None,
    ) -> None:
        review_docs_text = format_review_docs_for_prompt(dor, dod)
        if (
            continue_run_id is None
            and (self._injected_planner is not None or os.environ.get("MACHINA_LLM_BASE_URL"))
        ):
            await self._start_llm_run(profile, intent)
            return
        await self._show_handoff(
            profile,
            intent,
            review_docs_text=review_docs_text,
            continue_run_id=continue_run_id,
            auto_send=continue_run_id is not None,
        )

    async def _run_contextual_action(self, widget_id: str) -> bool:
        if widget_id in ("act-propose-change", "act-confirm-review", "act-cancel-review"):
            if not self._review_active:
                return False
            if widget_id == "act-cancel-review":
                self._cancel_planning_review()
                return True
            if widget_id == "act-propose-change":
                self._review_proposing_change = True
                stage_label = "DoR" if self._review_stage == "dor" else "DoD"
                prompt = self.query_one("#prompt-input", Input)
                prompt.placeholder = (
                    f"Describe the change to {stage_label} "
                    "(e.g. add security review, remove 2)..."
                )
                self._focus_prompt()
                self._render_live_board()
                return True
            if widget_id == "act-confirm-review":
                if self._review_stage == "dor":
                    if self._review_via_agent and self._review_dor is None:
                        self._show(
                            Text(
                                "Waiting for T3 Code to publish Definition of Ready…",
                                style="#c4b5fd",
                            )
                        )
                        return True
                    if self._review_via_agent and self._review_draft_id:
                        confirm_planning_stage(self.repo_path, self._review_draft_id)
                    if self._review_dor is not None:
                        self._review_dor.confirmed = True
                    self._review_stage = "dod"
                    self._review_proposing_change = False
                    prompt = self.query_one("#prompt-input", Input)
                    prompt.placeholder = "Pick Feature / Bugfix / Optimize, or type / for commands"
                    self._render_live_board()
                    return True
                if self._review_stage == "dod":
                    if self._review_via_agent and self._review_dod is None:
                        self._show(
                            Text(
                                "Waiting for T3 Code to publish Definition of Done…",
                                style="#c4b5fd",
                            )
                        )
                        return True
                    if (
                        self._review_profile is None
                        or self._review_dor is None
                        or self._review_dod is None
                    ):
                        self._cancel_planning_review()
                        return False
                    if self._review_via_agent and self._review_draft_id:
                        confirm_planning_stage(self.repo_path, self._review_draft_id)
                    self._review_dod.confirmed = True
                    profile = self._review_profile
                    intent = self._review_intent
                    continue_run_id = self._review_run_id
                    dor = self._review_dor
                    dod = self._review_dod
                    self._review_active = False
                    self._review_proposing_change = False
                    self._review_stage = "dor"
                    self._review_profile = None
                    self._review_intent = ""
                    self._review_run_id = None
                    self._review_dor = None
                    self._review_dod = None
                    self._review_draft_id = None
                    self._review_status = "ready_for_review"
                    self._review_via_agent = False
                    self._review_t3_thread_id = None
                    prompt = self.query_one("#prompt-input", Input)
                    prompt.placeholder = "Pick Feature / Bugfix / Optimize, or type / for commands"
                    self._render_live_board()
                    await self._proceed_after_review(
                        profile, intent, dor, dod, continue_run_id=continue_run_id
                    )
                    self._focus_prompt()
                    return True
            return False

        active = self._active_run()
        if active is None:
            return False
        if widget_id == "act-approve":
            await self._handle_slash_command(f"/approve {active.id}")
            return True
        if widget_id == "act-reject":
            try:
                async def _reject(s: MachinaStore) -> dict[str, Any]:
                    return await MachinaEngine(s).approve_run(active.id, approved=False)

                res = await self._with_store(_reject)
                await self._refresh_state()
                self._show(
                    Text(
                        f"✗ Rejected {active.title or active.id} · {res['status']}",
                        style="#f38ba8",
                    )
                )
            except Exception as exc:  # noqa: BLE001
                self._show(Text(f"Reject failed: {exc}", style="#f38ba8"))
            return True
        if widget_id == "act-run-t3":
            ready_ids = [t.id for t in self.active_tasks if t.status == TaskStatus.READY]
            if not ready_ids:
                return False
            repo = active.repo_path or str(self.repo_path)
            task_list = ", ".join(ready_ids)
            run_label = active.title or active.id
            title = f"[run] {run_label[:48]}"
            prompt_text = (
                f"Use the registered `machina` MCP server to continue run `{active.id}` "
                f"({run_label}) in `{repo}`.\n\n"
                f"Ready task(s): {task_list}\n\n"
                "For each ready task:\n"
                "1. Call `machina_claim_task` (pass `model_name` and `platform=\"t3-code\"`).\n"
                "2. Stream concise progress via `machina_report_status`.\n"
                "3. Implement and commit inside the isolated worktree.\n"
                "4. Verify in Docker via `machina_verify_task` and merge via `machina_merge_task`."
            )
            self._pending_handoff = (active.profile, f"Continue {run_label}", prompt_text)
            self._pending_handoff_fast = False
            await self._handle_handoff_action("ho-send-t3", repo_override=repo, title_override=title)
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
            await self._handle_slash_command(f"/resume {task_id} {action_map[widget_id]}")
            return True
        return False

    async def on_click(self, event: events.Click) -> None:
        """Handle `#prompt-send`, slash menu clicks, contextual buttons, and focus."""
        wid = event.widget.id if event.widget is not None else None
        if wid == "prompt-attach":
            prompt = self.query_one("#prompt-input", Input)
            if not prompt.value.strip():
                prompt.value = "/attach "
                prompt.cursor_position = len(prompt.value)
            else:
                self._show(
                    Text(
                        "Draft preserved — run /attach <path> or clear the prompt to attach an image.",
                        style="#a1a1aa",
                    )
                )
            self._focus_prompt()
            return
        if wid is not None and wid.startswith("att-chip-"):
            try:
                idx = int(wid.removeprefix("att-chip-"))
            except ValueError:
                return
            if 0 <= idx < len(self._attached_images):
                removed = self._attached_images[idx]
                self._attached_images = remove_attachment(self._attached_images, str(idx + 1))
                await self._refresh_attachments_bar()
                self._show(Text(f"Detached {removed.name}", style="#a1a1aa"))
            self._focus_prompt()
            return
        if wid == "prompt-send":
            active = self._active_run()
            if (
                active is not None
                and not self._new_run_page
                and not self._review_active
                and not self._is_completed_run(active)
                and self.query_one("#prompt-send", Static).has_class("-stop")
            ):
                await self._stop_turn_only(active)
                self._focus_prompt()
                return
            prompt = self.query_one("#prompt-input", Input)
            await prompt.action_submit()
            self._focus_prompt()
            return
        if wid is not None and wid.startswith("slash-opt-"):
            try:
                idx = int(wid.removeprefix("slash-opt-"))
            except ValueError:
                return
            if 0 <= idx < len(self._slash_matches):
                cmd, _, needs_args = self._slash_matches[idx]
                prompt = self.query_one("#prompt-input", Input)
                self._hide_slash_menu()
                if needs_args:
                    prompt.value = f"{cmd} "
                    prompt.cursor_position = len(prompt.value)
                    self._focus_prompt()
                else:
                    prompt.value = ""
                    await self._handle_slash_command(cmd)
                    self._focus_prompt()
            return
        if wid == "top-refresh-btn":
            await self._refresh_state(force=True)
            return
        if wid == "sb-new-run-btn":
            self._open_new_run_page()
            return
        if wid in ("top-sidebar-btn", "sb-hide-btn"):
            self.action_toggle_sidebar()
            return
        if wid in ("top-menu-btn", "actions-menu-btn"):
            self._toggle_actions_menu()
            return
        if wid == "menu-act-refresh":
            self.query_one("#actions-menu-box", Vertical).display = False
            await self._refresh_state(force=True)
            return
        if wid == "menu-act-sidebar":
            self.query_one("#actions-menu-box", Vertical).display = False
            self.action_toggle_sidebar()
            return
        if wid == "menu-act-clear":
            self.query_one("#actions-menu-box", Vertical).display = False
            self.action_clear_log()
            return
        if wid == "menu-act-status":
            self.query_one("#actions-menu-box", Vertical).display = False
            await self._handle_slash_command("/status")
            return
        if wid == "menu-act-doctor":
            self.query_one("#actions-menu-box", Vertical).display = False
            await self._handle_slash_command("/doctor")
            return
        if wid == "menu-act-threads":
            self.query_one("#actions-menu-box", Vertical).display = False
            self._toggle_threads_picker()
            return
        if wid == "menu-act-help":
            self.query_one("#actions-menu-box", Vertical).display = False
            await self._handle_slash_command("/help")
            return
        if wid == "model-picker-btn":
            self._toggle_model_picker()
            return
        if wid == "thought-picker-btn":
            self._toggle_thought_picker()
            return
        if wid is not None and wid.startswith("thought-opt-"):
            level = wid.removeprefix("thought-opt-")
            self._apply_t3_thought_level(level)
            return
        if wid == "demo-video-btn":
            self._toggle_demo_video()
            return
        if wid == "threads-picker-btn":
            self._toggle_threads_picker()
            return
        if wid == "tp-plan-save":
            val = self.query_one("#tp-plan-input", Input).value.strip()
            self._apply_t3_thread("plan", val or None)
            return
        if wid == "tp-plan-new":
            self._apply_t3_thread("plan", None)
            return
        if wid == "tp-exec-save":
            val = self.query_one("#tp-exec-input", Input).value.strip()
            self._apply_t3_thread("exec", val or None)
            return
        if wid == "tp-exec-new":
            self._apply_t3_thread("exec", None)
            return
        if wid == "tp-clear-both":
            self._persist_t3_thread("plan", None)
            self._persist_t3_thread("exec", None)
            self._show(
                Text("✓ Cleared saved plan and exec threads — next runs start fresh.", style="#a6e3a1")
            )
            return
        if wid == "tp-close":
            self.query_one("#threads-picker-box", Vertical).display = False
            return
        if wid in ("tp-plan-input", "tp-exec-input"):
            return
        if wid is not None and wid.startswith("model-opt-"):
            try:
                idx = int(wid.removeprefix("model-opt-"))
            except ValueError:
                return
            if 0 <= idx < len(_T3_MODEL_PRESETS):
                prov, model, _ = _T3_MODEL_PRESETS[idx]
                self._apply_t3_model(prov, model)
            return
        if wid == "fast-mode-btn":
            self._toggle_fast_mode()
            self._focus_prompt()
            return
        if wid is not None and wid.startswith("prof-"):
            raw_prof = wid.removeprefix("prof-")
            try:
                prof = RunProfile(raw_prof)
            except ValueError:
                return
            self._set_guided_profile(None if self._selected_profile == prof else prof)
            return
        if wid is not None and wid.startswith("ho-"):
            if wid in ("ho-provider", "ho-model", "ho-thread"):
                return
            await self._handle_handoff_action(wid)
            return
        if wid is not None and wid.startswith("act-"):
            await self._run_contextual_action(wid)
            return
        if self._click_hits_prompt(event):
            self._focus_prompt()

    async def on_event(self, event: events.Event) -> None:
        """Handle slash-menu navigation, Esc cancel, and auto-focus `#prompt-input`."""
        if isinstance(event, events.Key) and not event.is_forwarded:
            if self._slash_matches:
                if event.key == "down":
                    self._slash_idx = (self._slash_idx + 1) % len(self._slash_matches)
                    self._render_slash_menu()
                    event.stop()
                    event.prevent_default()
                    return
                if event.key == "up":
                    self._slash_idx = (self._slash_idx - 1) % len(self._slash_matches)
                    self._render_slash_menu()
                    event.stop()
                    event.prevent_default()
                    return
                if event.key == "escape":
                    self._hide_slash_menu()
                    event.stop()
                    event.prevent_default()
                    return
            elif event.key == "escape" and self.query_one("#model-picker-box", Vertical).display:
                self.query_one("#model-picker-box", Vertical).display = False
                event.stop()
                event.prevent_default()
                return
            elif event.key == "escape" and self.query_one("#thought-picker-box", Vertical).display:
                self.query_one("#thought-picker-box", Vertical).display = False
                event.stop()
                event.prevent_default()
                return
            elif event.key == "escape" and self.query_one("#threads-picker-box", Vertical).display:
                self.query_one("#threads-picker-box", Vertical).display = False
                event.stop()
                event.prevent_default()
                return
            elif event.key == "escape" and self.query_one("#actions-menu-box", Vertical).display:
                self.query_one("#actions-menu-box", Vertical).display = False
                event.stop()
                event.prevent_default()
                return
            elif event.key == "escape" and self._review_active:
                self._cancel_planning_review()
                event.stop()
                event.prevent_default()
                return
            elif event.key == "escape" and self._pending_handoff is not None:
                self._hide_handoff()
                event.stop()
                event.prevent_default()
                return
            elif event.key == "escape" and self._selected_profile is not None:
                self._set_guided_profile(None)
                event.stop()
                event.prevent_default()
                return
            if self.focused is None and event.is_printable and event.character:
                self._focus_prompt()
        await super().on_event(event)

    def _active_run(self) -> RunRecord | None:
        if not self.runs:
            return None
        if self.active_run_id is not None:
            for r in self.runs:
                if r.id == self.active_run_id:
                    return r
        self.active_run_id = self.runs[0].id
        return self.runs[0]

    @staticmethod
    def _is_completed_run(run: RunRecord) -> bool:
        return run.status in (RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.ABORTED)

    @staticmethod
    def _is_fast_run(run: RunRecord) -> bool:
        return run.baseline_metrics.get("mode") == "fast" or run.integration_branch == "fast"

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

    def _find_compose_dir(self) -> Path | None:
        candidates = [
            self.repo_path,
            Path(__file__).resolve().parents[2],
        ]
        for cand in candidates:
            if (cand / "docker-compose.yml").is_file() or (cand / "compose.yaml").is_file():
                return cand
        return None

    async def _start_postgres(self) -> None:
        if self._starting_postgres:
            return
        if self.pg_online:
            self._show(Text("Postgres is already online.", style="#a6e3a1"))
            return
        if not self.docker_version:
            self._show(
                Text("Docker is offline. Start Docker Desktop first, then click Start Postgres.", style="#f38ba8")
            )
            return
        compose_dir = self._find_compose_dir()
        if compose_dir is None:
            self._show(
                Text("Could not find docker-compose.yml for Machina Postgres.", style="#f38ba8")
            )
            return

        self._starting_postgres = True
        self._update_sidebar()
        self._show(Text(f"Starting Postgres via docker compose in {compose_dir}…", style="#a1a1aa"))
        try:
            proc = await asyncio.to_thread(
                subprocess.run,
                ["docker", "compose", "up", "-d"],
                cwd=str(compose_dir),
                capture_output=True,
                text=True,
                timeout=120,
            )
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
                self._show(Text(f"docker compose up -d failed: {err}", style="#f38ba8"))
                return

            db_url = get_database_url()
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
                    Text("Postgres container started, but port is not accepting connections yet.", style="#f9e2af")
                )
                return

            async with MachinaStore() as store:
                await store.setup()
            self._show(
                Text("Postgres is online and schema/checkpointer initialized.", style="#a6e3a1")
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
            self._t3_model,
            self._t3_thought_level,
            self._t3_plan_thread_id,
            self._t3_exec_thread_id,
            self._new_run_page,
            self._ongoing_expanded,
            self._completed_expanded,
            active.id if active is not None else None,
            len(ongoing),
            tuple(
                (r.id, r.title, r.profile.value, r.status.value, self._is_fast_run(r))
                for r in ongoing[:6]
            ),
            len(completed),
            tuple(
                (r.id, r.title, r.profile.value, r.status.value, self._is_fast_run(r))
                for r in completed[:6]
            ),
            self._shimmer_frame if has_shimmering else None,
        )

    def _update_sidebar(self, *, force: bool = False) -> None:
        render_key = self._sidebar_render_key()
        if not force and render_key == self._last_sidebar_key:
            return
        self._last_sidebar_key = render_key

        ongoing_glyphs = ("✦", "✧", "⋆", "✧")
        ongoing_glyph_styles = ("#f4f4f5", "#c4b5fd", "#8b5cf6", "#a78bfa")
        txt = Text()
        txt.append("SYSTEM\n", style="bold #a78bfa")
        txt.append("● ", style="#a6e3a1" if self.pg_online else "#f38ba8")
        txt.append("Postgres ", style="#e4e4e7")
        txt.append(
            "online\n" if self.pg_online else "offline\n",
            style="#a6e3a1" if self.pg_online else "#f38ba8",
        )

        self._sidebar_start_pg_line = None
        if not self.pg_online:
            self._sidebar_start_pg_line = txt.plain.count("\n")
            if self._starting_postgres:
                txt.append("  ⋯ Starting Postgres…\n", style="#c4b5fd")
            else:
                txt.append("  ▸ Start Postgres\n", style=f"bold {_BRAND_PURPLE}")

        txt.append("● ", style="#a6e3a1" if self.docker_version else "#f38ba8")
        txt.append("Docker ", style="#e4e4e7")
        txt.append(
            "online\n" if self.docker_version else "offline\n",
            style="#a6e3a1" if self.docker_version else "#f38ba8",
        )

        ongoing, completed = self._partition_runs()
        active = self._active_run()
        self._sidebar_run_lines = []
        self._sidebar_ongoing_header_line = None
        self._sidebar_completed_header_line = None

        def _append_group(
            group_key: str,
            heading: str,
            items: list[RunRecord],
            limit: int,
            expanded: bool,
        ) -> None:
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
                start_line = txt.plain.count("\n")
                is_active = (not self._new_run_page) and active is not None and r.id == active.id
                is_fast = self._is_fast_run(r)
                label = r.title or r.id
                max_len = 18 if is_fast else 20
                short_label = (label[:max_len] + "…") if len(label) > max_len + 1 else label
                is_active_stage = r.status in (
                    RunStatus.RUNNING,
                    RunStatus.INTEGRATING,
                    RunStatus.DOR_PENDING,
                )
                if r.status == RunStatus.AWAITING_APPROVAL:
                    txt.append("◆ ", style="#c4b5fd")
                elif is_active_stage:
                    glyph = ongoing_glyphs[self._shimmer_frame % len(ongoing_glyphs)]
                    g_style = ongoing_glyph_styles[self._shimmer_frame % len(ongoing_glyph_styles)]
                    txt.append(f"{glyph} ", style=g_style)
                elif r.status == RunStatus.COMPLETED:
                    txt.append("✓ ", style="#a6e3a1")
                elif r.status in (RunStatus.FAILED, RunStatus.ABORTED):
                    txt.append("✗ ", style="#f38ba8")
                elif is_active:
                    txt.append("▶ ", style=_BRAND_PURPLE)
                else:
                    txt.append("  ", style="#52525b")

                if is_fast:
                    txt.append("⚡ ", style="bold #fbbf24")
                txt.append(
                    f"{short_label}\n",
                    style="bold #f4f4f5" if is_active else "#a1a1aa",
                )
                txt.append("  ", style="#52525b")
                txt.append(r.profile.value, style=self._sidebar_profile_style(r.profile))
                if is_fast:
                    txt.append(" · ", style="#52525b")
                    txt.append("fast", style="#fbbf24")
                if r.status != RunStatus.COMPLETED:
                    txt.append(" · ", style="#52525b")
                    if is_active_stage:
                        txt.append_text(self._shimmer_text(r.status.value, self._shimmer_frame))
                    elif r.status == RunStatus.AWAITING_APPROVAL:
                        txt.append(r.status.value, style="#c4b5fd")
                    elif r.status in (RunStatus.FAILED, RunStatus.ABORTED):
                        txt.append(r.status.value, style="#f38ba8")
                    else:
                        txt.append(r.status.value, style=_BRAND_PURPLE if is_active else "#52525b")
                txt.append("\n")
                self._sidebar_run_lines.append((start_line, start_line + 1, r.id))

        _append_group("ongoing", "ONGOING", ongoing, limit=6, expanded=self._ongoing_expanded)
        _append_group(
            "completed",
            "COMPLETED",
            completed,
            limit=6,
            expanded=self._completed_expanded,
        )
        self._sync_guided_bar()
        self._update_agent_thread_status()
        self.query_one("#sidebar-content", Static).update(txt)

    def _sync_sidebar_toggle_btn(self) -> None:
        with contextlib.suppress(Exception):
            sb_open = self.query_one("#sidebar").display
            self.query_one("#top-sidebar-btn").display = not sb_open

    def _format_runtime_short(self, seconds: float) -> str:
        secs = max(0, int(seconds))
        if secs < 60:
            return f"{secs}s"
        mins, rem = divmod(secs, 60)
        if mins < 60:
            return f"{mins}m{rem:02d}s"
        hrs, mins = divmod(mins, 60)
        return f"{hrs}h{mins:02d}m"

    def _update_agent_thread_status(self) -> None:
        with contextlib.suppress(Exception):
            widget = self.query_one("#agent-thread-status", Static)
            txt = Text()
            ongoing, _ = self._partition_runs()
            active_plan_run = next(
                (r for r in ongoing if r.status in (RunStatus.PLANNING, RunStatus.DOR_PENDING)),
                None,
            )
            plan_running = bool(
                self._planning_in_progress
                or self._review_status in ("drafting", "revising")
                or active_plan_run is not None
            )
            plan_id = (
                (self._t3_plan_thread_id[:7] + "…")
                if len(self._t3_plan_thread_id) > 8
                else (self._t3_plan_thread_id or "fresh")
            )
            txt.append("Plan ", style="#a1a1aa")
            if plan_running:
                txt.append("✦ running", style="#c4b5fd")
                if self._plan_started_at is not None:
                    elapsed = time.monotonic() - self._plan_started_at
                    txt.append(f" {self._format_runtime_short(elapsed)}", style="#71717a")
                elif active_plan_run is not None:
                    anchor = active_plan_run.updated_at or active_plan_run.created_at
                    if anchor is not None:
                        now = (
                            datetime.now(anchor.tzinfo)
                            if anchor.tzinfo is not None
                            else datetime.now()
                        )
                        txt.append(
                            f" {self._format_runtime_short((now - anchor).total_seconds())}",
                            style="#71717a",
                        )
            else:
                txt.append("● idle", style="#71717a")
                txt.append(
                    f" · {plan_id}",
                    style="#a6e3a1" if self._t3_plan_thread_id else "#52525b",
                )

            txt.append("\n")

            active_exec = next(
                (
                    r
                    for r in ongoing
                    if r.status in (RunStatus.RUNNING, RunStatus.INTEGRATING)
                ),
                None,
            )
            exec_id = (
                (self._t3_exec_thread_id[:7] + "…")
                if len(self._t3_exec_thread_id) > 8
                else (self._t3_exec_thread_id or "fresh")
            )
            txt.append("Exec ", style="#a1a1aa")
            if active_exec is not None:
                txt.append("✦ running", style="#a6e3a1")
                anchor = active_exec.updated_at or active_exec.created_at
                if anchor is not None:
                    now = (
                        datetime.now(anchor.tzinfo)
                        if anchor.tzinfo is not None
                        else datetime.now()
                    )
                    elapsed_exec = (now - anchor).total_seconds()
                    txt.append(f" {self._format_runtime_short(elapsed_exec)}", style="#71717a")
            else:
                txt.append("● idle", style="#71717a")
                txt.append(
                    f" · {exec_id}",
                    style="#a6e3a1" if self._t3_exec_thread_id else "#52525b",
                )

            widget.update(txt)

    _TAB_ORDER: ClassVar[tuple[str, ...]] = (
        "overview",
        "stories",
        "gates",
        "events",
        "diff",
        "report",
    )

    def action_set_tab(self, tab: str) -> None:
        if tab not in self._TAB_ORDER:
            return
        self._new_run_page = False
        self.active_tab = tab
        for name in self._TAB_ORDER:
            widget = self.query_one(f"#tab-{name}", Static)
            widget.set_class(name == tab, "-active")
        self._sync_guided_bar()
        self._update_sidebar()
        self._render_live_board()

    def action_cycle_tab(self, step: int = 1) -> None:
        if self._new_run_page:
            profiles = (RunProfile.FEATURE, RunProfile.BUGFIX, RunProfile.OPTIMIZE)
            if self._selected_profile in profiles:
                next_idx = (profiles.index(self._selected_profile) + step) % len(profiles)
            else:
                next_idx = 0 if step >= 0 else len(profiles) - 1
            self._set_guided_profile(profiles[next_idx])
            return
        idx = self._TAB_ORDER.index(self.active_tab) if self.active_tab in self._TAB_ORDER else 0
        self.action_set_tab(self._TAB_ORDER[(idx + step) % len(self._TAB_ORDER)])

    def action_toggle_sidebar(self) -> None:
        sb = self.query_one("#sidebar")
        sb.display = not sb.display
        self._sync_sidebar_toggle_btn()
        self._update_responsive_logo()

    async def _with_store(self, fn: Any) -> Any:
        if self._injected_store is not None:
            return await fn(self._injected_store)
        if self._managed_store is None:
            managed = MachinaStore()
            try:
                await managed.open()
            except Exception:
                with contextlib.suppress(Exception):
                    await managed.close()
                raise
            self._managed_store = managed
        try:
            return await fn(self._managed_store)
        except Exception:
            await self._close_managed_store()
            raise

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

    def _pipeline_stages(self, active: RunRecord) -> tuple[int, list[tuple[str, str]]]:
        """Return (overall_pct, [(stage_label, state)]) where state is done|active|fail|pending."""
        if self._is_fast_run(active):
            if active.status == RunStatus.COMPLETED:
                return 100, [("BURST", "done"), ("DONE", "done")]
            if active.status in (RunStatus.FAILED, RunStatus.ABORTED):
                return 0, [("BURST", "fail"), ("DONE", "fail")]
            return 50, [("BURST", "active"), ("DONE", "pending")]

        dor_gates = [g for g in self.active_gates if g.gate_type == GateType.DOR]
        dod_gates = [g for g in self.active_gates if g.gate_type == GateType.DOD]
        total = len(self.active_tasks)
        merged = sum(1 for t in self.active_tasks if t.status == TaskStatus.MERGED)
        all_merged = total > 0 and merged == total
        verified_or_merged = sum(
            1 for t in self.active_tasks if t.status in (TaskStatus.VERIFIED, TaskStatus.MERGED)
        )
        in_flight = any(
            t.status in (TaskStatus.READY, TaskStatus.IN_PROGRESS) for t in self.active_tasks
        )
        any_failed = any(
            t.status in (TaskStatus.ESCALATED, TaskStatus.FAILED) for t in self.active_tasks
        )
        is_verifying = self._is_verifying_now()
        is_merging = self._is_merging_now(active) and not all_merged

        plan_st = "done" if total > 0 else "active"

        if any(g.passed for g in dor_gates):
            dor_st = "done"
        elif dor_gates and not dor_gates[0].passed:
            dor_st = "fail"
        elif active.status == RunStatus.DOR_PENDING:
            dor_st = "active"
        else:
            dor_st = "pending"

        if active.status in (RunStatus.RUNNING, RunStatus.INTEGRATING, RunStatus.COMPLETED):
            approve_st = "done"
        elif active.status == RunStatus.AWAITING_APPROVAL:
            approve_st = "active"
        elif active.status == RunStatus.ABORTED:
            approve_st = "fail"
        else:
            approve_st = "pending"

        if total > 0 and verified_or_merged == total:
            sprint_st = "done"
        elif any_failed:
            sprint_st = "fail"
        elif in_flight or approve_st == "done":
            sprint_st = "active"
        else:
            sprint_st = "pending"

        if total > 0 and verified_or_merged == total:
            dod_st = "done"
        elif dod_gates and not dod_gates[0].passed:
            dod_st = "fail"
        elif dod_gates:
            dod_st = "active"
        else:
            dod_st = "pending"

        if all_merged:
            merge_st = "done"
        elif merged > 0 or active.status == RunStatus.INTEGRATING:
            merge_st = "active"
        else:
            merge_st = "pending"

        if is_verifying:
            sprint_st = "done"
            dod_st = "active"
            merge_st = "pending"
        elif is_merging:
            sprint_st = "done"
            dod_st = "done"
            merge_st = "active"

        report_st = "done" if active.status == RunStatus.COMPLETED else "pending"

        stages = [
            ("PLAN", plan_st),
            ("DoR", dor_st),
            ("APPROVE", approve_st),
            ("SPRINT", sprint_st),
            ("DoD", dod_st),
            ("MERGE", merge_st),
            ("DONE", report_st),
        ]

        # Smooth overall pipeline percentage
        if active.status == RunStatus.COMPLETED:
            pct = 100
        else:
            score = 0.0
            if plan_st == "done":
                score += 12.0
            if dor_st == "done":
                score += 15.0
            if approve_st == "done":
                score += 13.0
            if total > 0:
                score += 30.0 * (verified_or_merged / total)
                score += 25.0 * (merged / total)
            pct = min(99, int(score))
        return pct, stages

    def _build_planning_review_view(self) -> RenderableType:
        is_dor = self._review_stage == "dor"
        doc = self._review_dor if is_dor else self._review_dod
        step_label = "Step 1 of 2" if is_dor else "Step 2 of 2"
        title = "Definition of Ready" if is_dor else "Definition of Done"
        version = doc.version if doc is not None else 1

        blocks: list[RenderableType] = []

        step_hdr = Text()
        is_updating = self._review_run_id is not None
        step_hdr.append(
            "Updating Run · " if is_updating else "Planning Review · ",
            style="bold #a78bfa",
        )
        step_hdr.append(step_label, style="#c4b5fd")
        blocks.append(step_hdr)

        title_line = Text()
        title_line.append(
            f"Updated {title}" if is_updating else title,
            style="bold #f4f4f5",
        )
        title_line.append("  ", style="#52525b")
        title_line.append(f"v{version}", style=f"bold {_BRAND_PURPLE}")
        blocks.append(title_line)

        if self._review_intent:
            req_line = Text()
            req_line.append("Follow-up: " if is_updating else "Request: ", style="#71717a")
            req_line.append(self._review_intent, style="#e4e4e7")
            blocks.append(req_line)

        blocks.append(Rule(style="#8b5cf6"))

        if self._review_status == "drafting":
            drafting_line = Text()
            drafting_line.append("✦ ", style=f"bold {_BRAND_PURPLE}")
            drafting_line.append_text(
                self._shimmer_text(
                    "Updating DoR & DoD via T3 Code"
                    if is_updating
                    else "Drafting tailored DoR & DoD via T3 Code",
                    self._shimmer_frame,
                )
            )
            blocks.append(drafting_line)
            if self._review_draft_id:
                id_line = Text()
                id_line.append("Draft ID: ", style="#71717a")
                id_line.append(self._review_draft_id, style="#c4b5fd")
                blocks.append(Padding(id_line, (0, 0, 0, 2)))
            return Group(*blocks)

        if self._review_status == "revising":
            revising_line = Text()
            revising_line.append("✦ ", style=f"bold {_BRAND_PURPLE}")
            revising_line.append_text(
                self._shimmer_text(f"Revising {title} via T3 Code", self._shimmer_frame)
            )
            blocks.append(revising_line)
            blocks.append(Text(""))

        has_rich_sections = False
        if doc is not None:
            if doc.user_stories:
                has_rich_sections = True
                blocks.append(Text("User Stories", style="bold #c4b5fd"))
                st_tbl = Table(
                    show_header=False,
                    box=None,
                    padding=(0, 1),
                    pad_edge=False,
                    expand=True,
                )
                st_tbl.add_column("#", style=f"bold {_BRAND_PURPLE}", no_wrap=True, width=4)
                st_tbl.add_column("Story", style="#e4e4e7", ratio=1)
                for idx, story in enumerate(doc.user_stories, start=1):
                    st_tbl.add_row(f"S{idx}", story)
                blocks.append(st_tbl)
                blocks.append(Text(""))

            if doc.acceptance_criteria:
                has_rich_sections = True
                blocks.append(Text("Acceptance Criteria", style="bold #a78bfa"))
                ac_tbl = Table(
                    show_header=False,
                    box=None,
                    padding=(0, 1),
                    pad_edge=False,
                    expand=True,
                )
                ac_tbl.add_column("AC", style=f"bold {_BRAND_PURPLE}", no_wrap=True, width=6)
                ac_tbl.add_column("Criterion", style="#e4e4e7", ratio=1)
                for idx, ac in enumerate(doc.acceptance_criteria, start=1):
                    match = re.match(r"^(AC-\d+)\s*[:\-–—]?\s*(.*)$", ac.strip(), re.IGNORECASE)
                    if match:
                        ac_id = match.group(1).upper()
                        ac_body = match.group(2).strip() or ac.strip()
                    else:
                        ac_id = f"AC-{idx}"
                        ac_body = ac
                    ac_tbl.add_row(ac_id, ac_body)
                blocks.append(ac_tbl)
                blocks.append(Text(""))

            if doc.scope:
                has_rich_sections = True
                blocks.append(Text("Scope", style="bold #c4b5fd"))
                scope_tbl = Table(
                    show_header=False,
                    box=None,
                    padding=(0, 1),
                    pad_edge=False,
                    expand=True,
                )
                scope_tbl.add_column("Area", style=_BRAND_PURPLE, no_wrap=True, width=3)
                scope_tbl.add_column("Detail", style="#d4d4d8", ratio=1)
                for scope_item in doc.scope:
                    scope_tbl.add_row("▸", scope_item)
                blocks.append(scope_tbl)
                blocks.append(Text(""))

            if doc.risks_and_dependencies:
                has_rich_sections = True
                blocks.append(Text("Risks & Dependencies", style="bold #fbbf24"))
                risk_tbl = Table(
                    show_header=False,
                    box=None,
                    padding=(0, 1),
                    pad_edge=False,
                    expand=True,
                )
                risk_tbl.add_column("!", style="#fbbf24", no_wrap=True, width=3)
                risk_tbl.add_column("Detail", style="#a1a1aa", ratio=1)
                for risk in doc.risks_and_dependencies:
                    risk_tbl.add_row("!", risk)
                blocks.append(risk_tbl)
                blocks.append(Text(""))

        items = doc.items if doc is not None else []
        if has_rich_sections and items:
            checklist_title = "Readiness Checklist" if is_dor else "Done Checklist"
            blocks.append(Text(checklist_title, style="bold #c4b5fd"))
        if items:
            chk_tbl = Table(
                show_header=False,
                box=None,
                padding=(0, 1),
                pad_edge=False,
                expand=True,
            )
            chk_tbl.add_column("#", style=f"bold {_BRAND_PURPLE}", no_wrap=True, width=4)
            chk_tbl.add_column("Item", style="#e4e4e7", ratio=1)
            for idx, item in enumerate(items, start=1):
                chk_tbl.add_row(f"{idx}.", item)
            blocks.append(chk_tbl)

        change_notes = doc.change_notes if doc is not None else []
        if change_notes:
            blocks.append(Text(""))
            blocks.append(Text("Revision history", style="bold #c4b5fd"))
            last_idx = len(change_notes) - 1
            for idx, note in enumerate(change_notes):
                style = "#e4e4e7" if idx == last_idx else "#71717a"
                prefix = "● " if idx == last_idx else "· "
                line = Text()
                line.append(prefix, style=_BRAND_PURPLE if idx == last_idx else "#52525b")
                line.append(note, style=style)
                blocks.append(Padding(line, (0, 0, 0, 2)))

        if self._review_proposing_change:
            blocks.append(Text(""))
            blocks.append(
                Text(
                    "Type your requested change below and press Enter to generate the next version.",
                    style="bold #c4b5fd",
                )
            )

        return Group(*blocks)

    @staticmethod
    def _review_doc_key(doc: ReviewDocument | None) -> tuple[Any, ...] | None:
        if doc is None:
            return None
        return (
            doc.kind,
            doc.version,
            doc.confirmed,
            doc.source,
            tuple(doc.user_stories),
            tuple(doc.acceptance_criteria),
            tuple(doc.scope),
            tuple(doc.risks_and_dependencies),
            tuple(doc.items),
            tuple(doc.change_notes),
        )

    def _board_render_key(self) -> tuple[Any, ...]:
        if self._pending_handoff is not None and self._pending_handoff_run_id is None:
            return ("handoff_new_run", self._pending_handoff[0].value, self._pending_handoff[1])
        if self._review_active:
            return (
                "review",
                self._review_stage,
                self._review_status,
                self._review_intent,
                self._review_draft_id,
                self._review_proposing_change,
                self._review_doc_key(self._review_dor),
                self._review_doc_key(self._review_dod),
                self._shimmer_frame if self._review_status in ("drafting", "revising") else None,
            )
        if self._new_run_page:
            return ("new_run_page",)
        active = self._active_run()
        if active is None:
            return ("empty",)
        active_key = (
            active.id,
            active.title,
            active.profile.value,
            active.status.value,
            active.pr_url,
            active.created_at,
            active.updated_at,
            active.baseline_metrics.get("t3_thread_id"),
            active.baseline_metrics.get("model"),
            active.baseline_metrics.get("status_message"),
            active.baseline_metrics.get("summary"),
            tuple(active.baseline_metrics.get("files_changed") or ()),
            len(active.baseline_metrics.get("turns") or ()),
            bool(active.baseline_metrics.get("pr_merged")),
        )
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
        shimmer_key = (
            self._shimmer_frame
            if self.active_tab == "overview" and not self._is_completed_run(active)
            else None
        )
        return (
            "board",
            self.active_tab,
            active_key,
            stories_key,
            tasks_key,
            gates_key,
            events_key,
            shimmer_key,
        )

    def _render_live_board(self, *, force: bool = False) -> None:
        """Render the active inspection tab (`overview`, `stories`, `gates`, `events`, `report`)."""
        render_key = self._board_render_key()
        if not force and render_key == self._last_board_key:
            return
        self._last_board_key = render_key

        board = self.query_one("#live-board", Static)
        tab_bar = self.query_one("#tab-bar")
        if self._review_active:
            tab_bar.display = False
            board.update(self._build_planning_review_view())
            self._update_action_bar(self._active_run())
            return
        if self._new_run_page:
            tab_bar.display = False
            self._action_context = ("", None)
            self.query_one("#action-bar", Horizontal).display = False
            self.query_one("#act-merge-pr", Static).display = False
            self._sync_prompt_send_btn(None)
            fresh = Text()
            fresh.append("New run\n", style="bold #f4f4f5")
            fresh.append(
                "Pick Feature, Bugfix, or Optimize below, then describe what you want to build.",
                style="#71717a",
            )
            board.update(fresh)
            return
        if self._pending_handoff is not None and self._pending_handoff_run_id is None:
            tab_bar.display = False
            self._update_action_bar(None)
            self.query_one("#act-merge-pr", Static).display = False
            fresh = Text()
            fresh.append("Ready to launch\n", style="bold #f4f4f5")
            fresh.append(
                "Review the prompt below and click Send to T3 Code to start this run.",
                style="#71717a",
            )
            board.update(fresh)
            return
        active = self._active_run()
        if active is None:
            tab_bar.display = False
            board.update("")
            self._update_action_bar(None)
            return
        tab_bar.display = True

        if self.active_tab == "stories":
            board.update(self._build_stories_tab(active))
        elif self.active_tab == "gates":
            board.update(self._build_gates_tab(active))
        elif self.active_tab == "events":
            board.update(self._build_events_tab(active))
        elif self.active_tab == "diff":
            board.update(self._build_diff_tab(active))
        elif self.active_tab == "report":
            board.update(self._build_report_tab(active))
        else:
            board.update(self._build_overview_tab(active))

        self._update_action_bar(active)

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
                        capture_output=True,
                        check=False,
                    )
            subprocess.run(
                ["git", "worktree", "prune"],
                cwd=str(repo),
                capture_output=True,
                check=False,
            )
            if runs_dir.exists():
                shutil.rmtree(runs_dir, ignore_errors=True)
            prefix = f"refs/heads/machina/{run.id}/"
            res = subprocess.run(
                ["git", "for-each-ref", "--format=%(refname:short)", prefix],
                cwd=str(repo),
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
                        capture_output=True,
                        check=False,
                    )

        try:
            await asyncio.to_thread(_cleanup_git)

            async def _delete(s: MachinaStore) -> None:
                await s.delete_run(run.id)

            await self._with_store(_delete)
            self.active_run_id = None
            await self._refresh_state()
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
        """Stop the active turn without deleting the run or its Conversation history."""
        label = run.title or run.id
        metrics = dict(run.baseline_metrics or {})
        metrics["status_message"] = "Turn stopped — ready to steer"
        try:
            async def _pause(s: MachinaStore) -> None:
                await s.update_run_metrics(run.id, metrics)
                await s.update_run_status(run.id, RunStatus.COMPLETED)
                await s.append_event(
                    run.id,
                    "turn_stopped",
                    {"message": "User stopped active turn"},
                )

            await self._with_store(_pause)
            await self._refresh_state()
            self._focus_prompt()
            self._show(
                Text(
                    f"⏹ Stopped active turn on {label} — history kept; type below to steer.",
                    style="#fbbf24",
                ),
                ttl=4.5,
            )
        except Exception as exc:  # noqa: BLE001
            self._show(Text(f"Stop Turn failed: {exc}", style="#f38ba8"))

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
            return subprocess.run(
                ["gh", "pr", "create", "--title", title, "--body", body],
                cwd=repo,
                capture_output=True,
                text=True,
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
                capture_output=True,
                text=True,
                check=False,
                timeout=45,
            )

        try:
            res = await asyncio.to_thread(_run_merge)
            if res.returncode != 0:
                detail = (res.stderr or res.stdout).strip() or f"exit {res.returncode}"
                self._show(Text(f"✗ Merge PR failed: {detail}", style="#f38ba8"))
                return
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
        """Show red ■ stop icon only when viewing an ongoing run; otherwise ▶."""
        is_stop_active = bool(
            active is not None
            and not self._new_run_page
            and not self._review_active
            and not (self._pending_handoff is not None and self._pending_handoff_run_id is None)
            and not self._is_completed_run(active)
        )
        with contextlib.suppress(Exception):
            send_btn = self.query_one("#prompt-send", Static)
            send_btn.set_class(is_stop_active, "-stop")
            send_btn.update("■ " if is_stop_active else "▶ ")

    def _update_action_bar(self, active: RunRecord | None) -> None:
        self._sync_prompt_send_btn(active)
        bar = self.query_one("#action-bar", Horizontal)
        label = self.query_one("#action-label", Static)
        btn_approve = self.query_one("#act-approve", Static)
        btn_reject = self.query_one("#act-reject", Static)
        btn_run_t3 = self.query_one("#act-run-t3", Static)
        btn_grant = self.query_one("#act-grant-retries", Static)
        btn_manual = self.query_one("#act-manual-fix", Static)
        btn_abort = self.query_one("#act-abort", Static)
        btn_mark_done = self.query_one("#act-mark-done", Static)
        btn_merge_pr = self.query_one("#act-merge-pr", Static)
        btn_propose = self.query_one("#act-propose-change", Static)
        btn_confirm = self.query_one("#act-confirm-review", Static)
        btn_cancel = self.query_one("#act-cancel-review", Static)

        def _hide_all() -> None:
            for b in (
                btn_approve,
                btn_reject,
                btn_run_t3,
                btn_grant,
                btn_manual,
                btn_abort,
                btn_mark_done,
                btn_propose,
                btn_confirm,
                btn_cancel,
            ):
                b.display = False

        # Merge PR lives in #tab-row as the sole PR action on completed runs with an open PR
        pr_merged = bool((active.baseline_metrics or {}).get("pr_merged")) if active else False
        btn_merge_pr.display = bool(
            active is not None
            and not self._new_run_page
            and not self._review_active
            and not (self._pending_handoff is not None and self._pending_handoff_run_id is None)
            and active.status == RunStatus.COMPLETED
            and active.pr_url
            and not pr_merged
        )

        if self._review_active:
            if self._review_status != "ready_for_review":
                self._action_context = ("review_loading", self._review_stage)
                _hide_all()
                bar.display = False
                return
            new_ctx: tuple[str, str | None] = ("review", self._review_stage)
            self._action_context = new_ctx
            label.update("DoR review:" if self._review_stage == "dor" else "DoD review:")
            _hide_all()
            btn_propose.display = True
            btn_confirm.display = True
            btn_cancel.display = True
            bar.display = True
            return

        if active is None or self.active_tab != "overview":
            self._action_context = ("", None)
            _hide_all()
            bar.display = False
            return

        is_ongoing = not self._is_completed_run(active)
        escalated = next(
            (t for t in self.active_tasks if t.status == TaskStatus.ESCALATED),
            None,
        )
        ready_tasks = [t for t in self.active_tasks if t.status == TaskStatus.READY]
        if is_ongoing and self._is_fast_run(active):
            new_ctx = ("fast_ongoing", active.id)
        elif active.status == RunStatus.AWAITING_APPROVAL:
            new_ctx = ("approval", active.id)
        elif escalated is not None:
            new_ctx = ("escalated", escalated.id)
        elif active.status == RunStatus.RUNNING and ready_tasks:
            new_ctx = ("ready", ",".join(t.id for t in ready_tasks))
        elif is_ongoing:
            new_ctx = ("ongoing", active.id)
        else:
            new_ctx = ("", None)

        if new_ctx == self._action_context:
            return
        self._action_context = new_ctx
        kind, ref_id = new_ctx
        _hide_all()

        if kind == "fast_ongoing":
            label.update("⚡ Fast burst:")
            btn_mark_done.display = True
            bar.display = True
        elif kind == "approval":
            label.update("Action:")
            btn_approve.display = True
            btn_reject.display = True
            bar.display = True
        elif kind == "ready" and ref_id is not None:
            label.update(f"{ref_id} ready:")
            btn_run_t3.display = True
            bar.display = True
        elif kind == "escalated" and ref_id is not None:
            label.update(f"{ref_id} escalated:")
            btn_grant.display = True
            btn_manual.display = True
            btn_abort.display = True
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

    @staticmethod
    def _shimmer_text(label: str, frame: int) -> Text:
        """Render an active stage label with a smooth, even purple-to-white shimmer sweep."""
        dots = "." * ((frame // 4) % 3 + 1)
        full = f"{label}{dots}"
        # Keep sweep length constant (independent of dot count) so the wave never jumps
        base_len = len(label) + 3
        span = base_len + 8
        peak = (frame % span) - 3
        txt = Text()
        for i, ch in enumerate(full):
            dist = abs(i - peak)
            if dist == 0:
                style = "#f4f4f5"
            elif dist == 1:
                style = "#ddd6fe"
            elif dist == 2:
                style = "#a78bfa"
            elif dist == 3:
                style = _BRAND_PURPLE
            else:
                style = "#71717a"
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
                if ev.event_type in types and ev.created_at is not None:
                    return ev.created_at
            return None

        def _last_ts(types: tuple[str, ...]) -> datetime | None:
            for ev in self.active_events:
                if ev.event_type in types and ev.created_at is not None:
                    return ev.created_at
            return None

        def _diff_secs(start: datetime | None, end: datetime | None) -> int | None:
            if start is None:
                return None
            if end is None:
                end = datetime.now(UTC) if start.tzinfo is not None else datetime.now()
            return max(0, int((end - start).total_seconds()))

        dor_ms = sum(g.duration_ms for g in self.active_gates if g.gate_type == GateType.DOR)
        dod_ms = sum(g.duration_ms for g in self.active_gates if g.gate_type == GateType.DOD)
        int_ms = sum(g.duration_ms for g in self.active_gates if g.gate_type == GateType.INTEGRATION)

        t_plan = _first_ts(("plan_submitted",)) or active.created_at
        t_dor = _first_ts(("dor_passed", "dor_failed", "dor_evaluated"))
        t_approve = _first_ts(("run_approved", "dor_approved"))
        t_claim = _first_ts(("task_claimed",))
        t_merge = _last_ts(("task_merged",))
        t_done = _last_ts(("run_completed",)) or (
            active.updated_at if self._is_completed_run(active) else None
        )

        # Sprint duration: sum of task durations or claim→merge span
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

        return {
            "PLAN": _diff_secs(active.created_at, t_plan) if t_plan else 0,
            "DoR": max(1, round(dor_ms / 1000)) if dor_ms > 0 else _diff_secs(t_plan, t_dor),
            "APPROVE": _diff_secs(t_dor or t_plan, t_approve),
            "SPRINT": sprint_secs,
            "DoD": max(1, round(dod_ms / 1000)) if dod_ms > 0 else None,
            "MERGE": max(1, round(int_ms / 1000)) if int_ms > 0 else _diff_secs(t_merge, t_done),
            "DONE": _diff_secs(t_merge or active.created_at, t_done),
        }

    def _build_conversation_blocks(self, active: RunRecord) -> list[RenderableType]:
        """Render persistent multi-turn user/model conversation history for any run."""
        metrics = active.baseline_metrics or {}
        raw_turns = metrics.get("turns")
        turns: list[dict[str, Any]] = []
        if isinstance(raw_turns, list):
            turns = [t for t in raw_turns if isinstance(t, dict)]

        if not turns:
            legacy_summary = str(metrics.get("summary") or "").strip()
            legacy_files = metrics.get("files_changed")
            if legacy_summary or (isinstance(legacy_files, list) and legacy_files):
                turns = [
                    {
                        "role": "assistant",
                        "text": legacy_summary,
                        "files_changed": legacy_files if isinstance(legacy_files, list) else [],
                        "model": str(metrics.get("model") or ""),
                    }
                ]

        if not turns:
            return []

        blocks: list[RenderableType] = [Text("Conversation", style="bold #71717a")]
        for idx, turn in enumerate(turns):
            role = str(turn.get("role") or "assistant").lower()
            text = str(turn.get("text") or "").strip()
            task_id = str(turn.get("task_id") or "").strip()
            model_lbl = str(turn.get("model") or "").strip()
            files_changed = turn.get("files_changed")

            if role == "user":
                hdr = Text("You ◂", style="bold #c4b5fd", justify="right")
                blocks.append(Padding(hdr, (0, 2, 0, 0)))
                if text:
                    blocks.append(
                        Padding(Text(text, style="#e4e4e7", justify="right"), (0, 2, 0, 8))
                    )
            else:
                hdr = Text()
                icon = self._model_icon(model_lbl) if model_lbl else "✦"
                hdr.append(f"{icon} ", style="bold #a6e3a1")
                hdr.append(model_lbl or "Agent", style="bold #a6e3a1")
                if task_id:
                    hdr.append(f" · {task_id}", style="#71717a")
                blocks.append(hdr)
                if text:
                    blocks.append(Padding(Markdown(text), (0, 8, 0, 2)))
                if isinstance(files_changed, list) and files_changed:
                    f_line = Text()
                    f_line.append("  Files: ", style="#71717a")
                    f_line.append(", ".join(str(f) for f in files_changed[:10]), style="#a1a1aa")
                    blocks.append(f_line)
            if idx < len(turns) - 1:
                blocks.append(Text(""))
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

        def _git(*args: str) -> str:
            try:
                res = subprocess.run(
                    ["git", *args],
                    cwd=str(repo),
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
            stat_out = _git("diff", "--stat", diff_range).strip()
            patch_out = _git("diff", diff_range)
            scope_lbl = f"range {diff_range[:18]}"
        else:
            stat_out = _git("diff", "--stat", "HEAD").strip()
            patch_out = _git("diff", "HEAD")
            scope_lbl = "working tree vs HEAD"
            if not patch_out.strip() and base and base != "pending":
                stat_out = _git("diff", "--stat", f"{base}..HEAD").strip()
                patch_out = _git("diff", f"{base}..HEAD")
                scope_lbl = f"{base[:7]}..HEAD"

        blocks: list[RenderableType] = [
            hdr,
            Text(f"  Scope: {scope_lbl}", style="#71717a"),
            Rule(style="#3f3f46"),
        ]
        if not patch_out.strip():
            blocks.append(Text("  No diff changes detected for this run.", style="#71717a"))
            return Group(*blocks)

        if stat_out:
            blocks.append(Text("Summary", style="bold #71717a"))
            for ln in stat_out.splitlines()[:25]:
                blocks.append(Text(f"  {ln}", style="#d4d4d8"))
            blocks.append(Rule(style="#3f3f46"))

        diff_lines = patch_out.splitlines()
        max_lines = 220
        for ln in diff_lines[:max_lines]:
            if ln.startswith(("diff --git", "+++ ", "--- ")):
                blocks.append(Text(ln, style="bold #c4b5fd"))
            elif ln.startswith("@@"):
                blocks.append(Text(ln, style="#60a5fa"))
            elif ln.startswith("+"):
                blocks.append(Text(ln, style="#a6e3a1"))
            elif ln.startswith("-"):
                blocks.append(Text(ln, style="#f38ba8"))
            else:
                blocks.append(Text(ln, style="#a1a1aa"))
        if len(diff_lines) > max_lines:
            blocks.append(
                Text(
                    f"\n  … truncated ({len(diff_lines) - max_lines} more lines)",
                    style="#71717a",
                )
            )
        return Group(*blocks)

    def _build_overview_tab(self, active: RunRecord) -> RenderableType:
        pct, stages = self._pipeline_stages(active)
        run_heading = active.title or active.id
        stage_secs = self._stage_seconds(active)

        pr_merged = bool((active.baseline_metrics or {}).get("pr_merged"))
        stage_copy: dict[str, tuple[str, str, str, str]] = {
            "BURST": ("Fast burst", "Running fast burst", "Ran fast burst", "Fast burst failed"),
            "PLAN": ("Plan", "Planning", "Planned", "Planning failed"),
            "DoR": ("Check DoR", "Checking DoR", "Checked DoR", "DoR check failed"),
            "APPROVE": ("Approve", "Awaiting approval", "Approved", "Approval aborted"),
            "SPRINT": ("Run sprint", "Running sprint", "Built sprint", "Sprint failed"),
            "DoD": ("Verify DoD", "Verifying DoD", "Verified DoD", "DoD verification failed"),
            "MERGE": (
                ("Merge PR", "Merging PR", "Merged PR", "Merge failed")
                if pr_merged
                else ("Integrate", "Integrating", "Integrated", "Integration failed")
            ),
            "DONE": ("Complete", "Completing", "Completed", "Run failed"),
        }

        # Determine current activity stage label for the title row
        current_stage_lbl = "Completed" if active.status == RunStatus.COMPLETED else "Pending"
        current_stage_style = "#a6e3a1" if active.status == RunStatus.COMPLETED else "#71717a"
        for key, st in stages:
            _, active_lbl, _, fail_lbl = stage_copy.get(key, (key, key, key, f"{key} failed"))
            if st == "fail":
                current_stage_lbl = fail_lbl
                current_stage_style = "#f38ba8"
                break
            if st == "active":
                dots = "." * ((self._shimmer_frame // 2) % 3 + 1)
                current_stage_lbl = f"{active_lbl}{dots}"
                current_stage_style = "#c4b5fd"
                break

        # 1. Clean typographic title row: title + percentage + current activity stage
        is_fast = self._is_fast_run(active)
        header_txt = Text()
        if is_fast:
            header_txt.append("⚡ ", style="bold #fbbf24")
        header_txt.append(run_heading, style="bold #f4f4f5")
        if is_fast:
            header_txt.append("  ·  ", style="#52525b")
            header_txt.append("FAST", style="bold #fbbf24")
        header_txt.append("  ·  ", style="#52525b")
        header_txt.append(f"{pct}%", style="bold #fbbf24" if is_fast else f"bold {_BRAND_PURPLE}")
        header_txt.append("  ·  ", style="#52525b")
        header_txt.append(current_stage_lbl, style=current_stage_style)

        # 2. Vertical Activity list (shimmer present-continuous → ✓ past tense + seconds)
        run_elapsed = self._format_elapsed(
            active.created_at,
            active.updated_at if self._is_completed_run(active) else None,
        )
        activity_hdr = Text()
        activity_hdr.append("Activity", style="bold #71717a")
        activity_hdr.append("  ·  ", style="#3f3f46")
        activity_hdr.append(
            run_elapsed,
            style="#a1a1aa" if not self._is_completed_run(active) else "#52525b",
        )
        pipeline_lines: list[RenderableType] = [activity_hdr]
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

        rail_tbl = Group(*pipeline_lines)

        if is_fast and not self.active_tasks:
            metrics = active.baseline_metrics or {}
            t3_model = str(metrics.get("model") or self._t3_model or "").strip()
            status_msg = str(metrics.get("status_message") or "").strip()
            if not status_msg:
                if active.status == RunStatus.COMPLETED:
                    status_msg = "Completed · ready for follow-up"
                elif active.status in (RunStatus.FAILED, RunStatus.ABORTED):
                    status_msg = f"Burst {active.status.value}"
                else:
                    status_msg = "Running fast burst..."

            fast_blocks: list[RenderableType] = [
                Text("Fast Burst", style="bold #fbbf24"),
                Text(
                    "  ⚡ Direct execution — skipped planning, DoR, approval & DoD gates.",
                    style="#a1a1aa",
                ),
            ]
            meta = Text()
            meta.append("  ╰ ", style="#3f3f46")
            icon = self._model_icon(t3_model)
            meta.append(f"{icon} {t3_model or 't3-agent'}", style=_BRAND_PURPLE)
            meta.append(" · ", style="#52525b")
            if not self._is_completed_run(active):
                meta.append_text(self._shimmer_text(status_msg.rstrip("."), self._shimmer_frame))
            else:
                meta.append(status_msg, style="#a6e3a1" if active.status == RunStatus.COMPLETED else "#a1a1aa")
            fast_blocks.append(meta)

            convo_blocks = self._build_conversation_blocks(active)
            if convo_blocks:
                fast_blocks.append(Text(""))
                fast_blocks.extend(convo_blocks)
            elif not self._is_completed_run(active):
                fast_blocks.append(
                    Text(
                        "  Waiting for model response (click ■ in the prompt box to stop).",
                        style="#71717a",
                    )
                )
            return Group(
                header_txt,
                Rule(style="#fbbf24"),
                rail_tbl,
                Rule(style="#fbbf24"),
                *fast_blocks,
            )

        # 3. Clean borderless TASKS list — task heading + indented agent/model/platform/status sub-line
        gate_ms_by_task: dict[str, int] = {}
        for g in self.active_gates:
            if g.task_id:
                gate_ms_by_task[g.task_id] = gate_ms_by_task.get(g.task_id, 0) + g.duration_ms

        task_blocks: list[RenderableType] = [Text("Tasks", style="bold #71717a")]
        for idx_t, task in enumerate(self.active_tasks):
            if task.status == TaskStatus.MERGED:
                glyph, color, state_label = (
                    ("✓", "#a6e3a1", "merged")
                    if pr_merged
                    else ("✓", "#a6e3a1", "ready for PR")
                )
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

            # Elapsed duration (live while working, final when completed, gate fallback for older runs)
            if task.started_at is not None:
                end_ts = None if task.status == TaskStatus.IN_PROGRESS else task.updated_at
                elapsed_str = self._format_elapsed(task.started_at, end_ts)
            elif task.id in gate_ms_by_task:
                elapsed_str = f"{max(1, round(gate_ms_by_task[task.id] / 1000))}s"
            else:
                elapsed_str = "—"

            # Row 1: Full-width task heading + right-aligned elapsed & state
            row_tbl = Table.grid(expand=True)
            row_tbl.add_column(ratio=1, justify="left", no_wrap=True)
            row_tbl.add_column(justify="right", no_wrap=True)

            t_left = Text()
            t_left.append(f"{glyph} ", style=color)
            t_left.append(f"{task.id} ", style="bold #e4e4e7")
            t_left.append(task.title, style="#f4f4f5")

            t_right = Text()
            t_right.append(
                f"{elapsed_str}   ",
                style="bold #e4e4e7" if task.status == TaskStatus.IN_PROGRESS else "#71717a",
            )
            t_right.append(
                state_label,
                style=color if task.status != TaskStatus.PENDING else "#71717a",
            )
            row_tbl.add_row(t_left, t_right)
            task_blocks.append(row_tbl)

            # Row 2: Indented agent/model + platform + live single-line status update
            agent_name = task.claimed_by
            model_name = task.model_name
            platform = task.platform
            if agent_name and not model_name and ":" in agent_name:
                agent_name, model_name = agent_name.split(":", 1)
            if not platform and agent_name:
                platform = "t3-code" if "t3" in agent_name.lower() else agent_name

            sub = Text(no_wrap=True, overflow="ellipsis")
            sub.append("  ╰ ", style="#3f3f46")
            if model_name or agent_name:
                icon = self._model_icon(model_name)
                primary_label = model_name or f"@{agent_name}"
                sub.append(f"{icon} {primary_label}", style=_BRAND_PURPLE)
                if platform:
                    sub.append(f" · {platform}", style="#71717a")
            else:
                sub.append("unassigned", style="#52525b")

            status_msg = task.status_message.strip()
            if not status_msg:
                if task.status == TaskStatus.MERGED:
                    status_msg = (
                        "Verified & PR merged"
                        if pr_merged
                        else "Verified & ready for PR (not merged yet)"
                    )
                elif task.status == TaskStatus.VERIFIED:
                    status_msg = "Passed DoD & holdout checks"
                elif task.status == TaskStatus.IN_PROGRESS:
                    status_msg = "Working in isolated git worktree..."
                elif task.status == TaskStatus.READY:
                    status_msg = "Waiting for agent to claim"
            elif not pr_merged and status_msg.lower() == "completed & merged":
                status_msg = "Verified & ready for PR"
            if status_msg:
                sub.append("   ", style="#52525b")
                sub.append(
                    status_msg,
                    style="#e4e4e7" if task.status == TaskStatus.IN_PROGRESS else "#a1a1aa",
                )

            task_blocks.append(sub)
            if idx_t < len(self.active_tasks) - 1:
                task_blocks.append(Text(""))

        convo_blocks = self._build_conversation_blocks(active)
        tail: list[RenderableType] = []
        if convo_blocks:
            tail.extend([Rule(style="#3f3f46"), *convo_blocks])
        return Group(
            header_txt,
            Rule(style="#8b5cf6"),
            rail_tbl,
            Rule(style="#8b5cf6"),
            *task_blocks,
            *tail,
        )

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

    def _resolve_ac_proofs(self) -> dict[str, tuple[str, str]]:
        """Map each AC id to `(status, proof_text)` derived from DoD/integration holdout checks."""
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
        for story in self.active_stories:
            for ac in story.acceptance_criteria:
                pattern = re.compile(rf"(?<![a-z0-9]){re.escape(ac.id.lower())}(?![a-z0-9])")
                resolved: tuple[str, str] | None = None

                for chk in holdout_checks:
                    resolved = _match_ac_in_check(chk, pattern)
                    if resolved is not None:
                        break

                if resolved is None:
                    if verifying_now:
                        resolved = ("verifying", "Checking acceptance criteria…")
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

        proofs = self._resolve_ac_proofs()
        for idx, story in enumerate(self.active_stories):
            s_hdr = Text()
            s_hdr.append(f"{story.id}  ", style=f"bold {_BRAND_PURPLE}")
            s_hdr.append(self._humanize_text(story.title), style="bold #f4f4f5")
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
                        ac_cell = Text(f"✦ {ac.id}", style="bold #c4b5fd")
                        proof_cell = Text(proof, style="#c4b5fd")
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
        summary_lines: list[str] = []
        useful = [
            ln.strip()
            for ln in clean_trace.splitlines()
            if ln.strip()
            and not set(ln.strip()) <= {"=", "-", "^", "."}
            and not ln.strip().startswith("===")
            and not ln.strip().startswith("Traceback (most recent call last)")
        ]
        for ln in useful:
            if ln.startswith(("FAIL:", "ERROR:", "FAILED ")):
                summary_lines.append(ln)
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

        def _append_planned_items(
            check_items: list[tuple[str, str]],
            *,
            live_states: dict[str, tuple[str, bool | None]] | None = None,
            completed: bool = False,
        ) -> None:
            states = live_states or {}
            for check_name, stmt in check_items:
                item_line = Text()
                st: tuple[str, bool | None] | None = None
                if completed:
                    item_line.append("✓ ", style="#a6e3a1")
                    item_line.append(stmt, style="#e4e4e7")
                else:
                    st = states.get(check_name)
                    if st is not None and st[0] == "running":
                        item_line.append("✦ ", style="#c4b5fd")
                        item_line.append(stmt, style="bold #c4b5fd")
                    elif st is not None and st[0] == "done" and st[1] is True:
                        item_line.append("✓ ", style="#a6e3a1")
                        item_line.append(stmt, style="#e4e4e7")
                    elif st is not None and st[0] == "done" and st[1] is False:
                        item_line.append("✗ ", style="#f38ba8")
                        item_line.append(stmt, style="bold #f4f4f5")
                    else:
                        item_line.append("○ ", style="#71717a")
                        item_line.append(stmt, style="#71717a")
                blocks.append(Padding(item_line, (0, 0, 0, 2)))
                if not completed and st is not None and st[0] == "running":
                    blocks.append(Padding(Text("Checking now…", style="#c4b5fd"), (0, 0, 0, 4)))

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

        # 1. Definition of Ready checklist document
        blocks.append(Text("Definition of Ready", style="bold #f4f4f5"))
        blocks.append(Text("Before work starts, we confirm that:", style="#71717a"))
        if not dor_gates:
            planned_dor = self._expected_dor_checks(active.profile)
            dor_items = [
                (
                    name,
                    self._gate_plain_statement(
                        CheckResult(name=name, command="", exit_code=0, passed=True)
                    ),
                )
                for name in planned_dor
            ]
            dor_live = self._live_check_states(GateType.DOR)
            _append_planned_items(dor_items, live_states=dor_live)
            if active.status == RunStatus.DOR_PENDING or any(
                st[0] == "running" for st in dor_live.values()
            ):
                dor_signoff = Text("Sign-off: Checking readiness…", style="#c4b5fd")
            else:
                dor_signoff = Text("Sign-off: Waiting for readiness checks", style="#71717a")
            blocks.append(Padding(dor_signoff, (1, 0, 1, 2)))
        else:
            latest_dor = _append_attempts(dor_gates)
            if not latest_dor.passed:
                dor_signoff = Text("Sign-off: Blocked — resolve items above before starting", style="#f38ba8")
            elif active.status == RunStatus.AWAITING_APPROVAL:
                dor_signoff = Text("Sign-off: Waiting for approval", style="#c4b5fd")
            else:
                dor_signoff = Text("Sign-off: Approved & ready to start", style="#a6e3a1")
            blocks.append(Padding(dor_signoff, (1, 0, 1, 2)))

        # 2. Definition of Done checklist document
        blocks.append(Text("Definition of Done", style="bold #f4f4f5"))
        blocks.append(Text("Before delivering, we confirm that:", style="#71717a"))
        planned_dod = self._expected_dod_checks()
        dod_items = [
            (
                name,
                self._gate_plain_statement(
                    CheckResult(name=name, command="", exit_code=0, passed=True)
                ),
            )
            for name in planned_dod
        ]

        grouped: dict[str, list[GateRunRecord]] = {}
        for g in dod_gates:
            key = g.task_id or "Verification"
            grouped.setdefault(key, []).append(g)

        rendered_dod_sections = 0
        # Render tasks that already have DoD gates first
        for task_id, gates in grouped.items():
            if rendered_dod_sections > 0:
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
            rendered_dod_sections += 1

        # Render planned DoD checklists for tasks without a DoD gate yet
        tasks_without_dod = [t for t in self.active_tasks if t.id not in grouped]
        for t in tasks_without_dod:
            if rendered_dod_sections > 0:
                blocks.append(Text(""))
            heading = f"{t.id} — {t.title}" if t.title else t.id
            blocks.append(Padding(Text(heading, style="bold #c4b5fd"), (0, 0, 0, 2)))
            task_live = self._live_check_states(GateType.DOD, task_id=t.id)
            _append_planned_items(dod_items, live_states=task_live)
            if any(st[0] == "running" for st in task_live.values()):
                pending_signoff = Text("Sign-off: Checking now…", style="#c4b5fd")
            else:
                pending_signoff = Text("Sign-off: Waiting for verification", style="#71717a")
            blocks.append(Padding(pending_signoff, (1, 0, 0, 2)))
            rendered_dod_sections += 1

        # If no DoD gates and no tasks exist yet, still show planned checklist upfront
        if rendered_dod_sections == 0:
            dod_live = self._live_check_states(GateType.DOD)
            _append_planned_items(dod_items, live_states=dod_live)
            if any(st[0] == "running" for st in dod_live.values()):
                pending_signoff = Text("Sign-off: Checking now…", style="#c4b5fd")
            else:
                pending_signoff = Text("Sign-off: Waiting for verification", style="#71717a")
            blocks.append(Padding(pending_signoff, (1, 0, 0, 2)))

        # 3. Integration checklist (always visible)
        blocks.append(Text(""))
        blocks.append(Text("Integration", style="bold #f4f4f5"))
        blocks.append(Text("Before opening the pull request, we confirm that:", style="#71717a"))
        if int_gates:
            latest_int = _append_attempts(int_gates)
            int_signoff = (
                Text("Sign-off: Integrated cleanly", style="#a6e3a1")
                if latest_int.passed
                else Text("Sign-off: Integration failed", style="#f38ba8")
            )
            blocks.append(Padding(int_signoff, (1, 0, 0, 2)))
        else:
            int_items = [
                ("merge", "Changes merge cleanly into the integration branch"),
                ("test", "Quality & style standards hold after integration"),
            ]
            int_live = self._live_check_states(GateType.INTEGRATION)
            if active.status == RunStatus.COMPLETED:
                _append_planned_items(int_items, completed=True)
                int_signoff = Text("Sign-off: Complete & integrated", style="#a6e3a1")
            elif self._is_merging_now(active) or int_live:
                _append_planned_items(int_items, live_states=int_live)
                int_signoff = Text("Sign-off: Merging & verifying…", style="#c4b5fd")
            else:
                _append_planned_items(int_items, live_states=int_live)
                int_signoff = Text("Sign-off: Waiting for integration…", style="#71717a")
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

        # Summary KPI row
        proofs = self._resolve_ac_proofs()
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

        # User stories section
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

        # Tasks section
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

        # Verification checks section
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
                self.runs = await s.list_runs(limit=20)
                active = self._active_run()
                if active is not None:
                    detail_key = await self._compute_detail_key(s, active)
                    if force or detail_key is None or detail_key != self._last_detail_key:
                        self.active_stories = await s.list_stories(active.id)
                        self.active_tasks = await s.list_tasks(active.id)
                        self.active_gates = await s.list_gate_runs(active.id)
                        self.active_events = await s.list_events(active.id, limit=25)
                        self._last_detail_key = detail_key
                else:
                    self.active_stories = []
                    self.active_tasks = []
                    self.active_gates = []
                    self.active_events = []
                    self._last_detail_key = None

            await self._with_store(_load)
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

        self._update_sidebar(force=force)
        self._sync_planning_session()
        self._render_live_board(force=force)

    def _sync_planning_session(self) -> None:
        """Reload persisted planning session drafted/revised by T3 Code via MCP."""
        if not self._review_active or not self._review_draft_id:
            return
        session = load_planning_session(self.repo_path, self._review_draft_id)
        if session is None:
            return
        changed = (
            session.dor != self._review_dor
            or session.dod != self._review_dod
            or session.status != self._review_status
        )
        if changed:
            self._review_dor = session.dor
            self._review_dod = session.dod
            self._review_status = session.status
            if session.t3_thread_id:
                self._review_t3_thread_id = session.t3_thread_id
            if self.is_mounted:
                self._render_live_board()

    def _show(self, content: Text | str, *, ttl: float | None = None) -> None:
        self._show_gen += 1
        gen = self._show_gen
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

    def _build_handoff_prompt(
        self, profile: RunProfile, intent: str, review_docs_text: str = ""
    ) -> str:
        formatted_intent = format_intent_with_attachments(intent, self._attached_images)
        if review_docs_text.strip():
            return (
                f"Execute the approved `{profile.value}` run in `{self.repo_path}` "
                "using the registered `machina` MCP server.\n\n"
                f"Request: {formatted_intent}\n\n"
                "IMPORTANT: The user already reviewed and approved the DoR, DoD, and "
                "Acceptance Criteria below in the planning phase. Do NOT re-plan from "
                "scratch and do NOT ask the user to approve DoR again.\n\n"
                "Follow these steps strictly:\n"
                "1. Register the pre-approved stories/ACs/tasks below via "
                "`machina_submit_plan(..., pre_approved=True)` so automated DoR verifies "
                "and immediately unlocks Wave 0 without pausing for a second approval.\n"
                "2. Implement each task inside its isolated worktree (`machina_claim_task`), "
                "streaming brief progress via `machina_report_status`.\n"
                "3. Verify each task against the approved DoD & holdout tests "
                "(`machina_verify_task`) and integrate (`machina_merge_task`).\n"
                "4. Send your final summary via `machina_log_output` in clean Markdown "
                "(headings, bullet lists, inline code, verification results, PR link) "
                "— never a dense single paragraph.\n\n"
                f"{review_docs_text.strip()}"
            )
        return (
            f"Use the registered `machina` MCP server to execute a `{profile.value}` run "
            f"in `{self.repo_path}`.\n\n"
            f"Request: {formatted_intent}\n\n"
            "Follow all Machina stages strictly:\n"
            "1. Call `machina_submit_plan` with user stories, Given/When/Then ACs, contract, "
            "task DAG, and hidden holdout tests.\n"
            "2. Check `machina_get_dor_status` and pause for approval only if awaiting sign-off.\n"
            "3. For each ready task: `machina_claim_task`, stream concise progress via "
            "`machina_report_status`, implement inside the isolated worktree, verify with "
            "`machina_verify_task`, and merge with `machina_merge_task`.\n"
            "4. Send your final summary via `machina_log_output` in clean Markdown "
            "(headings, bullet lists, inline code, verification results, PR link) "
            "— never a dense single paragraph."
        )

    async def _show_handoff(
        self,
        profile: RunProfile,
        intent: str,
        review_docs_text: str = "",
        *,
        continue_run_id: str | None = None,
        auto_send: bool = False,
    ) -> None:
        prompt_text = self._build_handoff_prompt(
            profile, intent, review_docs_text=review_docs_text
        )
        self._pending_handoff = (profile, intent, prompt_text)
        self._pending_handoff_fast = False
        self._pending_handoff_run_id = continue_run_id
        self._review_status = "ready_for_review"
        self._planning_in_progress = False
        self._plan_started_at = None
        self._attached_images.clear()
        await self._refresh_attachments_bar()
        self._set_guided_profile(None)
        self.query_one("#ho-thread", Input).value = self._t3_exec_thread_id
        if auto_send:
            await self._handle_handoff_action("ho-send-t3")
            return
        hdr = (
            f"Continue {continue_run_id} · {profile.value} · {self.repo_path.name}"
            if continue_run_id
            else f"Ready prompt · {profile.value} · {self.repo_path.name}"
        )
        self.query_one("#handoff-title", Static).update(hdr)
        self.query_one("#handoff-prompt", Static).update(Text(prompt_text))
        self.query_one("#handoff-box", Vertical).display = True
        self._update_agent_thread_status()
        self._render_live_board(force=True)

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
            pbcopy = shutil.which("pbcopy")
            if pbcopy:
                await asyncio.to_thread(
                    subprocess.run,
                    [pbcopy],
                    input=prompt_text.encode("utf-8"),
                    check=False,
                )
                self._show(Text("✓ Copied ready prompt to clipboard.", style="#a6e3a1"))
            else:
                self._show(Text("pbcopy not available — copy the prompt above.", style="#f38ba8"))
            return

        if widget_id == "ho-send-t3":
            prov = self.query_one("#ho-provider", Input).value.strip()
            model = self.query_one("#ho-model", Input).value.strip()
            thread_raw = self.query_one("#ho-thread", Input).value.strip()
            existing_thread_id: str | None = (
                None if thread_raw.lower() in ("", "new", "fresh") else thread_raw
            )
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
                        cli_status = (
                            f'"{sys.executable}" -m machina.cli fast-status {reuse_run_id} '
                            '"<short live status>"'
                        )
                        cli_done = (
                            f'"{sys.executable}" -m machina.cli complete-fast {reuse_run_id} '
                            '--summary "<concise result>"'
                        )
                        prompt_text = (
                            f"{prompt_text}\n\n"
                            f"Optional live status updates: call `machina_fast_status("
                            f'run_id="{reuse_run_id}", message="...")` or run `{cli_status}`.\n'
                            f"When finished, report your result back to Machina by calling "
                            f'`machina_complete_fast_run(run_id="{reuse_run_id}", '
                            f'summary="<concise result>", files_changed=[...], pr_url="<url>")` '
                            f"via the `machina` MCP server (or run `{cli_done}` with optional "
                            f"`--file <path>` and `--pr-url <url>` flags)."
                        )
                    else:
                        cli_out = (
                            f'"{sys.executable}" -m machina.cli log-output {reuse_run_id} '
                            '--summary "<concise result>"'
                        )
                        prompt_text = (
                            f"{prompt_text}\n"
                            f"Reuse this existing run_id when calling machina_submit_plan: "
                            f'run_id="{reuse_run_id}"\n'
                            f"Also report your final model summary via `machina_log_output("
                            f'run_id="{reuse_run_id}", summary="...")` or `{cli_out}`.'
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
                        cli_status = (
                            f'"{sys.executable}" -m machina.cli fast-status {rid} '
                            '"<short live status>"'
                        )
                        cli_fallback = (
                            f'"{sys.executable}" -m machina.cli complete-fast {rid} '
                            '--summary "<concise result>"'
                        )
                        prompt_text = (
                            f"{prompt_text}\n\n"
                            f"Optional live status updates: call `machina_fast_status("
                            f'run_id="{rid}", message="...")` or run `{cli_status}`.\n'
                            f"When finished, report your result back to Machina by calling "
                            f'`machina_complete_fast_run(run_id="{rid}", summary="<concise result>", '
                            f'files_changed=[...], pr_url="<url>")` via the `machina` MCP server '
                            f"(or if the `machina` MCP server is unavailable, run `{cli_fallback}` "
                            f"with optional `--file <path>` and `--pr-url <url>` flags)."
                        )
                    else:
                        cli_out = (
                            f'"{sys.executable}" -m machina.cli log-output {rid} '
                            '--summary "<concise result>"'
                        )
                        prompt_text = (
                            f"{prompt_text}\n"
                            f"Reuse this pre-created run_id when calling machina_submit_plan: "
                            f'run_id="{rid}"\n'
                            f"Also report your final model summary via `machina_log_output("
                            f'run_id="{rid}", summary="...")` or `{cli_out}`.'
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
                    result = await asyncio.to_thread(
                        dispatch_t3_prompt,
                        repo_path=repo,
                        title=title,
                        prompt_text=prompt_text,
                        existing_thread_id=existing_thread_id,
                        provider=prov,
                        model=model,
                        thought_level=self._t3_thought_level or _DEFAULT_T3_THOUGHT_LEVEL,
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

    async def _launch_planning_agent(
        self,
        session: PlanningSession,
        *,
        feedback: str | None = None,
    ) -> None:
        prompt_text = build_planning_agent_prompt(session, feedback=feedback)
        title = (
            f"[plan:{session.stage}] {session.intent[:42]}"
            if feedback
            else f"[plan] {session.intent[:48]}"
        )
        repo = session.repo_path
        session_repo = Path(repo) if repo else self.repo_path
        persisted = load_planning_session(session_repo, session.draft_id)
        existing_thread_id = (
            session.t3_thread_id
            or (persisted.t3_thread_id if persisted is not None else None)
            or (
                self._review_t3_thread_id
                if self._review_draft_id in (None, session.draft_id)
                else None
            )
            or (self._t3_plan_thread_id or None)
        )
        try:
            if self._injected_t3_launcher is not None:
                thread_id = await self._injected_t3_launcher(repo, title, prompt_text)
            else:
                try:
                    prov = self.query_one("#ho-provider", Input).value.strip()
                    model = self.query_one("#ho-model", Input).value.strip()
                except Exception:  # noqa: BLE001  # noqa: BLE001
                    prov = self._t3_provider.strip()
                    model = self._t3_model.strip()
                thought_level = self._t3_thought_level or _DEFAULT_T3_THOUGHT_LEVEL
                result = await asyncio.to_thread(
                    dispatch_t3_prompt,
                    repo_path=repo,
                    title=title,
                    prompt_text=prompt_text,
                    existing_thread_id=existing_thread_id,
                    provider=prov,
                    model=model,
                    thought_level=thought_level,
                    timeout=30,
                    which_fn=shutil.which,
                    run_fn=subprocess.run,
                )
                thread_id = result.thread_id

            if thread_id:
                resolved_id = str(thread_id)
                self._review_t3_thread_id = resolved_id
                session.t3_thread_id = resolved_id
                self._persist_t3_thread("plan", resolved_id)
                latest = load_planning_session(session_repo, session.draft_id) or session
                latest.t3_thread_id = resolved_id
                save_planning_session(session_repo, latest)
            self._sync_planning_session()
        except Exception as exc:  # noqa: BLE001
            if self.is_mounted:
                self._show(
                    Text(
                        f"✗ Could not launch T3 Code planning agent: {exc}",
                        style="#f38ba8",
                    )
                )
            if self._review_profile is not None:
                if self._review_dor is None:
                    self._review_dor = default_dor_document(self._review_profile)
                if self._review_dod is None:
                    self._review_dod = default_dod_document(self._review_profile)
            self._review_via_agent = False
            self._review_status = "ready_for_review"
            if self.is_mounted:
                self._render_live_board()

    def _build_fast_prompt(self, profile: RunProfile, intent: str) -> str:
        formatted_intent = format_intent_with_attachments(intent, self._attached_images)
        demo_step = (
            "record a brief VHS demo navigating the change "
            "(if `.machina/demo.tape` exists and `vhs` is available) and upload it "
            "to the `machina-demos` release, then push and open a GitHub PR with "
            "the summary and demo video embedded."
            if self._demo_video_enabled
            else "skip recording a PR demo video, then push and open a GitHub PR with the summary."
        )
        return (
            f"FAST MODE ({profile.value}) in `{self.repo_path}`.\n\n"
            f"Request: {formatted_intent}\n\n"
            "Skip Machina planning, DoR, approval, and DoD/holdout gates. "
            "Implement the change directly on a branch, run quick targeted local "
            f"checks if relevant, {demo_step} Report the PR URL back concisely."
        )

    async def _start_fast_run(
        self,
        profile: RunProfile,
        intent: str,
        *,
        continue_run_id: str | None = None,
        auto_send: bool = False,
        thread_id_override: str | None = None,
    ) -> None:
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
            await self._handle_handoff_action("ho-send-t3")
            return
        title_prefix = (
            f"⚡ Continue {continue_run_id}" if continue_run_id else f"⚡ Fast {profile.value}"
        )
        self.query_one("#handoff-title", Static).update(
            f"{title_prefix} · {self.repo_path.name} (skips planning/DoR/DoD)"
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

    async def _continue_active_run(self, active: RunRecord, follow_up: str) -> None:
        """Continue iterating inside the active run (fast burst or updated DoR/DoD cycle)."""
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

        # Normal run: append user follow-up and enter the Updating DoR -> DoD review loop
        metrics = dict(active.baseline_metrics or {})
        turns = list(metrics.get("turns") or [])
        turns.append({"role": "user", "text": follow_up})
        metrics["turns"] = turns[-30:]

        async def _save_turn(
            s: MachinaStore, rid_val: str = active.id, m_val: dict[str, Any] = metrics
        ) -> None:
            await s.update_run_metrics(rid_val, m_val)

        with contextlib.suppress(psycopg.Error, OSError, RuntimeError):
            await self._with_store(_save_turn)

        await self._start_guided_run(
            active.profile,
            follow_up,
            continue_run_id=active.id,
        )

    async def _start_guided_run(
        self,
        profile: RunProfile,
        intent: str,
        *,
        continue_run_id: str | None = None,
    ) -> None:
        if self._fast_mode and continue_run_id is None:
            await self._start_fast_run(profile, intent)
            return
        use_t3_agent = self._injected_t3_launcher is not None or (
            shutil.which("t3") is not None and not self.is_headless
        )
        self._review_active = True
        self._review_stage = "dor"
        self._review_profile = profile
        self._review_intent = intent
        self._review_run_id = continue_run_id
        self._review_proposing_change = False
        self._new_run_page = False
        self._show("")
        self._set_guided_profile(None)

        if use_t3_agent:
            session = create_planning_session(self.repo_path, profile=profile, intent=intent)
            self._review_draft_id = session.draft_id
            self._review_via_agent = True
            self._review_status = "drafting"
            self._review_t3_thread_id = None
            self._review_dor = None
            self._review_dod = None
            self._render_live_board()
            await self._launch_planning_agent(session)
        else:
            self._review_draft_id = None
            self._review_via_agent = False
            self._review_status = "ready_for_review"
            self._review_t3_thread_id = None
            self._review_dor = default_dor_document(profile)
            self._review_dod = default_dod_document(profile)
            self._render_live_board()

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
        status.append("  Generating stories, ACs, task DAG, holdouts & running DoR...", style="#71717a")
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
                    run_dor=True,
                )

            res = await self._with_store(_submit)
            new_run_id = str(res["run_id"])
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
            self.query_one("#guided-bar", Horizontal).display = True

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
        raw = event.value.strip()
        if self._slash_matches and raw.startswith("/") and " " not in raw:
            cmd, _, needs_args = self._slash_matches[self._slash_idx]
            self._hide_slash_menu()
            if needs_args and raw != cmd:
                event.input.value = f"{cmd} "
                event.input.cursor_position = len(event.input.value)
                return
            event.input.value = ""
            await self._handle_slash_command(cmd)
            return
        self._hide_slash_menu()
        event.input.value = ""
        if not raw:
            return
        first_token = raw.split()[0].lower()
        is_slash_cmd = first_token.startswith("/") and (
            first_token in _KNOWN_SLASH_COMMANDS
            or ("/" not in first_token[1:] and not is_probably_image_path(raw))
        )
        if is_slash_cmd:
            await self._handle_slash_command(raw)
        elif self._review_active:
            is_dor = self._review_stage == "dor"
            label = "Definition of Ready" if is_dor else "Definition of Done"
            if self._review_via_agent and self._review_draft_id:
                session = submit_planning_feedback(self.repo_path, self._review_draft_id, raw)
                self._review_status = "revising"
                self._review_proposing_change = False
                event.input.placeholder = (
                    "Pick Feature / Bugfix / Optimize, or type / for commands"
                )
                self._render_live_board()
                self._show(Text(f"✦ Revising {label} via T3 Code…", style="bold #c4b5fd"))
                await self._launch_planning_agent(session, feedback=raw)
            else:
                current_doc = self._review_dor if is_dor else self._review_dod
                if current_doc is not None:
                    updated_doc = apply_document_feedback(current_doc, raw)
                    if is_dor:
                        self._review_dor = updated_doc
                    else:
                        self._review_dod = updated_doc
                    self._review_proposing_change = False
                    event.input.placeholder = (
                        "Pick Feature / Bugfix / Optimize, or type / for commands"
                    )
                    self._render_live_board()
                    self._show(
                        Text(f"✓ Updated {label} to v{updated_doc.version}", style="#a6e3a1")
                    )
        elif is_probably_image_path(raw) and (
            await self._try_auto_attach(raw, report_error=_looks_like_explicit_image_path(raw))
            or _looks_like_explicit_image_path(raw)
        ):
            return
        elif not self._new_run_page and (active_run := self._active_run()) is not None:
            await self._continue_active_run(active_run, raw)
        elif self._selected_profile is not None:
            await self._start_guided_run(self._selected_profile, raw)
        else:
            # Default gently: highlight Feature and prompt user to pick type or re-submit
            self._set_guided_profile(RunProfile.FEATURE)
            event.input.value = raw
            event.input.cursor_position = len(raw)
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

    async def _handle_slash_command(self, raw: str) -> None:
        parts = raw.split()
        cmd = parts[0].lower()
        args = parts[1:]

        if cmd in ("/quit", "/exit", "/q"):
            self.exit()
            return

        if cmd == "/clear":
            self._show("")
            return

        if cmd == "/new":
            self._open_new_run_page()
            return

        if cmd == "/fast":
            sub = args[0].lower() if args else ""
            if sub in ("on", "true", "1"):
                self._set_fast_mode(True)
                self._show(
                    Text(
                        "⚡ Fast Mode ON — bursts skip planning, DoR, and DoD verification.",
                        style="#fbbf24",
                    )
                )
            elif sub in ("off", "false", "0"):
                self._set_fast_mode(False)
                self._show(
                    Text(
                        "Fast Mode OFF — full Machina planning, DoR & DoD gates enabled.",
                        style="#a1a1aa",
                    )
                )
            else:
                self._toggle_fast_mode()
            return

        if cmd in ("/overview", "/status"):
            await self._refresh_state()
            self.action_set_tab("overview")
            self._show("")
            return

        if cmd in ("/stories", "/ac", "/acs"):
            await self._refresh_state()
            self.action_set_tab("stories")
            self._show("")
            return

        if cmd in ("/gates", "/dor", "/dod"):
            await self._refresh_state()
            self.action_set_tab("gates")
            self._show("")
            return

        if cmd == "/events":
            await self._refresh_state()
            self.action_set_tab("events")
            self._show("")
            return

        if cmd == "/diff":
            await self._refresh_state()
            self.action_set_tab("diff")
            self._show("")
            return

        if cmd == "/report":
            await self._refresh_state()
            self.action_set_tab("report")
            self._show("")
            return

        if cmd == "/help":
            txt = Text()
            for name, desc, _ in self._SLASH_COMMANDS:
                txt.append(f"{name:<14}", style=_BRAND_PURPLE)
                txt.append(f"{desc}\n", style="#bac2de")
            self._show(txt)
            return

        if cmd == "/runs":
            await self._refresh_state()
            txt = Text()
            if not self.runs:
                txt.append("No runs recorded yet.", style="#7f849c")
            else:
                ongoing, completed = self._partition_runs()
                active = self._active_run()
                for heading, group in (("ONGOING", ongoing), ("COMPLETED", completed)):
                    if not group:
                        continue
                    txt.append(f"{heading} ({len(group)})\n", style="bold #71717a")
                    for r in group:
                        mark = "▶ " if active and r.id == active.id else "  "
                        label = r.title or r.id
                        txt.append(mark, style=_BRAND_PURPLE)
                        if self._is_fast_run(r):
                            txt.append("⚡ ", style="bold #fbbf24")
                        txt.append(f"{label:<28} ", style="#cdd6f4")
                        txt.append(f"{r.id:<14} ", style="#52525b")
                        txt.append(f"{r.profile.value:<9}", style=_BRAND_PURPLE)
                        txt.append(f" {r.status.value}\n", style="#7f849c")
                    txt.append("\n")
            self._show(txt)
            return

        if cmd == "/use" and args:
            target_id = args[0]
            if any(r.id == target_id for r in self.runs):
                self.active_run_id = target_id
                await self._refresh_state()
                self._show(Text(f"Active run: {target_id}", style=_BRAND_PURPLE))
                return
            self._show(Text(f"Run not found: {target_id}", style="#f38ba8"))
            return

        if cmd == "/done":
            active = self._active_run()
            if active is None or self._is_completed_run(active):
                self._show(Text("No ongoing run selected to mark done.", style="#f38ba8"))
                return
            await self._complete_fast_run(active)
            return

        if cmd == "/pause":
            active = self._active_run()
            if active is None or self._is_completed_run(active):
                self._show(Text("No ongoing run selected to stop turn.", style="#f38ba8"))
                return
            await self._stop_turn_only(active)
            return

        if cmd == "/pr":
            active = self._active_run()
            if active is None:
                self._show(Text("No run selected to create a PR for.", style="#f38ba8"))
                return
            await self._create_pr_for_run(active)
            return

        if cmd == "/merge-pr":
            active = self._active_run()
            if active is None:
                self._show(Text("No run selected to merge a PR for.", style="#f38ba8"))
                return
            await self._merge_pr_for_run(active)
            return

        if cmd == "/stop":
            active = self._active_run()
            if active is None or self._is_completed_run(active):
                self._show(Text("No ongoing run selected to stop.", style="#f38ba8"))
                return
            await self._stop_and_clear_run(active)
            return

        if cmd == "/approve":
            target_id = args[0] if args else (self._active_run().id if self._active_run() else "")
            if not target_id:
                self._show(Text("No run selected to approve.", style="#f38ba8"))
                return
            try:
                async def _approve(s: MachinaStore) -> dict[str, Any]:
                    return await MachinaEngine(s).approve_run(target_id, approved=True)

                res = await self._with_store(_approve)
                await self._refresh_state()
                run_name = next(
                    (r.title for r in self.runs if r.id == target_id and r.title),
                    target_id,
                )
                ready = ", ".join(str(t) for t in (res.get("ready_tasks") or [])) or "none"
                self._show(
                    Text(
                        f"✓ Approved {run_name} · {res['status']} (ready: {ready})",
                        style="#a6e3a1",
                    )
                )
            except Exception as exc:  # noqa: BLE001
                self._show(Text(f"Approve failed: {exc}", style="#f38ba8"))
            return

        if cmd == "/resume" and len(args) >= 2:
            active = self._active_run()
            if not active:
                self._show(Text("No active run.", style="#f38ba8"))
                return
            task_id, action = args[0], args[1]
            try:
                async def _resume(s: MachinaStore) -> dict[str, Any]:
                    return await MachinaEngine(s).resume_escalated_task(
                        active.id, task_id, action=action
                    )

                res = await self._with_store(_resume)
                await self._refresh_state()
                self._show(Text(f"✓ Resumed {task_id} · {res['status']}", style="#a6e3a1"))
            except Exception as exc:  # noqa: BLE001
                self._show(Text(f"Resume failed: {exc}", style="#f38ba8"))
            return

        if cmd == "/attach":
            raw_path = raw[len(parts[0]) :].strip()
            await self._attach_image(raw_path)
            return

        if cmd == "/detach":
            selector = raw[len(parts[0]) :].strip() or None
            await self._detach_image(selector)
            return

        if cmd == "/model":
            if not args:
                self._toggle_model_picker()
                return
            if len(args) == 1 and args[0].lower() in ("clear", "reset"):
                self._apply_t3_model(None, None)
                return
            if len(args) >= 2:
                prov = args[0].strip()
                model = " ".join(args[1:]).strip()
                self._apply_t3_model(prov, model)
                return
            self._show(
                Text(
                    "Usage: /model  |  /model <provider> <model>  |  /model clear",
                    style="#f38ba8",
                )
            )
            return

        if cmd in ("/threads", "/thread"):
            if not args:
                self._show(self._format_threads_status())
                return
            sub = args[0].lower()
            if sub in ("clear", "reset"):
                self._persist_t3_thread("plan", None)
                self._persist_t3_thread("exec", None)
                self._show(
                    Text(
                        "✓ Cleared saved plan and exec threads — next runs start fresh.",
                        style="#a6e3a1",
                    )
                )
                return
            if sub in ("plan", "exec"):
                if len(args) == 1:
                    current = (
                        self._t3_plan_thread_id if sub == "plan" else self._t3_exec_thread_id
                    )
                    label = "Planning" if sub == "plan" else "Execution"
                    self._show(
                        Text(
                            f"{label} thread: {current or '(none — next run starts fresh)'}",
                            style=_BRAND_PURPLE if current else "#71717a",
                        )
                    )
                    return
                target = " ".join(args[1:]).strip()
                self._apply_t3_thread(sub, target)
                return
            self._show(
                Text(
                    "Usage: /threads  |  /threads plan <id|new|clear>  |  /threads exec <id|new|clear>  |  /threads clear",
                    style="#f38ba8",
                )
            )
            return

        if cmd == "/doctor":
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
            return

        if cmd == "/start-postgres":
            await self._start_postgres()
            return

        if cmd == "/init":
            cfg = detect_repo_config(self.repo_path)
            saved = save_config(self.repo_path, cfg)
            self._show(Text(f"Initialized {saved} ({cfg.docker.image})", style="#a6e3a1"))
            return

        self._show(Text(f"Unknown command: {cmd}. Type /help.", style="#f38ba8"))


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


def run_tui(repo_path: Path | None = None) -> None:
    """Launch the interactive Machina TUI."""
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    _install_windows_webdriver_esc_fix()
    MachinaTUI(repo_path=repo_path).run()
