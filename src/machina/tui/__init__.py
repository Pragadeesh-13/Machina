"""Modular interactive Terminal UI package for Machina (``machina`` / ``machina tui``).

This package facade preserves full backward compatibility for every public symbol
and monkeypatchable dependency previously exposed on monolithic ``machina.tui``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import webbrowser

os.environ.setdefault("ESCDELAY", "15")
if os.environ.get("TERM_PROGRAM") == "t3code":
    # T3 Code's Ghostty terminal advertises mode 2048 (in-band resize), which
    # triggers Textual to switch to mode 1016 (SGR-Pixels) and divide mouse
    # coordinates by pixel cell size. Stay in standard SGR cell mode (1006).
    os.environ.setdefault("TEXTUAL_SMOOTH_SCROLL", "0")

from machina.attachments import read_clipboard_image_paths
from machina.config import demos_dir, detect_repo_config, load_config, save_config
from machina.db.store import MachinaStore, get_database_url
from machina.engine import MachinaEngine
from machina.git_sync import get_git_sync_status, sync_git_branch
from machina.postgres_bootstrap import find_compose_dir, start_postgres_service
from machina.repo_setup import ensure_repo_config, ensure_t3_selection
from machina.sandbox.docker_runner import (
    DockerRunner,
    DockerUnavailableError,
    invalidate_db_probe_cache,
    probe_postgres_ready,
)
from machina.sixel_preview import (
    compute_preview_box_size,
    detect_sixel_support,
    load_live_preview_frame,
)
from machina.t3_catalog import load_t3_catalog
from machina.t3_runtime import T3ThreadRuntime
from machina.t3_threads import (
    interrupt_t3_threads,
    merge_t3_activity_items,
    read_t3_thread_activity,
)
from machina.tui.app import MachinaTUI, run_tui
from machina.tui.ask_mode import AskModeMixin
from machina.tui.commands import CommandsMixin
from machina.tui.live_preview import LivePreviewMixin
from machina.tui.orchestration import OrchestrationMixin
from machina.tui.render_overview import OverviewRenderMixin
from machina.tui.render_tabs import TabsRenderMixin, _fetch_github_pr_details
from machina.tui.setup_gate import SetupGateMixin
from machina.tui.sidebar import SidebarMixin, _sidebar_run_display_label
from machina.tui.t3_pickers import T3PickersMixin
from machina.tui.theme import (
    _ANSI_ESCAPE_RE,
    _BRAND_PURPLE,
    _BRAND_SHADOW,
    _KNOWN_SLASH_COMMANDS,
    _SHIMMER_PALETTES,
    _SIDEBAR_DELETE_ICON,
    _T3_MODEL_SLOTS,
    _T3_PROVIDER_SLOTS,
    _T3_THOUGHT_SLOTS,
    _THINKING_OPTION_LABELS,
    _THINKING_VALUE_LABELS,
    LOGO_FULL,
    LOGO_MEDIUM,
    TUI_CSS,
    _looks_like_explicit_image_path,
    _match_thinking_value,
    _model_brand_icon,
    _render_logo,
    _strip_ansi,
    _thinking_value_label,
    _truncate_to_cells,
    tui_attr,
)
from machina.tui.widgets import (
    _install_t3_terminal_mouse_fix,
    _install_windows_webdriver_esc_fix,
    _PromptInput,
    _SixelLivePreview,
)
from machina.workers.planner import LLMPlanner, dispatch_t3_prompt
from machina.workers.t3_orchestrator import (
    resume_t3_sprint,
    run_t3_sprint,
    sprint_thread_id,
)

__all__ = [
    "LOGO_FULL",
    "LOGO_MEDIUM",
    "TUI_CSS",
    "_ANSI_ESCAPE_RE",
    "_BRAND_PURPLE",
    "_BRAND_SHADOW",
    "_KNOWN_SLASH_COMMANDS",
    "_SHIMMER_PALETTES",
    "_SIDEBAR_DELETE_ICON",
    "_T3_MODEL_SLOTS",
    "_T3_PROVIDER_SLOTS",
    "_T3_THOUGHT_SLOTS",
    "_THINKING_OPTION_LABELS",
    "_THINKING_VALUE_LABELS",
    "AskModeMixin",
    "CommandsMixin",
    "DockerRunner",
    "DockerUnavailableError",
    "LLMPlanner",
    "LivePreviewMixin",
    "MachinaEngine",
    "MachinaStore",
    "MachinaTUI",
    "OrchestrationMixin",
    "OverviewRenderMixin",
    "SetupGateMixin",
    "SidebarMixin",
    "T3PickersMixin",
    "T3ThreadRuntime",
    "TabsRenderMixin",
    "_PromptInput",
    "_SixelLivePreview",
    "_fetch_github_pr_details",
    "_install_t3_terminal_mouse_fix",
    "_install_windows_webdriver_esc_fix",
    "_looks_like_explicit_image_path",
    "_match_thinking_value",
    "_model_brand_icon",
    "_render_logo",
    "_sidebar_run_display_label",
    "_strip_ansi",
    "_thinking_value_label",
    "_truncate_to_cells",
    "compute_preview_box_size",
    "demos_dir",
    "detect_repo_config",
    "detect_sixel_support",
    "dispatch_t3_prompt",
    "ensure_repo_config",
    "ensure_t3_selection",
    "find_compose_dir",
    "get_database_url",
    "get_git_sync_status",
    "interrupt_t3_threads",
    "invalidate_db_probe_cache",
    "load_config",
    "load_live_preview_frame",
    "load_t3_catalog",
    "merge_t3_activity_items",
    "probe_postgres_ready",
    "read_clipboard_image_paths",
    "read_t3_thread_activity",
    "resume_t3_sprint",
    "run_t3_sprint",
    "run_tui",
    "save_config",
    "shutil",
    "sprint_thread_id",
    "start_postgres_service",
    "subprocess",
    "sync_git_branch",
    "tui_attr",
    "webbrowser",
]
