"""Headless Textual pilot tests for the interactive Machina TUI."""

from __future__ import annotations

from pathlib import Path

import pytest
from textual.widgets import Input, Static

from machina.models import (
    AcceptanceCriterion,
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
from machina.tui import MachinaTUI
from tests.test_mcp_and_workers import InMemoryStore


@pytest.mark.asyncio
async def test_tui_renders_tasks_and_handles_slash_commands() -> None:
    store = InMemoryStore()
    store.runs["run-tui-1"] = RunRecord(
        id="run-tui-1",
        title="Add rate limiting",
        repo_path="/tmp/demo",
        profile=RunProfile.FEATURE,
        base_commit="1234567890abcdef",
        integration_branch="machina/run-tui-1/integration",
        status=RunStatus.RUNNING,
    )
    store.stories["run-tui-1"] = [
        Story(
            id="S1",
            run_id="run-tui-1",
            title="API rate limiter",
            story_text="As an operator, I want request rate limits so abusive clients are throttled.",
            acceptance_criteria=[
                AcceptanceCriterion(
                    id="AC-1",
                    given="a limit of 10 req/min",
                    when="11th request arrives",
                    then="returns HTTP 429",
                )
            ],
        )
    ]
    store.tasks["run-tui-1"] = {
        "T1": TaskRecord(
            run_id="run-tui-1",
            id="T1",
            title="Implement parser",
            allowed_files=["src/parser.py", "src/ast.py"],
            status=TaskStatus.MERGED,
            attempts=1,
        ),
        "T2": TaskRecord(
            run_id="run-tui-1",
            id="T2",
            title="Add validator",
            depends_on=["T1"],
            allowed_files=["src/validator.py", "tests/test_validator.py"],
            status=TaskStatus.IN_PROGRESS,
            attempts=1,
            claimed_by="t3-mcp",
        ),
        "T3": TaskRecord(
            run_id="run-tui-1",
            id="T3",
            title="Wire CLI",
            depends_on=["T2"],
            allowed_files=["src/cli.py"],
            status=TaskStatus.PENDING,
            attempts=0,
        ),
    }
    store.gates["run-tui-1"] = [
        GateRunRecord(
            id="gate-tui-1",
            run_id="run-tui-1",
            task_id="T1",
            gate_type=GateType.DOD,
            passed=True,
            checks=[
                CheckResult(
                    name="holdout",
                    command="pytest /holdouts",
                    exit_code=0,
                    passed=True,
                    duration_ms=210,
                )
            ],
            duration_ms=210,
        )
    ]

    app = MachinaTUI(store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        app.action_set_tab("overview")
        await pilot.pause()

        assert app.pg_online is True
        assert len(app.active_tasks) == 3

        # Live board & sidebar should show KPI cards, pipeline progress, stages, feature title & agents
        from rich.console import Console

        buf = Console(width=100, record=True)
        buf.print(app.query_one("#live-board", Static).content)
        board_text = buf.export_text()
        sidebar_text = str(app.query_one("#sidebar-content", Static).render())
        assert "Add rate limiting" in board_text
        assert "Activity" in board_text and "Planned" in board_text and "DoD" in board_text
        assert "Add rate limiting" in sidebar_text
        assert "ONGOING (1)" in sidebar_text
        assert "COMPLETED (0)" in sidebar_text
        assert "43%" in board_text and "Running sprint" in board_text
        assert "@t3-mcp" in board_text

        def _board_text() -> str:
            c = Console(width=110, record=True)
            c.print(app.query_one("#live-board", Static).content)
            return c.export_text()

        # Switch to Stories & ACs tab via Tab key
        await pilot.press("tab")
        await pilot.pause()
        assert app.active_tab == "stories"
        stories_text = _board_text()
        assert "API rate limiter" in stories_text
        assert "AC-1" in stories_text and "HTTP 429" in stories_text

        # Switch to Report tab and verify plain Rich Group (not raw Markdown) is rendered
        await pilot.click("#tab-report")
        await pilot.pause()
        assert app.active_tab == "report"
        from rich.console import Group

        assert isinstance(app.query_one("#live-board", Static).content, Group)
        report_text = _board_text()
        assert "Delivery Summary" in report_text
        assert "Add rate limiting" in report_text

        # Switch to DoR & DoD tab via /gates
        prompt = app.query_one("#prompt-input", Input)
        prompt.value = "/gates"
        await pilot.press("enter")
        await pilot.pause()
        gates_text = _board_text()
        assert "Definition of Ready" in gates_text
        assert "Definition of Done" in gates_text
        assert "Before work starts, we confirm that:" in gates_text
        assert "Before delivering, we confirm that:" in gates_text
        assert "Every acceptance criterion is verified" in gates_text
        assert "210ms" not in gates_text

        # Switch to Events tab via /events
        prompt.value = "/events"
        await pilot.press("enter")
        await pilot.pause()
        events_text = _board_text()
        assert "No events recorded yet." in events_text or "Details" in events_text

        # Submit /status returns to Overview tab
        prompt.value = "/status"
        await pilot.press("enter")
        await pilot.pause()
        buf2 = Console(width=100, record=True)
        buf2.print(app.query_one("#live-board", Static).content)
        assert "Implement parser" in buf2.export_text()

        # Submit /help command via the prompt input
        prompt.value = "/help"
        await pilot.press("enter")
        await pilot.pause()

        log_text = str(app.query_one("#command-log", Static).render())
        assert "/approve" in log_text
        assert "/report" in log_text

        # Submit /runs command
        prompt.value = "/runs"
        await pilot.press("enter")
        await pilot.pause()

        runs_text = str(app.query_one("#command-log", Static).render())
        assert "run-tui-1" in runs_text

        # Click outside -> prompt unfocuses; click back inside -> re-focuses and blinks
        await pilot.click("#sidebar")
        await pilot.pause(0.1)
        assert prompt.has_focus is False

        await pilot.click("#prompt-box")
        await pilot.pause(0.1)
        assert prompt.has_focus is True
        assert prompt.cursor_blink is True
        states = []
        for _ in range(5):
            states.append(prompt._cursor_visible)
            await pilot.pause(0.3)
        assert True in states and False in states


@pytest.mark.asyncio
async def test_tui_raw_mouse_click_refocuses_input_after_blur() -> None:
    """Regression: clicking inside the prompt after clicking outside must refocus it.

    A real terminal driver posts raw (unforwarded) `MouseDown` events to the App with
    `event.widget=None`; Textual forwards them with coordinates remapped relative to
    the target widget. Only absolute `screen_x`/`screen_y` can be hit-tested safely.
    """
    from textual import events

    app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt-input", Input)
        assert prompt.has_focus is True

        sidebar = app.query_one("#sidebar")
        # Raw MouseDown outside the prompt box (sidebar area) -> blur
        app.post_message(
            events.MouseDown(
                None,
                sidebar.region.x + 2,
                sidebar.region.y + 6,
                0,
                0,
                1,
                False,
                False,
                False,
                sidebar.region.x + 2,
                sidebar.region.y + 6,
            )
        )
        await pilot.pause()
        assert prompt.has_focus is False

        # Raw MouseDown inside the input area -> must refocus immediately
        region = prompt.region
        app.post_message(
            events.MouseDown(
                None,
                region.x + 3,
                region.y,
                0,
                0,
                1,
                False,
                False,
                False,
                region.x + 3,
                region.y,
            )
        )
        await pilot.pause()
        assert prompt.has_focus is True
        assert prompt.cursor_blink is True

        # Keystrokes must actually reach the input after refocusing
        await pilot.press("a", "b", "c")
        await pilot.pause()
        assert prompt.value == "abc"

        # And the cursor must blink again
        states = []
        for _ in range(5):
            states.append(prompt._cursor_visible)
            await pilot.pause(0.3)
        assert True in states and False in states

        # Typing while blurred must also refocus the input and register the keystroke
        app.screen.set_focus(None)
        await pilot.pause()
        assert prompt.has_focus is False
        await pilot.press("x")
        await pilot.pause()
        assert prompt.has_focus is True
        assert prompt.value == "abcx"


@pytest.mark.asyncio
async def test_tui_logo_is_responsive_across_widths() -> None:
    app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    # Wide -> 6-row full block logo
    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.pause()
        wide = str(app.query_one("#logo", Static).render())
        assert "███╗" in wide

    # Medium -> 3-row compact half-block logo
    app2 = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    async with app2.run_test(size=(80, 32)) as pilot:
        await pilot.pause()
        med = str(app2.query_one("#logo", Static).render())
        assert "█▄ ▄█" in med

    # Narrow -> 1-line compact header
    app3 = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    async with app3.run_test(size=(55, 32)) as pilot:
        await pilot.pause()
        narrow = str(app3.query_one("#logo", Static).render())
        assert "M A C H I N A" in narrow

        # Clicking the triangle send icon submits the input
        prompt = app3.query_one("#prompt-input", Input)
        prompt.value = "/help"
        await pilot.click("#prompt-send")
        await pilot.pause()
        assert "/approve" in str(app3.query_one("#command-log", Static).render())


@pytest.mark.asyncio
async def test_tui_slash_autocomplete_action_bar_and_sidebar_click(tmp_path: Path) -> None:
    store = InMemoryStore()
    store.runs["run-a"] = RunRecord(
        id="run-a",
        title="Alpha feature",
        repo_path="/tmp/demo",
        profile=RunProfile.FEATURE,
        base_commit="1234567890abcdef",
        integration_branch="machina/run-a/integration",
        status=RunStatus.AWAITING_APPROVAL,
    )
    store.runs["run-b"] = RunRecord(
        id="run-b",
        title="Beta fix",
        repo_path="/tmp/demo",
        profile=RunProfile.BUGFIX,
        base_commit="abcdef1234567890",
        integration_branch="machina/run-b/integration",
        status=RunStatus.COMPLETED,
    )
    store.tasks["run-a"] = {}
    store.tasks["run-b"] = {}

    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        # Switch off the initial New Run view to inspect run-a
        run_a_line = next(start for start, _, rid in app._sidebar_run_lines if rid == "run-a")
        await pilot.click("#sidebar-content", offset=(2, run_a_line))
        await pilot.pause()

        # 1. Contextual action bar visible for awaiting_approval run
        bar = app.query_one("#action-bar")
        assert bar.display is True
        assert app.query_one("#act-approve") is not None
        assert app.query_one("#act-reject") is not None

        # 2. Clicking the second run in the sidebar switches active_run_id
        assert app.active_run_id == "run-a"
        app._completed_expanded = True
        app._update_sidebar(force=True)
        await pilot.pause()
        target_line = next(start for start, _, rid in app._sidebar_run_lines if rid == "run-b")
        await pilot.click(
            "#sidebar-content",
            offset=(2, target_line),
        )
        await pilot.pause()
        assert app.active_run_id == "run-b"
        assert app.query_one("#act-approve").display is False
        assert app.query_one("#act-merge-pr").display is False
        assert app.query_one("#action-bar").display is False

        # 3. Slash autocomplete menu opens on '/', navigates with arrows, escapes cleanly
        await pilot.click("#prompt-box")
        prompt = app.query_one("#prompt-input", Input)
        prompt.value = "/d"
        await pilot.pause()
        menu = app.query_one("#slash-menu")
        assert menu.display is True
        assert len(app._slash_matches) >= 2
        await pilot.press("down")
        await pilot.pause()
        assert app._slash_idx == 1
        await pilot.press("escape")
        await pilot.pause()
        assert menu.display is False

        # Clicking a slash menu option executes it immediately
        prompt.value = "/e"
        await pilot.pause()
        assert menu.display is True
        await pilot.click("#slash-opt-0")
        await pilot.pause()
        assert app.active_tab == "events"
        assert menu.display is False

        # 4. Guided new-run prompt box: open New Run, pick Feature/Bugfix/Optimize, cancel with Esc
        await app._handle_slash_command("/new")
        await pilot.pause()
        assert app.query_one("#guided-bar").display is True
        await pilot.click("#prof-bugfix")
        await pilot.pause()
        assert app._selected_profile == RunProfile.BUGFIX
        assert "bug to fix" in prompt.placeholder
        await pilot.press("escape")
        await pilot.pause()
        assert app._selected_profile is None

        # Plain text without picking a type pre-selects Feature and asks to confirm
        prompt.value = "Add health endpoint"
        await pilot.press("enter")
        await pilot.pause()
        assert app._selected_profile == RunProfile.FEATURE
        assert prompt.value == "Add health endpoint"
        assert "press Enter to start" in str(app.query_one("#command-log", Static).render())

        # Pressing Enter again with a type selected shows the ready prompt & Send to T3 Code
        launched: list[tuple[str, str, str]] = []

        async def _fake_t3(repo: str, title: str, msg: str) -> str:
            launched.append((repo, title, msg))
            return "thread-test-123"

        await pilot.press("enter")
        await pilot.pause()
        assert app._review_active is True
        assert app._review_stage == "dor"
        await pilot.click("#act-confirm-review")
        await pilot.pause()
        assert app._review_stage == "dod"
        await pilot.click("#act-confirm-review")
        await pilot.pause()
        assert app._review_active is False
        assert app.query_one("#handoff-box").display is True
        ho_txt = str(app.query_one("#handoff-prompt", Static).render())
        assert "Do NOT re-plan from scratch" in ho_txt
        assert "machina_claim_task" in ho_txt

        app._injected_t3_launcher = _fake_t3
        await pilot.click("#ho-send-t3")
        await pilot.pause()
        assert len(launched) == 1
        assert launched[0][1] == "[feature] Add health endpoint"
        assert "thread-test-123" in str(app.query_one("#command-log", Static).render())
        assert app.query_one("#handoff-box").display is False

        # 5. Ready task on a running run shows one-click "Run in T3 Code" button
        store.runs["run-b"].status = RunStatus.RUNNING
        store.tasks["run-b"] = {
            "T1": TaskRecord(
                run_id="run-b",
                id="T1",
                title="Fix bug",
                allowed_files=["app.py"],
                status=TaskStatus.READY,
            )
        }
        app.active_run_id = "run-b"
        await app._refresh_state()
        app.action_set_tab("overview")
        await pilot.pause()
        assert app.query_one("#action-bar").display is True
        assert app.query_one("#act-run-t3").display is True
        await pilot.click("#act-run-t3")
        await pilot.pause()
        assert len(launched) == 2
        assert "machina_claim_task" in launched[1][2]
        assert "run-b" in launched[1][2]

        # 6. Stop & Clear button removed from UI; /stop still removes the active ongoing run
        assert not app.query("#act-stop-clear")
        await app._handle_slash_command("/stop")
        await pilot.pause()
        assert "run-b" not in store.runs
        assert "Stopped & cleared Beta fix" in str(app.query_one("#command-log", Static).render())

        # 7. /new opens a clean fresh page (hides tabs & action bar) and Esc clears profile
        await pilot.click("#prompt-box")
        prompt.value = "/new"
        await pilot.press("enter")
        await pilot.pause()
        assert app._new_run_page is True
        assert app.query_one("#tab-bar").display is False
        assert app.query_one("#action-bar").display is False
        assert app._selected_profile == RunProfile.FEATURE
        await pilot.press("escape")
        await pilot.pause()
        assert app._new_run_page is True
        assert app._selected_profile is None


@pytest.mark.asyncio
async def test_tui_photo_attachments_flow(tmp_path: Path) -> None:
    from types import SimpleNamespace

    img1 = tmp_path / "mockup.png"
    img2 = tmp_path / "bug shot.jpg"
    img1.write_bytes(b"png")
    img2.write_bytes(b"jpg")

    store = InMemoryStore()
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt-input", Input)
        bar = app.query_one("#attachments-bar")
        assert bar.display is False

        # Clicking '+' prefills '/attach ' and focuses prompt
        await pilot.click("#prompt-attach")
        await pilot.pause()
        assert prompt.value == "/attach "
        assert prompt.has_focus is True

        # Attach via /attach command (relative path)
        prompt.value = "/attach mockup.png"
        await pilot.press("enter")
        await pilot.pause()
        assert bar.display is True
        assert app._attached_images == [img1.resolve()]
        chip0 = app.query_one("#att-chip-0", Static)
        assert "mockup.png" in str(chip0.render())

        # Invalid /attach shows error without modifying attachments
        prompt.value = "/attach missing.png"
        await pilot.press("enter")
        await pilot.pause()
        assert "Attach failed" in str(app.query_one("#command-log", Static).render())
        assert app._attached_images == [img1.resolve()]

        # Submitting standalone valid image path auto-attaches instead of starting a run
        prompt.value = f'"{img2}"'
        await pilot.press("enter")
        await pilot.pause()
        assert app._attached_images == [img1.resolve(), img2.resolve()]
        assert app._pending_handoff is None
        chip1 = app.query_one("#att-chip-1", Static)
        assert "bug shot.jpg" in str(chip1.render())

        # Duplicate attach does not duplicate chip
        prompt.value = str(img1)
        await pilot.press("enter")
        await pilot.pause()
        assert len(app._attached_images) == 2

        # Clicking chip removes that attachment
        await pilot.click("#att-chip-0")
        await pilot.pause()
        assert app._attached_images == [img2.resolve()]
        assert bar.display is True

        # /detach clears remaining attachment and hides bar
        prompt.value = "/detach"
        await pilot.press("enter")
        await pilot.pause()
        assert app._attached_images == []
        assert bar.display is False

        # Re-attach and verify handoff prompt includes Attached images and clears bar
        prompt.value = "/attach mockup.png"
        await pilot.press("enter")
        await pilot.pause()
        assert app._attached_images == [img1.resolve()]

        await pilot.click("#prof-feature")
        await pilot.pause()
        prompt.value = "Match the mockup"
        await pilot.press("enter")
        await pilot.pause()
        assert app._review_active is True
        assert app._attached_images == [img1.resolve()]
        await pilot.click("#act-confirm-review")
        await pilot.pause()
        await pilot.click("#act-confirm-review")
        await pilot.pause()

        assert app.query_one("#handoff-box").display is True
        handoff_text = str(app.query_one("#handoff-prompt", Static).render())
        assert f"Attached images:\n- {img1.resolve()}" in handoff_text
        assert app._attached_images == []
        assert bar.display is False

        # Also verify _start_llm_run passes formatted intent and clears attachments
        seen_intents: list[str] = []

        class _FakePlanner:
            async def generate_plan(
                self, *, repo_path: Path, profile: RunProfile, intent: str
            ) -> SimpleNamespace:
                del repo_path, profile
                seen_intents.append(intent)
                return SimpleNamespace(
                    stories=[
                        Story(
                            id="S1",
                            run_id="",
                            title="UI",
                            story_text="Match mockup",
                            acceptance_criteria=[
                                AcceptanceCriterion(
                                    id="AC-1",
                                    given="a mockup",
                                    when="rendered",
                                    then="matches layout",
                                )
                            ],
                        )
                    ],
                    contract="# Contract",
                    tasks=[
                        TaskRecord(
                            run_id="",
                            id="T1",
                            title="Build UI",
                            allowed_files=["ui.py"],
                        )
                    ],
                    holdouts={},
                )

        app._injected_planner = _FakePlanner()  # type: ignore[assignment]
        prompt.value = "/attach mockup.png"
        await pilot.press("enter")
        await pilot.pause()
        assert app._attached_images == [img1.resolve()]

        await app._start_llm_run(RunProfile.FEATURE, "Implement screen")
        await pilot.pause()
        assert len(seen_intents) == 1
        assert f"Attached images:\n- {img1.resolve()}" in seen_intents[0]
        assert app._attached_images == []
        assert bar.display is False


@pytest.mark.asyncio
async def test_tui_photo_attachments_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from urllib.parse import quote

    bracket_img = tmp_path / "screen [1].png"
    bracket_img.write_bytes(b"png")
    monkeypatch.setenv("HOME", str(tmp_path))

    store = InMemoryStore()
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt-input", Input)
        bar = app.query_one("#attachments-bar")
        cmd_log = app.query_one("#command-log", Static)

        # Clicking '+' with existing draft text preserves the draft and hints /attach <path>
        prompt.value = "Fix button spacing in header"
        await pilot.click("#prompt-attach")
        await pilot.pause()
        assert prompt.value == "Fix button spacing in header"
        assert prompt.has_focus is True
        assert "/attach <path>" in str(cmd_log.render())

        # Filenames with Rich markup brackets render literally in chips and handoff prompt
        prompt.value = str(bracket_img)
        await pilot.press("enter")
        await pilot.pause()
        assert bar.display is True
        assert app._attached_images == [bracket_img.resolve()]
        chip0 = app.query_one("#att-chip-0", Static)
        assert "screen [1].png" in str(chip0.render())

        # /detach accepts normalized selectors (file:// URI, quoted name, tilde, relative)
        prompt.value = f"/detach file://{quote(str(bracket_img))}"
        await pilot.press("enter")
        await pilot.pause()
        assert app._attached_images == []
        assert bar.display is False

        prompt.value = '/attach "screen [1].png"'
        await pilot.press("enter")
        await pilot.pause()
        assert app._attached_images == [bracket_img.resolve()]

        prompt.value = "/detach '~/screen [1].png'"
        await pilot.press("enter")
        await pilot.pause()
        assert app._attached_images == []

        prompt.value = "/attach screen [1].png"
        await pilot.press("enter")
        await pilot.pause()
        assert app._attached_images == [bracket_img.resolve()]

        await pilot.click("#prof-feature")
        await pilot.pause()
        prompt.value = "Match screenshot"
        await pilot.press("enter")
        await pilot.pause()
        await pilot.click("#act-confirm-review")
        await pilot.pause()
        await pilot.click("#act-confirm-review")
        await pilot.pause()
        handoff_text = str(app.query_one("#handoff-prompt", Static).render())
        assert f"Attached images:\n- {bracket_img.resolve()}" in handoff_text
        assert app._attached_images == []
        assert bar.display is False

        # Dismiss handoff and verify missing image-like paths never start a run
        await pilot.click("#ho-cancel")
        await pilot.pause()
        await pilot.click("#prof-bugfix")
        await pilot.pause()
        missing_inputs = [
            str(tmp_path / "missing.png"),
            "./missing.png",
            "~/missing.png",
            f"file://{quote(str(tmp_path / 'missing.png'))}",
            "sub/missing.png",
            f'"{tmp_path / "my missing.png"}"',
        ]
        for raw in missing_inputs:
            prompt.value = raw
            await pilot.press("enter")
            await pilot.pause()
            assert "Attach failed:" in str(cmd_log.render()), raw
            assert app._pending_handoff is None, raw
            assert app.query_one("#handoff-box").display is False, raw
            assert app._attached_images == [], raw

        # Prose mentioning an image filename without explicit standalone path still starts run
        prompt.value = "Fix layout for banner.png"
        await pilot.press("enter")
        await pilot.pause()
        await pilot.click("#act-confirm-review")
        await pilot.pause()
        await pilot.click("#act-confirm-review")
        await pilot.pause()
        assert app._pending_handoff is not None
        assert "Fix layout for banner.png" in app._pending_handoff[2]

        await pilot.click("#ho-cancel")
        await pilot.pause()
        await pilot.click("#prof-bugfix")
        await pilot.pause()
        prompt.value = "Fix bug in src/logo.png"
        await pilot.press("enter")
        await pilot.pause()
        await pilot.click("#act-confirm-review")
        await pilot.pause()
        await pilot.click("#act-confirm-review")
        await pilot.pause()
        assert app._pending_handoff is not None
        assert "Fix bug in src/logo.png" in app._pending_handoff[2]


def test_summarize_event_payload_branch_and_duration() -> None:
    assert (
        MachinaTUI._summarize_event_payload({"branch": "feat/add-oauth2-device-login"})
        == "feat/add-oauth2-device-login"
    )
    assert MachinaTUI._summarize_event_payload({"branch": "fix/login"}) == "fix/login"
    assert MachinaTUI._summarize_event_payload({"duration_ms": 1420}) == "1.4s"
    assert MachinaTUI._summarize_event_payload({"duration_ms": 420}) == "420ms"
    assert (
        MachinaTUI._summarize_event_payload({"duration_ms": 1420.9, "step": "lint"})
        == "1.4s · step=lint"
    )


def test_build_events_tab_newest_first_and_local_timezone() -> None:
    from datetime import UTC, datetime

    from rich.console import Console

    from machina.models import EventRecord

    earlier = datetime(2026, 6, 15, 10, 0, 0, tzinfo=UTC)
    later = datetime(2026, 6, 15, 12, 30, 45, tzinfo=UTC)

    run = RunRecord(
        id="run-ev-1",
        title="Events ordering",
        repo_path="/tmp/demo",
        profile=RunProfile.FEATURE,
        base_commit="1234567890abcdef",
        integration_branch="machina/run-ev-1/integration",
        status=RunStatus.RUNNING,
    )
    app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    app.active_events = [
        EventRecord(
            run_id="run-ev-1",
            task_id="T1",
            event_type="task_started",
            payload={"branch": "feat/add-oauth2-device-login"},
            created_at=earlier,
        ),
        EventRecord(
            run_id="run-ev-1",
            task_id="T1",
            event_type="task_finished",
            payload={"duration_ms": 1420},
            created_at=later,
        ),
    ]

    console = Console(width=120, record=True)
    console.print(app._build_events_tab(run))
    output = console.export_text()

    expected_later = later.astimezone().strftime("%H:%M:%S")
    expected_earlier = earlier.astimezone().strftime("%H:%M:%S")
    assert expected_later in output
    assert expected_earlier in output
    assert output.index(expected_later) < output.index(expected_earlier)
    assert "feat/add-oauth2-device-login" in output
    assert "1.4s" in output
    assert "duration_ms=1420" not in output


def test_build_events_tab_missing_timestamps_reversed_order() -> None:
    from types import SimpleNamespace

    from rich.console import Console

    run = RunRecord(
        id="run-ev-2",
        title="Events missing ts",
        repo_path="/tmp/demo",
        profile=RunProfile.FEATURE,
        base_commit="1234567890abcdef",
        integration_branch="machina/run-ev-2/integration",
        status=RunStatus.RUNNING,
    )
    app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    app.active_events = [  # type: ignore[assignment]
        SimpleNamespace(task_id="T1", event_type="first_event", payload={}, created_at=None),
        SimpleNamespace(task_id="T2", event_type="second_event", payload={}, created_at=None),
    ]

    console = Console(width=120, record=True)
    console.print(app._build_events_tab(run))
    output = console.export_text()

    assert "--:--:--" in output
    assert output.index("Second event") < output.index("First event")


def test_resolve_ac_proofs_and_stories_tab() -> None:
    from datetime import UTC, datetime

    from rich.console import Console

    run = RunRecord(
        id="run-ac-1",
        title="AC proof verification",
        repo_path="/tmp/demo",
        profile=RunProfile.FEATURE,
        base_commit="1234567890abcdef",
        integration_branch="machina/run-ac-1/integration",
        status=RunStatus.RUNNING,
    )
    app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    app.active_stories = [
        Story(
            id="S1",
            run_id="run-ac-1",
            title="Verification proofs",
            story_text="As a reviewer, I want real AC verification proof.",
            acceptance_criteria=[
                AcceptanceCriterion(id="AC-1", given="g1", when="w1", then="t1"),
                AcceptanceCriterion(id="AC-10", given="g10", when="w10", then="t10"),
                AcceptanceCriterion(id="AC-2", given="g2", when="w2", then="t2"),
            ],
        )
    ]

    # No gates yet -> all pending
    pending = app._resolve_ac_proofs()
    assert pending == {
        "AC-1": ("pending", "Waiting for verification"),
        "AC-10": ("pending", "Waiting for verification"),
        "AC-2": ("pending", "Waiting for verification"),
    }
    console = Console(width=140, record=True)
    console.print(app._build_stories_tab(run))
    pending_out = console.export_text()
    assert "Proof" in pending_out
    assert "○ AC-1" in pending_out
    assert "✓ AC-1" not in pending_out
    assert "Waiting for" in pending_out and "verification" in pending_out

    # Add older failing gate and newer passing gate for AC-1; AC-10 fails; AC-2 falls back to summary
    old_ts = datetime(2026, 6, 15, 10, 0, 0, tzinfo=UTC)
    new_ts = datetime(2026, 6, 15, 11, 0, 0, tzinfo=UTC)
    app.active_gates = [
        GateRunRecord(
            id="gate-old",
            run_id="run-ac-1",
            task_id="T1",
            gate_type=GateType.DOD,
            passed=False,
            created_at=old_ts,
            checks=[
                CheckResult(
                    name="holdout",
                    command="pytest holdouts",
                    exit_code=1,
                    passed=False,
                    stdout="test_ac-1_old FAILED\n",
                )
            ],
        ),
        GateRunRecord(
            id="gate-new",
            run_id="run-ac-1",
            task_id="T1",
            gate_type=GateType.INTEGRATION,
            passed=False,
            created_at=new_ts,
            checks=[
                CheckResult(
                    name="holdout",
                    command="pytest holdouts",
                    exit_code=1,
                    passed=False,
                    stdout="test_ac-1_happy PASSED\ntest_ac-10_edge FAILED\n",
                )
            ],
        ),
    ]
    resolved = app._resolve_ac_proofs()
    assert resolved["AC-1"] == ("passed", "Verified — test_ac-1_happy PASSED")
    assert resolved["AC-10"] == ("failed", "Failed — test_ac-10_edge FAILED")
    assert resolved["AC-2"] == ("failed", "Failed — test_ac-10_edge FAILED")

    console2 = Console(width=140, record=True)
    console2.print(app._build_stories_tab(run))
    out2 = console2.export_text()
    assert "✓ AC-1" in out2
    assert "✗ AC-10" in out2
    assert "✗ AC-2" in out2

    # When latest holdout passes without per-AC lines, fall back to clean summary without banners/exit
    app.active_gates = [
        GateRunRecord(
            id="gate-pass",
            run_id="run-ac-1",
            task_id="T1",
            gate_type=GateType.DOD,
            passed=True,
            checks=[
                CheckResult(
                    name="holdout",
                    command="pytest holdouts",
                    exit_code=0,
                    passed=True,
                    stdout="collecting...\n==== 3 passed in 0.42s ====\n\n",
                )
            ],
        )
    ]
    resolved_pass = app._resolve_ac_proofs()
    assert resolved_pass["AC-1"] == ("passed", "Verified — 3 passed in 0.42s")
    assert "exit 0" not in resolved_pass["AC-1"][1]
    assert "====" not in resolved_pass["AC-1"][1]

    # Empty stdout fallback
    app.active_gates = [
        GateRunRecord(
            id="gate-pass-empty",
            run_id="run-ac-1",
            task_id="T1",
            gate_type=GateType.DOD,
            passed=True,
            checks=[
                CheckResult(name="holdout", command="pytest holdouts", exit_code=0, passed=True)
            ],
        )
    ]
    assert app._resolve_ac_proofs()["AC-1"] == ("passed", "Verified by acceptance check")

    # Stories tab strips markdown backticks from story text and AC fields
    app.active_stories = [
        Story(
            id="S2",
            run_id="run-ac-1",
            title="Clean `report` text",
            story_text="As a user, I want `clean` summaries.",
            acceptance_criteria=[
                AcceptanceCriterion(
                    id="AC-3",
                    given="a `passed` check",
                    when="viewed in `Stories`",
                    then="shows no `backticks`",
                )
            ],
        )
    ]
    console3 = Console(width=140, record=True)
    console3.print(app._build_stories_tab(run))
    out3 = console3.export_text()
    assert "`" not in out3
    assert "clean summaries" in out3
    assert "a passed check" in out3


def test_check_statement_format_command_and_gates_proof() -> None:
    from rich.console import Console

    assert (
        MachinaTUI._check_statement("parallel_file_overlap", "")
        == "Parallel tasks have no overlapping allowed_files"
    )
    assert (
        MachinaTUI._check_statement("bugfix_red_first", "")
        == "Holdout tests reproduce the bug before the fix is applied"
    )

    assert (
        MachinaTUI._format_check_command(r"ls D:\Machina\.machina\runs\run-123\holdouts")
        == "ls .machina/runs/<id>/holdouts"
    )
    assert (
        MachinaTUI._format_check_command("ls /repo/.machina/runs/run-123/holdouts")
        == "ls .machina/runs/<id>/holdouts"
    )

    empty_chk = CheckResult(name="test", command="pytest", exit_code=0, passed=True)
    assert MachinaTUI._summarize_check_proof(empty_chk) == ""

    long_line = "x" * 120
    long_chk = CheckResult(
        name="test",
        command="pytest",
        exit_code=1,
        passed=False,
        stdout=f"header\n{long_line}\n=====\n",
    )
    proof_long = MachinaTUI._summarize_check_proof(long_chk)
    assert proof_long.endswith("(exit 1)")
    assert "…" in proof_long
    assert len(proof_long.removesuffix(" (exit 1)")) <= 90

    run = RunRecord(
        id="run-gate-1",
        title="Gates proof",
        repo_path="/tmp/demo",
        profile=RunProfile.FEATURE,
        base_commit="1234567890abcdef",
        integration_branch="machina/run-gate-1/integration",
        status=RunStatus.RUNNING,
    )
    app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    app.active_gates = [
        GateRunRecord(
            id="g-dor",
            run_id="run-gate-1",
            gate_type=GateType.DOR,
            passed=True,
            checks=[
                CheckResult(
                    name="holdouts_present",
                    command=r"ls D:\Machina\.machina\runs\run-123\holdouts",
                    exit_code=0,
                    passed=True,
                    stdout="test_ac1.py\n",
                )
            ],
        ),
        GateRunRecord(
            id="g-dod",
            run_id="run-gate-1",
            task_id="T1",
            gate_type=GateType.DOD,
            passed=False,
            checks=[
                CheckResult(
                    name="test",
                    command="pytest",
                    exit_code=1,
                    passed=False,
                    stdout="1 failed, 2 passed in 0.30s\n",
                )
            ],
        ),
    ]
    console = Console(width=140, record=True)
    console.print(app._build_gates_tab(run))
    out = console.export_text()
    assert "$ ls" not in out
    assert "(exit 0)" not in out
    assert "Target" not in out
    assert "Checks & Criteria" not in out
    assert "Baseline" not in out
    assert "0ms" not in out
    assert "holdouts_present" not in out
    assert "Acceptance criteria have verification checks ready" in out
    assert "Acceptance checks are ready" in out
    assert "Sign-off: Approved & ready to start" in out
    assert "Existing behavior is unbroken" in out
    assert "1 failed, 2 passed in 0.30s" in out
    assert "Sign-off: Not ready — resolve items above" in out


def test_gates_tab_checklist_documents_states() -> None:
    from rich.console import Console, Group

    def _render(app: MachinaTUI, run: RunRecord) -> str:
        c = Console(width=120, record=True)
        renderable = app._build_gates_tab(run)
        assert isinstance(renderable, Group)
        c.print(renderable)
        return c.export_text()

    base_run = RunRecord(
        id="run-chk-1",
        title="Checklist states",
        repo_path="/tmp/demo",
        profile=RunProfile.FEATURE,
        base_commit="1234567890abcdef",
        integration_branch="machina/run-chk-1/integration",
        status=RunStatus.RUNNING,
    )

    # Empty state: all three checklists render upfront with planned items
    empty_app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    empty_out = _render(empty_app, base_run)
    assert "Definition of Ready" in empty_out
    assert "Before work starts, we confirm that:" in empty_out
    assert "Work is broken into clear, ordered tasks with no conflicts" in empty_out
    assert "Parallel tasks cover separate areas (no collisions)" in empty_out
    assert "Acceptance criteria have verification checks ready" in empty_out
    assert "The app is healthy before changes begin" in empty_out
    assert "Waiting to run readiness checks…" not in empty_out
    assert "Definition of Done" in empty_out
    assert "Before delivering, we confirm that:" in empty_out
    assert "Quality & style standards are met" in empty_out
    assert "Existing behavior is unbroken" in empty_out
    assert "Every acceptance criterion is verified" in empty_out
    assert "Sign-off: Waiting for verification" in empty_out
    assert "Waiting for task verification…" not in empty_out
    assert "Integration" in empty_out
    assert "Before opening the pull request, we confirm that:" in empty_out
    assert "Changes merge cleanly into the integration branch" in empty_out
    assert "Quality & style standards hold after integration" in empty_out
    assert "Sign-off: Waiting for integration…" in empty_out

    # DoR passed + AWAITING_APPROVAL
    approval_run = base_run.model_copy(update={"status": RunStatus.AWAITING_APPROVAL})
    approval_app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    approval_app.active_gates = [
        GateRunRecord(
            id="g-dor-1",
            run_id="run-chk-1",
            gate_type=GateType.DOR,
            passed=True,
            checks=[
                CheckResult(name="dag_validation", command="validate_dag", exit_code=0, passed=True),
                CheckResult(name="parallel_file_overlap", command="", exit_code=0, passed=True),
                CheckResult(name="holdouts_present", command="", exit_code=0, passed=True),
                CheckResult(name="baseline_test", command="pytest", exit_code=0, passed=True),
                CheckResult(name="bugfix_red_first", command="", exit_code=0, passed=True),
            ],
        )
    ]
    approval_out = _render(approval_app, approval_run)
    for forbidden in (
        "dag_validation",
        "holdouts_present",
        "parallel_file_overlap",
        "bugfix_red_first",
        "baseline_test",
        "Baseline",
        "0ms",
    ):
        assert forbidden not in approval_out
    assert "Work is broken into clear, ordered tasks with no conflicts" in approval_out
    assert "Parallel tasks cover separate areas (no collisions)" in approval_out
    assert "Acceptance criteria have verification checks ready" in approval_out
    assert "The app is healthy before changes begin" in approval_out
    assert "The issue is confirmed to reproduce before fixing" in approval_out
    assert "Sign-off: Waiting for approval" in approval_out

    # DoR failed + DoD grouped by task with task title and passed sign-off
    dod_app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    dod_app.active_tasks = [
        TaskRecord(
            id="T1",
            run_id="run-chk-1",
            title="Implement login flow",
            description="desc",
            status=TaskStatus.MERGED,
        )
    ]
    dod_app.active_gates = [
        GateRunRecord(
            id="g-dor-fail",
            run_id="run-chk-1",
            gate_type=GateType.DOR,
            passed=False,
            checks=[
                CheckResult(name="baseline_test", command="pytest", exit_code=1, passed=False, stdout="1 failed"),
            ],
        ),
        GateRunRecord(
            id="g-dod-1",
            run_id="run-chk-1",
            task_id="T1",
            gate_type=GateType.DOD,
            passed=True,
            checks=[
                CheckResult(name="lint", command="ruff check", exit_code=0, passed=True),
                CheckResult(name="test", command="pytest", exit_code=0, passed=True, stdout="5 passed in 0.2s"),
                CheckResult(name="holdout", command="pytest", exit_code=0, passed=True, stdout="3 passed in 0.1s"),
                CheckResult(name="typecheck", command="mypy", exit_code=0, passed=True),
                CheckResult(name="build", command="build", exit_code=0, passed=True),
            ],
        ),
        GateRunRecord(
            id="g-dod-2",
            run_id="run-chk-1",
            task_id="T2",
            gate_type=GateType.DOD,
            passed=False,
            checks=[
                CheckResult(name="test", command="pytest", exit_code=1, passed=False, stdout="2 failed"),
            ],
        ),
    ]
    dod_out = _render(dod_app, base_run)
    assert "Sign-off: Blocked — resolve items above before starting" in dod_out
    assert "T1 — Implement login flow" in dod_out
    assert "Quality & style standards are met" in dod_out
    assert "Existing behavior is unbroken" in dod_out
    assert "Every acceptance criterion is verified" in dod_out
    assert "Static checks are clean" in dod_out
    assert "The project builds cleanly" in dod_out
    assert "Sign-off: Complete & delivered" in dod_out
    assert "T2" in dod_out
    assert "Sign-off: Not ready — resolve items above" in dod_out


def test_humanize_helpers_and_event_payload_agile() -> None:
    assert MachinaTUI._humanize_text("==== `hello`   world ====") == "hello world"

    assert (
        MachinaTUI._humanize_check_result(
            CheckResult(name="dag_validation", command="", exit_code=0, passed=True)
        )
        == "Task plan is ordered cleanly with no conflicts"
    )
    assert (
        MachinaTUI._humanize_check_result(
            CheckResult(name="parallel_file_overlap", command="", exit_code=0, passed=True)
        )
        == "Parallel tasks work on separate areas without overlap"
    )
    assert (
        MachinaTUI._humanize_check_result(
            CheckResult(name="holdouts_present", command="", exit_code=0, passed=True)
        )
        == "Acceptance checks are ready"
    )
    assert (
        MachinaTUI._humanize_check_result(
            CheckResult(name="bugfix_red_first", command="", exit_code=0, passed=True)
        )
        == "Confirmed the issue reproduces before applying the fix"
    )
    assert (
        MachinaTUI._humanize_check_result(
            CheckResult(name="lint", command="ruff check", exit_code=0, passed=True)
        )
        == "Code quality checks passed"
    )

    pytest_pass = CheckResult(
        name="test",
        command="pytest",
        exit_code=0,
        passed=True,
        stdout="==== 50 passed, 1 deselected in 23.62s ====\n",
    )
    assert MachinaTUI._humanize_check_result(pytest_pass) == "50 passed, 1 deselected in 23.62s"

    pytest_fail = CheckResult(
        name="test",
        command="pytest",
        exit_code=1,
        passed=False,
        stdout="==== 1 failed, 3 passed in 1.12s ====\n",
    )
    assert MachinaTUI._humanize_check_result(pytest_fail) == "1 failed, 3 passed in 1.12s"

    # Event payload summarization
    assert (
        MachinaTUI._summarize_event_payload({"demos": [{"notes": "Walked through `login` flow"}]})
        == "Walked through login flow"
    )
    assert (
        MachinaTUI._summarize_event_payload({"demos": [{"path": "demo.mp4"}]})
        == "Walkthrough video recorded"
    )
    assert MachinaTUI._summarize_event_payload({"demos": []}) == "No walkthrough video recorded"
    assert (
        MachinaTUI._summarize_event_payload({"gate_id": "gate-8efb4f6559"})
        == "Verification check recorded"
    )
    assert (
        MachinaTUI._summarize_event_payload({"merged_sha": "abcdef123456"})
        == "Merged commit abcdef1"
    )
    assert (
        MachinaTUI._summarize_event_payload({"merged_sha": ""})
        == "Merged into integration branch"
    )
    generic = MachinaTUI._summarize_event_payload(
        {"meta": {"a": 1}, "items": [1, 2], "status": "`ok`"}
    )
    assert "{" not in generic and "[" not in generic and "}" not in generic
    assert generic == "status=ok"


def test_build_report_tab_agile_group() -> None:
    from rich.console import Console, Group

    run = RunRecord(
        id="run-rep-1",
        title="Deliver `clean` report",
        repo_path="/tmp/demo",
        profile=RunProfile.FEATURE,
        base_commit="1234567890abcdef",
        integration_branch="machina/run-rep-1/integration",
        status=RunStatus.COMPLETED,
    )
    app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    app.active_stories = [
        Story(
            id="S1",
            run_id="run-rep-1",
            title="Plain `Agile` view",
            story_text="Show human-readable report.",
            acceptance_criteria=[
                AcceptanceCriterion(id="AC-1", given="g", when="w", then="t")
            ],
        )
    ]
    app.active_tasks = [
        TaskRecord(
            run_id="run-rep-1",
            id="T1",
            title="Convert `tabs`",
            allowed_files=["src/machina/tui.py"],
            status=TaskStatus.MERGED,
            claimed_by="t3-mcp",
        )
    ]
    app.active_gates = [
        GateRunRecord(
            id="g-1",
            run_id="run-rep-1",
            task_id="T1",
            gate_type=GateType.DOD,
            passed=True,
            checks=[
                CheckResult(
                    name="holdout",
                    command="pytest",
                    exit_code=0,
                    passed=True,
                    stdout="==== 4 passed, 1 warning in 2.23s ====\n",
                )
            ],
        )
    ]
    renderable = app._build_report_tab(run)
    assert isinstance(renderable, Group)

    console = Console(width=120, record=True)
    console.print(renderable)
    out = console.export_text()
    assert "Deliver clean report" in out
    assert "Delivery Summary" in out
    assert "User Stories" in out
    assert "Tasks Delivered" in out
    assert "Quality Checks" in out
    assert "4 passed, 1 warning in 2.23s" in out
    assert "`" not in out
    assert "====" not in out
    assert "(exit 0)" not in out


def test_pipeline_stages_and_stories_verifying_and_merging() -> None:
    from rich.console import Console

    run = RunRecord(
        id="run-live-1",
        title="Live stage updates",
        repo_path="/tmp/demo",
        profile=RunProfile.FEATURE,
        base_commit="1234567890abcdef",
        integration_branch="machina/run-live-1/integration",
        status=RunStatus.RUNNING,
    )
    app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    app.active_stories = [
        Story(
            id="S1",
            run_id="run-live-1",
            title="Live verification status",
            story_text="Show verifying and merging stages live.",
            acceptance_criteria=[
                AcceptanceCriterion(id="AC-1", given="g1", when="w1", then="t1"),
            ],
        )
    ]

    # Verifying state: IN_PROGRESS task with "checking quality" or "verifying"
    app.active_tasks = [
        TaskRecord(
            run_id="run-live-1",
            id="T1",
            title="Verify task",
            allowed_files=["src/machina/tui.py"],
            status=TaskStatus.IN_PROGRESS,
            status_message="Checking quality & acceptance tests…",
        )
    ]
    assert app._is_verifying_now() is True
    assert app._is_merging_now(run) is False
    _, stages = app._pipeline_stages(run)
    stage_map = dict(stages)
    assert stage_map["SPRINT"] == "done"
    assert stage_map["DoD"] == "active"
    assert stage_map["MERGE"] == "pending"

    assert app._resolve_ac_proofs() == {"AC-1": ("verifying", "Checking acceptance criteria…")}
    console = Console(width=140, record=True)
    console.print(app._build_stories_tab(run))
    out = console.export_text()
    assert "✦ AC-1" in out
    assert "Checking acceptance" in out
    assert "criteria…" in out

    # Merging state via RunStatus.INTEGRATING
    app.active_tasks = [
        TaskRecord(
            run_id="run-live-1",
            id="T1",
            title="Merge task",
            allowed_files=["src/machina/tui.py"],
            status=TaskStatus.VERIFIED,
            status_message="Verified — ready to merge",
        )
    ]
    integrating_run = run.model_copy(update={"status": RunStatus.INTEGRATING})
    assert app._is_verifying_now() is False
    assert app._is_merging_now(integrating_run) is True
    _, stages = app._pipeline_stages(integrating_run)
    stage_map = dict(stages)
    assert stage_map["SPRINT"] == "done"
    assert stage_map["DoD"] == "done"
    assert stage_map["MERGE"] == "active"

    # Merging state via task status_message containing "merging"
    app.active_tasks = [
        TaskRecord(
            run_id="run-live-1",
            id="T1",
            title="Merge task",
            allowed_files=["src/machina/tui.py"],
            status=TaskStatus.VERIFIED,
            status_message="Merging into integration branch…",
        )
    ]
    assert app._is_merging_now(run) is True
    _, stages = app._pipeline_stages(run)
    stage_map = dict(stages)
    assert stage_map["SPRINT"] == "done"
    assert stage_map["DoD"] == "done"
    assert stage_map["MERGE"] == "active"

    # All merged -> MERGE is done even if run status is still INTEGRATING
    app.active_tasks = [
        TaskRecord(
            run_id="run-live-1",
            id="T1",
            title="Merged task",
            allowed_files=["src/machina/tui.py"],
            status=TaskStatus.MERGED,
            status_message="Completed & merged",
        )
    ]
    _, stages = app._pipeline_stages(integrating_run)
    stage_map = dict(stages)
    assert stage_map["MERGE"] == "done"


def test_sidebar_profile_style() -> None:
    assert MachinaTUI._sidebar_profile_style(RunProfile.FEATURE) == "#a78bfa"
    assert MachinaTUI._sidebar_profile_style(RunProfile.BUGFIX) == "#fbbf24"
    assert MachinaTUI._sidebar_profile_style(RunProfile.OPTIMIZE) == "#2dd4bf"


def test_expected_checks_and_upfront_live_gates_and_acs() -> None:
    from rich.console import Console

    def _render_gates(app: MachinaTUI, run: RunRecord) -> str:
        c = Console(width=120, record=True)
        c.print(app._build_gates_tab(run))
        return c.export_text()

    assert MachinaTUI._expected_dor_checks(RunProfile.FEATURE) == [
        "dag_validation",
        "parallel_file_overlap",
        "holdouts_present",
        "baseline_test",
    ]
    assert MachinaTUI._expected_dor_checks(RunProfile.OPTIMIZE) == [
        "dag_validation",
        "parallel_file_overlap",
        "holdouts_present",
        "baseline_test",
    ]
    assert MachinaTUI._expected_dor_checks(RunProfile.BUGFIX) == [
        "dag_validation",
        "parallel_file_overlap",
        "holdouts_present",
        "baseline_test",
        "bugfix_red_first",
    ]
    assert MachinaTUI._expected_dod_checks() == ["lint", "test", "holdout"]

    # BUGFIX DoR pending shows real event-driven check states (no fake shimmer cycling)
    bugfix_run = RunRecord(
        id="run-upfront-1",
        title="Upfront bugfix checklist",
        repo_path="/tmp/demo",
        profile=RunProfile.BUGFIX,
        base_commit="1234567890abcdef",
        integration_branch="machina/run-upfront-1/integration",
        status=RunStatus.DOR_PENDING,
    )
    app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    app._shimmer_frame = 24
    out_dor_idle = _render_gates(app, bugfix_run)
    assert "The issue is confirmed to reproduce before fixing" in out_dor_idle
    assert "○ Work is broken into clear, ordered tasks with no conflicts" in out_dor_idle
    assert "○ Parallel tasks cover separate areas (no collisions)" in out_dor_idle
    assert "✦ " not in out_dor_idle
    assert "✓ " not in out_dor_idle

    # Events can arrive newest-first with monotonic ids
    app.active_events = [
        EventRecord(
            id=5,
            run_id="run-upfront-1",
            event_type="gate_check_started",
            payload={"gate_type": "dor", "check": "bugfix_red_first"},
        ),
        EventRecord(
            id=4,
            run_id="run-upfront-1",
            event_type="gate_check_finished",
            payload={"gate_type": "dor", "check": "baseline_test", "passed": False},
        ),
        EventRecord(
            id=3,
            run_id="run-upfront-1",
            event_type="gate_check_started",
            payload={"gate_type": "dor", "check": "baseline_test"},
        ),
        EventRecord(
            id=2,
            run_id="run-upfront-1",
            event_type="gate_check_finished",
            payload={"gate_type": "dor", "check": "dag_validation", "passed": True},
        ),
        EventRecord(
            id=1,
            run_id="run-upfront-1",
            event_type="gate_check_started",
            payload={"gate_type": "dor", "check": "dag_validation"},
        ),
    ]
    out_dor_live = _render_gates(app, bugfix_run)
    assert "✓ Work is broken into clear, ordered tasks with no conflicts" in out_dor_live
    assert "✗ The app is healthy before changes begin" in out_dor_live
    assert "✦ The issue is confirmed to reproduce before fixing" in out_dor_live
    assert "Checking now…" in out_dor_live

    # Events can also arrive oldest-first (chronological)
    app.active_events = list(reversed(app.active_events))
    assert app._live_check_states(GateType.DOR) == {
        "dag_validation": ("done", True),
        "baseline_test": ("done", False),
        "bugfix_red_first": ("running", None),
    }

    # DoD mixed: T1 has real gate, T2 shows real live check events without fake cycling
    app.active_tasks = [
        TaskRecord(
            id="T1",
            run_id="run-upfront-1",
            title="Done task",
            status=TaskStatus.VERIFIED,
        ),
        TaskRecord(
            id="T2",
            run_id="run-upfront-1",
            title="Verifying task",
            status=TaskStatus.IN_PROGRESS,
            status_message="Verifying quality checks…",
        ),
    ]
    app.active_gates = [
        GateRunRecord(
            id="g-dod-t1",
            run_id="run-upfront-1",
            task_id="T1",
            gate_type=GateType.DOD,
            passed=True,
            checks=[
                CheckResult(name="lint", command="ruff", exit_code=0, passed=True),
                CheckResult(name="test", command="pytest", exit_code=0, passed=True),
            ],
        )
    ]
    app.active_events = [
        EventRecord(
            id=12,
            run_id="run-upfront-1",
            task_id="T2",
            event_type="gate_check_started",
            payload={"gate_type": "dod", "check": "test"},
        ),
        EventRecord(
            id=11,
            run_id="run-upfront-1",
            task_id="T2",
            event_type="gate_check_finished",
            payload={"gate_type": "dod", "check": "lint", "passed": True},
        ),
        EventRecord(
            id=10,
            run_id="run-upfront-1",
            task_id="T2",
            event_type="gate_check_started",
            payload={"gate_type": "dod", "check": "lint"},
        ),
    ]
    app._shimmer_frame = 0
    running_run = bugfix_run.model_copy(update={"status": RunStatus.RUNNING})
    out_dod = _render_gates(app, running_run)
    assert "T1 — Done task" in out_dod
    assert "Sign-off: Complete & delivered" in out_dod
    assert "T2 — Verifying task" in out_dod
    assert "✓ Quality & style standards are met" in out_dod
    assert "✦ Existing behavior is unbroken" in out_dod
    assert "Checking now…" in out_dod
    assert "○ Every acceptance criterion is verified" in out_dod

    # Integration states: merging (no fake shimmer cycling), completed, passed gate, failed gate
    app.active_gates = []
    app.active_events = []
    app.active_tasks = [
        TaskRecord(
            id="T1",
            run_id="run-upfront-1",
            title="Merge task",
            status=TaskStatus.VERIFIED,
            status_message="Merging into integration branch…",
        )
    ]
    app._shimmer_frame = 6
    out_merge = _render_gates(app, running_run)
    assert "○ Changes merge cleanly into the integration branch" in out_merge
    assert "○ Quality & style standards hold after integration" in out_merge
    assert "✦ " not in out_merge
    assert "Sign-off: Merging & verifying…" in out_merge

    app.active_events = [
        EventRecord(
            run_id="run-upfront-1",
            event_type="gate_check_started",
            payload={"gate_type": "integration", "check": "test"},
        ),
        EventRecord(
            run_id="run-upfront-1",
            event_type="gate_check_finished",
            payload={"gate_type": "integration", "check": "merge", "passed": True},
        ),
    ]
    out_merge_live = _render_gates(app, running_run)
    assert "✓ Changes merge cleanly into the integration branch" in out_merge_live
    assert "✦ Quality & style standards hold after integration" in out_merge_live
    app.active_events = []

    completed_run = running_run.model_copy(update={"status": RunStatus.COMPLETED})
    app.active_tasks = [
        TaskRecord(
            id="T1",
            run_id="run-upfront-1",
            title="Merged task",
            status=TaskStatus.MERGED,
        )
    ]
    out_done = _render_gates(app, completed_run)
    assert "✓ Changes merge cleanly into the integration branch" in out_done
    assert "✓ Quality & style standards hold after integration" in out_done
    assert "Sign-off: Complete & integrated" in out_done

    app.active_gates = [
        GateRunRecord(
            id="g-int-pass",
            run_id="run-upfront-1",
            gate_type=GateType.INTEGRATION,
            passed=True,
            checks=[CheckResult(name="test", command="pytest", exit_code=0, passed=True)],
        )
    ]
    assert "Sign-off: Integrated cleanly" in _render_gates(app, running_run)

    app.active_gates = [
        GateRunRecord(
            id="g-int-fail",
            run_id="run-upfront-1",
            gate_type=GateType.INTEGRATION,
            passed=False,
            checks=[CheckResult(name="test", command="pytest", exit_code=1, passed=False)],
        )
    ]
    assert "Sign-off: Integration failed" in _render_gates(app, running_run)

    # Real event-driven AC verification status without fake shimmer cycling
    ac_app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    ac_app.active_stories = [
        Story(
            id="S1",
            run_id="run-upfront-1",
            title="First story",
            story_text="Story 1",
            acceptance_criteria=[
                AcceptanceCriterion(id="AC-1", given="g1", when="w1", then="t1"),
                AcceptanceCriterion(id="AC-2", given="g2", when="w2", then="t2"),
            ],
        ),
        Story(
            id="S2",
            run_id="run-upfront-1",
            title="Second story",
            story_text="Story 2",
            acceptance_criteria=[
                AcceptanceCriterion(id="AC-3", given="g3", when="w3", then="t3"),
            ],
        ),
    ]
    ac_app.active_tasks = [
        TaskRecord(
            id="T1",
            run_id="run-upfront-1",
            title="Verify",
            status=TaskStatus.IN_PROGRESS,
            status_message="Checking quality & acceptance tests…",
        )
    ]
    # When gate_check_started exists for lint (not holdout), do NOT fall back to fake verifying
    ac_app.active_events = [
        EventRecord(
            run_id="run-upfront-1",
            task_id="T1",
            event_type="gate_check_started",
            payload={"gate_type": "dod", "check": "lint"},
        ),
    ]
    assert ac_app._resolve_ac_proofs() == {
        "AC-1": ("pending", "Waiting for verification"),
        "AC-2": ("pending", "Waiting for verification"),
        "AC-3": ("pending", "Waiting for verification"),
    }
    # When holdout check is actively running, all pending ACs show verifying (no cycling)
    ac_app.active_events = [
        EventRecord(
            run_id="run-upfront-1",
            task_id="T1",
            event_type="gate_check_started",
            payload={"gate_type": "dod", "check": "holdout"},
        ),
    ]
    ac_app._shimmer_frame = 0
    assert ac_app._resolve_ac_proofs() == {
        "AC-1": ("verifying", "Checking acceptance criteria…"),
        "AC-2": ("verifying", "Checking acceptance criteria…"),
        "AC-3": ("verifying", "Checking acceptance criteria…"),
    }
    ac_app._shimmer_frame = 12
    assert ac_app._resolve_ac_proofs() == {
        "AC-1": ("verifying", "Checking acceptance criteria…"),
        "AC-2": ("verifying", "Checking acceptance criteria…"),
        "AC-3": ("verifying", "Checking acceptance criteria…"),
    }
    assert all(status != "passed" for status, _ in ac_app._resolve_ac_proofs().values())


async def test_sidebar_styling_glyphs_and_tick_shimmer() -> None:
    from rich.text import Text

    def _mk_run(rid: str, title: str, profile: RunProfile, status: RunStatus) -> RunRecord:
        return RunRecord(
            id=rid,
            title=title,
            repo_path="/tmp/demo",
            profile=profile,
            base_commit="1234567890abcdef",
            integration_branch=f"machina/{rid}/integration",
            status=status,
        )

    runs = [
        _mk_run("r-run", "Active run", RunProfile.FEATURE, RunStatus.RUNNING),
        _mk_run("r-int", "Merging run", RunProfile.BUGFIX, RunStatus.INTEGRATING),
        _mk_run("r-dor", "DoR run", RunProfile.OPTIMIZE, RunStatus.DOR_PENDING),
        _mk_run("r-app", "Approve run", RunProfile.FEATURE, RunStatus.AWAITING_APPROVAL),
        _mk_run("r-ok", "Done run", RunProfile.BUGFIX, RunStatus.COMPLETED),
        _mk_run("r-fail", "Fail run", RunProfile.OPTIMIZE, RunStatus.FAILED),
        _mk_run("r-abt", "Abort run", RunProfile.FEATURE, RunStatus.ABORTED),
    ]

    store = InMemoryStore()
    for r in runs:
        store.runs[r.id] = r
    app = MachinaTUI(store=store)  # type: ignore[arg-type]

    def _span_styles(txt: Text, needle: str) -> list[str]:
        styles: list[str] = []
        start = 0
        while True:
            idx = txt.plain.find(needle, start)
            if idx == -1:
                break
            end = idx + len(needle)
            for span in txt.spans:
                if span.start <= idx and span.end >= end:
                    styles.append(str(span.style))
            start = idx + 1
        return styles

    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app.pg_online = False
        app.docker_version = "26.0"
        app.runs = runs
        app.active_run_id = "r-ok"
        app.active_tab = "events"
        app._completed_expanded = True
        app._shimmer_frame = 0
        app._update_sidebar()

        sb_widget = app.query_one("#sidebar-content", Static)
        rendered = sb_widget.content
        assert isinstance(rendered, Text)

        # Section headers
        for heading in ("SYSTEM", "ONGOING (4)", "COMPLETED (3)"):
            assert "bold #a78bfa" in _span_styles(rendered, heading)
        assert "tab" in str(app.query_one("#sidebar-keys", Static).render())

        # SYSTEM online/offline
        assert "#f38ba8" in _span_styles(rendered, "offline")
        assert "#a6e3a1" in _span_styles(rendered, "online")
        assert app._sidebar_start_pg_line is not None
        lines = rendered.plain.split("\n")
        assert "Start Postgres" in lines[app._sidebar_start_pg_line]

        # Run glyphs & line tracking
        assert "✦" in rendered.plain
        assert "#c4b5fd" in _span_styles(rendered, "◆")
        assert "#a6e3a1" in _span_styles(rendered, "✓")
        assert "#f38ba8" in _span_styles(rendered, "✗")
        assert [rid for _, _, rid in app._sidebar_run_lines] == [r.id for r in runs]
        for start_line, end_line, rid in app._sidebar_run_lines:
            assert end_line == start_line + 1
            run = next(r for r in runs if r.id == rid)
            assert (run.title or rid) in lines[start_line]

        # Profile colors
        assert "#a78bfa" in _span_styles(rendered, "feature")
        assert "#fbbf24" in _span_styles(rendered, "bugfix")
        assert "#2dd4bf" in _span_styles(rendered, "optimize")

        # Shortcut keys footer lives in #sidebar-keys
        keys_text = str(app.query_one("#sidebar-keys", Static).render())
        for key in ("tab", "^n", "^b", "^l", "^c"):
            assert key in keys_text

        # _tick_shimmer advances frame & updates sidebar even when viewing completed run / other tab
        frame_before = app._shimmer_frame
        app._tick_shimmer()
        assert app._shimmer_frame == frame_before + 1
        rendered_next = sb_widget.content
        assert isinstance(rendered_next, Text)
        assert "✧" in rendered_next.plain

        # No ongoing runs -> _tick_shimmer is a no-op
        app.runs = [_mk_run("r-ok", "Done run", RunProfile.BUGFIX, RunStatus.COMPLETED)]
        app.active_run_id = "r-ok"
        frame_idle = app._shimmer_frame
        app._tick_shimmer()
        assert app._shimmer_frame == frame_idle

        # Completed run sidebar second line shows only profile label (no " · completed")
        app.runs = [
            _mk_run("r-ok", "Done run", RunProfile.BUGFIX, RunStatus.COMPLETED),
            _mk_run("r-fail", "Fail run", RunProfile.OPTIMIZE, RunStatus.FAILED),
            _mk_run("r-abt", "Abort run", RunProfile.FEATURE, RunStatus.ABORTED),
        ]
        app._update_sidebar()
        sb_after = sb_widget.content
        assert isinstance(sb_after, Text)
        sb_lines = sb_after.plain.split("\n")
        for start_line, end_line, rid in app._sidebar_run_lines:
            subline = sb_lines[end_line]
            if rid == "r-ok":
                assert subline == "  bugfix"
                assert " · completed" not in subline
            elif rid == "r-fail":
                assert subline == "  optimize · failed"
                assert "#f38ba8" in _span_styles(sb_after, "failed")
            elif rid == "r-abt":
                assert subline == "  feature · aborted"
                assert "#f38ba8" in _span_styles(sb_after, "aborted")


def test_format_stage_duration_and_overview_tab() -> None:
    from datetime import UTC, datetime, timedelta

    from rich.console import Console

    assert MachinaTUI._format_stage_duration(-5) == "0s"
    assert MachinaTUI._format_stage_duration(0) == "0s"
    assert MachinaTUI._format_stage_duration(46) == "46s"
    assert MachinaTUI._format_stage_duration(60) == "1m 00s"
    assert MachinaTUI._format_stage_duration(223) == "3m 43s"

    now = datetime.now(UTC)
    run = RunRecord(
        id="run-dur-1",
        title="Duration formatting run",
        repo_path="/tmp/demo",
        profile=RunProfile.FEATURE,
        base_commit="1234567890abcdef",
        integration_branch="machina/run-dur-1/integration",
        status=RunStatus.COMPLETED,
        created_at=now,
        updated_at=now,
    )
    app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    app.active_tasks = [
        TaskRecord(
            run_id="run-dur-1",
            id="T1",
            title="Long sprint task",
            allowed_files=["src/machina/tui.py"],
            status=TaskStatus.MERGED,
            started_at=now - timedelta(seconds=223),
            updated_at=now,
        )
    ]
    console = Console(width=120, record=True)
    console.print(app._build_overview_tab(run))
    out = console.export_text()
    assert "3m 43s" in out
    assert "223s" not in out


def test_sort_gates_oldest_first() -> None:
    from datetime import UTC, datetime

    t1 = datetime(2026, 6, 15, 10, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 6, 15, 11, 0, 0, tzinfo=UTC)

    g_none_a = GateRunRecord(id="a", run_id="r", gate_type=GateType.DOD, passed=True, created_at=None)
    g_none_b = GateRunRecord(id="b", run_id="r", gate_type=GateType.DOD, passed=False, created_at=None)
    assert [g.id for g in MachinaTUI._sort_gates_oldest_first([g_none_b, g_none_a])] == ["b", "a"]

    g_old = GateRunRecord(id="old", run_id="r", gate_type=GateType.DOD, passed=False, created_at=t1)
    g_tie_1 = GateRunRecord(id="tie1", run_id="r", gate_type=GateType.DOD, passed=False, created_at=t2)
    g_tie_2 = GateRunRecord(id="tie2", run_id="r", gate_type=GateType.DOD, passed=True, created_at=t2)
    assert [
        g.id for g in MachinaTUI._sort_gates_oldest_first([g_tie_1, g_old, g_tie_2])
    ] == ["old", "tie1", "tie2"]


def test_resolve_ac_proofs_retry_history_and_superseded_failures() -> None:
    from datetime import UTC, datetime

    t1 = datetime(2026, 6, 15, 10, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 6, 15, 11, 0, 0, tzinfo=UTC)

    app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    app.active_stories = [
        Story(
            id="S1",
            run_id="run-retry",
            title="Retry history",
            story_text="As a reviewer, I want accurate AC proofs after retries.",
            acceptance_criteria=[
                AcceptanceCriterion(id="AC-1", given="g1", when="w1", then="t1"),
                AcceptanceCriterion(id="AC-2", given="g2", when="w2", then="t2"),
                AcceptanceCriterion(id="AC-3", given="g3", when="w3", then="t3"),
            ],
        )
    ]

    # DoD attempt 1 failed AC-1 and AC-2; passed AC-3
    # DoD attempt 2 passed AC-1 (per-AC line), passed AC-2 via summary fallback, failed AC-3
    # Passed out of order to verify chronological sorting
    app.active_gates = [
        GateRunRecord(
            id="dod-2",
            run_id="run-retry",
            task_id="T1",
            gate_type=GateType.DOD,
            passed=True,
            created_at=t2,
            checks=[
                CheckResult(
                    name="holdout",
                    command="pytest holdouts",
                    exit_code=0,
                    passed=True,
                    stdout="test_ac-1_happy PASSED\n==== 2 passed in 0.12s ====\n",
                )
            ],
        ),
        GateRunRecord(
            id="dod-1",
            run_id="run-retry",
            task_id="T1",
            gate_type=GateType.DOD,
            passed=False,
            created_at=t1,
            checks=[
                CheckResult(
                    name="holdout",
                    command="pytest holdouts",
                    exit_code=1,
                    passed=False,
                    stdout="test_ac-1_old FAILED\ntest_ac-2_old ERROR\ntest_ac-3_old PASSED\n",
                )
            ],
        ),
    ]

    proofs = app._resolve_ac_proofs()
    assert proofs["AC-1"] == ("passed", "Verified — test_ac-1_happy PASSED (previously failed)")
    assert proofs["AC-2"] == ("passed", "Verified — 2 passed in 0.12s (previously failed)")
    assert proofs["AC-3"] == ("passed", "Verified — 2 passed in 0.12s")

    # Integration retry: attempt 1 failed AC-3, attempt 2 passed AC-3
    app.active_gates = [
        GateRunRecord(
            id="int-1",
            run_id="run-retry",
            gate_type=GateType.INTEGRATION,
            passed=False,
            created_at=t1,
            checks=[
                CheckResult(
                    name="holdout",
                    command="pytest holdouts",
                    exit_code=1,
                    passed=False,
                    stdout="test_ac-3_int FAILED\n",
                )
            ],
        ),
        GateRunRecord(
            id="int-2",
            run_id="run-retry",
            gate_type=GateType.INTEGRATION,
            passed=True,
            created_at=t2,
            checks=[
                CheckResult(
                    name="holdout",
                    command="pytest holdouts",
                    exit_code=0,
                    passed=True,
                    stdout="test_ac-3_int PASSED\n",
                )
            ],
        ),
    ]
    int_proofs = app._resolve_ac_proofs()
    assert int_proofs["AC-3"] == ("passed", "Verified — test_ac-3_int PASSED (previously failed)")


def test_gates_tab_retry_history_labels_order_and_signoff() -> None:
    from datetime import UTC, datetime

    from rich.console import Console, Group
    from rich.padding import Padding
    from rich.text import Text

    t1 = datetime(2026, 6, 15, 10, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 6, 15, 11, 0, 0, tzinfo=UTC)

    run = RunRecord(
        id="run-retry-gates",
        title="Retry gates",
        repo_path="/tmp/demo",
        profile=RunProfile.FEATURE,
        base_commit="1234567890abcdef",
        integration_branch="machina/run-retry-gates/integration",
        status=RunStatus.RUNNING,
    )
    app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    app.active_tasks = [
        TaskRecord(
            id="T1",
            run_id="run-retry-gates",
            title="Retry task",
            description="desc",
            status=TaskStatus.MERGED,
        )
    ]
    app.active_gates = [
        # DoR: attempt 1 failed, attempt 2 passed
        GateRunRecord(
            id="dor-1",
            run_id="run-retry-gates",
            gate_type=GateType.DOR,
            passed=False,
            created_at=t1,
            checks=[
                CheckResult(name="baseline_test", command="pytest", exit_code=1, passed=False, stdout="1 failed"),
            ],
        ),
        GateRunRecord(
            id="dor-2",
            run_id="run-retry-gates",
            gate_type=GateType.DOR,
            passed=True,
            created_at=t2,
            checks=[
                CheckResult(name="baseline_test", command="pytest", exit_code=0, passed=True, stdout="3 passed"),
            ],
        ),
        # DoD T1: provided newest-first to verify chronological attempt numbering (1=old, 2=new)
        GateRunRecord(
            id="dod-2",
            run_id="run-retry-gates",
            task_id="T1",
            gate_type=GateType.DOD,
            passed=True,
            created_at=t2,
            checks=[
                CheckResult(name="test", command="pytest", exit_code=0, passed=True, stdout="5 passed"),
            ],
        ),
        GateRunRecord(
            id="dod-1",
            run_id="run-retry-gates",
            task_id="T1",
            gate_type=GateType.DOD,
            passed=False,
            created_at=t1,
            checks=[
                CheckResult(name="test", command="pytest", exit_code=1, passed=False, stdout="2 failed"),
                CheckResult(name="lint", command="ruff check", exit_code=0, passed=True),
            ],
        ),
        # Integration: attempt 1 failed, attempt 2 passed
        GateRunRecord(
            id="int-1",
            run_id="run-retry-gates",
            gate_type=GateType.INTEGRATION,
            passed=False,
            created_at=t1,
            checks=[
                CheckResult(name="test", command="pytest", exit_code=1, passed=False, stdout="1 failed"),
            ],
        ),
        GateRunRecord(
            id="int-2",
            run_id="run-retry-gates",
            gate_type=GateType.INTEGRATION,
            passed=True,
            created_at=t2,
            checks=[
                CheckResult(name="test", command="pytest", exit_code=0, passed=True, stdout="8 passed"),
            ],
        ),
    ]

    renderable = app._build_gates_tab(run)
    assert isinstance(renderable, Group)

    c = Console(width=120, record=True)
    c.print(renderable)
    out = c.export_text()

    # All three sections show labeled attempts, latest first
    assert out.count("Attempt 2 — Latest") == 3
    assert out.count("Attempt 1 — Previous attempt") == 3
    assert out.index("Attempt 2 — Latest") < out.index("Attempt 1 — Previous attempt")

    # Sign-off strictly reflects latest attempt (all passed)
    assert "Sign-off: Approved & ready to start" in out
    assert "Sign-off: Blocked" not in out
    assert "Sign-off: Complete & delivered" in out
    assert "Sign-off: Not ready" not in out
    assert "Sign-off: Integrated cleanly" in out
    assert "Sign-off: Integration failed" not in out

    # Check colored attempt headers, dividers, and semantic styling on previous attempts
    texts: list[Text] = []
    for item in renderable.renderables:
        inner = item.renderable if isinstance(item, Padding) else item
        if isinstance(inner, Text):
            texts.append(inner)

    latest_headings = [t for t in texts if t.plain == "Attempt 2 — Latest · ✓ Passed"]
    assert len(latest_headings) == 3
    for hdr in latest_headings:
        span_map = {hdr.plain[s.start : s.end]: s.style for s in hdr.spans}
        assert span_map["Attempt 2 — Latest"] == "bold #f4f4f5"
        assert span_map[" · "] == "#52525b"
        assert span_map["✓ Passed"] == "bold #a6e3a1"

    prev_headings = [t for t in texts if t.plain == "Attempt 1 — Previous attempt · ✗ Failed"]
    assert len(prev_headings) == 3
    for hdr in prev_headings:
        span_map = {hdr.plain[s.start : s.end]: s.style for s in hdr.spans}
        assert span_map["Attempt 1 — Previous attempt"] == "bold #a1a1aa"
        assert span_map[" · "] == "#52525b"
        assert span_map["✗ Failed"] == "#f38ba8"

    dividers = [t for t in texts if t.plain == "─" * 56]
    assert len(dividers) == 3
    assert all(d.style == "#27272a" for d in dividers)

    failed_hist_lines = [t for t in texts if "2 failed" in t.plain]
    assert len(failed_hist_lines) == 1
    assert failed_hist_lines[0].style == "#fca5a5"

    failed_glyph_lines = [t for t in texts if t.plain.startswith("✗ ") and "Existing behavior" in t.plain]
    assert any(
        span.style == "#f38ba8" and t.plain[span.start : span.end].startswith("✗")
        for t in failed_glyph_lines
        for span in t.spans
    )

    # Single attempt has no extra attempt sub-heading
    single_app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    single_app.active_gates = [
        GateRunRecord(
            id="dor-only",
            run_id="run-retry-gates",
            gate_type=GateType.DOR,
            passed=True,
            checks=[CheckResult(name="baseline_test", command="pytest", exit_code=0, passed=True)],
        )
    ]
    c2 = Console(width=120, record=True)
    c2.print(single_app._build_gates_tab(run))
    single_out = c2.export_text()
    assert "Attempt 1" not in single_out


def test_tui_gates_strips_ansi_and_divides_attempts() -> None:
    from datetime import UTC, datetime

    from rich.console import Console, Group
    from rich.padding import Padding
    from rich.text import Text

    from machina.sandbox.docker_runner import sanitize_trace

    t1 = datetime(2026, 6, 15, 10, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 6, 15, 11, 0, 0, tzinfo=UTC)

    ansi_stdout = "\x1b[31m\x1b[1mFAILED tests/test_app.py::test_calc\x1b[0m\r\n\x1b]0;pytest\x07\x1b[31m1 failed\x1b[0m\r\n"
    ansi_trace = (
        "\x1b[1;31m=== test (exit 1) ===\x1b[0m\r\n"
        "\x1b[31mFAILED tests/test_app.py::test_calc\x1b[0m\r\n"
        "\x1b[33mAssertionError: expected 2 got 1\x1b[0m\r\n"
    )

    # sanitize_trace also strips ANSI escapes and carriage returns
    sanitized = sanitize_trace(
        [
            CheckResult(
                name="test",
                command="pytest",
                exit_code=1,
                passed=False,
                stdout=ansi_stdout,
            )
        ]
    )
    assert "\x1b" not in sanitized
    assert "\r" not in sanitized
    assert "FAILED tests/test_app.py::test_calc" in sanitized

    # Direct helper checks for ANSI stripping
    assert "\x1b" not in MachinaTUI._humanize_text(ansi_stdout)
    assert "\r" not in MachinaTUI._humanize_text(ansi_stdout)
    proof = MachinaTUI._summarize_check_proof(
        CheckResult(name="test", command="pytest", exit_code=1, passed=False, stdout=ansi_stdout)
    )
    assert "\x1b" not in proof and "\r" not in proof
    assert "1 failed (exit 1)" in proof

    run = RunRecord(
        id="run-ansi-gates",
        title="ANSI gates",
        repo_path="/tmp/demo",
        profile=RunProfile.FEATURE,
        base_commit="1234567890abcdef",
        integration_branch="machina/run-ansi-gates/integration",
        status=RunStatus.RUNNING,
    )
    app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    app.active_tasks = [
        TaskRecord(
            id="T1",
            run_id="run-ansi-gates",
            title="Fix calc",
            description="desc",
            status=TaskStatus.MERGED,
        )
    ]
    app.active_gates = [
        GateRunRecord(
            id="dod-1",
            run_id="run-ansi-gates",
            task_id="T1",
            gate_type=GateType.DOD,
            passed=False,
            created_at=t1,
            checks=[
                CheckResult(
                    name="test",
                    command="pytest",
                    exit_code=1,
                    passed=False,
                    stdout=ansi_stdout,
                ),
            ],
            sanitized_trace=ansi_trace,
            scope_warnings=["extra.py"],
        ),
        GateRunRecord(
            id="dod-2",
            run_id="run-ansi-gates",
            task_id="T1",
            gate_type=GateType.DOD,
            passed=True,
            created_at=t2,
            checks=[
                CheckResult(
                    name="test",
                    command="pytest",
                    exit_code=0,
                    passed=True,
                    stdout="\x1b[32m4 passed\x1b[0m\r\n",
                ),
            ],
        ),
    ]

    renderable = app._build_gates_tab(run)
    assert isinstance(renderable, Group)

    c = Console(width=120, record=True)
    c.print(renderable)
    out = c.export_text()

    assert "\x1b" not in out
    assert "\r" not in out
    assert "4 passed" in out
    assert "FAILED tests/test_app.py::test_calc" in out
    assert "AssertionError: expected 2 got 1" in out
    assert "─" * 56 in out
    assert "Attempt 2 — Latest · ✓ Passed" in out
    assert "Attempt 1 — Previous attempt · ✗ Failed" in out

    # Verify trace & scope warning semantic colors on previous attempt
    texts: list[Text] = []
    for item in renderable.renderables:
        inner = item.renderable if isinstance(item, Padding) else item
        if isinstance(inner, Text):
            texts.append(inner)
    trace_lines = [t for t in texts if t.plain.startswith("╰ ")]
    assert trace_lines and all(t.style == "#fca5a5" for t in trace_lines)
    scope_lines = [t for t in texts if t.plain.startswith("! scope:")]
    assert len(scope_lines) == 1 and scope_lines[0].style == "#fbbf24"


@pytest.mark.asyncio
async def test_tui_planning_review_loop_propose_confirm_and_cancel() -> None:
    from rich.console import Console

    store = InMemoryStore()
    app = MachinaTUI(store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()

        def _board_text() -> str:
            c = Console(width=110, record=True)
            c.print(app.query_one("#live-board", Static).content)
            return c.export_text()

        # Works even when there are no existing runs in the DB
        assert app._active_run() is None
        prompt = app.query_one("#prompt-input", Input)
        await pilot.click("#prof-bugfix")
        await pilot.pause()
        prompt.value = "Fix crash on empty config"
        await pilot.press("enter")
        await pilot.pause()

        assert app._review_active is True
        assert app._review_stage == "dor"
        assert app.query_one("#tab-bar").display is False
        assert app.query_one("#action-bar").display is True
        assert app.query_one("#act-propose-change").display is True
        assert app.query_one("#act-confirm-review").display is True
        assert app.query_one("#act-cancel-review").display is True
        assert app.query_one("#act-approve").display is False
        assert "DoR review:" in str(app.query_one("#action-label", Static).render())

        dor_v1 = _board_text()
        assert "Planning Review · Step 1 of 2" in dor_v1
        assert "Definition of Ready" in dor_v1
        assert "v1" in dor_v1
        assert "Fix crash on empty config" in dor_v1

        # Propose Change focuses prompt, shows instruction, and bumps DoR to v2
        await pilot.click("#act-propose-change")
        await pilot.pause()
        assert app._review_proposing_change is True
        assert "DoR" in prompt.placeholder
        assert "Type your requested change below" in _board_text()

        prompt.value = "add security review before start"
        await pilot.press("enter")
        await pilot.pause()
        assert app._review_proposing_change is False
        assert app._review_dor is not None and app._review_dor.version == 2
        assert "Updated Definition of Ready to v2" in str(
            app.query_one("#command-log", Static).render()
        )
        dor_v2 = _board_text()
        assert "v2" in dor_v2
        assert "Revision history" in dor_v2
        assert "Security review before start" in dor_v2

        # Confirm DoR -> transitions to DoD Step 2 of 2
        await pilot.click("#act-confirm-review")
        await pilot.pause()
        assert app._review_stage == "dod"
        assert app._review_dor.confirmed is True
        assert "DoD review:" in str(app.query_one("#action-label", Static).render())
        dod_v1 = _board_text()
        assert "Planning Review · Step 2 of 2" in dod_v1
        assert "Definition of Done" in dod_v1

        # Confirm DoD -> exits review and shows handoff prompt with confirmed docs
        await pilot.click("#act-confirm-review")
        await pilot.pause()
        assert app._review_active is False
        assert app.query_one("#handoff-box").display is True
        handoff_text = str(app.query_one("#handoff-prompt", Static).render())
        assert "Definition of Ready (v2):" in handoff_text
        assert "Security review before start" in handoff_text
        assert "Definition of Done (v1):" in handoff_text

        # Escape cancels an active planning review cleanly
        await pilot.click("#ho-cancel")
        await pilot.pause()
        await pilot.click("#prof-optimize")
        await pilot.pause()
        prompt.value = "Speed up indexing"
        await pilot.press("enter")
        await pilot.pause()
        assert app._review_active is True
        await pilot.press("escape")
        await pilot.pause()
        assert app._review_active is False
        assert app.query_one("#action-bar").display is False


@pytest.mark.asyncio
async def test_tui_dynamic_t3_mcp_planning_flow(tmp_path: Path) -> None:
    from rich.console import Console

    from machina.mcp_server import machina_get_planning_session, machina_publish_planning_doc

    store = InMemoryStore()
    dispatched: list[tuple[str, str, str]] = []

    async def _fake_t3(repo: str, title: str, msg: str) -> str:
        dispatched.append((repo, title, msg))
        return f"thread-plan-{len(dispatched)}"

    app = MachinaTUI(
        repo_path=tmp_path,
        store=store,  # type: ignore[arg-type]
        t3_launcher=_fake_t3,
    )
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()

        def _board_text() -> str:
            c = Console(width=110, record=True)
            c.print(app.query_one("#live-board", Static).content)
            return c.export_text()

        prompt = app.query_one("#prompt-input", Input)
        await pilot.click("#prof-feature")
        await pilot.pause()
        prompt.value = "Add OAuth2 device login"
        await pilot.press("enter")
        await pilot.pause()

        # 1. Enters T3 Code drafting state and dispatches planning agent prompt
        assert app._review_active is True
        assert app._review_via_agent is True
        assert app._review_status == "drafting"
        assert app._review_draft_id is not None
        assert app._review_t3_thread_id == "thread-plan-1"
        assert len(dispatched) == 1
        assert app._review_draft_id in dispatched[0][2]
        assert "machina_publish_planning_doc" in dispatched[0][2]

        drafting_text = _board_text()
        assert "Drafting tailored DoR & DoD via T3 Code" in drafting_text
        assert app._review_draft_id in drafting_text

        # MCP get_planning_session returns the persisted session
        session_data = await machina_get_planning_session(
            repo_path=str(tmp_path),
            draft_id=app._review_draft_id,
        )
        assert session_data["draft_id"] == app._review_draft_id
        assert session_data["status"] == "drafting"

        # 2. T3 Code publishes tailored DoR v1 and DoD v1 via MCP
        await machina_publish_planning_doc(
            repo_path=str(tmp_path),
            draft_id=app._review_draft_id,
            kind="dor",
            items=["OAuth client ID config documented", "Token refresh contract agreed"],
            user_stories=["As a CLI user, I can log in via OAuth2 device flow"],
            acceptance_criteria=["Given a device code, when authorized, then token is stored"],
            scope=["src/auth/device.py", "tests/test_device_auth.py"],
            risks_and_dependencies=["Requires OAuth provider polling rate-limit handling"],
            change_note="Initial tailored DoR",
        )
        await machina_publish_planning_doc(
            repo_path=str(tmp_path),
            draft_id=app._review_draft_id,
            kind="dod",
            items=["All OAuth2 unit & integration tests pass", "Zero ruff lint errors"],
            acceptance_criteria=["Device polling timeout returns clean error"],
            change_note="Initial tailored DoD",
        )

        # Sync reloads the published documents and renders rich sections
        app._sync_planning_session()
        await pilot.pause()
        assert app._review_status == "ready_for_review"
        assert app._review_dor is not None and app._review_dor.version == 1
        assert app._review_dod is not None and app._review_dod.version == 1

        dor_v1_text = _board_text()
        assert "User Stories" in dor_v1_text
        assert "As a CLI user, I can log in via OAuth2 device flow" in dor_v1_text
        assert "Acceptance Criteria" in dor_v1_text
        assert "Given a device code, when authorized, then token is stored" in dor_v1_text
        assert "Scope" in dor_v1_text
        assert "src/auth/device.py" in dor_v1_text
        assert "Risks & Dependencies" in dor_v1_text
        assert "Requires OAuth provider polling rate-limit handling" in dor_v1_text
        assert "Readiness Checklist" in dor_v1_text
        assert "OAuth client ID config documented" in dor_v1_text

        # 3. Propose Change dispatches revision prompt to T3 Code and shows revising state
        await pilot.click("#act-propose-change")
        await pilot.pause()
        prompt.value = "Add PKCE security check"
        await pilot.press("enter")
        await pilot.pause()

        assert app._review_status == "revising"
        assert len(dispatched) == 2
        assert "Add PKCE security check" in dispatched[1][2]
        assert "Revising Definition of Ready via T3 Code" in _board_text()

        # T3 Code publishes DoR v2 via MCP
        await machina_publish_planning_doc(
            repo_path=str(tmp_path),
            draft_id=app._review_draft_id,
            kind="dor",
            items=[
                "OAuth client ID config documented",
                "Token refresh contract agreed",
                "PKCE security check verified",
            ],
            user_stories=["As a CLI user, I can log in via OAuth2 device flow"],
            acceptance_criteria=["Given a device code, when authorized, then token is stored"],
            scope=["src/auth/device.py", "tests/test_device_auth.py"],
            risks_and_dependencies=["Requires OAuth provider polling rate-limit handling"],
            change_note="Added PKCE security check",
        )
        app._sync_planning_session()
        await pilot.pause()
        assert app._review_status == "ready_for_review"
        assert app._review_dor is not None and app._review_dor.version == 2
        dor_v2_text = _board_text()
        assert "v2" in dor_v2_text
        assert "PKCE security check verified" in dor_v2_text
        assert "Added PKCE security check" in dor_v2_text

        # 4. Confirm DoR -> Step 2 of 2 (DoD)
        await pilot.click("#act-confirm-review")
        await pilot.pause()
        assert app._review_stage == "dod"
        dod_text = _board_text()
        assert "Planning Review · Step 2 of 2" in dod_text
        assert "Done Checklist" in dod_text
        assert "All OAuth2 unit & integration tests pass" in dod_text

        # 5. Confirm DoD -> exits review and populates handoff box with rich confirmed docs
        await pilot.click("#act-confirm-review")
        await pilot.pause()
        assert app._review_active is False
        assert app._review_draft_id is None
        assert app._review_via_agent is False
        assert app.query_one("#handoff-box").display is True
        handoff_text = str(app.query_one("#handoff-prompt", Static).render())
        assert "Definition of Ready (v2):" in handoff_text
        assert "User Stories:" in handoff_text
        assert "PKCE security check verified" in handoff_text
        assert "Definition of Done (v1):" in handoff_text
        assert "All OAuth2 unit & integration tests pass" in handoff_text


@pytest.mark.asyncio
async def test_tui_model_picker_slash_command_and_config_preload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from machina.config import load_config

    monkeypatch.delenv("MACHINA_T3_PROVIDER", raising=False)
    monkeypatch.delenv("MACHINA_T3_MODEL", raising=False)

    app = MachinaTUI(repo_path=tmp_path, store=InMemoryStore())  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()

        btn = app.query_one("#model-picker-btn", Static)
        picker = app.query_one("#model-picker-box")
        ho_prov = app.query_one("#ho-provider", Input)
        ho_model = app.query_one("#ho-model", Input)
        prompt = app.query_one("#prompt-input", Input)

        assert picker.display is False
        assert "Model: pick…" in str(btn.render())
        assert ho_prov.value == ""
        assert ho_model.value == ""

        # Click #model-picker-btn opens picker; Escape closes it
        await pilot.click("#model-picker-btn")
        await pilot.pause()
        assert picker.display is True

        await pilot.press("escape")
        await pilot.pause()
        assert picker.display is False

        # Click #model-picker-btn -> #model-opt-0 selects and persists preset
        await pilot.click("#model-picker-btn")
        await pilot.pause()
        assert picker.display is True

        await pilot.click("#model-opt-0")
        await pilot.pause()
        assert picker.display is False
        assert ho_prov.value == "antigravity"
        assert ho_model.value == "gemini-4-neon"
        assert "Model: gemini-4-neon" in str(btn.render())
        assert "antigravity / gemini-4-neon" in str(app.query_one("#command-log", Static).render())
        assert "Model  gemini-4-neon" not in str(app.query_one("#sidebar-content", Static).render())

        cfg = load_config(tmp_path)
        assert cfg.defaults.t3_provider == "antigravity"
        assert cfg.defaults.t3_model == "gemini-4-neon"

        # /model with no args toggles picker open and closed
        await pilot.click("#prompt-box")
        prompt.value = "/model"
        await pilot.press("enter")
        await pilot.pause()
        assert picker.display is True

        prompt.value = "/model"
        await pilot.press("enter")
        await pilot.pause()
        assert picker.display is False

        # /model <provider> <model> updates UI and persists to config
        prompt.value = "/model codex gpt-6-luna"
        await pilot.press("enter")
        await pilot.pause()
        assert picker.display is False
        assert ho_prov.value == "codex"
        assert ho_model.value == "gpt-6-luna"
        assert "Model: gpt-6-luna" in str(btn.render())
        assert "Model  gpt-6-luna" not in str(app.query_one("#sidebar-content", Static).render())

        cfg2 = load_config(tmp_path)
        assert cfg2.defaults.t3_provider == "codex"
        assert cfg2.defaults.t3_model == "gpt-6-luna"

    # Fresh app preloads saved provider/model from .machina/config.yaml
    app2 = MachinaTUI(repo_path=tmp_path, store=InMemoryStore())  # type: ignore[arg-type]
    async with app2.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        assert app2.query_one("#ho-provider", Input).value == "codex"
        assert app2.query_one("#ho-model", Input).value == "gpt-6-luna"
        assert "Model: gpt-6-luna" in str(app2.query_one("#model-picker-btn", Static).render())
        assert "Model  gpt-6-luna" not in str(app2.query_one("#sidebar-content", Static).render())

        # /model clear resets saved provider/model
        prompt2 = app2.query_one("#prompt-input", Input)
        prompt2.value = "/model clear"
        await pilot.press("enter")
        await pilot.pause()
        assert app2.query_one("#ho-provider", Input).value == ""
        assert app2.query_one("#ho-model", Input).value == ""
        assert "Model: pick…" in str(app2.query_one("#model-picker-btn", Static).render())

        cfg_cleared = load_config(tmp_path)
        assert cfg_cleared.defaults.t3_provider is None
        assert cfg_cleared.defaults.t3_model is None

    # Env vars take precedence over .machina/config.yaml on startup
    cfg3 = load_config(tmp_path)
    cfg3.defaults.t3_provider = "codex"
    cfg3.defaults.t3_model = "gpt-6-luna"
    from machina.config import save_config

    save_config(tmp_path, cfg3)
    monkeypatch.setenv("MACHINA_T3_PROVIDER", "antigravity")
    monkeypatch.setenv("MACHINA_T3_MODEL", "claude-opus-5-5")

    app3 = MachinaTUI(repo_path=tmp_path, store=InMemoryStore())  # type: ignore[arg-type]
    async with app3.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        assert app3.query_one("#ho-provider", Input).value == "antigravity"
        assert app3.query_one("#ho-model", Input).value == "claude-opus-5-5"
        assert "Model: claude-opus-5-5" in str(
            app3.query_one("#model-picker-btn", Static).render()
        )


def test_planning_review_view_renders_compact_rich_tables() -> None:
    from rich.console import Console, Group
    from rich.table import Table

    from machina.planning_docs import ReviewDocument

    app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    app._review_active = True
    app._review_stage = "dor"
    app._review_status = "ready_for_review"
    app._review_intent = "Add OAuth2 device login"
    app._review_dor = ReviewDocument(
        kind="dor",
        version=1,
        user_stories=[
            "As a user, I can sign in via device code",
            "As an admin, I can revoke active tokens",
        ],
        acceptance_criteria=[
            "AC-1: Device code expires after 10 minutes",
            "Refresh tokens rotate on every use",
        ],
        scope=[
            "src/auth/device.py — device flow client",
            "tests/test_device.py — unit tests",
        ],
        risks_and_dependencies=[
            "Provider polling rate limits",
        ],
        items=[
            "OAuth client ID documented",
            "Error codes agreed",
        ],
        source="agent",
    )

    renderable = app._build_planning_review_view()
    assert isinstance(renderable, Group)
    tables = [r for r in renderable.renderables if isinstance(r, Table)]
    assert len(tables) == 5  # User Stories, ACs, Scope, Risks, Readiness Checklist
    for tbl in tables:
        assert tbl.expand is True
        assert tbl.show_header is False
        assert tbl.box is None
        assert tbl.pad_edge is False

    console = Console(width=100, record=True)
    console.print(renderable)
    out = console.export_text()
    assert "S1" in out and "S2" in out
    assert "AC-1" in out and "Device code expires after 10 minutes" in out
    assert "AC-2" in out and "Refresh tokens rotate on every use" in out
    assert "src/auth/device.py — device flow client" in out
    assert "Provider polling rate limits" in out
    assert "1." in out and "OAuth client ID documented" in out


@pytest.mark.asyncio
async def test_tui_send_to_t3_immediately_creates_ongoing_planning_run(tmp_path: Path) -> None:
    store = InMemoryStore()
    launched: list[tuple[str, str, str]] = []

    async def _fake_t3(repo: str, title: str, msg: str) -> str:
        launched.append((repo, title, msg))
        return "thread-instant-1"

    app = MachinaTUI(
        repo_path=tmp_path,
        store=store,  # type: ignore[arg-type]
    )
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt-input", Input)
        await pilot.click("#prof-feature")
        await pilot.pause()
        prompt.value = "Add instant ongoing run"
        await pilot.press("enter")
        await pilot.pause()

        # Confirm DoR and DoD to reach handoff box
        await pilot.click("#act-confirm-review")
        await pilot.pause()
        await pilot.click("#act-confirm-review")
        await pilot.pause()
        assert app.query_one("#handoff-box").display is True

        app._injected_t3_launcher = _fake_t3
        await pilot.click("#ho-send-t3")
        await pilot.pause()

        assert len(store.runs) == 1
        created_id, created_run = next(iter(store.runs.items()))
        assert created_id.startswith("run-")
        assert created_run.status == RunStatus.PLANNING
        assert created_run.title == "Add instant ongoing run"
        assert app.active_run_id == created_id
        assert app.active_tab == "overview"
        assert app._new_run_page is False

        assert len(launched) == 1
        assert f'run_id="{created_id}"' in launched[0][2]

        sidebar_text = str(app.query_one("#sidebar-content", Static).render())
        assert "ONGOING (1)" in sidebar_text
        assert "planning" in sidebar_text


@pytest.mark.asyncio
async def test_tui_t3_thread_start_pipes_multiline_prompt_over_stdin(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import subprocess

    from machina.planning_docs import build_planning_agent_prompt, create_planning_session

    t3_calls: list[tuple[list[str], dict[str, object]]] = []

    def _fake_which(name: str) -> str | None:
        return "/fake/bin/t3" if name == "t3" else None

    def _fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if not cmd or cmd[0] != "/fake/bin/t3":
            stdout = "deadbeef\n" if cmd and cmd[0] == "git" else ""
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
        t3_calls.append((list(cmd), dict(kwargs)))
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=f'{{"threadId": "thread-stdin-{len(t3_calls)}"}}',
            stderr="",
        )

    monkeypatch.setattr("machina.tui.shutil.which", _fake_which)
    monkeypatch.setattr("machina.tui.subprocess.run", _fake_run)

    store = InMemoryStore()
    app = MachinaTUI(
        repo_path=tmp_path,
        store=store,  # type: ignore[arg-type]
    )
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()

        # 1. _launch_planning_agent pipes full multiline prompt over stdin with "-" arg
        session = create_planning_session(
            tmp_path,
            profile=RunProfile.FEATURE,
            intent="Add multiline stdin support",
        )
        expected_plan_prompt = build_planning_agent_prompt(session)
        assert "\n" in expected_plan_prompt

        await app._launch_planning_agent(session)
        assert len(t3_calls) == 1
        plan_cmd, plan_kwargs = t3_calls[0]
        assert plan_cmd[-3:] == ["--json", str(tmp_path), "-"]
        assert plan_kwargs["input"] == expected_plan_prompt
        assert plan_kwargs["encoding"] == "utf-8"

        # 2. _handle_handoff_action("ho-send-t3") pipes full multiline prompt over stdin
        multiline_prompt = "Line 1: Execute plan\nLine 2: Keep newlines intact\nLine 3: Finish"
        app._pending_handoff = (RunProfile.FEATURE, "Ship stdin fix", multiline_prompt)
        await app._handle_handoff_action("ho-send-t3")

        assert len(t3_calls) == 2
        handoff_cmd, handoff_kwargs = t3_calls[1]
        assert handoff_cmd[-3:] == ["--json", str(tmp_path), "-"]
        assert handoff_kwargs["encoding"] == "utf-8"
        piped_handoff = handoff_kwargs["input"]
        assert isinstance(piped_handoff, str)
        assert piped_handoff.startswith(multiline_prompt)
        assert "machina_submit_plan" in piped_handoff


@pytest.mark.asyncio
async def test_tui_planning_revision_reuses_t3_thread_and_falls_back_on_stale(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import subprocess

    from machina.planning_docs import create_planning_session, load_planning_session

    t3_calls: list[list[str]] = []
    fail_send = [False]

    def _fake_which(name: str) -> str | None:
        return "/fake/bin/t3" if name == "t3" else None

    def _fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        if not cmd or cmd[0] != "/fake/bin/t3":
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        t3_calls.append(list(cmd))
        if cmd[1:3] == ["thread", "send"]:
            if fail_send[0]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="thread expired")
            return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}', stderr="")
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=f'{{"threadId": "thread-plan-{len(t3_calls)}"}}',
            stderr="",
        )

    monkeypatch.setattr("machina.tui.shutil.which", _fake_which)
    monkeypatch.setattr("machina.tui.subprocess.run", _fake_run)

    app = MachinaTUI(repo_path=tmp_path, store=InMemoryStore())  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()

        session = create_planning_session(
            tmp_path, profile=RunProfile.OPTIMIZE, intent="Speed up TUI polling"
        )
        app._review_draft_id = session.draft_id

        # 1. Initial launch spawns a new thread
        await app._launch_planning_agent(session)
        assert len(t3_calls) == 1
        assert t3_calls[0][1:3] == ["thread", "start"]
        assert app._review_t3_thread_id == "thread-plan-1"
        persisted = load_planning_session(tmp_path, session.draft_id)
        assert persisted is not None and persisted.t3_thread_id == "thread-plan-1"

        # 2. Planning revision reuses existing thread via `t3 thread send`
        await app._launch_planning_agent(persisted, feedback="Add latency benchmark")
        assert len(t3_calls) == 2
        assert t3_calls[1] == ["/fake/bin/t3", "thread", "send", "--json", "thread-plan-1", "-"]
        assert app._review_t3_thread_id == "thread-plan-1"

        # 3. Stale thread falls back to `t3 thread start` and updates stored thread_id
        fail_send[0] = True
        await app._launch_planning_agent(persisted, feedback="Also cover cache eviction")
        assert len(t3_calls) == 4
        assert t3_calls[2] == ["/fake/bin/t3", "thread", "send", "--json", "thread-plan-1", "-"]
        assert t3_calls[3][1:3] == ["thread", "start"]
        assert app._review_t3_thread_id == "thread-plan-4"
        persisted_after = load_planning_session(tmp_path, session.draft_id)
        assert persisted_after is not None and persisted_after.t3_thread_id == "thread-plan-4"


@pytest.mark.asyncio
async def test_tui_refresh_skips_unchanged_db_queries_and_widget_redraws(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import time

    class _CountingSignatureStore(InMemoryStore):
        def __init__(self) -> None:
            super().__init__()
            self.counts: dict[str, int] = {
                "list_runs": 0,
                "signature": 0,
                "list_stories": 0,
                "list_tasks": 0,
                "list_gates": 0,
                "list_events": 0,
            }
            self.version = 1
            self.detail_delay = 0.0

        async def list_runs(self, limit: int = 20) -> list[RunRecord]:
            self.counts["list_runs"] += 1
            return await super().list_runs(limit=limit)

        async def get_run_state_signature(
            self, run_id: str
        ) -> tuple[int, int, str, int, str, int, int]:
            self.counts["signature"] += 1
            return (
                len(self.stories.get(run_id, [])),
                len(self.tasks.get(run_id, {})),
                f"v{self.version}",
                len(self.gates.get(run_id, [])),
                "",
                len(self.events.get(run_id, [])),
                self.version,
            )

        async def list_stories(self, run_id: str) -> list[Story]:
            self.counts["list_stories"] += 1
            if self.detail_delay:
                await asyncio.sleep(self.detail_delay)
            return await super().list_stories(run_id)

        async def list_tasks(self, run_id: str) -> list[TaskRecord]:
            self.counts["list_tasks"] += 1
            return await super().list_tasks(run_id)

        async def list_gate_runs(
            self, run_id: str, task_id: str | None = None
        ) -> list[GateRunRecord]:
            self.counts["list_gates"] += 1
            return await super().list_gate_runs(run_id, task_id=task_id)

        async def list_events(self, run_id: str, limit: int = 100) -> list[object]:
            self.counts["list_events"] += 1
            return await super().list_events(run_id, limit=limit)

    store = _CountingSignatureStore()
    store.runs["run-opt-1"] = RunRecord(
        id="run-opt-1",
        title="Optimize polling",
        repo_path="/tmp/demo",
        profile=RunProfile.OPTIMIZE,
        base_commit="1234567890abcdef",
        integration_branch="machina/run-opt-1/integration",
        status=RunStatus.RUNNING,
    )
    store.tasks["run-opt-1"] = {
        "T1": TaskRecord(
            run_id="run-opt-1",
            id="T1",
            title="Cache probes",
            status=TaskStatus.IN_PROGRESS,
        )
    }

    docker_calls: list[bool] = []

    def _fake_ensure_available(self: object, *, force_refresh: bool = False) -> str:
        del self
        docker_calls.append(force_refresh)
        return "27.3.1"

    monkeypatch.setattr("machina.tui.DockerRunner.ensure_available", _fake_ensure_available)
    app = MachinaTUI(store=store)  # type: ignore[arg-type]

    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        app.action_set_tab("overview")
        await pilot.pause()

        sb_widget = app.query_one("#sidebar-content", Static)
        board_widget = app.query_one("#live-board", Static)
        sb_updates = [0]
        board_updates = [0]
        orig_sb_update = sb_widget.update
        orig_board_update = board_widget.update

        def _counted_sb_update(*args: object, **kwargs: object) -> object:
            sb_updates[0] += 1
            return orig_sb_update(*args, **kwargs)  # type: ignore[arg-type]

        def _counted_board_update(*args: object, **kwargs: object) -> object:
            board_updates[0] += 1
            return orig_board_update(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(sb_widget, "update", _counted_sb_update)
        monkeypatch.setattr(board_widget, "update", _counted_board_update)

        # Steady-state polls skip detail queries and widget redraws
        before_details = (
            store.counts["list_stories"],
            store.counts["list_tasks"],
            store.counts["list_gates"],
            store.counts["list_events"],
        )
        for _ in range(5):
            await app._refresh_state()

        after_details = (
            store.counts["list_stories"],
            store.counts["list_tasks"],
            store.counts["list_gates"],
            store.counts["list_events"],
        )
        assert after_details == before_details
        assert sb_updates[0] == 0
        assert board_updates[0] == 0

        # State change immediately fetches details and redraws live widgets
        store.version = 2
        store.tasks["run-opt-1"]["T1"] = store.tasks["run-opt-1"]["T1"].model_copy(
            update={"status_message": "Running benchmark..."}
        )
        await app._refresh_state()
        assert store.counts["list_tasks"] == before_details[1] + 1
        assert board_updates[0] == 1

        # Shimmer tick immediately redraws ongoing sidebar & live overview board
        app._tick_shimmer()
        assert sb_updates[0] == 1
        assert board_updates[0] == 2

        # /doctor forces fresh probes
        docker_calls.clear()
        await app._handle_slash_command("/doctor")
        assert True in docker_calls

        # Latency reduction: steady-state refresh loop vs forced detail queries
        store.detail_delay = 0.01
        t0 = time.perf_counter()
        for _ in range(6):
            await app._refresh_state(force=True)
        forced_elapsed = time.perf_counter() - t0

        t1 = time.perf_counter()
        for _ in range(6):
            await app._refresh_state()
        steady_elapsed = time.perf_counter() - t1

        assert steady_elapsed < forced_elapsed * 0.5


@pytest.mark.asyncio
async def test_tui_reuses_managed_store_pool_and_closes_on_error_and_unmount(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created_stores: list[object] = []

    class _FakeManagedStore:
        def __init__(self) -> None:
            self.open_count = 0
            self.close_count = 0
            self.fail_next = False
            created_stores.append(self)

        async def open(self) -> None:
            self.open_count += 1

        async def close(self) -> None:
            self.close_count += 1

        async def list_runs(self, limit: int = 20) -> list[RunRecord]:
            del limit
            if self.fail_next:
                raise RuntimeError("pool dropped")
            return []

    monkeypatch.setattr("machina.tui.MachinaStore", _FakeManagedStore)
    monkeypatch.setattr("machina.tui.probe_postgres_ready", lambda *a, **k: True)
    monkeypatch.setattr("machina.tui.DockerRunner.ensure_available", lambda self, **k: "27.3.1")

    app = MachinaTUI()

    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        await app._refresh_state()
        await app._refresh_state()
        assert len(created_stores) == 1
        first_store = created_stores[0]
        assert first_store.open_count == 1  # type: ignore[attr-defined]
        assert first_store.close_count == 0  # type: ignore[attr-defined]

        # Error closes and resets the managed store
        first_store.fail_next = True  # type: ignore[attr-defined]
        await app._refresh_state()
        assert first_store.close_count == 1  # type: ignore[attr-defined]
        assert app._managed_store is None

        # Next healthy poll opens a fresh store
        await app._refresh_state()
        assert len(created_stores) == 2
        second_store = created_stores[1]
        assert second_store.open_count == 1  # type: ignore[attr-defined]

    # Exiting app (on_unmount) closes the active managed store
    assert second_store.close_count == 1  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_store_get_run_state_signature_single_query() -> None:
    from contextlib import asynccontextmanager

    from machina.db.store import MachinaStore

    executed: list[tuple[str, tuple[object, ...]]] = []

    class _FakeCursor:
        async def fetchone(self) -> dict[str, object]:
            return {
                "story_count": 2,
                "task_count": 3,
                "max_task_updated": "2026-12-21 21:00:00+00",
                "gate_count": 4,
                "max_gate_created": "2026-12-21 21:05:00+00",
                "event_count": 9,
                "max_event_id": 42,
            }

    class _FakeConn:
        async def execute(self, sql: str, params: tuple[object, ...]) -> _FakeCursor:
            executed.append((sql, params))
            return _FakeCursor()

    class _FakePool:
        @asynccontextmanager
        async def connection(self) -> object:
            yield _FakeConn()

    store = MachinaStore("postgresql://fake/db")
    store._pool = _FakePool()  # type: ignore[assignment]

    sig = await store.get_run_state_signature("run-sig-1")
    assert len(executed) == 1
    assert sig == (2, 3, "2026-12-21 21:00:00+00", 4, "2026-12-21 21:05:00+00", 9, 42)


@pytest.mark.asyncio
async def test_threads_slash_command_persists_separate_plan_and_exec_threads(
    tmp_path: Path,
) -> None:
    from machina.config import detect_repo_config, load_config, save_config

    save_config(tmp_path, detect_repo_config(tmp_path))
    app = MachinaTUI(repo_path=tmp_path, store=InMemoryStore())  # type: ignore[arg-type]

    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()

        await app._handle_slash_command("/threads")
        log_text = str(app.query_one("#command-log", Static).render())
        assert "Reusable T3 Code threads" in log_text

        await app._handle_slash_command("/threads plan plan-001")
        await app._handle_slash_command("/threads exec exec-002")
        assert app._t3_plan_thread_id == "plan-001"
        assert app._t3_exec_thread_id == "exec-002"
        assert app.query_one("#ho-thread", Input).value == "exec-002"

        cfg = load_config(tmp_path)
        assert cfg.defaults.t3_plan_thread_id == "plan-001"
        assert cfg.defaults.t3_exec_thread_id == "exec-002"

        await app._handle_slash_command("/threads plan new")
        assert app._t3_plan_thread_id == ""
        assert app._t3_exec_thread_id == "exec-002"
        cfg2 = load_config(tmp_path)
        assert cfg2.defaults.t3_plan_thread_id is None
        assert cfg2.defaults.t3_exec_thread_id == "exec-002"

        await app._handle_slash_command("/threads clear")
        assert app._t3_plan_thread_id == ""
        assert app._t3_exec_thread_id == ""
        cfg3 = load_config(tmp_path)
        assert cfg3.defaults.t3_plan_thread_id is None
        assert cfg3.defaults.t3_exec_thread_id is None


@pytest.mark.asyncio
async def test_handoff_thread_input_reuses_overrides_or_starts_fresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import subprocess

    from machina.config import detect_repo_config, load_config, save_config

    cfg = detect_repo_config(tmp_path)
    cfg.defaults.t3_exec_thread_id = "exec-saved-1"
    cfg.defaults.t3_plan_thread_id = "plan-saved-9"
    save_config(tmp_path, cfg)

    calls: list[list[str]] = []

    def _fake_which(name: str) -> str | None:
        return "/fake/bin/t3" if name == "t3" else None

    def _fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        calls.append(list(cmd))
        if cmd[:3] == ["/fake/bin/t3", "thread", "send"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"threadId": cmd[4]}), stderr=""
            )
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps({"threadId": f"exec-new-{len(calls)}"}),
            stderr="",
        )

    monkeypatch.setattr("machina.tui.shutil.which", _fake_which)
    monkeypatch.setattr("machina.tui.subprocess.run", _fake_run)

    app = MachinaTUI(repo_path=tmp_path, store=InMemoryStore())  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        assert app._t3_exec_thread_id == "exec-saved-1"
        assert app._t3_plan_thread_id == "plan-saved-9"

        # 1. Pre-filled saved exec thread is reused
        await app._show_handoff(RunProfile.FEATURE, "Add dark mode")
        assert app.query_one("#ho-thread", Input).value == "exec-saved-1"
        await app._handle_handoff_action("ho-send-t3", title_override="[run] Add dark mode")
        assert calls[0] == ["/fake/bin/t3", "thread", "send", "--json", "exec-saved-1", "-"]
        assert "Reused T3 Code thread" in str(app.query_one("#command-log", Static).render())

        # 2. Entering a custom thread ID targets that thread and saves it
        await app._show_handoff(RunProfile.BUGFIX, "Fix crash")
        app.query_one("#ho-thread", Input).value = "exec-custom-7"
        await app._handle_handoff_action("ho-send-t3", title_override="[run] Fix crash")
        assert calls[1] == ["/fake/bin/t3", "thread", "send", "--json", "exec-custom-7", "-"]
        assert load_config(tmp_path).defaults.t3_exec_thread_id == "exec-custom-7"

        # 3. Entering 'new' forces a fresh thread and saves the new ID
        await app._show_handoff(RunProfile.FEATURE, "New module")
        app.query_one("#ho-thread", Input).value = "new"
        await app._handle_handoff_action("ho-send-t3", title_override="[run] New module")
        assert calls[2][1:3] == ["thread", "start"]
        assert load_config(tmp_path).defaults.t3_exec_thread_id == "exec-new-3"
        # Plan thread stayed completely untouched / separate
        assert load_config(tmp_path).defaults.t3_plan_thread_id == "plan-saved-9"


@pytest.mark.asyncio
async def test_planning_agent_reuses_saved_plan_thread_across_new_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import subprocess

    from machina.config import detect_repo_config, load_config, save_config
    from machina.planning_docs import create_planning_session

    cfg = detect_repo_config(tmp_path)
    cfg.defaults.t3_plan_thread_id = "plan-global-1"
    cfg.defaults.t3_exec_thread_id = "exec-global-2"
    save_config(tmp_path, cfg)

    calls: list[list[str]] = []

    def _fake_which(name: str) -> str | None:
        return "/fake/bin/t3" if name == "t3" else None

    def _fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        calls.append(list(cmd))
        return subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps({"threadId": "plan-global-1"}), stderr=""
        )

    monkeypatch.setattr("machina.tui.shutil.which", _fake_which)
    monkeypatch.setattr("machina.tui.subprocess.run", _fake_run)

    app = MachinaTUI(repo_path=tmp_path, store=InMemoryStore())  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        session = create_planning_session(
            tmp_path, profile=RunProfile.FEATURE, intent="Add reusable threads"
        )
        await app._launch_planning_agent(session)

        assert len(calls) == 1
        assert calls[0] == ["/fake/bin/t3", "thread", "send", "--json", "plan-global-1", "-"]
        assert load_config(tmp_path).defaults.t3_plan_thread_id == "plan-global-1"
        assert load_config(tmp_path).defaults.t3_exec_thread_id == "exec-global-2"


