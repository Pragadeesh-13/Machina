"""Main MachinaTUI Textual application composing all TUI mixins and entry point."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar

import psycopg
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Input, Static, TextArea

from machina.attachments import remove_attachment
from machina.config import DockerConfig
from machina.db.store import MachinaStore, get_database_url
from machina.git_sync import GitSyncStatus
from machina.models import (
    EventRecord,
    GateRunRecord,
    RunProfile,
    RunRecord,
    RunStatus,
    Story,
    TaskRecord,
)
from machina.repo_setup import ensure_repo_config
from machina.sandbox.docker_runner import (
    DockerRunner,
    DockerUnavailableError,
    invalidate_db_probe_cache,
    probe_postgres_ready,
)
from machina.sixel_preview import LivePreviewFrame, SixelCapability
from machina.t3_catalog import T3ModelOption, T3ProviderOption, load_t3_catalog
from machina.t3_threads import T3ActivityItem
from machina.tui.ask_mode import AskModeMixin
from machina.tui.commands import CommandsMixin
from machina.tui.live_preview import LivePreviewMixin
from machina.tui.orchestration import OrchestrationMixin
from machina.tui.render_overview import OverviewRenderMixin
from machina.tui.render_tabs import TabsRenderMixin
from machina.tui.setup_gate import SetupGateMixin
from machina.tui.sidebar import SidebarMixin
from machina.tui.t3_pickers import T3PickersMixin
from machina.tui.theme import (
    _T3_MODEL_SLOTS,
    _T3_PROVIDER_SLOTS,
    _T3_THOUGHT_SLOTS,
    TUI_CSS,
    _render_logo,
    tui_attr,
)
from machina.tui.widgets import (
    _install_t3_terminal_mouse_fix,
    _install_windows_webdriver_esc_fix,
    _PromptInput,
    _SixelLivePreview,
)
from machina.workers.planner import LLMPlanner


class MachinaTUI(
    SetupGateMixin,
    T3PickersMixin,
    SidebarMixin,
    LivePreviewMixin,
    AskModeMixin,
    OverviewRenderMixin,
    TabsRenderMixin,
    OrchestrationMixin,
    CommandsMixin,
    App[None],
):
    """Clean, anchored interactive Terminal UI for Machina."""

    TITLE = "Machina"
    AUTO_FOCUS = "#prompt-input"
    CSS = TUI_CSS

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

    _THREAD_PICKER_SLOTS: ClassVar[tuple[tuple[str, str], ...]] = (
        ("plan", "Plan:"),
        ("exec", "Exec:"),
        ("tester", "Test:"),
        ("review", "Bynd:"),
        ("ask", "Ask:"),
    )

    _THREAD_ROLES: ClassVar[tuple[str, ...]] = ("plan", "tester", "exec", "review", "ask")

    _TAB_ORDER: ClassVar[tuple[str, ...]] = (
        "overview",
        "stories",
        "gates",
        "events",
        "diff",
        "report",
        "pr",
    )

    # --- Initialization ---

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

    # --- Widget composition ---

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
        self, prefix: str, button_label: str, header_label: str, slot_count: int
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
            yield Static("tab tabs · ^n run · ^b hide\n^l clear · ^c quit", id="sidebar-keys")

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

    # --- Lifecycle ---

    def _hydrate_initial_t3_settings(self) -> None:
        ensure_cfg = tui_attr("ensure_repo_config", ensure_repo_config)
        load_catalog = tui_attr("load_t3_catalog", load_t3_catalog)
        with contextlib.suppress(Exception):
            ensure_cfg(self.repo_path)
        if self._injected_t3_catalog is not None:
            self._t3_catalog = list(self._injected_t3_catalog)
        elif self._injected_store is not None:
            try:
                self._t3_catalog = load_catalog()
            except Exception:  # noqa: BLE001
                self._t3_catalog = []
        else:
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

    async def on_mount(self) -> None:
        self.query_one("#stream").can_focus = False
        self.query_one("#sidebar").can_focus = False
        self._hydrate_initial_t3_settings()
        for inp in self.query(Input):
            inp.cursor_blink = False
        self._focus_prompt()
        if self._setup_prober is not None:
            checks = list(self._setup_prober())
            if checks and all(c.ok for c in checks) and self._setup_gate_countdown_seconds <= 0:
                self._ensure_intervals_started()
            else:
                self._enter_setup_gate(checks, start_auto_tasks=False)
                return
        elif self._injected_store is None:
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
            with contextlib.suppress(Exception):
                self._driver.write("\x1b[?25l\x1b[?12l")

    async def _bootstrap_on_mount(self) -> None:
        """Non-blocking startup probe so the first TUI frame paints immediately."""
        from machina.setup import probe_setup_checks

        load_catalog = tui_attr("load_t3_catalog", load_t3_catalog)
        if self._injected_t3_catalog is None and not self._t3_catalog:
            with contextlib.suppress(Exception):
                loaded = await asyncio.to_thread(load_catalog)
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
        if os.environ.get("TERM_PROGRAM") != "t3code":
            return
        with contextlib.suppress(Exception):
            self._driver.write(
                "\x1b[?2048l\x1b[?1016l\x1b[?1000h\x1b[?1003h\x1b[?1006h\x1b[?25l\x1b[?12l"
            )

    async def on_unmount(self) -> None:
        self._stop_ask_polling()
        tasks = [t for t in list(self._orchestrator_tasks.values()) if not t.done()]
        for rid in list(self._orchestrator_tasks):
            self._cancel_orchestrator_task(rid)
        if tasks:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=3.0)
        with contextlib.suppress(Exception):
            self._driver.write("\x1b[?25h\x1b[0 q")
        await self._close_managed_store()

    # --- Layout, resize, polling, input & mouse events ---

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
            total_width=event.size.width, total_height=event.size.height
        )
        if self._active_run() is not None:
            self._render_live_board(force=True)

    def _sync_prompt_preview(self) -> None:
        with contextlib.suppress(Exception):
            self.query_one("#prompt-input", _PromptInput)._sync_height()

    def _focus_prompt(self) -> None:
        prompt = self.query_one("#prompt-input", _PromptInput)
        self.screen.set_focus(prompt, scroll_visible=False)
        with contextlib.suppress(Exception):
            prompt._pause_blink(visible=True)

    async def _poll_live(self) -> None:
        if self._setup_gate_active or not self.is_mounted:
            return
        await self._refresh_state()
        await self._sync_live_video_preview(self._active_run())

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

    def _click_hits_prompt(self, event: events.MouseEvent) -> bool:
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

    def _click_hits_handoff_input(self, event: events.MouseEvent) -> Input | None:
        if self.query_one("#handoff-box", Vertical).display:
            for iid in ("#ho-provider", "#ho-model", "#ho-thread"):
                inp = self.query_one(iid, Input)
                if inp.region.contains(int(event.screen_x), int(event.screen_y)):
                    return inp
        if self.query_one("#threads-picker-box", Vertical).display:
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

    async def on_mouse_down(self, event: events.MouseDown) -> None:
        if self._handle_resizer_mouse_down(event):
            return
        if (tab_name := self._click_hits_tab(event)) is not None:
            self.action_set_tab(tab_name)
            return
        if (ho_inp := self._click_hits_handoff_input(event)) is not None:
            self.screen.set_focus(ho_inp, scroll_visible=False)
            return
        if await self._handle_sidebar_click(event):
            return
        if self._click_hits_prompt(event):
            self._focus_prompt()
        else:
            self.screen.set_focus(None)

    def on_mouse_up(self, event: events.MouseUp) -> None:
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
        with contextlib.suppress(ValueError):
            self._set_guided_profile(RunProfile(wid.removeprefix("prof-")))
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

    # --- Tab navigation & live board rendering ---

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
            self.query_one(f"#tab-{name}", Static).set_class(name == tab, "-active")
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

    @staticmethod
    def _sorted_kv_tuple(mapping: Any, val_fn: Callable[[Any], Any]) -> tuple[tuple[str, Any], ...]:
        if not isinstance(mapping, dict):
            return ()
        return tuple(sorted((str(k), val_fn(v)) for k, v in mapping.items()))

    @staticmethod
    def _turns_render_key(metrics: dict[str, Any]) -> tuple[tuple[str, str, str, str], ...]:
        return tuple(
            (
                str(t.get("role") or ""),
                str(t.get("agent") or ""),
                str(t.get("task_id") or ""),
                str(t.get("text") or ""),
            )
            for t in (metrics.get("turns") or [])
            if isinstance(t, dict)
        )[-12:]

    @staticmethod
    def _planned_tasks_render_key(metrics: dict[str, Any]) -> tuple[Any, ...]:
        return tuple(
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

    def _baseline_metrics_render_key(self, metrics: dict[str, Any]) -> tuple[Any, ...]:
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
            self._turns_render_key(metrics),
            tuple(metrics.get("definition_of_ready") or ()),
            tuple(metrics.get("definition_of_done") or ()),
            self._planned_tasks_render_key(metrics),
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

    # --- State refresh & command log ---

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

    def _clear_active_collections(self) -> None:
        self.active_stories = []
        self.active_tasks = []
        self.active_gates = []
        self.active_events = []
        self._last_detail_key = None

    async def _load_active_run_details(
        self, store: MachinaStore, my_gen: int, *, force: bool
    ) -> None:
        loaded_runs = await store.list_runs(limit=20)
        if my_gen != self._refresh_gen:
            return
        self.runs = loaded_runs
        if self._new_run_page:
            return
        active = self._active_run()
        if active is None:
            self._clear_active_collections()
            return
        detail_key = await self._compute_detail_key(store, active)
        if my_gen != self._refresh_gen:
            return
        if not force and detail_key is not None and detail_key == self._last_detail_key:
            return
        stories = await store.list_stories(active.id)
        tasks = await store.list_tasks(active.id)
        gates = await store.list_gate_runs(active.id)
        events_list = await store.list_events(active.id, limit=25)
        if my_gen != self._refresh_gen:
            return
        self.active_stories = stories
        self.active_tasks = tasks
        self.active_gates = gates
        self.active_events = events_list
        self._last_detail_key = detail_key

    async def _refresh_state(self, force: bool = False) -> None:
        async with self._refresh_lock:
            await self._refresh_state_locked(force)

    async def _refresh_state_locked(self, force: bool = False) -> None:
        self._refresh_gen += 1
        my_gen = self._refresh_gen
        docker_cls = tui_attr("DockerRunner", DockerRunner)
        get_db_url_fn = tui_attr("get_database_url", get_database_url)
        probe_pg_fn = tui_attr("probe_postgres_ready", probe_postgres_ready)
        inv_pg_fn = tui_attr("invalidate_db_probe_cache", invalidate_db_probe_cache)

        def _probe_docker() -> str | None:
            try:
                runner = docker_cls(DockerConfig())
                return runner.ensure_available(force_refresh=True) if force else runner.ensure_available()
            except DockerUnavailableError:
                return None

        if self._injected_store is None or force:
            self.docker_version = await asyncio.to_thread(_probe_docker)

        db_url: str | None = None
        try:
            if self._injected_store is None:
                db_url = get_db_url_fn()

                def _probe_postgres() -> bool:
                    assert db_url is not None
                    return probe_pg_fn(db_url, force_refresh=True) if force else probe_pg_fn(db_url)

                if not await asyncio.to_thread(_probe_postgres):
                    raise OSError("PostgreSQL is not reachable")
            await self._with_store(lambda s: self._load_active_run_details(s, my_gen, force=force))
            if my_gen != self._refresh_gen:
                return
            self.pg_online = True
        except (psycopg.Error, OSError, RuntimeError):
            inv_pg_fn(db_url or get_db_url_fn())
            self.pg_online = False
            self.runs = []
            self._clear_active_collections()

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
    app_cls = tui_attr("MachinaTUI", MachinaTUI)
    app_cls(repo_path=repo_path).run()
