"""Theme palette, Textual CSS, constants, and shared TUI formatting helpers."""

from __future__ import annotations

import re
import sys
from typing import Any

from rich.cells import cell_len
from rich.text import Text

from machina import __version__
from machina.attachments import is_probably_image_path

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

_SHIMMER_PALETTES: dict[str, tuple[str, str, str]] = {
    "purple": ("#9a94b8", "#c4b5fd", "#ffffff"),
    "cyan": ("#0e7490", "#22d3ee", "#ecfeff"),
    "amber": ("#b45309", "#fbbf24", "#fef3c7"),
}


def tui_attr(name: str, fallback: Any = None) -> Any:
    """Resolve a monkeypatchable dependency dynamically through ``machina.tui``."""
    mod = sys.modules.get("machina.tui")
    if mod is not None and hasattr(mod, name):
        return getattr(mod, name)
    return fallback


def _truncate_to_cells(text: str, max_cols: int, ellipsis: str = "…") -> str:
    """Truncate ``text`` to at most ``max_cols`` terminal cells, appending ``ellipsis``."""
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


TUI_CSS = """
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