@pytest.mark.asyncio
async def test_thought_picker_defaults_medium_and_persists_choice(tmp_path: Path) -> None:
    from textual.containers import Vertical

    from machina.config import detect_repo_config, load_config, save_config

    save_config(tmp_path, detect_repo_config(tmp_path))
    app = MachinaTUI(repo_path=tmp_path, store=InMemoryStore())  # type: ignore[arg-type]

    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        assert app._t3_thought_level == "medium"
        assert "Think: medium" in str(app.query_one("#thought-picker-btn", Static).render())
        assert "Think" not in str(app.query_one("#sidebar-content", Static).render())

        await pilot.click("#thought-picker-btn")
        assert app.query_one("#thought-picker-box", Vertical).display is True

        await pilot.click("#thought-opt-high")
        assert app._t3_thought_level == "high"
        assert app.query_one("#thought-picker-box", Vertical).display is False
        assert "Think: high" in str(app.query_one("#thought-picker-btn", Static).render())
        assert load_config(tmp_path).defaults.t3_thought_level == "high"


@pytest.mark.asyncio
async def test_threads_picker_panel_manages_threads_without_commands(tmp_path: Path) -> None:
    from textual.containers import Vertical

    from machina.config import detect_repo_config, load_config, save_config

    save_config(tmp_path, detect_repo_config(tmp_path))
    app = MachinaTUI(repo_path=tmp_path, store=InMemoryStore())  # type: ignore[arg-type]

    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        assert "Threads: new" in str(app.query_one("#threads-picker-btn", Static).render())

        await pilot.click("#threads-picker-btn")
        assert app.query_one("#threads-picker-box", Vertical).display is True

        app.query_one("#tp-plan-input", Input).value = "plan-ui-1"
        await pilot.click("#tp-plan-save")
        app.query_one("#tp-exec-input", Input).value = "exec-ui-2"
        await pilot.click("#tp-exec-save")

        assert app._t3_plan_thread_id == "plan-ui-1"
        assert app._t3_exec_thread_id == "exec-ui-2"
        assert "Threads 2/2" in str(app.query_one("#threads-picker-btn", Static).render())
        sidebar = str(app.query_one("#sidebar-content", Static).render())
        assert "plan-ui-1" not in sidebar
        assert "exec-ui-2" not in sidebar
        cfg = load_config(tmp_path)
        assert cfg.defaults.t3_plan_thread_id == "plan-ui-1"
        assert cfg.defaults.t3_exec_thread_id == "exec-ui-2"

        await pilot.click("#tp-plan-new")
        assert app._t3_plan_thread_id == ""
        assert "Threads 1/2" in str(app.query_one("#threads-picker-btn", Static).render())

        await pilot.click("#tp-clear-both")
        assert app._t3_plan_thread_id == ""
        assert app._t3_exec_thread_id == ""
        assert "Threads: new" in str(app.query_one("#threads-picker-btn", Static).render())


