"""Unit tests for the modular ``machina.tui`` package architecture and compatibility facade."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from rich.console import Console

import machina.tui as tui_mod
from machina.models import (
    AcceptanceCriterion,
    CheckResult,
    GateRunRecord,
    GateType,
    RunProfile,
    RunRecord,
    RunStatus,
    Story,
    TaskRecord,
    TaskStatus,
)
from machina.tui import (
    AskModeMixin,
    CommandsMixin,
    LivePreviewMixin,
    MachinaTUI,
    OrchestrationMixin,
    OverviewRenderMixin,
    SetupGateMixin,
    SidebarMixin,
    T3PickersMixin,
    TabsRenderMixin,
    _fetch_github_pr_details,
    _install_t3_terminal_mouse_fix,
    _match_thinking_value,
    _model_brand_icon,
    _render_logo,
    _sidebar_run_display_label,
    _strip_ansi,
    _thinking_value_label,
    _truncate_to_cells,
    run_tui,
)
from machina.workers import t3_prompts


def _render_to_text(renderable: Any, width: int = 120) -> str:
    console = Console(width=width, record=True, force_terminal=False)
    console.print(renderable)
    return console.export_text()


def test_tui_package_layout_and_mixin_composition() -> None:
    """Monolithic tui.py is replaced by the modular machina.tui package."""
    pkg_file = Path(tui_mod.__file__ or "").resolve()
    assert pkg_file.name == "__init__.py"
    assert pkg_file.parent.name == "tui"
    assert not (pkg_file.parent.parent / "tui.py").exists()

    submodules = (
        "theme",
        "widgets",
        "setup_gate",
        "t3_pickers",
        "sidebar",
        "live_preview",
        "ask_mode",
        "render_overview",
        "render_tabs",
        "orchestration",
        "commands",
        "app",
    )
    for mod_name in submodules:
        loaded = importlib.import_module(f"machina.tui.{mod_name}")
        assert loaded is not None

    expected_mixins = (
        SetupGateMixin,
        T3PickersMixin,
        SidebarMixin,
        LivePreviewMixin,
        AskModeMixin,
        OverviewRenderMixin,
        TabsRenderMixin,
        OrchestrationMixin,
        CommandsMixin,
    )
    for mixin in expected_mixins:
        assert issubclass(MachinaTUI, mixin)


def test_tui_facade_exposes_all_monkeypatchable_symbols() -> None:
    """All contract-required facade and monkeypatchable attributes live on machina.tui."""
    required = (
        "MachinaTUI",
        "run_tui",
        "_install_t3_terminal_mouse_fix",
        "DockerRunner",
        "MachinaStore",
        "probe_postgres_ready",
        "shutil",
        "subprocess",
        "interrupt_t3_threads",
        "read_clipboard_image_paths",
        "get_git_sync_status",
        "sync_git_branch",
        "dispatch_t3_prompt",
        "load_t3_catalog",
        "get_database_url",
        "start_postgres_service",
        "load_config",
    )
    for attr in required:
        assert hasattr(tui_mod, attr), f"machina.tui missing {attr}"
    assert callable(run_tui)
    assert callable(_install_t3_terminal_mouse_fix)


def test_dynamic_monkeypatch_routing_across_mixins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Monkeypatching attributes on machina.tui intercepts calls inside extracted mixins."""
    # 1. load_config inside T3PickersMixin
    monkeypatch.setattr(
        tui_mod,
        "load_config",
        lambda _repo: SimpleNamespace(demo=SimpleNamespace(enabled=True)),
    )
    app = MachinaTUI(repo_path=tmp_path)
    assert app._resolve_initial_demo_video() is True

    # 2. shutil & subprocess inside render_tabs._fetch_github_pr_details
    fake_shutil = SimpleNamespace(which=lambda name: "/usr/bin/gh" if name == "gh" else None)
    fake_subproc = SimpleNamespace(
        SubprocessError=Exception,
        run=lambda *a, **k: SimpleNamespace(
            returncode=0,
            stdout='{"number": 42, "title": "Modular TUI", "state": "OPEN"}',
            stderr="",
        ),
    )
    monkeypatch.setattr(tui_mod, "shutil", fake_shutil)
    monkeypatch.setattr(tui_mod, "subprocess", fake_subproc)
    data, err = _fetch_github_pr_details("https://github.com/org/repo/pull/42")
    assert err == ""
    assert data is not None and data["number"] == 42

    # 3. subprocess inside OrchestrationMixin._resolve_git_head
    fake_git_subproc = SimpleNamespace(
        SubprocessError=Exception,
        run=lambda *a, **k: SimpleNamespace(returncode=0, stdout="deadbeef1234\n", stderr=""),
    )
    monkeypatch.setattr(tui_mod, "subprocess", fake_git_subproc)
    assert app._resolve_git_head(tmp_path) == "deadbeef1234"


