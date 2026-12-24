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
from machina.tui import MachinaTUI, cleanup_run_artifacts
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
        await app._refresh_state(force=True)
        await pilot.pause()

        assert app.pg_online is True
        assert len(app.active_tasks) == 3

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
        assert "58%" in board_text and "Building sprint" in board_text
        assert "@t3-mcp" in board_text

        def _board_text() -> str:
            c = Console(width=110, record=True)
            c.print(app.query_one("#live-board", Static).content)
            return c.export_text()

        await pilot.press("tab")
        await pilot.pause()
        assert app.active_tab == "stories"
        stories_text = _board_text()
        assert "API rate limiter" in stories_text
        assert "AC-1" in stories_text and "HTTP 429" in stories_text

        await pilot.click("#tab-report")
        await pilot.pause()
        assert app.active_tab == "report"
        from rich.console import Group

        assert isinstance(app.query_one("#live-board", Static).content, Group)
        report_text = _board_text()
        assert "Delivery Summary" in report_text
        assert "Add rate limiting" in report_text

        prompt = app.query_one("#prompt-input", Input)
        prompt.value = "/gates"
        await pilot.press("enter")
        await pilot.pause()
        gates_text = _board_text()
        assert "Definition of Ready" in gates_text
        assert "Definition of Done" in gates_text
        assert "Request-specific readiness criteria defined by the Planning Agent:" in gates_text
        assert "Request-specific completion criteria defined by the Planning Agent:" in gates_text
        assert "Sign-off: Passed — plan confirmed by user" in gates_text
        assert "Sign-off: Waiting for integration gate" in gates_text

        prompt.value = "/events"
        await pilot.press("enter")
        await pilot.pause()
        events_text = _board_text()
        assert "No events recorded yet." in events_text or "Details" in events_text

        prompt.value = "/status"
        await pilot.press("enter")
        await pilot.pause()
        buf2 = Console(width=100, record=True)
        buf2.print(app.query_one("#live-board", Static).content)
        assert "Implement parser" in buf2.export_text()

        prompt.value = "/help"
        await pilot.press("enter")
        await pilot.pause()

        log_text = str(app.query_one("#command-log", Static).render())
        assert "/approve" in log_text
        assert "/report" in log_text

        prompt.value = "/runs"
        await pilot.press("enter")
        await pilot.pause()

        runs_text = str(app.query_one("#command-log", Static).render())
        assert "run-tui-1" in runs_text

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

        await pilot.press("a", "b", "c")
        await pilot.pause()
        assert prompt.value == "abc"

        states = []
        for _ in range(5):
            states.append(prompt._cursor_visible)
            await pilot.pause(0.3)
        assert True in states and False in states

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
    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.pause()
        wide = str(app.query_one("#logo", Static).render())
        assert "███╗" in wide

    app2 = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    async with app2.run_test(size=(80, 32)) as pilot:
        await pilot.pause()
        med = str(app2.query_one("#logo", Static).render())
        assert "█▄ ▄█" in med

    app3 = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    async with app3.run_test(size=(55, 32)) as pilot:
        await pilot.pause()
        narrow = str(app3.query_one("#logo", Static).render())
        assert "M A C H I N A" in narrow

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
        run_a_line = next(start for start, _, rid in app._sidebar_run_lines if rid == "run-a")
        await pilot.click("#sidebar-content", offset=(2, run_a_line))
        await pilot.pause()

        bar = app.query_one("#action-bar")
        assert bar.display is True
        assert app.query_one("#act-approve") is not None
        assert app.query_one("#act-reject") is not None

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

        prompt.value = "/e"
        await pilot.pause()
        assert menu.display is True
        await pilot.click("#slash-opt-0")
        await pilot.pause()
        assert app.active_tab == "events"
        assert menu.display is False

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

        prompt.value = "Add health endpoint"
        await pilot.press("enter")
        await pilot.pause()
        assert app._selected_profile == RunProfile.FEATURE
        assert prompt.value == "Add health endpoint"
        assert "press Enter to start" in str(app.query_one("#command-log", Static).render())

        launched: list[tuple[str, str, str]] = []

        async def _fake_t3(repo: str, title: str, msg: str) -> str:
            launched.append((repo, title, msg))
            return "thread-plan-123"

        app._injected_t3_launcher = _fake_t3
        await pilot.press("enter")
        await pilot.pause()
        assert app._new_run_page is False
        assert app.query_one("#handoff-box").display is False
        assert len(launched) == 1
        assert launched[0][1].startswith("[plan:feature]")
        assert "machina_submit_plan" in launched[0][2]
        assert app._t3_plan_thread_id == "thread-plan-123"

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
        assert len(app.query("#act-run-t3")) == 0
        assert len(launched) == 2
        assert launched[1][1].startswith("[exec]")
        assert "machina_claim_task" in launched[1][2]
        assert "run-b" in launched[1][2]
        assert app.query_one("#action-bar").display is False

        assert not app.query("#act-stop-clear")
        await app._handle_slash_command("/stop")
        await pilot.pause()
        assert "run-b" not in store.runs
        assert "Stopped & cleared Beta fix" in str(app.query_one("#command-log", Static).render())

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

        await pilot.click("#prompt-attach")
        await pilot.pause()
        assert prompt.value == "/attach "
        assert prompt.has_focus is True

        prompt.value = "/attach mockup.png"
        await pilot.press("enter")
        await pilot.pause()
        assert bar.display is True
        assert app._attached_images == [img1.resolve()]
        chip0 = app.query_one("#att-chip-0", Static)
        assert "mockup.png" in str(chip0.render())

        prompt.value = "/attach missing.png"
        await pilot.press("enter")
        await pilot.pause()
        assert "Attach failed" in str(app.query_one("#command-log", Static).render())
        assert app._attached_images == [img1.resolve()]

        prompt.value = f'"{img2}"'
        await pilot.press("enter")
        await pilot.pause()
        assert app._attached_images == [img1.resolve(), img2.resolve()]
        assert app._pending_handoff is None
        chip1 = app.query_one("#att-chip-1", Static)
        assert "bug shot.jpg" in str(chip1.render())

        prompt.value = str(img1)
        await pilot.press("enter")
        await pilot.pause()
        assert len(app._attached_images) == 2

        await pilot.click("#att-chip-0")
        await pilot.pause()
        assert app._attached_images == [img2.resolve()]
        assert bar.display is True

        prompt.value = "/detach"
        await pilot.press("enter")
        await pilot.pause()
        assert app._attached_images == []
        assert bar.display is False

        prompt.value = "/attach mockup.png"
        await pilot.press("enter")
        await pilot.pause()
        assert app._attached_images == [img1.resolve()]

        launched_prompts: list[str] = []

        async def _fake_plan_launcher(repo: str, title: str, msg: str) -> str:
            del repo, title
            launched_prompts.append(msg)
            return "thread-img-1"

        app._injected_t3_launcher = _fake_plan_launcher
        await pilot.click("#prof-feature")
        await pilot.pause()
        prompt.value = "Match the mockup"
        await pilot.press("enter")
        await pilot.pause(0.2)

        assert len(launched_prompts) == 1
        assert f"Attached images:\n- {img1.resolve()}" in launched_prompts[0]
        assert app._attached_images == []
        assert bar.display is False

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
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    store = InMemoryStore()
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt-input", Input)
        bar = app.query_one("#attachments-bar")
        cmd_log = app.query_one("#command-log", Static)

        prompt.value = "Fix button spacing in header"
        await pilot.click("#prompt-attach")
        await pilot.pause()
        assert prompt.value == "Fix button spacing in header"
        assert prompt.has_focus is True
        assert "/attach <path>" in str(cmd_log.render())

        prompt.value = str(bracket_img)
        await pilot.press("enter")
        await pilot.pause()
        assert bar.display is True
        assert app._attached_images == [bracket_img.resolve()]
        chip0 = app.query_one("#att-chip-0", Static)
        assert "screen [1].png" in str(chip0.render())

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

        launched_prompts: list[str] = []

        async def _fake_plan_launcher(repo: str, title: str, msg: str) -> str:
            del repo, title
            launched_prompts.append(msg)
            return f"thread-hard-{len(launched_prompts)}"

        app._injected_t3_launcher = _fake_plan_launcher

        await pilot.click("#prof-feature")
        await pilot.pause()
        prompt.value = "Match screenshot"
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert len(launched_prompts) == 1
        assert f"Attached images:\n- {bracket_img.resolve()}" in launched_prompts[0]
        assert app._attached_images == []
        assert bar.display is False

        app._open_new_run_page()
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
            assert len(launched_prompts) == 1, raw
            assert app._attached_images == [], raw

        prompt.value = "Fix layout for banner.png"
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert len(launched_prompts) == 2
        assert "Fix layout for banner.png" in launched_prompts[1]

        app._open_new_run_page()
        await pilot.pause()
        await pilot.click("#prof-bugfix")
        await pilot.pause()
        prompt.value = "Fix bug in src/logo.png"
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert len(launched_prompts) == 3
        assert "Fix bug in src/logo.png" in launched_prompts[2]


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
    assert "Sign-off: Passed — plan confirmed by user" in out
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

    empty_app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    empty_out = _render(empty_app, base_run)
    assert "Definition of Ready" in empty_out
    assert "Request-specific readiness criteria defined by the Planning Agent:" in empty_out
    assert "The Planning Agent did not provide Definition of Ready items." in empty_out
    assert "Definition of Done" in empty_out
    assert "Request-specific completion criteria defined by the Planning Agent:" in empty_out
    assert "Integration" in empty_out
    assert "Before work starts, we confirm that:" not in empty_out

    planned_run = base_run.model_copy(
        update={
            "baseline_metrics": {
                "definition_of_ready": [
                    "Stories S1 AC-1 defines HTTP 429 response for the 11th request",
                    "Task DAG T1->T2 matches the rate-limit module and tests",
                ],
                "definition_of_done": [
                    "pytest tests/test_rate_limit.py passes inside Docker",
                    "Holdout test_ac_1 verifies the 429 JSON body",
                ],
            }
        }
    )
    planned_out = _render(empty_app, planned_run)
    assert "Stories S1 AC-1 defines HTTP 429 response for the 11th request" in planned_out
    assert "pytest tests/test_rate_limit.py passes inside Docker" in planned_out
    assert "Sign-off: Passed — plan confirmed by user · stories are ready to be worked on" in planned_out
    assert "Sign-off: Verification in progress — per-task results appear below" in planned_out
    assert "Work is broken into clear, ordered tasks with no conflicts" not in planned_out

    awaiting_run = planned_run.model_copy(update={"status": RunStatus.AWAITING_APPROVAL})
    awaiting_out = _render(empty_app, awaiting_run)
    assert "Sign-off: Ready for your review — click Confirm to mark stories ready" in awaiting_out
    assert "Sign-off: Waiting for your confirmation" in awaiting_out
    assert "Stories S1 AC-1 defines HTTP 429 response for the 11th request" in awaiting_out
    assert "○ Pending" in awaiting_out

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
    assert "Sign-off: Passed — plan confirmed by user" in dod_out
    assert "The app is healthy before changes begin" in dod_out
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
    assert "The Planning Agent did not provide Definition of Ready items." in out_dor_idle
    assert "Sign-off: Preparing plan for review…" in out_dor_idle
    assert "✦ " not in out_dor_idle
    assert "✓ " not in out_dor_idle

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
    assert "The Planning Agent did not provide Definition of Ready items." in out_dor_live
    assert "✦ " not in out_dor_live
    assert "Checking now…" not in out_dor_live

    app.active_events = list(reversed(app.active_events))
    assert app._live_check_states(GateType.DOR) == {
        "dag_validation": ("done", True),
        "baseline_test": ("done", False),
        "bugfix_red_first": ("running", None),
    }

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
    assert "✓ Quality & style standards are met" in out_dod
    assert "✓ Existing behavior is unbroken" in out_dod
    assert "T2 — Verifying task" not in out_dod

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
    assert "Changes merge cleanly into the integration branch" not in out_merge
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
    assert "Quality & style standards hold after integration" not in out_merge_live
    assert "Sign-off: Merging & verifying…" in out_merge_live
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
    assert "Changes merge cleanly into the integration branch" not in out_done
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
        "AC-2": ("pending", "Waiting for verification"),
        "AC-3": ("pending", "Waiting for verification"),
    }
    ac_app._shimmer_frame = 12
    assert ac_app._resolve_ac_proofs() == {
        "AC-1": ("verifying", "Checking acceptance criteria…"),
        "AC-2": ("pending", "Waiting for verification"),
        "AC-3": ("pending", "Waiting for verification"),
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
            styles.extend(
                str(span.style)
                for span in txt.spans
                if span.start <= idx and span.end >= end
            )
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

        for heading in ("SYSTEM", "ONGOING (4)", "COMPLETED (3)"):
            assert "bold #a78bfa" in _span_styles(rendered, heading)
        assert "tab" in str(app.query_one("#sidebar-keys", Static).render())

        assert "#f38ba8" in _span_styles(rendered, "offline")
        assert "#a6e3a1" in _span_styles(rendered, "online")
        assert app._sidebar_start_pg_line is not None
        lines = rendered.plain.split("\n")
        assert "Start Postgres" in lines[app._sidebar_start_pg_line]

        assert "✦" in rendered.plain
        assert "#c4b5fd" in _span_styles(rendered, "◆")
        assert "#a6e3a1" in _span_styles(rendered, "✓")
        assert "#f38ba8" in _span_styles(rendered, "✗")
        assert [rid for _, _, rid in app._sidebar_run_lines] == [r.id for r in runs]
        for start_line, end_line, rid in app._sidebar_run_lines:
            assert end_line == start_line + 1
            run = next(r for r in runs if r.id == rid)
            assert (run.title or rid) in lines[start_line]

        assert "#a78bfa" in _span_styles(rendered, "feature")
        assert "#fbbf24" in _span_styles(rendered, "bugfix")
        assert "#2dd4bf" in _span_styles(rendered, "optimize")

        keys_text = str(app.query_one("#sidebar-keys", Static).render())
        for key in ("tab", "^n", "^b", "^l", "^c"):
            assert key in keys_text

        frame_before = app._shimmer_frame
        app._tick_shimmer()
        assert app._shimmer_frame == frame_before + 1
        rendered_next = sb_widget.content
        assert isinstance(rendered_next, Text)
        assert "✧" in rendered_next.plain

        app.runs = [_mk_run("r-ok", "Done run", RunProfile.BUGFIX, RunStatus.COMPLETED)]
        app.active_run_id = "r-ok"
        frame_idle = app._shimmer_frame
        app._tick_shimmer()
        assert app._shimmer_frame == frame_idle

        app.runs = [
            _mk_run("r-ok", "Done run", RunProfile.BUGFIX, RunStatus.COMPLETED),
            _mk_run("r-fail", "Fail run", RunProfile.OPTIMIZE, RunStatus.FAILED),
            _mk_run("r-abt", "Abort run", RunProfile.FEATURE, RunStatus.ABORTED),
        ]
        app._update_sidebar()
        sb_after = sb_widget.content
        assert isinstance(sb_after, Text)
        sb_lines = sb_after.plain.split("\n")
        for _start_line, end_line, rid in app._sidebar_run_lines:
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

    assert out.count("Attempt 2 — Latest") == 3
    assert out.count("Attempt 1 — Previous attempt") == 3
    assert out.index("Attempt 2 — Latest") < out.index("Attempt 1 — Previous attempt")

    assert "Sign-off: Passed — plan confirmed by user" in out
    assert "Sign-off: Blocked" not in out
    assert "Sign-off: Complete & delivered" in out
    assert "Sign-off: Not ready" not in out
    assert "Sign-off: Integrated cleanly" in out
    assert "Sign-off: Integration failed" not in out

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
async def test_tui_plan_confirm_exec_activity_flow(tmp_path: Path) -> None:
    """Verify Plan -> Live Status -> Confirm -> Planned tick -> Executor dispatched -> Sprint."""
    from rich.console import Console

    store = InMemoryStore()
    dispatched: list[tuple[str, str]] = []

    async def _fake_launcher(repo: str, title: str, msg: str) -> str:
        del repo, msg
        dispatched.append((title, f"mcp:thread-{len(dispatched) + 1}"))
        return dispatched[-1][1]

    app = MachinaTUI(
        repo_path=tmp_path,
        store=store,  # type: ignore[arg-type]
        t3_launcher=_fake_launcher,
    )
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()

        def _board_text() -> str:
            c = Console(width=110, record=True)
            c.print(app.query_one("#live-board", Static).content)
            return c.export_text()

        await pilot.click("#prof-feature")
        await pilot.pause()
        prompt = app.query_one("#prompt-input", Input)
        prompt.value = "Add audit log export"
        await pilot.press("enter")
        await pilot.pause(0.2)

        assert len(dispatched) == 1
        assert dispatched[0][0].startswith("[plan:feature]")
        run = app._active_run()
        assert run is not None
        board_planning = _board_text()
        assert "Planning" in board_planning
        assert "Planning agent dispatched" in board_planning
        assert "✓ Planned" not in board_planning

        await store.update_run_status(run.id, RunStatus.AWAITING_APPROVAL)
        await app._refresh_state(force=True)
        await pilot.pause()
        board_wait = _board_text()
        assert "Awaiting confirmation" in board_wait
        assert "✓ Planned" not in board_wait
        assert app.query_one("#act-approve", Static).display is True
        assert not app.query_one("#act-approve", Static).has_class("-disabled")
        gates_console = Console(width=110, record=True)
        gates_console.print(app._build_gates_tab(app._active_run()))  # type: ignore[arg-type]
        gates_text = gates_console.export_text()
        assert "Sign-off: Ready for your review — click Confirm to mark stories ready" in gates_text
        assert "Waiting for your confirmation" not in gates_text

        await store.update_run_status(run.id, RunStatus.RUNNING)
        await app._dispatch_exec_for_run(run, ["T1"])
        await app._refresh_state(force=True)
        await pilot.pause()

        assert len(dispatched) == 2
        assert dispatched[1][0].startswith("[exec]")
        board_exec = _board_text()
        assert "✓ Planned" in board_exec
        assert "✓ Executor dispatched" in board_exec
        assert "Building sprint" in board_exec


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
        app._injected_t3_launcher = _fake_t3
        prompt = app.query_one("#prompt-input", Input)
        await pilot.click("#prof-feature")
        await pilot.pause()
        prompt.value = "Add instant ongoing run"
        await pilot.press("enter")
        await pilot.pause(0.2)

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
        assert "do NOT run any automated checks" in launched[0][2]

        sidebar_text = str(app.query_one("#sidebar-content", Static).render())
        assert "ONGOING (1)" in sidebar_text
        assert "planning" in sidebar_text


@pytest.mark.asyncio
async def test_tui_t3_thread_start_pipes_multiline_prompt_over_stdin(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import subprocess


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

        plan_run = await store.create_run(
            RunRecord(
                id="run-stdin-1",
                title="Add multiline stdin support",
                repo_path=str(tmp_path),
                profile=RunProfile.FEATURE,
                base_commit="deadbeef",
                integration_branch="pending",
                status=RunStatus.PLANNING,
            )
        )
        await app._dispatch_plan_for_run(plan_run, "Add multiline stdin support")
        assert len(t3_calls) == 1
        plan_cmd, plan_kwargs = t3_calls[0]
        assert plan_cmd[-3:] == ["--json", str(tmp_path), "-"]
        assert isinstance(plan_kwargs["input"], str) and "\n" in plan_kwargs["input"]
        assert "machina_submit_plan" in plan_kwargs["input"]
        assert plan_kwargs["encoding"] == "utf-8"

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

    store = InMemoryStore()
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()

        plan_run = await store.create_run(
            RunRecord(
                id="run-rev-1",
                title="Speed up TUI polling",
                repo_path=str(tmp_path),
                profile=RunProfile.OPTIMIZE,
                base_commit="abc1234",
                integration_branch="pending",
                status=RunStatus.PLANNING,
            )
        )

        await app._dispatch_plan_for_run(plan_run, "Speed up TUI polling")
        assert len(t3_calls) == 1
        assert t3_calls[0][1:3] == ["thread", "start"]
        assert app._t3_plan_thread_id == "thread-plan-1"

        await app._dispatch_plan_for_run(plan_run, "Add latency benchmark", is_revision=True)
        assert len(t3_calls) == 2
        assert t3_calls[1] == ["/fake/bin/t3", "thread", "send", "--json", "thread-plan-1", "-"]
        assert app._t3_plan_thread_id == "thread-plan-1"

        fail_send[0] = True
        await app._dispatch_plan_for_run(plan_run, "Also cover cache eviction", is_revision=True)
        assert len(t3_calls) == 4
        assert t3_calls[2] == ["/fake/bin/t3", "thread", "send", "--json", "thread-plan-1", "-"]
        assert t3_calls[3][1:3] == ["thread", "start"]
        assert app._t3_plan_thread_id == "thread-plan-4"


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

        store.version = 2
        store.tasks["run-opt-1"]["T1"] = store.tasks["run-opt-1"]["T1"].model_copy(
            update={"status_message": "Running benchmark..."}
        )
        await app._refresh_state()
        assert store.counts["list_tasks"] == before_details[1] + 1
        assert board_updates[0] == 1

        app._tick_shimmer()
        assert sb_updates[0] == 1
        assert board_updates[0] == 2

        docker_calls.clear()
        await app._handle_slash_command("/doctor")
        assert True in docker_calls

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

        first_store.fail_next = True  # type: ignore[attr-defined]
        await app._refresh_state()
        assert first_store.close_count == 1  # type: ignore[attr-defined]
        assert app._managed_store is None

        await app._refresh_state()
        assert len(created_stores) == 2
        second_store = created_stores[1]
        assert second_store.open_count == 1  # type: ignore[attr-defined]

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

        await app._show_handoff(RunProfile.FEATURE, "Add dark mode")
        assert app.query_one("#ho-thread", Input).value == "exec-saved-1"
        await app._handle_handoff_action("ho-send-t3", title_override="[run] Add dark mode")
        assert calls[0] == ["/fake/bin/t3", "thread", "send", "--json", "exec-saved-1", "-"]
        assert "Reused T3 Code thread" in str(app.query_one("#command-log", Static).render())

        await app._show_handoff(RunProfile.BUGFIX, "Fix crash")
        app.query_one("#ho-thread", Input).value = "exec-custom-7"
        await app._handle_handoff_action("ho-send-t3", title_override="[run] Fix crash")
        assert calls[1] == ["/fake/bin/t3", "thread", "send", "--json", "exec-custom-7", "-"]
        assert load_config(tmp_path).defaults.t3_exec_thread_id == "exec-custom-7"

        await app._show_handoff(RunProfile.FEATURE, "New module")
        app.query_one("#ho-thread", Input).value = "new"
        await app._handle_handoff_action("ho-send-t3", title_override="[run] New module")
        assert calls[2][1:3] == ["thread", "start"]
        assert load_config(tmp_path).defaults.t3_exec_thread_id == "exec-new-3"
        assert load_config(tmp_path).defaults.t3_plan_thread_id == "plan-saved-9"


@pytest.mark.asyncio
async def test_planning_agent_reuses_saved_plan_thread_across_new_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import subprocess

    from machina.config import detect_repo_config, load_config, save_config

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

    store = InMemoryStore()
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        plan_run = await store.create_run(
            RunRecord(
                id="run-reuse-1",
                title="Add reusable threads",
                repo_path=str(tmp_path),
                profile=RunProfile.FEATURE,
                base_commit="abc1234",
                integration_branch="pending",
                status=RunStatus.PLANNING,
            )
        )
        await app._dispatch_plan_for_run(plan_run, "Add reusable threads")

        t3_calls = [c for c in calls if c and c[0] == "/fake/bin/t3"]
        assert len(t3_calls) == 1
        assert t3_calls[0] == ["/fake/bin/t3", "thread", "send", "--json", "plan-global-1", "-"]
        assert load_config(tmp_path).defaults.t3_plan_thread_id == "plan-global-1"
        assert load_config(tmp_path).defaults.t3_exec_thread_id == "exec-global-2"


@pytest.mark.asyncio
async def test_thought_picker_uses_dynamic_t3_modes_and_persists_choice(tmp_path: Path) -> None:
    from textual.containers import Vertical

    from machina.config import detect_repo_config, load_config, save_config
    from machina.t3_catalog import T3ModelOption, T3ProviderOption

    cfg = detect_repo_config(tmp_path)
    cfg.defaults.t3_provider = "opencode"
    cfg.defaults.t3_model = "opencode-go/deepseek-v4.1-flash"
    cfg.defaults.t3_thought_level = "t3:default"
    save_config(tmp_path, cfg)
    catalog = [
        T3ProviderOption(
            instance_id="opencode",
            driver="opencode",
            display_name="OpenCode",
            models=(
                T3ModelOption(
                    slug="opencode-go/deepseek-v4.1-flash",
                    label="DeepSeek V4.1 Flash",
                    thinking_option_id="variant",
                    thinking_values=("t3:default", "low", "high", "max"),
                    thinking_default="t3:default",
                ),
            ),
        )
    ]
    app = MachinaTUI(
        repo_path=tmp_path,  # type: ignore[arg-type]
        store=InMemoryStore(),  # type: ignore[arg-type]
        t3_catalog=catalog,
    )

    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        assert app._t3_thought_option_id == "variant"
        assert app._t3_thought_level == "t3:default"
        assert "Think: Default" in str(app.query_one("#thought-picker-btn", Static).render())
        assert "Think" not in str(app.query_one("#sidebar-content", Static).render())
        assert "reasoning" in str(app.query_one("#thought-picker-header", Static).render())
        assert app.query_one("#thought-opt-0", Static).display is True
        assert "Default" in str(app.query_one("#thought-opt-0", Static).render())
        assert "Max" in str(app.query_one("#thought-opt-3", Static).render())
        assert app.query_one("#thought-opt-4", Static).display is False

        await pilot.click("#thought-picker-btn")
        assert app.query_one("#thought-picker-box", Vertical).display is True

        await pilot.click("#thought-opt-2")
        await pilot.pause()
        assert app._t3_thought_level == "high"
        assert app.query_one("#thought-picker-box", Vertical).display is False
        assert "Think: High" in str(app.query_one("#thought-picker-btn", Static).render())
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
    from machina.t3_catalog import T3ModelOption, T3ProviderOption

    cfg = detect_repo_config(tmp_path)
    cfg.defaults.t3_provider = "antigravity"
    cfg.defaults.t3_model = "gemini-helium"
    save_config(tmp_path, cfg)
    catalog = [
        T3ProviderOption(
            instance_id="antigravity",
            driver="antigravity",
            display_name="All models",
            models=(
                T3ModelOption(
                    slug="gemini-helium",
                    label="Gemini Helium",
                    thinking_option_id="thought_level",
                    thinking_values=("low", "medium", "high", "xhigh"),
                    thinking_default="medium",
                ),
            ),
        )
    ]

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

    store = InMemoryStore()
    app = MachinaTUI(
        repo_path=tmp_path,
        store=store,  # type: ignore[arg-type]
        t3_catalog=catalog,
    )
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()

        plan_run = await store.create_run(
            RunRecord(
                id="run-med-1",
                title="Test medium thinking",
                repo_path=str(tmp_path),
                profile=RunProfile.FEATURE,
                base_commit="abc1234",
                integration_branch="pending",
                status=RunStatus.PLANNING,
            )
        )
        await app._dispatch_plan_for_run(plan_run, "Test medium thinking")
        t3_calls = [c for c in calls if c and c[0] == "/fake/bin/t3"]
        assert "thought_level=medium" in t3_calls[0]

        await app._show_handoff(RunProfile.FEATURE, "Exec with medium thinking")
        app.query_one("#ho-thread", Input).value = "new"
        await app._handle_handoff_action("ho-send-t3", title_override="[run] Exec test")
        t3_calls = [c for c in calls if c and c[0] == "/fake/bin/t3"]
        assert "thought_level=medium" in t3_calls[1]


@pytest.mark.asyncio
async def test_tui_configures_existing_threads_with_dynamic_thinking_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from machina.config import detect_repo_config, save_config
    from machina.t3_catalog import T3ModelOption, T3ProviderOption

    cfg = detect_repo_config(tmp_path)
    cfg.defaults.t3_provider = "opencode"
    cfg.defaults.t3_model = "opencode-go/deepseek-v4.1-flash"
    cfg.defaults.t3_thought_level = "t3:default"
    cfg.defaults.t3_plan_thread_id = "plan-1"
    cfg.defaults.t3_exec_thread_id = "exec-2"
    save_config(tmp_path, cfg)
    catalog = [
        T3ProviderOption(
            instance_id="opencode",
            driver="opencode",
            display_name="OpenCode",
            models=(
                T3ModelOption(
                    slug="opencode-go/deepseek-v4.1-flash",
                    label="DeepSeek V4.1 Flash",
                    thinking_option_id="variant",
                    thinking_values=("t3:default", "low", "high", "max"),
                    thinking_default="t3:default",
                ),
            ),
        )
    ]

    calls: list[list[str]] = []

    def _fake_which(name: str) -> str | None:
        return "/fake/bin/t3" if name == "t3" else None

    def _fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

    monkeypatch.setattr("machina.tui.shutil.which", _fake_which)
    monkeypatch.setattr("machina.tui.subprocess.run", _fake_run)

    app = MachinaTUI(
        repo_path=tmp_path,
        store=InMemoryStore(),  # type: ignore[arg-type]
        t3_catalog=catalog,
    )
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        app._t3_thought_level = "high"
        await app._configure_t3_threads_for_model(
            "opencode", "opencode-go/deepseek-v4.1-flash"
        )
        assert len(calls) == 2
        for tid in ("plan-1", "exec-2"):
            cmd = next(c for c in calls if c[3] == tid)
            assert cmd[1:3] == ["thread", "configure"]
            assert cmd[4:6] == ["--provider", "opencode"]
            assert cmd[cmd.index("--option") + 1] == "variant=high"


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
    async with app.run_test(size=(110, 46)) as pilot:
        await pilot.pause()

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
            "tab-pr",
        ]

        sidebar = app.query_one("#sidebar")
        assert sidebar.query_one("#sb-new-run-btn") is not None
        assert sidebar.query_one("#sb-hide-btn") is not None
        assert not sidebar.query("#actions-group")
        assert sidebar.query_one("#sidebar-keys") is not None

        settings_group = sidebar.query_one("#settings-group")
        assert [c.id for c in settings_group.children] == [
            "provider-picker-btn",
            "provider-picker-box",
            "model-picker-btn",
            "model-picker-box",
            "thought-picker-btn",
            "thought-picker-box",
            "threads-picker-btn",
            "threads-picker-box",
            "demo-video-btn",
        ]

        sb_text = str(sidebar.query_one("#sidebar-content", Static).render())
        assert "Postgres" in sb_text
        assert "Docker" in sb_text
        assert "Model" not in sb_text
        assert "Think" not in sb_text
        assert "Plan" not in sb_text
        assert "Exec" not in sb_text
        assert "▾ ONGOING (1)" in sb_text
        assert "▸ COMPLETED (0)" in sb_text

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

        await pilot.click(
            "#sidebar-content",
            offset=(2, app._sidebar_ongoing_header_line),
        )
        await pilot.pause()
        assert app._ongoing_expanded is True
        assert "▾ ONGOING (1)" in str(sb_widget.render())

        top_sb_btn = app.query_one("#top-sidebar-btn", Static)
        assert "Open" in str(top_sb_btn.render())
        assert sidebar.display is True
        assert top_sb_btn.display is False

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

        await pilot.press("escape")
        await pilot.pause()
        assert app._selected_profile is None
        assert app._new_run_page is True
        assert guided_bar.display is True

        provider_box = app.query_one("#provider-picker-box", Vertical)
        model_box = app.query_one("#model-picker-box", Vertical)
        thought_box = app.query_one("#thought-picker-box", Vertical)
        threads_box = app.query_one("#threads-picker-box", Vertical)

        await pilot.click("#provider-picker-btn")
        await pilot.pause()
        assert provider_box.display is True

        await pilot.click("#model-picker-btn")
        await pilot.pause()
        assert model_box.display is True
        assert provider_box.display is False

        await pilot.click("#thought-picker-btn")
        await pilot.pause()
        assert thought_box.display is True
        assert model_box.display is False

        await pilot.click("#threads-picker-btn")
        await pilot.pause()
        assert threads_box.display is True
        assert thought_box.display is False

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

        await pilot.click("#fast-mode-btn")
        await pilot.click("#prof-bugfix")
        await pilot.pause()
        prompt = app.query_one("#prompt-input", Input)
        prompt.value = "fix sidebar padding"
        await pilot.press("enter")
        await pilot.pause()

        await pilot.click("#ho-send-t3")
        await pilot.pause()

        assert len(dispatched) == 1
        assert "[fast:bugfix]" in dispatched[0][1]
        assert "machina_submit_plan" not in dispatched[0][2]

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

        c1 = Console(record=True, width=120)
        c1.print(app.query_one("#live-board", Static).content)
        board_text = c1.export_text()
        assert "⚡ fix sidebar padding" in board_text
        assert "FAST" in board_text
        assert "Running fast burst" in board_text
        assert "Check DoR" not in board_text
        assert "Verify DoD" not in board_text
        assert app.query_one("#act-mark-done", Static).display is True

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

        c = Console(record=True, width=120)
        c.print(app.query_one("#live-board", Static).content)
        board = c.export_text()
        assert "Conversation" in board
        assert "Implemented initial feature cleanly." in board

        app._show("Temporary toast", ttl=0.05)
        assert "Temporary toast" in str(app.query_one("#command-log", Static).render())
        await pilot.pause(0.15)
        assert str(app.query_one("#command-log", Static).render()).strip() == ""

        revisions: list[tuple[str, str, str]] = []

        async def _fake_plan_revise(repo: str, title: str, msg: str) -> str:
            revisions.append((repo, title, msg))
            return "thread-plan-rev"

        app._injected_t3_launcher = _fake_plan_revise
        prompt = app.query_one("#prompt-input", Input)
        prompt.value = "add dark mode toggle too"
        await pilot.press("enter")
        await pilot.pause()

        assert len(revisions) == 1
        assert revisions[0][1].startswith("[revise]")
        assert "add dark mode toggle too" in revisions[0][2]
        assert app.runs[0].status == RunStatus.PLANNING
        assert not app.query("#act-propose-change")


@pytest.mark.asyncio
async def test_tui_diff_tab_stop_turn_and_pr_merge_controls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Diff tab renders readable inline git diff; Stop Turn preserves history; PR tab has controls."""
    import subprocess

    from rich.console import Console

    monkeypatch.setattr(
        "machina.tui._fetch_github_pr_details",
        lambda pr_url: (
            {
                "number": 99,
                "title": "Bump x and add y",
                "state": "OPEN",
                "isDraft": False,
                "url": pr_url,
                "body": "### Summary\n- bumps x to 2\n- adds y",
                "author": {"login": "tester"},
                "baseRefName": "main",
                "headRefName": "feat/bump-x",
                "additions": 2,
                "deletions": 1,
                "changedFiles": 1,
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "mergedAt": None,
                "reviewDecision": "",
                "statusCheckRollup": [],
                "reviews": [],
                "labels": [],
            },
            "",
        ),
    )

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

        send_btn = app.query_one("#prompt-send", Static)
        assert send_btn.has_class("-stop")
        assert "■" in str(send_btn.render())
        assert not app.query("#act-stop-turn")
        assert app.query_one("#act-mark-done", Static).display is True

        app._open_new_run_page()
        await pilot.pause()
        assert not send_btn.has_class("-stop")
        assert "▶" in str(send_btn.render())

        app._new_run_page = False
        app.active_run_id = run.id
        await app._refresh_state(force=True)
        await pilot.pause()
        assert send_btn.has_class("-stop")

        app.action_set_tab("diff")
        await pilot.pause()
        c = Console(record=True, width=120)
        c.print(app.query_one("#live-board", Static).content)
        diff_txt = c.export_text()
        assert "hello.py" in diff_txt
        assert "-x = 1" in diff_txt
        assert "+x = 2" in diff_txt

        app.action_set_tab("overview")
        await pilot.pause()
        await pilot.click("#prompt-send")
        await pilot.pause()

        assert len(app.runs) == 1
        assert app.runs[0].status == RunStatus.COMPLETED
        assert app.runs[0].baseline_metrics.get("status_message") == "Turn stopped — ready to steer"
        assert len(app.runs[0].baseline_metrics.get("turns") or []) == 1

        assert not app.query("#act-create-pr")
        assert app.query_one("#act-merge-pr", Static).display is False
        assert app.query_one("#action-bar").display is False

        await store.set_run_pr_url(run.id, "https://github.com/org/repo/pull/99")
        await app._refresh_state(force=True)
        await pilot.pause()
        assert app.query_one("#action-bar").display is False

        app.action_set_tab("pr")
        await pilot.pause()
        assert app.query_one("#action-bar").display is True
        assert app.query_one("#act-open-pr", Static).display is True
        assert app.query_one("#act-merge-pr", Static).display is True
        pr_console = Console(record=True, width=120)
        pr_console.print(app.query_one("#live-board", Static).content)
        pr_txt = pr_console.export_text()
        assert "#99" in pr_txt
        assert "Bump x and add y" in pr_txt
        assert "feat/bump-x → main" in pr_txt

        opened: list[str] = []

        async def _fake_open_pr(active: object = None) -> None:
            del active
            opened.append("https://github.com/org/repo/pull/99")

        monkeypatch.setattr(app, "_open_pr_in_browser", _fake_open_pr)
        await pilot.click("#act-open-pr")
        await pilot.pause()
        assert opened == ["https://github.com/org/repo/pull/99"]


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
        assert "dedicated subagent" in app._build_fast_prompt(RunProfile.FEATURE, "demo change")
        assert "actually launch and use" in app._build_fast_prompt(
            RunProfile.FEATURE, "demo change"
        )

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


@pytest.mark.asyncio
async def test_tui_dynamic_provider_and_model_picker_from_catalog(tmp_path: Path) -> None:
    """Providers/models come dynamically from T3 catalogue; choosing provider filters models."""
    from machina.config import load_config
    from machina.t3_catalog import T3ModelOption, T3ProviderOption

    catalog = [
        T3ProviderOption(
            instance_id="antigravity",
            driver="antigravity",
            display_name="All models",
            models=(
                T3ModelOption(slug="gemini-4-neon", label="Gemini Neon"),
                T3ModelOption(slug="gemini-helium", label="Gemini Helium"),
            ),
        ),
        T3ProviderOption(
            instance_id="opencode",
            driver="opencode",
            display_name="OpenCode",
            models=(
                T3ModelOption(
                    slug="opencode-go/deepseek",
                    label="DeepSeek Flash",
                    thinking_option_id="variant",
                    thinking_values=("t3:default", "low", "high", "max"),
                    thinking_default="t3:default",
                ),
                T3ModelOption(
                    slug="opencode-go/other",
                    label="Other Model",
                    thinking_option_id="variant",
                    thinking_values=("low", "high"),
                    thinking_default="high",
                ),
            ),
        ),
    ]
    app = MachinaTUI(
        repo_path=tmp_path,
        store=InMemoryStore(),  # type: ignore[arg-type]
        t3_catalog=catalog,
    )
    async with app.run_test(size=(110, 46)) as pilot:
        await pilot.pause()
        assert [p.instance_id for p in app._t3_catalog] == ["antigravity", "opencode"]

        await pilot.click("#provider-picker-btn")
        await pilot.pause()
        assert app.query_one("#provider-picker-box").display is True
        assert app.query_one("#provider-opt-0", Static).display is True
        assert "All models" in str(app.query_one("#provider-opt-0", Static).render())
        assert "OpenCode" in str(app.query_one("#provider-opt-1", Static).render())
        assert app.query_one("#provider-opt-2", Static).display is False

        await pilot.click("#provider-opt-1")
        await pilot.pause()
        assert app._t3_provider == "opencode"
        assert app._t3_model == "opencode-go/deepseek"
        assert "OpenCode" in str(app.query_one("#provider-picker-btn", Static).render())
        assert app._t3_thought_option_id == "variant"
        assert app._t3_thought_values == ("t3:default", "low", "high", "max")
        assert app._t3_thought_level == "t3:default"
        assert "Think: Default" in str(app.query_one("#thought-picker-btn", Static).render())

        await pilot.click("#model-picker-btn")
        await pilot.pause()
        assert "OpenCode" in str(app.query_one("#model-picker-header", Static).render())
        assert "DeepSeek Flash" in str(app.query_one("#model-opt-0", Static).render())
        assert "Other Model" in str(app.query_one("#model-opt-1", Static).render())
        assert app.query_one("#model-opt-2", Static).display is False

        await pilot.click("#model-opt-1")
        await pilot.pause()
        assert app._t3_model == "opencode-go/other"
        cfg = load_config(tmp_path)
        assert cfg.defaults.t3_provider == "opencode"
        assert cfg.defaults.t3_model == "opencode-go/other"
        assert app._t3_thought_values == ("low", "high")
        assert app._t3_thought_level == "high"
        assert "Think: High" in str(app.query_one("#thought-picker-btn", Static).render())
        assert app.query_one("#thought-opt-2", Static).display is False


@pytest.mark.asyncio
async def test_tui_long_model_names_truncate_instead_of_blank_rows(tmp_path: Path) -> None:
    """Long model slugs must stay visible in the narrow sidebar picker (clipped, not wrapped away)."""
    from textual.geometry import Region

    from machina.t3_catalog import T3ModelOption, T3ProviderOption

    catalog = [
        T3ProviderOption(
            instance_id="opencode",
            driver="opencode",
            display_name="OpenCode",
            models=(
                T3ModelOption(slug="openai/chat-latest", label="openai/chat-latest"),
                T3ModelOption(
                    slug="openai/gpt-5-search-api",
                    label="openai/gpt-5-search-api",
                ),
                T3ModelOption(slug="openai/gpt-5.2", label="openai/gpt-5.2"),
            ),
        )
    ]
    app = MachinaTUI(
        repo_path=tmp_path,
        store=InMemoryStore(),  # type: ignore[arg-type]
        t3_catalog=catalog,
    )
    async with app.run_test(size=(111, 42)) as pilot:
        await pilot.pause()
        await pilot.click("#model-picker-btn")
        await pilot.pause()
        for idx, expected in (
            (0, "openai/chat"),
            (1, "openai/gpt-5"),
            (2, "openai/gpt-5.2"),
        ):
            opt = app.query_one(f"#model-opt-{idx}", Static)
            strips = opt.render_lines(Region(0, 0, opt.region.width, opt.region.height))
            rendered = strips[0].text
            assert expected in rendered, rendered
            if idx < 2:
                assert "…" in rendered, rendered


@pytest.mark.asyncio
async def test_tui_merged_tasks_never_show_ready_for_pr(tmp_path: Path) -> None:
    """Tasks merge into the single run integration branch/PR; they should just show merged."""
    from rich.console import Console

    run = RunRecord(
        id="run-pr-label",
        title="Single PR per request",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc1234",
        integration_branch="machina/run-pr-label/integration",
        status=RunStatus.INTEGRATING,
    )
    app = MachinaTUI(repo_path=tmp_path, store=InMemoryStore())  # type: ignore[arg-type]
    app.active_tasks = [
        TaskRecord(
            run_id=run.id,
            id="T1",
            title="First task",
            allowed_files=["src/a.py"],
            status=TaskStatus.MERGED,
            status_message="Completed & merged",
        )
    ]
    console = Console(width=140, record=True)
    console.print(app._build_overview_tab(run))
    out = console.export_text()
    assert "ready for pr" not in out.lower()
    assert "merged into integration branch" in out
    assert "merged" in out


def test_tui_conversation_shows_planner_and_appended_executor_updates() -> None:
    """Conversation separates Planner from Executor and appends every milestone line."""
    from rich.console import Console

    run = RunRecord(
        id="run-convo-1",
        title="Conversation stream",
        repo_path="/tmp/demo",
        profile=RunProfile.FEATURE,
        base_commit="abc1234",
        integration_branch="machina/run-convo-1/integration",
        status=RunStatus.RUNNING,
        baseline_metrics={
            "turns": [
                {"role": "user", "text": "Fix the bug"},
                {
                    "role": "assistant",
                    "agent": "planner",
                    "model": "planner",
                    "text": "Plan is ready (2 stories, 2 tasks). Please review and click Confirm.",
                },
                {
                    "role": "status",
                    "agent": "executor",
                    "task_id": "T1",
                    "text": "Claimed T1 — starting implementation in worktree",
                },
                {
                    "role": "status",
                    "agent": "executor",
                    "task_id": "T1",
                    "text": "AC-1 verified: regression test passes",
                },
                {
                    "role": "status",
                    "agent": "executor",
                    "task_id": "T1",
                    "text": "Docker DoD passed — merging T1",
                },
                {
                    "role": "assistant",
                    "agent": "executor",
                    "model": "gemini-4-neon",
                    "task_id": "T1",
                    "text": "### Summary\nAll checks passed.",
                },
            ]
        },
    )
    app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    app._shimmer_frame = 4
    blocks = app._build_conversation_blocks(run)
    console = Console(width=120, record=True)
    for block in blocks:
        console.print(block)
    out = console.export_text()

    assert out.count("✦ Planner") == 1
    assert out.count("Executor") >= 1
    assert out.index("Plan is ready") < out.index("Claimed T1") < out.index("AC-1 verified")
    assert out.index("AC-1 verified") < out.index("Docker DoD passed") < out.index("All checks passed")


def test_tui_conversation_planner_updates_task_dividers_bullets_and_completed_dots() -> None:
    """Planner progress streams in Conversation; executor groups use dividers, bullets, and dots."""
    from rich.console import Console
    from rich.rule import Rule
    from rich.text import Text

    run = RunRecord(
        id="run-convo-2",
        title="Conversation grouping",
        repo_path="/tmp/demo",
        profile=RunProfile.FEATURE,
        base_commit="abc1234",
        integration_branch="machina/run-convo-2/integration",
        status=RunStatus.RUNNING,
        baseline_metrics={
            "turns": [
                {"role": "user", "text": "Fix the setup flow"},
                {"role": "status", "agent": "planner", "text": "Drafting user stories…"},
                {"role": "status", "agent": "planner", "text": "Planning T1: Create helper"},
                {
                    "role": "assistant",
                    "agent": "planner",
                    "model": "planner",
                    "text": "Plan is ready (1 story, 2 tasks). Please review and click Confirm.",
                },
                {
                    "role": "status",
                    "agent": "executor",
                    "task_id": "T1",
                    "text": "Claimed T1 — starting implementation…",
                },
                {
                    "role": "status",
                    "agent": "executor",
                    "task_id": "T1",
                    "text": "Verification failed on attempt 1/3 — fixing issues & retrying…",
                },
                {
                    "role": "status",
                    "agent": "executor",
                    "task_id": "T1",
                    "text": "Verified — ready to merge",
                },
                {
                    "role": "status",
                    "agent": "executor",
                    "task_id": "T2",
                    "text": "Claimed T2 — starting implementation…",
                },
            ]
        },
    )
    app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    app.active_tasks = [
        TaskRecord(run_id=run.id, id="T1", title="Create helper", status=TaskStatus.MERGED),
        TaskRecord(run_id=run.id, id="T2", title="Add tests", status=TaskStatus.IN_PROGRESS),
    ]
    blocks = app._build_conversation_blocks(run)
    console = Console(width=120, record=True)
    for block in blocks:
        console.print(block)
    out = console.export_text()

    assert "Drafting user stories" in out
    assert "Planning T1: Create helper" in out
    assert out.index("Drafting user stories") < out.index("Plan is ready")
    assert out.count("Executor") == 1
    assert sum(isinstance(block, Rule) for block in blocks) >= 1
    assert "● Claimed T1" in out
    assert "● Verification failed on attempt 1/3" in out
    assert "● Claimed T2" in out

    status_lines = [b for b in blocks if isinstance(b, Text) and "●" in b.plain]

    def _bullet_style(line: Text) -> str | None:
        for span in line.spans:
            if "●" in line.plain[span.start : span.end]:
                return span.style
        return None

    claimed_t1 = next(line for line in status_lines if "Claimed T1" in line.plain)
    failed_t1 = next(line for line in status_lines if "Verification failed" in line.plain)
    claimed_t2 = next(line for line in status_lines if "Claimed T2" in line.plain)
    assert _bullet_style(claimed_t1) == "#a6e3a1"
    assert _bullet_style(failed_t1) == "#f38ba8"
    assert _bullet_style(claimed_t2) == "#22d3ee"


def test_tui_overview_shows_planned_tasks_progressively() -> None:
    """Tasks appear in Overview as soon as the planner reports them (before submit)."""
    from rich.console import Console

    run = RunRecord(
        id="run-draft-1",
        title="Progressive tasks",
        repo_path="/tmp/demo",
        profile=RunProfile.FEATURE,
        base_commit="abc1234",
        integration_branch="machina/run-draft-1/integration",
        status=RunStatus.PLANNING,
        baseline_metrics={
            "planned_tasks": [
                {"id": "T1", "title": "Create setup helper"},
                {"id": "T2", "title": "Add setup tests"},
            ]
        },
    )
    app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    app.active_tasks = []
    c = Console(width=120, record=True)
    c.print(app._build_overview_tab(run))
    out = c.export_text()
    assert "T1" in out and "Create setup helper" in out
    assert "T2" in out and "Add setup tests" in out
    assert out.index("Create setup helper") < out.index("Add setup tests")
    assert "drafted" in out

    no_drafts = run.model_copy(update={"baseline_metrics": {}})
    c2 = Console(width=120, record=True)
    c2.print(app._build_overview_tab(no_drafts))
    assert "Planner is drafting tasks" in c2.export_text()


def test_tui_ac_retry_transitions_failed_to_retrying_to_verified() -> None:
    app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    app.active_stories = [
        Story(
            id="S1",
            run_id="run-retry-ac",
            title="Retry AC",
            story_text="Retry story",
            acceptance_criteria=[
                AcceptanceCriterion(id="AC-9", given="g", when="w", then="t"),
            ],
        )
    ]
    base_run = RunRecord(
        id="run-retry-ac",
        title="Retry",
        repo_path="/tmp/demo",
        profile=RunProfile.FEATURE,
        base_commit="abc1234",
        integration_branch="machina/run-retry-ac/integration",
        status=RunStatus.RUNNING,
    )

    def _proofs(texts: list[str]) -> dict[str, tuple[str, str]]:
        run = base_run.model_copy(
            update={
                "baseline_metrics": {
                    "turns": [
                        {"role": "status", "agent": "executor", "task_id": "T1", "text": t}
                        for t in texts
                    ]
                }
            }
        )
        return app._resolve_ac_proofs(run)

    failed = _proofs(["AC-9 failed: expected farewell machina"])
    assert failed["AC-9"][0] == "failed"
    assert "AC-9 failed" in failed["AC-9"][1]

    still_failed = _proofs(
        [
            "AC-9 failed: expected farewell machina",
            "Verification failed on attempt 1/3 — fixing issues & retrying…",
        ]
    )
    assert still_failed["AC-9"][0] == "failed"

    retrying = _proofs(
        [
            "AC-9 failed: expected farewell machina",
            "Verification failed on attempt 1/3 — fixing issues & retrying…",
            "Retrying quality & acceptance checks (attempt 2/3)…",
        ]
    )
    assert retrying["AC-9"][0] == "verifying"
    assert "Retrying" in retrying["AC-9"][1]

    passed = _proofs(
        [
            "AC-9 failed: expected farewell machina",
            "Verification failed on attempt 1/3 — fixing issues & retrying…",
            "Retrying quality & acceptance checks (attempt 2/3)…",
            "AC-9 verified: fixed return value",
        ]
    )
    assert passed["AC-9"][0] == "passed"
    assert "AC-9 verified" in passed["AC-9"][1]


def test_tui_dod_shows_retrying_after_failed_attempt() -> None:
    from rich.console import Console

    run = RunRecord(
        id="run-dod-retry",
        title="DoD retry",
        repo_path="/tmp/demo",
        profile=RunProfile.FEATURE,
        base_commit="abc1234",
        integration_branch="machina/run-dod-retry/integration",
        status=RunStatus.RUNNING,
        baseline_metrics={
            "definition_of_done": ["Unit test gate `pytest tests/test_x.py` passes (AC-1)."]
        },
    )
    app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    app.active_tasks = [
        TaskRecord(
            run_id=run.id,
            id="T1",
            title="Fix",
            status=TaskStatus.IN_PROGRESS,
            attempts=1,
            status_message="Verification failed on attempt 1/3 — fixing issues & retrying…",
        )
    ]
    app.active_gates = [
        GateRunRecord(
            id="g-retry",
            run_id=run.id,
            task_id="T1",
            gate_type=GateType.DOD,
            passed=False,
            checks=[
                CheckResult(
                    name="test",
                    command="pytest",
                    exit_code=1,
                    passed=False,
                    stdout="1 failed",
                )
            ],
        )
    ]
    c = Console(width=120, record=True)
    c.print(app._build_gates_tab(run))
    out = c.export_text()
    assert "Retrying" in out
    assert "Sign-off: Retrying after verification failure" in out


def test_tui_live_ac_proofs_update_per_ac_and_live_dod_items() -> None:
    """AC proofs tick as each AC is verified; DoD items become active/checked sequentially."""
    from rich.console import Console

    run = RunRecord(
        id="run-live-ac",
        title="Live ACs",
        repo_path="/tmp/demo",
        profile=RunProfile.FEATURE,
        base_commit="abc1234",
        integration_branch="machina/run-live-ac/integration",
        status=RunStatus.RUNNING,
        baseline_metrics={
            "definition_of_ready": ["RC-1 concrete readiness item"],
            "definition_of_done": [
                "T1 exports farewell() returning farewell machina (AC-1, AC-2).",
                "Unit test gate `pytest tests/test_farewell.py` passes (AC-3).",
            ],
            "turns": [
                {"role": "status", "agent": "executor", "task_id": "T1", "text": "AC-1 verified: farewell returns farewell machina"},
            ],
        },
    )
    app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    app.active_stories = [
        Story(
            id="S1",
            run_id=run.id,
            title="Farewell helper",
            story_text="Add farewell helper",
            acceptance_criteria=[
                AcceptanceCriterion(id="AC-1", given="g", when="w", then="t1"),
                AcceptanceCriterion(id="AC-2", given="g", when="w", then="t2"),
            ],
        )
    ]
    app.active_tasks = [
        TaskRecord(
            run_id=run.id,
            id="T1",
            title="Implement",
            status=TaskStatus.IN_PROGRESS,
            status_message="AC-1 verified; moving on to AC-2",
        )
    ]

    proofs = app._resolve_ac_proofs(run)
    assert proofs["AC-1"][0] == "passed"
    assert "AC-1 verified" in proofs["AC-1"][1]
    assert proofs["AC-2"][0] in ("verifying", "pending")

    stories_console = Console(width=120, record=True)
    app._shimmer_frame = 4
    stories_console.print(app._build_stories_tab(run))
    stories_txt = stories_console.export_text()
    assert "✓ AC-1" in stories_txt
    assert "Verified" in stories_txt

    gates_console = Console(width=120, record=True)
    gates_console.print(app._build_gates_tab(run))
    gates_txt = gates_console.export_text()
    assert "RC-1 concrete readiness item" in gates_txt
    assert "✓ Passed" in gates_txt
    assert "T1 exports farewell() returning farewell machina (AC-1, AC-2)." in gates_txt
    assert "✦ Verifying" in gates_txt
    assert "Unit test gate `pytest tests/test_farewell.py` passes (AC-3)." in gates_txt
    assert "○ Pending" in gates_txt


def test_shimmer_fixed_text_preserves_exact_text_and_animates() -> None:
    a = MachinaTUI._shimmer_text("Verifying AC-1 in Docker", 0, dots=False)
    b = MachinaTUI._shimmer_text("Verifying AC-1 in Docker", 11, dots=False)
    assert a.plain == "Verifying AC-1 in Docker"
    assert b.plain == "Verifying AC-1 in Docker"
    assert [s.style for s in a.spans] != [s.style for s in b.spans]
    cyan = MachinaTUI._shimmer_text("Verifying AC-1 in Docker", 0, dots=False, palette="cyan")
    assert cyan.plain == "Verifying AC-1 in Docker"
    assert [s.style for s in cyan.spans] != [s.style for s in a.spans]


@pytest.mark.asyncio
async def test_tui_new_run_from_completed_run_focuses_new_run_immediately(tmp_path: Path) -> None:
    """Starting a new run via + New Run from an old completed run focuses the new PLANNING run."""
    store = InMemoryStore()
    old_run = await store.create_run(
        RunRecord(
            id="run-old-done",
            title="old completed run",
            repo_path=str(tmp_path),
            profile=RunProfile.FEATURE,
            base_commit="abc1234",
            integration_branch="machina/run-old-done/integration",
            status=RunStatus.COMPLETED,
        )
    )
    dispatched: list[str] = []

    async def _fake_launcher(repo: str, title: str, prompt: str) -> str:
        dispatched.append(title)
        return "mcp:plan-thread-1"

    app = MachinaTUI(
        repo_path=tmp_path,
        store=store,  # type: ignore[arg-type]
        t3_launcher=_fake_launcher,
    )

    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        app.active_run_id = old_run.id
        app._new_run_page = False
        app.action_set_tab("diff")
        await pilot.pause()
        assert app.active_run_id == old_run.id
        assert app.active_tab == "diff"

        await pilot.click("#sb-new-run-btn")
        await pilot.pause()
        assert app._new_run_page is True
        assert app.active_run_id is None

        await pilot.click("#prof-feature")
        await pilot.pause()
        inp = app.query_one("#prompt-input", Input)
        inp.focus()
        inp.value = "fresh planning run"
        await pilot.press("enter")
        await pilot.pause(0.5)

        assert app._new_run_page is False
        assert app.active_run_id is not None
        assert app.active_run_id != old_run.id
        assert app.active_tab == "overview"
        assert app.query_one("#tab-overview", Static).has_class("-active")
        assert not app.query_one("#tab-diff", Static).has_class("-active")
        active = app._active_run()
        assert active is not None
        assert active.title == "fresh planning run"
        assert active.status == RunStatus.PLANNING
        assert len(dispatched) == 1

        bar = app.query_one("#action-bar")
        btn_confirm = app.query_one("#act-approve", Static)
        assert bar.display is False
        assert btn_confirm.display is False

        for tab in ("stories", "gates"):
            app.action_set_tab(tab)
            await pilot.pause()
            assert bar.display is False
            assert btn_confirm.display is False

        app.action_set_tab("diff")
        await pilot.pause()
        assert bar.display is False

        await store.update_run_status(active.id, RunStatus.AWAITING_APPROVAL)
        app.action_set_tab("stories")
        await app._refresh_state(force=True)
        await pilot.pause()
        assert bar.display is True
        assert btn_confirm.display is True
        assert not btn_confirm.has_class("-disabled")


def test_t3_terminal_mouse_fix_keeps_sgr_cell_coordinates(monkeypatch: pytest.MonkeyPatch) -> None:
    """In T3 Code's terminal, disable mode 2048/1016 pixel scaling and stay in SGR cell mode."""
    from textual import constants as textual_constants
    from textual import events
    from textual._xterm_parser import XTermParser
    from textual.drivers import linux_driver as ld

    from machina.tui import _install_t3_terminal_mouse_fix

    orig_smooth = textual_constants.SMOOTH_SCROLL
    orig_query = ld.LinuxDriver._query_in_band_window_resize
    orig_pixels = ld.LinuxDriver._enable_mouse_pixels

    try:
        monkeypatch.setenv("TERM_PROGRAM", "t3code")
        _install_t3_terminal_mouse_fix()

        assert textual_constants.SMOOTH_SCROLL is False

        # LinuxDriver must not emit ?2048$p or ?1016h after the fix.
        written: list[str] = []

        class _FakeDriver:
            _mouse = True
            _mouse_pixels = False

            def write(self, data: str) -> None:
                written.append(data)

        fake = _FakeDriver()
        ld.LinuxDriver._query_in_band_window_resize(fake)  # type: ignore[arg-type]
        ld.LinuxDriver._enable_mouse_pixels(fake)  # type: ignore[arg-type]
        assert written == []
        assert fake._mouse_pixels is False

        # XTermParser ignores mode 2048 report and keeps SGR cell coordinates 1:1.
        parser = XTermParser()
        mode_events = list(parser.feed("\x1b[?2048;2$y"))
        assert mode_events == []
        assert parser.mouse_pixels is False

        click_events = list(parser.feed("\x1b[<0;50;10M"))
        assert len(click_events) == 1
        assert isinstance(click_events[0], events.MouseDown)
        assert click_events[0].x == 49
        assert click_events[0].y == 9

        # Reassert helper explicitly turns off 2048/1016 and enables SGR cell mouse.
        app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
        app._driver = fake  # type: ignore[assignment]
        app._reassert_t3_terminal_mouse_mode()
        assert written == ["\x1b[?2048l\x1b[?1016l\x1b[?1000h\x1b[?1003h\x1b[?1006h"]
    finally:
        textual_constants.SMOOTH_SCROLL = orig_smooth  # type: ignore[misc]
        ld.LinuxDriver._query_in_band_window_resize = orig_query  # type: ignore[method-assign]
        ld.LinuxDriver._enable_mouse_pixels = orig_pixels  # type: ignore[method-assign]

def test_cleanup_run_artifacts_removes_only_target_run(tmp_path: Path) -> None:
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.dev"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
    (repo / "README.md").write_text("demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
    for branch in (
        "machina/run-del/T1",
        "machina/run-del/integration",
        "machina/run-keep/T1",
        "feature/unrelated",
    ):
        subprocess.run(["git", "branch", branch], cwd=repo, check=True, capture_output=True)

    target_wt = repo / ".machina" / "runs" / "run-del" / "worktrees" / "T1"
    target_wt.mkdir(parents=True)
    (target_wt / "partial.txt").write_text("working", encoding="utf-8")
    sibling_run = repo / ".machina" / "runs" / "run-keep" / "worktrees" / "T1"
    sibling_run.mkdir(parents=True)
    (sibling_run / "keep.txt").write_text("keep", encoding="utf-8")

    cleanup_run_artifacts(str(repo), "run-del")

    assert not (repo / ".machina" / "runs" / "run-del").exists()
    assert (sibling_run / "keep.txt").read_text(encoding="utf-8") == "keep"
    branches = set(
        subprocess.run(
            ["git", "for-each-ref", "--format=%(refname:short)", "refs/heads/"],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.splitlines()
    )
    assert "machina/run-del/T1" not in branches
    assert "machina/run-del/integration" not in branches
    assert "machina/run-keep/T1" in branches
    assert "feature/unrelated" in branches

    # Repeat, missing repo, None, and non-git paths are best-effort no-ops.
    cleanup_run_artifacts(repo, "run-del")
    cleanup_run_artifacts(repo / "missing-repo", "run-del")
    cleanup_run_artifacts(None, "run-del")
    non_git = tmp_path / "non-git"
    non_git.mkdir()
    cleanup_run_artifacts(non_git, "run-del")


@pytest.mark.asyncio
async def test_delete_completed_run_cleans_artifacts_and_falls_back(tmp_path: Path) -> None:
    store = InMemoryStore()
    runs = [
        RunRecord(
            id="run-active",
            title="Active planning",
            repo_path=str(tmp_path),
            profile=RunProfile.FEATURE,
            base_commit="abc1234",
            integration_branch="machina/run-active/integration",
            status=RunStatus.AWAITING_APPROVAL,
        ),
        RunRecord(
            id="run-done",
            title="Done run",
            repo_path=str(tmp_path),
            profile=RunProfile.BUGFIX,
            base_commit="abc1234",
            integration_branch="machina/run-done/integration",
            status=RunStatus.COMPLETED,
        ),
        RunRecord(
            id="run-fail",
            title="Failed run",
            repo_path=str(tmp_path),
            profile=RunProfile.OPTIMIZE,
            base_commit="abc1234",
            integration_branch="machina/run-fail/integration",
            status=RunStatus.FAILED,
        ),
        RunRecord(
            id="run-abort",
            title="Aborted run",
            repo_path=str(tmp_path),
            profile=RunProfile.FEATURE,
            base_commit="abc1234",
            integration_branch="machina/run-abort/integration",
            status=RunStatus.ABORTED,
        ),
    ]
    for run in runs:
        store.runs[run.id] = run
    store.stories["run-done"] = []
    store.tasks["run-done"] = {}
    store.gates["run-done"] = []
    store.events["run-done"] = []
    for run in runs:
        marker = tmp_path / ".machina" / "runs" / run.id / "marker.txt"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(run.id, encoding="utf-8")

    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app._new_run_page = False
        app.active_run_id = "run-active"
        await app._refresh_state(force=True)
        await pilot.pause()

        done = next(r for r in app.runs if r.id == "run-done")
        assert await app._delete_completed_run(done) is True
        assert "run-done" not in store.runs
        assert "run-done" not in store.stories
        assert "run-done" not in store.tasks
        assert "run-done" not in store.gates
        assert "run-done" not in store.events
        assert not (tmp_path / ".machina" / "runs" / "run-done").exists()
        assert (tmp_path / ".machina" / "runs" / "run-active" / "marker.txt").exists()
        assert app.active_run_id == "run-active"
        log = str(app.query_one("#command-log", Static).render())
        assert "✓ Deleted Done run" in log

        app.active_run_id = "run-fail"
        await app._refresh_state()
        await pilot.pause()
        failed = next(r for r in app.runs if r.id == "run-fail")
        assert await app._delete_completed_run(failed) is True
        assert "run-fail" not in store.runs
        assert not (tmp_path / ".machina" / "runs" / "run-fail").exists()
        assert app.active_run_id == "run-active"
        log = str(app.query_one("#command-log", Static).render())
        assert "✓ Deleted Failed run" in log

        aborted = next(r for r in app.runs if r.id == "run-abort")
        assert await app._delete_completed_run(aborted) is True
        assert "run-abort" not in store.runs
        assert not (tmp_path / ".machina" / "runs" / "run-abort").exists()
        assert app.active_run_id == "run-active"
        log = str(app.query_one("#command-log", Static).render())
        assert "✓ Deleted Aborted run" in log

        app.active_run_id = "run-active"
        await app._refresh_state()
        await pilot.pause()
        assert app.active_run_id == "run-active"
        assert len(app.runs) == 1


@pytest.mark.asyncio
async def test_delete_completed_run_clears_active_when_last_run_removed(tmp_path: Path) -> None:
    store = InMemoryStore()
    run = RunRecord(
        id="run-only",
        title="Only run",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc1234",
        integration_branch="machina/run-only/integration",
        status=RunStatus.COMPLETED,
    )
    store.runs[run.id] = run
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app._new_run_page = False
        app.active_run_id = run.id
        await app._refresh_state(force=True)
        await pilot.pause()
        rec = app.runs[0]
        assert await app._delete_completed_run(rec) is True
        assert app.runs == []
        assert app.active_run_id is None
        log = str(app.query_one("#command-log", Static).render())
        assert "✓ Deleted Only run" in log


@pytest.mark.parametrize(
    "status",
    [
        RunStatus.PLANNING,
        RunStatus.DOR_PENDING,
        RunStatus.DOR_FAILED,
        RunStatus.AWAITING_APPROVAL,
        RunStatus.RUNNING,
        RunStatus.INTEGRATING,
    ],
)
@pytest.mark.asyncio
async def test_delete_completed_run_rejects_non_terminal_statuses(
    tmp_path: Path, status: RunStatus
) -> None:
    store = InMemoryStore()
    run = RunRecord(
        id=f"run-{status.value}",
        title="Ongoing run",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc1234",
        integration_branch=f"machina/run-{status.value}/integration",
        status=status,
    )
    store.runs[run.id] = run
    marker = tmp_path / ".machina" / "runs" / run.id / "marker.txt"
    marker.parent.mkdir(parents=True)
    marker.write_text("keep", encoding="utf-8")
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app._new_run_page = False
        app.active_run_id = run.id
        await app._refresh_state(force=True)
        await pilot.pause()
        rec = next(r for r in app.runs if r.id == run.id)
        assert await app._delete_completed_run(rec) is False
        await pilot.pause()
        assert run.id in store.runs
        assert marker.exists()
        assert app.active_run_id == run.id
        log = str(app.query_one("#command-log", Static).render())
        assert "Only completed runs can be deleted." in log


@pytest.mark.asyncio
async def test_stop_and_clear_run_uses_shared_cleanup(tmp_path: Path) -> None:
    store = InMemoryStore()
    run = RunRecord(
        id="run-ongoing",
        title="Ongoing run",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc1234",
        integration_branch="machina/run-ongoing/integration",
        status=RunStatus.RUNNING,
    )
    store.runs[run.id] = run
    marker = tmp_path / ".machina" / "runs" / run.id / "marker.txt"
    marker.parent.mkdir(parents=True)
    marker.write_text("remove", encoding="utf-8")
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app._new_run_page = False
        app.active_run_id = run.id
        await app._refresh_state(force=True)
        await pilot.pause()
        rec = next(r for r in app.runs if r.id == run.id)
        await app._stop_and_clear_run(rec)
        await pilot.pause()
        assert run.id not in store.runs
        assert not (tmp_path / ".machina" / "runs" / run.id).exists()
        assert app.active_run_id is None
        log = str(app.query_one("#command-log", Static).render())
        assert "✓ Stopped & cleared Ongoing run" in log


@pytest.mark.asyncio
async def test_delete_completed_run_reports_store_failure_and_preserves_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = InMemoryStore()
    run = RunRecord(
        id="run-fail-db",
        title="Delete failure run",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc1234",
        integration_branch="machina/run-fail-db/integration",
        status=RunStatus.COMPLETED,
    )
    store.runs[run.id] = run

    async def _boom(_run_id: str) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(store, "delete_run", _boom)
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app._new_run_page = False
        app.active_run_id = run.id
        await app._refresh_state(force=True)
        await pilot.pause()
        rec = app.runs[0]
        assert await app._delete_completed_run(rec) is False
        await pilot.pause()
        assert run.id in store.runs
        assert app.active_run_id == run.id
        log = str(app.query_one("#command-log", Static).render())
        assert "Delete failed: db down" in log


def _trash_test_run(
    rid: str, title: str, profile: RunProfile, status: RunStatus, repo: Path
) -> RunRecord:
    return RunRecord(
        id=rid,
        title=title,
        repo_path=str(repo),
        profile=profile,
        base_commit="abc1234",
        integration_branch=f"machina/{rid}/integration",
        status=status,
    )


@pytest.mark.asyncio
async def test_completed_sidebar_rows_render_one_trash_icon_with_hit_zone(tmp_path: Path) -> None:
    from rich.text import Text

    store = InMemoryStore()
    runs = [
        _trash_test_run("r-run", "Active run", RunProfile.FEATURE, RunStatus.RUNNING, tmp_path),
        _trash_test_run("r-int", "Merging run", RunProfile.BUGFIX, RunStatus.INTEGRATING, tmp_path),
        _trash_test_run("r-dor", "DoR run", RunProfile.OPTIMIZE, RunStatus.DOR_PENDING, tmp_path),
        _trash_test_run(
            "r-app", "Approve run", RunProfile.FEATURE, RunStatus.AWAITING_APPROVAL, tmp_path
        ),
        _trash_test_run("r-ok", "Done run", RunProfile.BUGFIX, RunStatus.COMPLETED, tmp_path),
        _trash_test_run("r-fail", "Fail run", RunProfile.OPTIMIZE, RunStatus.FAILED, tmp_path),
        _trash_test_run("r-abt", "Abort run", RunProfile.FEATURE, RunStatus.ABORTED, tmp_path),
    ]
    for run in runs:
        store.runs[run.id] = run

    def _span_styles(txt: Text, needle: str) -> list[str]:
        styles: list[str] = []
        start = 0
        while True:
            idx = txt.plain.find(needle, start)
            if idx == -1:
                break
            end = idx + len(needle)
            styles.extend(
                str(span.style)
                for span in txt.spans
                if span.start <= idx and span.end >= end
            )
            start = idx + 1
        return styles

    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app.pg_online = False
        app.docker_version = "26.0"
        app.runs = runs
        app.active_run_id = "r-ok"
        app._completed_expanded = True
        app._update_sidebar(force=True)
        await pilot.pause()

        widget = app.query_one("#sidebar-content", Static)
        rendered = widget.content
        assert isinstance(rendered, Text)
        lines = rendered.plain.split("\n")
        lines_by_id = {rid: start for start, _end, rid in app._sidebar_run_lines}
        zones = app._sidebar_delete_zones
        assert [rid for _line, _cs, _ce, rid in zones] == ["r-ok", "r-fail", "r-abt"]
        for line_idx, col_start, col_end, rid in zones:
            assert line_idx == lines_by_id[rid]
            assert 0 <= col_start < col_end <= widget.region.width
            line = lines[line_idx]
            assert line.count("🗑") == 1
            assert line.rstrip().endswith("🗑")
            assert "#f38ba8" in _span_styles(rendered, "🗑")
        for rid in ("r-run", "r-int", "r-dor", "r-app"):
            line_idx = lines_by_id[rid]
            assert "🗑" not in lines[line_idx]
            assert all(zone_rid != rid for *_rest, zone_rid in zones)
        assert lines[lines_by_id["r-ok"] + 1] == "  bugfix"
        assert lines[lines_by_id["r-fail"] + 1] == "  optimize · failed"
        assert lines[lines_by_id["r-abt"] + 1] == "  feature · aborted"
        assert "ONGOING (4)" in rendered.plain
        assert "COMPLETED (3)" in rendered.plain

        app._completed_expanded = False
        app._update_sidebar(force=True)
        await pilot.pause()
        collapsed = app.query_one("#sidebar-content", Static).content
        assert isinstance(collapsed, Text)
        assert "🗑" not in collapsed.plain
        assert app._sidebar_delete_zones == []


@pytest.mark.asyncio
async def test_sidebar_trash_zone_bounds_align_with_rendered_glyph(tmp_path: Path) -> None:
    from rich.cells import cell_len
    from rich.text import Text

    store = InMemoryStore()
    runs = [
        _trash_test_run(
            "r-complete", "Short title", RunProfile.BUGFIX, RunStatus.COMPLETED, tmp_path
        ),
        _trash_test_run(
            "r-failed",
            "A very long failed run title that must fit inside the sidebar",
            RunProfile.OPTIMIZE,
            RunStatus.FAILED,
            tmp_path,
        ),
        _trash_test_run(
            "r-aborted", "Abort title", RunProfile.FEATURE, RunStatus.ABORTED, tmp_path
        ),
    ]
    for run in runs:
        store.runs[run.id] = run
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app._completed_expanded = True
        app._update_sidebar(force=True)
        await pilot.pause()
        widget = app.query_one("#sidebar-content", Static)
        rendered = widget.content
        assert isinstance(rendered, Text)
        lines = rendered.plain.split("\n")
        left_pad = widget.content_region.x - widget.region.x
        assert len(app._sidebar_delete_zones) == 3
        for zone_line, col_start, col_end, rid in app._sidebar_delete_zones:
            line = lines[zone_line]
            assert line.count("🗑") == 1
            glyph_idx = line.index("🗑")
            expected_start = left_pad + cell_len(line[:glyph_idx])
            assert col_start == expected_start
            assert col_start < col_end
            assert col_end == expected_start + cell_len("🗑")
            assert cell_len(line) <= widget.content_region.width
            assert rid in ("r-complete", "r-failed", "r-aborted")

        app._completed_expanded = False
        app._update_sidebar(force=True)
        await pilot.pause()
        collapsed = app.query_one("#sidebar-content", Static).content
        assert isinstance(collapsed, Text)
        assert "🗑" not in collapsed.plain
        assert app._sidebar_delete_zones == []


@pytest.mark.asyncio
async def test_completed_sidebar_trash_respects_six_item_limit_and_width(tmp_path: Path) -> None:
    from rich.cells import cell_len
    from rich.text import Text

    store = InMemoryStore()
    runs = [
        _trash_test_run(
            f"r-{idx}",
            f"Very long completed run title number {idx}",
            RunProfile.FEATURE,
            RunStatus.COMPLETED,
            tmp_path,
        )
        for idx in range(8)
    ]
    for run in runs:
        store.runs[run.id] = run
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app._completed_expanded = True
        app._update_sidebar(force=True)
        await pilot.pause()
        widget = app.query_one("#sidebar-content", Static)
        rendered = widget.content
        assert isinstance(rendered, Text)
        lines = rendered.plain.split("\n")
        assert "COMPLETED (8)" in rendered.plain
        assert len(app._sidebar_delete_zones) == 6
        for line_idx, _cs, _ce, _rid in app._sidebar_delete_zones:
            assert cell_len(lines[line_idx]) <= widget.content_region.width
        assert sum(1 for line in lines if "🗑" in line) == 6


@pytest.mark.asyncio
async def test_sidebar_trash_click_deletes_run_and_row_body_click_selects(tmp_path: Path) -> None:
    store = InMemoryStore()
    active = _trash_test_run(
        "r-active", "Active planning", RunProfile.FEATURE, RunStatus.AWAITING_APPROVAL, tmp_path
    )
    done_a = _trash_test_run("r-a", "Alpha done", RunProfile.BUGFIX, RunStatus.COMPLETED, tmp_path)
    done_b = _trash_test_run("r-b", "Beta done", RunProfile.OPTIMIZE, RunStatus.FAILED, tmp_path)
    for run in (active, done_a, done_b):
        store.runs[run.id] = run
    for rid in ("r-active", "r-a", "r-b"):
        marker = tmp_path / ".machina" / "runs" / rid / "marker.txt"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(rid, encoding="utf-8")

    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app._new_run_page = False
        app.active_run_id = "r-active"
        app._completed_expanded = True
        await app._refresh_state(force=True)
        app._update_sidebar(force=True)
        await pilot.pause()

        zone = next(z for z in app._sidebar_delete_zones if z[3] == "r-a")
        line_idx, col_start, _col_end, _rid = zone
        await pilot.click("#sidebar-content", offset=(col_start, line_idx))
        await pilot.pause()
        assert "r-a" not in store.runs
        assert not (tmp_path / ".machina" / "runs" / "r-a").exists()
        assert "r-b" in store.runs
        assert app.active_run_id == "r-active"
        assert "✓ Deleted Alpha done" in str(app.query_one("#command-log", Static).render())
        sidebar_text = str(app.query_one("#sidebar-content", Static).render())
        assert "Alpha done" not in sidebar_text
        assert "COMPLETED (1)" in sidebar_text
        assert all(z[3] != "r-a" for z in app._sidebar_delete_zones)

        zone_b = next(z for z in app._sidebar_delete_zones if z[3] == "r-b")
        body_line = zone_b[0]
        await pilot.click("#sidebar-content", offset=(2, body_line))
        await pilot.pause()
        assert "r-b" in store.runs
        assert app.active_run_id == "r-b"
        assert (tmp_path / ".machina" / "runs" / "r-b" / "marker.txt").exists()

        app._completed_expanded = False
        app._update_sidebar(force=True)
        await pilot.pause()
        assert app._sidebar_delete_zones == []
        await pilot.click("#sidebar-content", offset=(col_start, line_idx))
        await pilot.pause()
        assert "r-b" in store.runs


@pytest.mark.asyncio
async def test_sidebar_trash_click_deletes_active_run_falls_back_and_collapse_blocks_stale_click(
    tmp_path: Path,
) -> None:
    store = InMemoryStore()
    first_done = _trash_test_run(
        "r-first", "First done", RunProfile.BUGFIX, RunStatus.COMPLETED, tmp_path
    )
    ongoing = _trash_test_run(
        "r-ongoing", "Ongoing run", RunProfile.FEATURE, RunStatus.RUNNING, tmp_path
    )
    second_done = _trash_test_run(
        "r-second", "Second done", RunProfile.OPTIMIZE, RunStatus.FAILED, tmp_path
    )
    for run in (first_done, ongoing, second_done):
        store.runs[run.id] = run
    for rid in ("r-first", "r-ongoing", "r-second"):
        marker = tmp_path / ".machina" / "runs" / rid / "marker.txt"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(rid, encoding="utf-8")

    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app._new_run_page = False
        app.active_run_id = "r-first"
        app._completed_expanded = True
        await app._refresh_state(force=True)
        app._update_sidebar(force=True)
        await pilot.pause()

        first_zone = next(z for z in app._sidebar_delete_zones if z[3] == "r-first")
        line_idx, col_start, _col_end, _rid = first_zone
        await pilot.click("#sidebar-content", offset=(col_start, line_idx))
        await pilot.pause()
        assert "r-first" not in store.runs
        assert not (tmp_path / ".machina" / "runs" / "r-first").exists()
        assert store.runs.get("r-ongoing") is not None
        assert app.active_run_id == "r-ongoing"
        assert "✓ Deleted First done" in str(app.query_one("#command-log", Static).render())
        assert "COMPLETED (1)" in str(app.query_one("#sidebar-content", Static).render())

        second_zone = next(z for z in app._sidebar_delete_zones if z[3] == "r-second")
        old_line, old_col, _old_end, _rid = second_zone
        header_line = app._sidebar_completed_header_line
        assert header_line is not None
        await pilot.click("#sidebar-content", offset=(2, header_line))
        await pilot.pause()
        assert app._completed_expanded is False
        assert app._sidebar_delete_zones == []
        collapsed = str(app.query_one("#sidebar-content", Static).render())
        assert "🗑" not in collapsed
        await pilot.click("#sidebar-content", offset=(old_col, old_line))
        await pilot.pause()
        assert "r-second" in store.runs
        assert (tmp_path / ".machina" / "runs" / "r-second" / "marker.txt").exists()


@pytest.mark.asyncio
async def test_completed_sidebar_trash_fits_fast_title_within_width(tmp_path: Path) -> None:
    from rich.cells import cell_len
    from rich.text import Text

    store = InMemoryStore()
    fast_run = _trash_test_run(
        "r-fast",
        "A very long fast completed run title that should truncate cleanly",
        RunProfile.FEATURE,
        RunStatus.COMPLETED,
        tmp_path,
    ).model_copy(update={"baseline_metrics": {"mode": "fast"}})
    store.runs[fast_run.id] = fast_run
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app._completed_expanded = True
        app._update_sidebar(force=True)
        await pilot.pause()
        widget = app.query_one("#sidebar-content", Static)
        rendered = widget.content
        assert isinstance(rendered, Text)
        lines = rendered.plain.split("\n")
        assert len(app._sidebar_delete_zones) == 1
        line_idx, col_start, col_end, rid = app._sidebar_delete_zones[0]
        assert rid == "r-fast"
        line = lines[line_idx]
        assert "⚡" in line
        assert line.count("🗑") == 1
        assert cell_len(line) <= widget.content_region.width
        assert 0 < col_start < col_end <= widget.region.width
        assert line.rstrip().endswith("🗑")


@pytest.mark.asyncio
async def test_sidebar_delete_hit_helper_requires_zone_and_visibility(tmp_path: Path) -> None:
    from types import SimpleNamespace

    store = InMemoryStore()
    run = _trash_test_run(
        "r-hit", "Hit test run", RunProfile.FEATURE, RunStatus.COMPLETED, tmp_path
    )
    store.runs[run.id] = run
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app._completed_expanded = True
        app._update_sidebar(force=True)
        await pilot.pause()
        widget = app.query_one("#sidebar-content", Static)
        sidebar = app.query_one("#sidebar")
        region = widget.region
        line_idx, col_start, col_end, rid = app._sidebar_delete_zones[0]

        def _event(x: int, y: int) -> SimpleNamespace:
            return SimpleNamespace(screen_x=x, screen_y=y)

        inside_x = region.x + col_start
        inside_y = region.y + line_idx
        assert app._click_hits_sidebar_delete(_event(inside_x, inside_y)) == rid
        assert app._click_hits_sidebar_delete(_event(region.x + col_end, inside_y)) is None
        assert app._click_hits_sidebar_delete(_event(inside_x - 1, inside_y)) is None
        assert app._click_hits_sidebar_delete(_event(inside_x, region.y - 1)) is None

        sidebar.display = False
        assert app._click_hits_sidebar_delete(_event(inside_x, inside_y)) is None
        sidebar.display = True
        widget.display = False
        assert app._click_hits_sidebar_delete(_event(inside_x, inside_y)) is None