@pytest.mark.asyncio
async def test_thread_creation_passes_medium_thought_level_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import subprocess

    from machina.config import detect_repo_config, save_config
    from machina.planning_docs import create_planning_session

    cfg = detect_repo_config(tmp_path)
    cfg.defaults.t3_provider = "antigravity"
    cfg.defaults.t3_model = "gemini-helium"
    save_config(tmp_path, cfg)

    calls: list[list[str]] = []

    def _fake_which(name: str) -> str | None:
        return "/fake/bin/t3" if name == "t3" else None

    def _fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        calls.append(list(cmd))
        return subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps({"threadId": f"t-{len(calls)}"}), stderr=""
        )

    monkeypatch.setattr("machina.tui.shutil.which", _fake_which)
    monkeypatch.setattr("machina.tui.subprocess.run", _fake_run)

    app = MachinaTUI(repo_path=tmp_path, store=InMemoryStore())  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()

        # 1. Planning thread creation passes thought_level=medium
        session = create_planning_session(
            tmp_path, profile=RunProfile.FEATURE, intent="Test medium thinking"
        )
        await app._launch_planning_agent(session)
        assert "thought_level=medium" in calls[0]

        # 2. Execution/handoff thread creation passes thought_level=medium
        await app._show_handoff(RunProfile.FEATURE, "Exec with medium thinking")
        app.query_one("#ho-thread", Input).value = "new"
        await app._handle_handoff_action("ho-send-t3", title_override="[run] Exec test")
        assert "thought_level=medium" in calls[1]