@pytest.mark.asyncio
async def test_dynamic_monkeypatch_routing_async_deps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Async mixin calls resolve interrupt_t3_threads and dispatch_t3_prompt via machina.tui."""
    interrupted: list[tuple[list[str], str]] = []
    dispatched: list[dict[str, Any]] = []

    def _fake_interrupt(tids: list[str], *, reason: str = "") -> dict[str, bool]:
        interrupted.append((list(tids), reason))
        return {t: True for t in tids}

    def _fake_dispatch(**kwargs: Any) -> Any:
        dispatched.append(kwargs)
        return SimpleNamespace(thread_id="helper-99", reused=False, fell_back=False)

    monkeypatch.setattr(tui_mod, "interrupt_t3_threads", _fake_interrupt)
    monkeypatch.setattr(tui_mod, "dispatch_t3_prompt", _fake_dispatch)

    app = MachinaTUI(repo_path=tmp_path)
    app._t3_ask_thread_id = "ask-thread-1"
    monkeypatch.setattr(app, "_render_live_board", lambda **_kw: None)
    await app._stop_ask_turn()
    assert interrupted == [(["ask-thread-1"], "User stopped Ask turn")]

    run = RunRecord(
        id="run-abort-1",
        title="Abort me",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc",
        integration_branch="machina/run-abort-1/int",
        status=RunStatus.RUNNING,
    )
    helper_id, err = await app._launch_abort_helper_thread(run, ["t-1", "t-2"])
    assert err == ""
    assert helper_id == "helper-99"
    assert len(dispatched) == 1
    assert "t-1" in dispatched[0]["prompt_text"]
    assert "t-2" in dispatched[0]["prompt_text"]


def test_prompt_delegation_to_t3_prompts(tmp_path: Path) -> None:
    """_build_fast_prompt and _abort_helper_prompt delegate cleanly to t3_prompts."""
    app = MachinaTUI(repo_path=tmp_path)

    app._demo_video_enabled = True
    fast_on = app._build_fast_prompt(RunProfile.FEATURE, "Add dark mode")
    expected_on = t3_prompts.build_fast_burst_prompt(
        repo_path=str(app.repo_path),
        profile="feature",
        intent="Add dark mode",
        demo_video_enabled=True,
    )
    assert fast_on == expected_on
    assert "same thread" in fast_on
    assert "Recording PR video" in fast_on

    app._demo_video_enabled = False
    fast_off = app._build_fast_prompt(RunProfile.BUGFIX, "Fix crash")
    expected_off = t3_prompts.build_fast_burst_prompt(
        repo_path=str(app.repo_path),
        profile="bugfix",
        intent="Fix crash",
        demo_video_enabled=False,
    )
    assert fast_off == expected_off
    assert "skip recording a PR demo video" in fast_off

    abort_prompt = MachinaTUI._abort_helper_prompt(["thr-a", "thr-b"])
    assert abort_prompt == t3_prompts.build_abort_helper_prompt(thread_ids=["thr-a", "thr-b"])
    with pytest.raises(ValueError, match="thread_ids must not be empty"):
        MachinaTUI._abort_helper_prompt([])


def test_unified_handoff_prompt_suffix() -> None:
    """Unified handoff prompt suffix handles fast/full and reused/new combinations."""
    fast_new = MachinaTUI._append_handoff_prompt_suffix("BASE", "run-1", is_fast=True, reused=False)
    assert 'machina_fast_status(run_id="run-1"' in fast_new
    assert 'machina_complete_fast_run(run_id="run-1"' in fast_new
    assert "via the `machina` MCP server" in fast_new

    fast_reused = MachinaTUI._append_handoff_prompt_suffix("BASE", "run-1", is_fast=True, reused=True)
    assert 'machina_complete_fast_run(run_id="run-1"' in fast_reused
    assert "via the `machina` MCP server" not in fast_reused

    full_new = MachinaTUI._append_handoff_prompt_suffix("BASE", "run-2", is_fast=False, reused=False)
    assert 'pre-created run_id when calling machina_submit_plan: run_id="run-2"' in full_new
    assert 'machina_log_output(run_id="run-2"' in full_new

    full_reused = MachinaTUI._append_handoff_prompt_suffix("BASE", "run-2", is_fast=False, reused=True)
    assert 'existing run_id when calling machina_submit_plan: run_id="run-2"' in full_reused


def test_theme_and_sidebar_helpers() -> None:
    """Theme formatting utilities and sidebar label helper handle boundary cases."""
    assert _truncate_to_cells("hello", 0) == ""
    assert _truncate_to_cells("hello", 10) == "hello"
    assert _truncate_to_cells("hello world", 6) == "hello…"
    assert _strip_ansi("\x1b[31mred\x1b[0m\r") == "red"
    assert "M A C H I N A" in _render_logo(25).plain
    assert len(_render_logo(80).plain.splitlines()) >= 6
    assert _model_brand_icon("gemini-2.5-pro") == ("✦", "#60a5fa")
    assert _model_brand_icon("claude-sonnet-4") == ("✳", "#fb923c")
    assert _model_brand_icon("gpt-5") == ("⬡", "#34d399")
    assert _thinking_value_label("xhigh") == "Extra High"
    assert _match_thinking_value(("low", "high"), "HIGH") == "high"

    pending_run = RunRecord(
        id="run-p1",
        title="Original prompt",
        repo_path=".",
        profile=RunProfile.FEATURE,
        base_commit="abc",
        integration_branch="pending",
        status=RunStatus.PLANNING,
        baseline_metrics={},
    )
    assert _sidebar_run_display_label(pending_run, is_fast=False) == "Generating title…"
    titled_run = pending_run.model_copy(
        update={"title": "  Nice\nTitle  ", "baseline_metrics": {"title_generated": True}}
    )
    assert _sidebar_run_display_label(titled_run, is_fast=False) == "Nice Title"


def test_decomposed_overview_grid_and_gates_renderers(tmp_path: Path) -> None:
    """Decomposed _pipeline_stages, _build_orchestrator_grid, _build_overview_parts, and _build_gates_tab render cleanly."""
    app = MachinaTUI(repo_path=tmp_path)
    now = datetime.now(UTC)
    run = RunRecord(
        id="run-mod-1",
        title="Modularize TUI",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc1234",
        integration_branch="machina/run-mod-1/int",
        status=RunStatus.RUNNING,
        created_at=now,
        updated_at=now,
        baseline_metrics={
            "title_generated": True,
            "exec_thread_id": "exec-1",
            "holdouts_status": "writing",
            "holdouts_ready_tasks": ["T1"],
            "holdouts_workers": {"holdouts T1": "Ready", "holdouts T2": "Writing…"},
            "definition_of_ready": ["DAG acyclic", "Baseline green"],
            "definition_of_done": ["AC-1 verified", "pytest passes"],
            "turns": [{"role": "user", "text": "Split tui.py"}],
        },
    )
    app.active_stories = [
        Story(
            id="US-1",
            run_id=run.id,
            title="Modular TUI",
            story_text="As a dev I want modular TUI",
            acceptance_criteria=[
                AcceptanceCriterion(
                    id="AC-1",
                    given="Monolith",
                    when="Split",
                    then="Tests pass",
                )
            ],
        )
    ]
    app.active_tasks = [
        TaskRecord(
            id="T1",
            run_id=run.id,
            title="Theme & widgets",
            description="Extract theme",
            status=TaskStatus.MERGED,
            status_message="Merged",
            started_at=now,
            updated_at=now,
        ),
        TaskRecord(
            id="T2",
            run_id=run.id,
            title="Renderers",
            description="Extract renderers",
            status=TaskStatus.IN_PROGRESS,
            status_message="Working",
            depends_on=["T1"],
            started_at=now,
            updated_at=now,
        ),
    ]
    app.active_gates = [
        GateRunRecord(
            id="g-1",
            run_id=run.id,
            task_id="T1",
            gate_type=GateType.DOD,
            passed=True,
            checks=[
                CheckResult(
                    name="holdout",
                    command="pytest",
                    exit_code=0,
                    passed=True,
                    stdout="test_ac_1 PASSED\n1 passed in 0.2s",
                    duration_ms=200,
                )
            ],
            duration_ms=200,
            created_at=now,
        )
    ]

    pct, stages = app._pipeline_stages(run)
    assert 25 <= pct <= 99
    assert [name for name, _ in stages] == ["PLAN", "EXEC", "SPRINT", "DoD", "MERGE", "DONE"]

    grid = app._build_orchestrator_grid(run, avail_w=100)
    assert grid is not None
    grid_txt = _render_to_text(grid)
    assert "Tester Orchestrator" in grid_txt
    assert "Exec Orchestrator" in grid_txt

    top, bottom = app._build_overview_parts(run)
    assert bottom is not None
    overview_txt = _render_to_text(top) + _render_to_text(bottom)
    assert "Modularize TUI" in overview_txt
    assert "Theme & widgets" in overview_txt
    assert "depends on T1" in overview_txt

    gates_txt = _render_to_text(app._build_gates_tab(run))
    assert "Definition of Ready" in gates_txt
    assert "Definition of Done" in gates_txt
    assert "DAG acyclic" in gates_txt
    assert "Integration" in gates_txt