@pytest.mark.asyncio
async def test_tui_grouped_controls_and_actions_menu_ac1_ac2_ac3(tmp_path: Path) -> None:
    """AC-1, AC-2, AC-3: button clusters, actions menu mutual exclusion, and actions."""
    from textual.containers import Vertical

    store = InMemoryStore()
    store.runs["run-grp-1"] = RunRecord(
        id="run-grp-1",
        title="Grouped UI test",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="1234567890abcdef",
        integration_branch="machina/run-grp-1/integration",
        status=RunStatus.RUNNING,
    )
    store.tasks["run-grp-1"] = {}

    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()

        # AC-1: top bar has compact sidebar toggle; sidebar has New Run, Hide, clean SYSTEM, vertical AGENT, no ACTIONS
        top_actions = app.query_one("#top-actions")
        assert [c.id for c in top_actions.children] == ["top-sidebar-btn"]
        assert app.query_one("#tab-row") is not None
        tab_bar = app.query_one("#tab-bar")
        assert [c.id for c in tab_bar.children] == [
            "tab-overview",
            "tab-stories",
            "tab-gates",
            "tab-events",
            "tab-diff",
            "tab-report",
        ]

        sidebar = app.query_one("#sidebar")
        assert sidebar.query_one("#sb-new-run-btn") is not None
        assert sidebar.query_one("#sb-hide-btn") is not None
        assert not sidebar.query("#actions-group")
        assert sidebar.query_one("#sidebar-keys") is not None

        settings_group = sidebar.query_one("#settings-group")
        assert [c.id for c in settings_group.children] == [
            "model-picker-btn",
            "model-picker-box",
            "thought-picker-btn",
            "thought-picker-box",
            "threads-picker-btn",
            "threads-picker-box",
            "demo-video-btn",
        ]

        # SYSTEM no longer duplicates Model / Think / Plan / Exec
        sb_text = str(sidebar.query_one("#sidebar-content", Static).render())
        assert "Postgres" in sb_text
        assert "Docker" in sb_text
        assert "Model" not in sb_text
        assert "Think" not in sb_text
        assert "Plan" not in sb_text
        assert "Exec" not in sb_text
        assert "▾ ONGOING (1)" in sb_text
        assert "▸ COMPLETED (0)" in sb_text

        # App opens directly on New Run; Tab cycles Feature -> Bugfix -> Optimize -> Feature
        guided_bar = app.query_one("#guided-bar")
        assert app._new_run_page is True
        assert guided_bar.display is True
        assert "What's on your mind:" in str(app.query_one("#guided-label", Static).render())
        await pilot.press("tab")
        await pilot.pause()
        assert app._new_run_page is True
        assert app._selected_profile == RunProfile.FEATURE
        await pilot.press("tab")
        await pilot.pause()
        assert app._selected_profile == RunProfile.BUGFIX
        await pilot.press("tab")
        await pilot.pause()
        assert app._selected_profile == RunProfile.OPTIMIZE
        await pilot.press("tab")
        await pilot.pause()
        assert app._selected_profile == RunProfile.FEATURE

        # Switching to an existing run hides guided bar; + New Run brings it back
        app.action_set_tab("overview")
        await pilot.pause()
        assert app._new_run_page is False
        assert guided_bar.display is False

        await pilot.click("#sb-new-run-btn")
        await pilot.pause()
        assert app._new_run_page is True
        assert guided_bar.display is True

        profile_group = app.query_one("#profile-group")
        assert [c.id for c in profile_group.children] == [
            "prof-feature",
            "prof-bugfix",
            "prof-optimize",
        ]
        assert app.query_one("#prof-optimize").region.right <= guided_bar.region.right

        # Toggle ONGOING collapse/expand via arrow header
        assert app._ongoing_expanded is True
        sb_widget = sidebar.query_one("#sidebar-content", Static)
        assert app._sidebar_ongoing_header_line is not None
        await pilot.click(
            "#sidebar-content",
            offset=(2, app._sidebar_ongoing_header_line),
        )
        await pilot.pause()
        assert app._ongoing_expanded is False
        assert "▸ ONGOING (1)" in str(sb_widget.render())
        assert "Grouped UI test" not in str(sb_widget.render())

        # Expand again
        await pilot.click(
            "#sidebar-content",
            offset=(2, app._sidebar_ongoing_header_line),
        )
        await pilot.pause()
        assert app._ongoing_expanded is True
        assert "▾ ONGOING (1)" in str(sb_widget.render())

        # Sidebar Hide & Open buttons
        top_sb_btn = app.query_one("#top-sidebar-btn", Static)
        assert "Open" in str(top_sb_btn.render())
        assert sidebar.display is True
        assert top_sb_btn.display is False

        # Agent thread status shows separate Plan and Exec lines
        status_text = str(sidebar.query_one("#agent-thread-status", Static).render())
        status_lines = status_text.splitlines()
        assert len(status_lines) == 2
        assert status_lines[0].startswith("Plan ")
        assert "idle" in status_lines[0]
        assert status_lines[1].startswith("Exec ")
        assert "running" in status_lines[1]

        await pilot.click("#sb-hide-btn")
        await pilot.pause()
        assert sidebar.display is False
        assert top_sb_btn.display is True
        await pilot.click("#top-sidebar-btn")
        await pilot.pause()
        assert sidebar.display is True
        assert top_sb_btn.display is False

        # Escape clears selected profile and stays on New Run
        await pilot.press("escape")
        await pilot.pause()
        assert app._selected_profile is None
        assert app._new_run_page is True
        assert guided_bar.display is True

        # Vertical AGENT picker buttons remain mutually exclusive
        model_box = app.query_one("#model-picker-box", Vertical)
        thought_box = app.query_one("#thought-picker-box", Vertical)
        threads_box = app.query_one("#threads-picker-box", Vertical)

        await pilot.click("#model-picker-btn")
        await pilot.pause()
        assert model_box.display is True

        await pilot.click("#thought-picker-btn")
        await pilot.pause()
        assert thought_box.display is True
        assert model_box.display is False

        await pilot.click("#threads-picker-btn")
        await pilot.pause()
        assert threads_box.display is True
        assert thought_box.display is False

        # Escape closes #threads-picker-box
        await pilot.press("escape")
        await pilot.pause()
        assert threads_box.display is False


@pytest.mark.asyncio
async def test_tui_fast_mode_skips_planning_and_dor_dod(tmp_path: Path) -> None:
    """Fast Mode lets users launch Feature/Bugfix/Optimize bursts without planning/DoR/DoD."""
    from textual.containers import Vertical

    app = MachinaTUI(repo_path=tmp_path, store=InMemoryStore())  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()

        fast_btn = app.query_one("#fast-mode-btn", Static)
        assert app._fast_mode is False
        assert "Fast" in str(fast_btn.render())

        await pilot.click("#fast-mode-btn")
        await pilot.pause()
        assert app._fast_mode is True
        assert "Fast: ON" in str(fast_btn.render())

        await pilot.click("#prof-feature")
        await pilot.pause()
        prompt = app.query_one("#prompt-input", Input)
        prompt.value = "tweak sidebar spacing"
        await pilot.press("enter")
        await pilot.pause()

        assert app._review_active is False
        assert app._new_run_page is True
        handoff = app.query_one("#handoff-box", Vertical)
        assert handoff.display is True
        ho_prompt = str(app.query_one("#handoff-prompt", Static).render())
        assert "FAST MODE (feature)" in ho_prompt
        assert "tweak sidebar spacing" in ho_prompt
        assert "Skip Machina planning, DoR, approval, and DoD/holdout gates" in ho_prompt

        await app._handle_slash_command("/fast off")
        await pilot.pause()
        assert app._fast_mode is False
        assert str(fast_btn.render()).strip() == "⚡ Fast"


@pytest.mark.asyncio
async def test_tui_fast_mode_sidebar_icon_compact_timeline_and_mark_done(tmp_path: Path) -> None:
    """Fast Mode runs appear under ONGOING & COMPLETED with ⚡, compact timeline, and Mark Done."""
    from rich.console import Console

    dispatched: list[tuple[str, str, str]] = []

    async def _fake_launcher(repo: str, title: str, prompt_text: str) -> str:
        dispatched.append((repo, title, prompt_text))
        return "thread-fast-1"

    store = InMemoryStore()
    app = MachinaTUI(
        repo_path=tmp_path,
        store=store,  # type: ignore[arg-type]
        t3_launcher=_fake_launcher,
    )
    async with app.run_test(size=(120, 38)) as pilot:
        await pilot.pause()

        # Enable Fast Mode and submit a bugfix burst
        await pilot.click("#fast-mode-btn")
        await pilot.click("#prof-bugfix")
        await pilot.pause()
        prompt = app.query_one("#prompt-input", Input)
        prompt.value = "fix sidebar padding"
        await pilot.press("enter")
        await pilot.pause()

        # Dispatch to T3 Code
        await pilot.click("#ho-send-t3")
        await pilot.pause()

        assert len(dispatched) == 1
        assert "[fast:bugfix]" in dispatched[0][1]
        assert "machina_submit_plan" not in dispatched[0][2]

        # Run is created as RUNNING + fast mode and shown in ONGOING with ⚡
        assert len(app.runs) == 1
        run = app.runs[0]
        assert run.status == RunStatus.RUNNING
        assert run.baseline_metrics.get("mode") == "fast"
        assert app._new_run_page is False
        assert app.active_run_id == run.id

        sidebar_text = str(app.query_one("#sidebar-content", Static).render())
        assert "ONGOING (1)" in sidebar_text
        assert "⚡ fix sidebar paddin" in sidebar_text
        assert "bugfix · fast · running" in sidebar_text

        # Overview renders compact 2-step Fast timeline (no DoR/DoD stages) + Mark Done button
        c1 = Console(record=True, width=120)
        c1.print(app.query_one("#live-board", Static).content)
        board_text = c1.export_text()
        assert "⚡ fix sidebar padding" in board_text
        assert "FAST" in board_text
        assert "Running fast burst" in board_text
        assert "Check DoR" not in board_text
        assert "Verify DoD" not in board_text
        assert app.query_one("#act-mark-done", Static).display is True

        # Clicking Mark Done moves it to COMPLETED (still keeping ⚡ in sidebar)
        await pilot.click("#act-mark-done")
        await pilot.pause()

        assert app.runs[0].status == RunStatus.COMPLETED
        app._completed_expanded = True
        app._update_sidebar(force=True)
        await pilot.pause()

        sidebar_done = str(app.query_one("#sidebar-content", Static).render())
        assert "ONGOING (0)" in sidebar_done
        assert "COMPLETED (1)" in sidebar_done
        assert "✓ ⚡ fix sidebar paddin" in sidebar_done
        assert "bugfix · fast" in sidebar_done

        c2 = Console(record=True, width=120)
        c2.print(app.query_one("#live-board", Static).content)
        board_done = c2.export_text()
        assert "100%" in board_done
        assert "Ran fast burst" in board_done
        assert "Completed" in board_done
        assert app.query_one("#act-merge-pr", Static).display is False
        assert app.query_one("#act-mark-done", Static).display is False


@pytest.mark.asyncio
async def test_tui_fast_mode_completes_via_mcp_tool(tmp_path: Path) -> None:
    """Fast Mode prompt instructs T3 agent to call machina_complete_fast_run and displays result."""
    from langgraph.checkpoint.memory import MemorySaver
    from rich.console import Console

    from machina.engine import MachinaEngine

    dispatched: list[tuple[str, str, str]] = []

    async def _fake_launcher(repo: str, title: str, prompt_text: str) -> str:
        dispatched.append((repo, title, prompt_text))
        return "mcp:exec-1"

    store = InMemoryStore()
    app = MachinaTUI(
        repo_path=tmp_path,
        store=store,  # type: ignore[arg-type]
        t3_launcher=_fake_launcher,
    )
    async with app.run_test(size=(120, 38)) as pilot:
        await pilot.pause()

        await pilot.click("#fast-mode-btn")
        await pilot.click("#prof-bugfix")
        await pilot.pause()
        prompt = app.query_one("#prompt-input", Input)
        prompt.value = "demo fast burst"
        await pilot.press("enter")
        await pilot.pause()

        await pilot.click("#ho-send-t3")
        await pilot.pause()

        assert len(app.runs) == 1
        run = app.runs[0]
        assert run.status == RunStatus.RUNNING
        assert f'machina_complete_fast_run(run_id="{run.id}"' in dispatched[0][2]

        # Simulate the T3 Code agent calling machina_complete_fast_run via MCP
        res = await MachinaEngine(store, checkpointer=MemorySaver()).complete_fast_run(  # type: ignore[arg-type]
            run.id,
            "Demo test acknowledged. No changes needed.",
            files_changed=["src/machina/tui.py"],
        )
        assert res["status"] == "completed"

        await app._refresh_state(force=True)
        await pilot.pause()

        assert app.runs[0].status == RunStatus.COMPLETED
        assert app.runs[0].baseline_metrics.get("completed_via") == "mcp"
        assert (
            app.runs[0].baseline_metrics.get("summary")
            == "Demo test acknowledged. No changes needed."
        )

        c = Console(record=True, width=120)
        c.print(app.query_one("#live-board", Static).content)
        board = c.export_text()
        assert "100%" in board
        assert "Conversation" in board
        assert "Demo test acknowledged. No changes needed." in board
        assert "src/machina/tui.py" in board
        assert "thread mcp:" not in board

        # Continue iterating in the SAME fast run (turn 2) — auto-dispatches without handoff box
        prompt.focus()
        prompt.value = "second follow-up burst"
        await pilot.press("enter")
        await pilot.pause()

        assert app.query_one("#handoff-box").display is False
        assert len(app.runs) == 1
        assert app.runs[0].id == run.id
        assert app.runs[0].status == RunStatus.RUNNING

        eng = MachinaEngine(store, checkpointer=MemorySaver())  # type: ignore[arg-type]
        await eng.update_fast_status(run.id, "Editing sidebar styles")
        await app._refresh_state(force=True)
        await pilot.pause()

        c_live = Console(record=True, width=120)
        c_live.print(app.query_one("#live-board", Static).content)
        live_board = c_live.export_text()
        assert "Editing sidebar styles" in live_board
        assert "thread mcp:" not in live_board

        await eng.complete_fast_run(run.id, "Applied follow-up fix.")
        await app._refresh_state(force=True)
        await pilot.pause()

        c2 = Console(record=True, width=120)
        c2.print(app.query_one("#live-board", Static).content)
        board2 = c2.export_text()
        assert "Demo test acknowledged. No changes needed." in board2
        assert "second follow-up burst" in board2
        assert "Applied follow-up fix." in board2


@pytest.mark.asyncio
async def test_tui_normal_run_continual_loop_output_and_toast_ttl(tmp_path: Path) -> None:
    """Normal runs support continual follow-up (Updating DoR/DoD), Conversation output, and TTL toast."""
    from langgraph.checkpoint.memory import MemorySaver
    from rich.console import Console

    from machina.engine import MachinaEngine

    store = InMemoryStore()
    run = await store.create_run(
        RunRecord(
            id="run-loop01",
            title="Initial feature run",
            repo_path=str(tmp_path),
            profile=RunProfile.FEATURE,
            base_commit="abc1234",
            integration_branch="machina/run-loop01/integration",
            status=RunStatus.COMPLETED,
        )
    )
    eng = MachinaEngine(store, checkpointer=MemorySaver())  # type: ignore[arg-type]
    await eng.record_run_output(run.id, "Implemented initial feature cleanly.", task_id="T1")

    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(120, 38)) as pilot:
        await pilot.pause()
        app._new_run_page = False
        app.active_run_id = run.id
        await app._refresh_state(force=True)
        await pilot.pause()

        # Normal run Overview shows Conversation with model output
        c = Console(record=True, width=120)
        c.print(app.query_one("#live-board", Static).content)
        board = c.export_text()
        assert "Conversation" in board
        assert "Implemented initial feature cleanly." in board

        # Auto-dismiss toast clears after TTL
        app._show("Temporary toast", ttl=0.05)
        assert "Temporary toast" in str(app.query_one("#command-log", Static).render())
        await pilot.pause(0.15)
        assert str(app.query_one("#command-log", Static).render()).strip() == ""

        # Typing a follow-up in a completed normal run enters Updating DoR review for the same run
        prompt = app.query_one("#prompt-input", Input)
        prompt.value = "add dark mode toggle too"
        await pilot.press("enter")
        await pilot.pause()

        assert app._review_active is True
        assert app._review_run_id == run.id
        c_rev = Console(record=True, width=120)
        c_rev.print(app.query_one("#live-board", Static).content)
        rev_board = c_rev.export_text()
        assert "Updating Run" in rev_board
        assert "Updated Definition of Ready" in rev_board


@pytest.mark.asyncio
async def test_tui_diff_tab_stop_turn_and_pr_merge_controls(tmp_path: Path) -> None:
    """Diff tab renders inline git diff; Stop Turn preserves history; PR buttons toggle cleanly."""
    import subprocess

    from rich.console import Console

    # Set up a minimal git repo with a working-tree diff
    def _setup_git() -> str:
        subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@t.dev"], cwd=tmp_path, check=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=tmp_path, check=True)
        sample = tmp_path / "hello.py"
        sample.write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, text=True
        ).stdout.strip()
        sample.write_text("x = 2\ny = 3\n", encoding="utf-8")
        return sha

    base_sha = _setup_git()

    store = InMemoryStore()
    run = await store.create_run(
        RunRecord(
            id="run-diff01",
            title="Test diff & PR controls",
            repo_path=str(tmp_path),
            profile=RunProfile.FEATURE,
            base_commit=base_sha,
            integration_branch="fast",
            status=RunStatus.RUNNING,
            baseline_metrics={
                "mode": "fast",
                "turns": [{"role": "user", "text": "bump x to 2"}],
            },
        )
    )

    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(120, 38)) as pilot:
        await pilot.pause()
        app._new_run_page = False
        app.active_run_id = run.id
        await app._refresh_state(force=True)
        await pilot.pause()

        # Ongoing fast run flips #prompt-send into stop icon (■) + shows Mark Run Done
        send_btn = app.query_one("#prompt-send", Static)
        assert send_btn.has_class("-stop")
        assert "■" in str(send_btn.render())
        assert not app.query("#act-stop-turn")
        assert app.query_one("#act-mark-done", Static).display is True

        # Opening New Run immediately resets #prompt-send back to ▶ (never stuck on ■)
        app._open_new_run_page()
        await pilot.pause()
        assert not send_btn.has_class("-stop")
        assert "▶" in str(send_btn.render())

        # Return to the ongoing run and verify Diff tab
        app._new_run_page = False
        app.active_run_id = run.id
        await app._refresh_state(force=True)
        await pilot.pause()
        assert send_btn.has_class("-stop")

        # Switch to Diff tab and verify inline diff output
        app.action_set_tab("diff")
        await pilot.pause()
        c = Console(record=True, width=120)
        c.print(app.query_one("#live-board", Static).content)
        diff_txt = c.export_text()
        assert "hello.py" in diff_txt
        assert "-x = 1" in diff_txt
        assert "+x = 2" in diff_txt

        # Clicking ■ stop icon in #prompt-box keeps the run & Conversation history (does not delete)
        app.action_set_tab("overview")
        await pilot.pause()
        await pilot.click("#prompt-send")
        await pilot.pause()

        assert len(app.runs) == 1
        assert app.runs[0].status == RunStatus.COMPLETED
        assert app.runs[0].baseline_metrics.get("status_message") == "Turn stopped — ready to steer"
        assert len(app.runs[0].baseline_metrics.get("turns") or []) == 1

        # Completed run without PR URL hides Merge PR; once pr_url is set, shows Merge PR in #tab-row
        assert not app.query("#act-create-pr")
        assert app.query_one("#act-merge-pr", Static).display is False
        assert app.query_one("#action-bar").display is False

        await store.set_run_pr_url(run.id, "https://github.com/org/repo/pull/99")
        await app._refresh_state(force=True)
        await pilot.pause()

        assert app.query_one("#act-merge-pr", Static).display is True
        assert app.query_one("#action-bar").display is False


@pytest.mark.asyncio
async def test_tui_pr_video_toggle_persists_and_controls_fast_prompt(tmp_path: Path) -> None:
    """PR Video toggle persists demo.enabled in config.yaml and updates Fast Mode prompt."""
    from machina.config import detect_repo_config, load_config, save_config

    save_config(tmp_path, detect_repo_config(tmp_path))
    app = MachinaTUI(repo_path=tmp_path, store=InMemoryStore())  # type: ignore[arg-type]

    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        btn = app.query_one("#demo-video-btn", Static)
        assert app._demo_video_enabled is True
        assert "PR Video: ON" in str(btn.render())
        assert "VHS demo" in app._build_fast_prompt(RunProfile.FEATURE, "demo change")

        await pilot.click("#demo-video-btn")
        await pilot.pause()
        assert app._demo_video_enabled is False
        assert "PR Video: OFF" in str(btn.render())
        assert load_config(tmp_path).demo.enabled is False
        assert "skip recording a PR demo video" in app._build_fast_prompt(
            RunProfile.FEATURE, "demo change"
        )

        await pilot.click("#demo-video-btn")
        await pilot.pause()
        assert app._demo_video_enabled is True
        assert load_config(tmp_path).demo.enabled is True








