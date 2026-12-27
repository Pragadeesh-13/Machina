"""Headless Textual pilot tests for the interactive Machina TUI."""

from __future__ import annotations

import sys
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

        prompt = app3.query_one("#prompt-input")
        prompt.value = "/help"
        await pilot.click("#prompt-send")
        await pilot.pause()
        assert "/approve" in str(app3.query_one("#command-log", Static).render())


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
        prompt = app.query_one("#prompt-input")
        bar = app.query_one("#attachments-bar")
        assert bar.display is False
        assert len(app.query("#prompt-attach")) == 0
        prompt_box_children = list(app.query_one("#prompt-box").children)
        assert [child.id for child in prompt_box_children] == ["prompt-send", "prompt-input"]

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
        prompt = app.query_one("#prompt-input")
        bar = app.query_one("#attachments-bar")
        cmd_log = app.query_one("#command-log", Static)
        assert len(app.query("#prompt-attach")) == 0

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
        assert "Threads 2/5" in str(app.query_one("#threads-picker-btn", Static).render())
        sidebar = str(app.query_one("#sidebar-content", Static).render())
        assert "plan-ui-1" not in sidebar
        assert "exec-ui-2" not in sidebar
        cfg = load_config(tmp_path)
        assert cfg.defaults.t3_plan_thread_id == "plan-ui-1"
        assert cfg.defaults.t3_exec_thread_id == "exec-ui-2"

        await pilot.click("#tp-plan-new")
        assert app._t3_plan_thread_id == ""
        assert "Threads 1/5" in str(app.query_one("#threads-picker-btn", Static).render())

        app.query_one("#tp-clear-both").scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click("#tp-clear-both")
        assert app._t3_plan_thread_id == ""
        assert app._t3_exec_thread_id == ""
        assert "Threads: new" in str(app.query_one("#threads-picker-btn", Static).render())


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
    from machina.git_sync import GitSyncStatus

    monkeypatch.setattr(
        "machina.tui.get_git_sync_status",
        lambda repo_path, fetch=True: GitSyncStatus(is_repo=False, branch=""),
    )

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
            "tab-conversation",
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
        assert app._ask_mode is True
        assert app._selected_profile is None
        await pilot.press("tab")
        await pilot.pause()
        assert app._ask_mode is False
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
            "prof-ask",
        ]
        assert app.query_one("#prof-ask").region.right <= guided_bar.region.right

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
        assert len(status_lines) == 5
        assert status_lines[0].startswith("Plan ")
        assert "idle" in status_lines[0]
        assert status_lines[1].startswith("Exec ")
        assert "running" in status_lines[1]
        assert status_lines[4].startswith("Ask ")
        assert "idle" in status_lines[4]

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
    """Fast Mode launches Feature/Bugfix/Optimize bursts straight to T3 without handoff box."""
    from textual.containers import Vertical

    dispatched: list[tuple[str, str, str]] = []

    async def _fake_launcher(repo: str, title: str, prompt_text: str) -> str:
        dispatched.append((repo, title, prompt_text))
        return "thread-fast-direct"

    app = MachinaTUI(
        repo_path=tmp_path,
        store=InMemoryStore(),  # type: ignore[arg-type]
        t3_launcher=_fake_launcher,
    )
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
        prompt = app.query_one("#prompt-input")
        prompt.value = "tweak sidebar spacing"
        await pilot.press("enter")
        await pilot.pause()

        handoff = app.query_one("#handoff-box", Vertical)
        assert handoff.display is False
        assert len(dispatched) == 1
        ho_prompt = dispatched[0][2]
        assert "Beyonder" in ho_prompt
        assert "Fast Mode Supreme Orchestrator" in ho_prompt
        assert "tweak sidebar spacing" in ho_prompt
        assert "ZERO test leakage" in ho_prompt

        await app._handle_slash_command("/fast off")
        await pilot.pause()
        assert app._fast_mode is False
        assert str(fast_btn.render()).strip() == "⚡ Fast"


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

        async def _fake_plan_revise(
            *,
            repo_path: object,
            title: str,
            prompt_text: str,
            **_: object,
        ) -> str:
            revisions.append((str(repo_path), title, prompt_text))
            return "thread-plan-rev"

        from machina.t3_runtime import T3ThreadRuntime, T3ThreadSnapshot

        app._injected_t3_runtime = T3ThreadRuntime(
            dispatch_fn=_fake_plan_revise,
            snapshot_fn=lambda tid: T3ThreadSnapshot(thread_id=tid, status="running"),
            interrupt_fn=lambda tids, **_: {t: True for t in tids},
        )
        prompt = app.query_one("#prompt-input")
        prompt.value = "add dark mode toggle too"
        await pilot.press("enter")
        await pilot.pause()

        assert len(revisions) == 1
        assert revisions[0][1].startswith("[plan:")
        assert "add dark mode toggle too" in revisions[0][2]
        assert app.runs[0].status == RunStatus.PLANNING
        assert not app.query("#act-propose-change")


@pytest.mark.asyncio
async def test_tui_pr_video_toggle_persists_and_controls_fast_prompt(tmp_path: Path) -> None:
    """PR Video toggle persists demo.enabled in config.yaml and updates Fast Mode prompt."""
    from machina.config import detect_repo_config, load_config, save_config

    save_config(tmp_path, detect_repo_config(tmp_path))
    app = MachinaTUI(repo_path=tmp_path, store=InMemoryStore())  # type: ignore[arg-type]

    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        btn = app.query_one("#demo-video-btn", Static)
        assert app._demo_video_enabled is False
        assert "PR Video: OFF" in str(btn.render())
        assert "skip recording a PR demo video" in app._build_fast_prompt(
            RunProfile.FEATURE, "demo change"
        )

        await pilot.click("#demo-video-btn")
        await pilot.pause()
        assert app._demo_video_enabled is True
        assert "PR Video: ON" in str(btn.render())
        assert load_config(tmp_path).demo.enabled is True
        fast_prompt = app._build_fast_prompt(RunProfile.FEATURE, "demo change")
        assert "same thread" in fast_prompt
        assert "do NOT spawn a separate/dedicated video-recording subagent" in fast_prompt
        assert "Recording PR video" in fast_prompt
        assert "Creating PR" in fast_prompt
        assert "actually launch and use" in fast_prompt

        await pilot.click("#demo-video-btn")
        await pilot.pause()
        assert app._demo_video_enabled is False
        assert load_config(tmp_path).demo.enabled is False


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
        ),
        TaskRecord(
            run_id=run.id,
            id="T2",
            title="Second task",
            allowed_files=["src/b.py"],
            depends_on=["T1"],
            status=TaskStatus.READY,
            status_message="Waiting for agent to claim",
        ),
    ]
    console = Console(width=140, record=True)
    console.print(app._build_overview_tab(run))
    out = console.export_text()
    assert "ready for pr" not in out.lower()
    assert "Completed & merged" in out
    assert "merged" in out
    assert "↳ depends on T1" in out


@pytest.mark.asyncio
async def test_tui_shows_recording_video_indicator(tmp_path: Path) -> None:
    """While PR video recording / PR creation runs, Activity and sidebar show indicators."""
    from rich.console import Console

    app = MachinaTUI(repo_path=tmp_path, store=InMemoryStore())  # type: ignore[arg-type]
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        for metrics, expected_activity, expected_sidebar in (
            (
                {"demo_recording": True, "demo_status": "Recording PR video…"},
                "Recording video",
                "● video",
            ),
            (
                {"pr_creating": True, "pr_status": "Creating PR…"},
                "Creating PR",
                "● PR",
            ),
        ):
            run = RunRecord(
                id="run-rec-vid",
                title="Record real feature video",
                repo_path=str(tmp_path),
                profile=RunProfile.FEATURE,
                base_commit="abc1234",
                integration_branch="machina/run-rec-vid/integration",
                status=RunStatus.INTEGRATING,
                baseline_metrics=metrics,
            )
            app.runs = [run]
            app.active_run_id = run.id
            app._update_sidebar(force=True)
            console = Console(width=140, record=True)
            console.print(app._build_overview_tab(run))
            overview = console.export_text()
            assert "Activity" in overview
            assert expected_activity in overview
            sidebar_text = str(app.query_one("#sidebar-content", Static).render())
            assert expected_sidebar in sidebar_text

        completed = RunRecord(
            id="run-rec-vid-done",
            title="Recorded feature video",
            repo_path=str(tmp_path),
            profile=RunProfile.FEATURE,
            base_commit="abc1234",
            integration_branch="machina/run-rec-vid/integration",
            status=RunStatus.COMPLETED,
            pr_url="https://github.com/org/repo/pull/1",
        )
        app.active_events = [
            EventRecord(run_id=completed.id, event_type="demos_recorded", payload={}),
            EventRecord(run_id=completed.id, event_type="run_completed", payload={}),
        ]
        console = Console(width=140, record=True)
        console.print(app._build_overview_tab(completed))
        done_overview = console.export_text()
        assert "Recorded PR video" in done_overview
        assert "Created PR" in done_overview
        activity_part = done_overview[done_overview.index("Activity") :]
        assert (
            activity_part.index("Integrated")
            < activity_part.index("Recorded PR video")
            < activity_part.index("Created PR")
            < activity_part.index("Completed")
        )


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

    assert out.count("✦ Plan Orchestrator") == 1
    assert out.count("Exec Orchestrator") >= 1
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
    assert out.count("Exec Orchestrator") == 1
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
    assert "Plan Orchestrator is drafting tasks" in c2.export_text()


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


@pytest.mark.skipif(sys.platform == "win32", reason="linux_driver requires termios (POSIX only)")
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
        assert len(written) == 1
        assert written[0].startswith("\x1b[?2048l\x1b[?1016l\x1b[?1000h\x1b[?1003h\x1b[?1006h")
        assert "\x1b[?1016h" not in written[0]
    finally:
        textual_constants.SMOOTH_SCROLL = orig_smooth  # type: ignore[misc]
        ld.LinuxDriver._query_in_band_window_resize = orig_query  # type: ignore[method-assign]
        ld.LinuxDriver._enable_mouse_pixels = orig_pixels  # type: ignore[method-assign]

@pytest.mark.asyncio
async def test_tui_planning_subagent_progress_in_activity_and_conversation(tmp_path: Path) -> None:
    """Worker-labelled planner updates render per-subagent progress in Activity and Conversation."""
    from rich.console import Console

    run = RunRecord(
        id="run-plan-fan",
        title="Fan-out planning",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc1234",
        integration_branch="pending",
        status=RunStatus.PLANNING,
        baseline_metrics={
            "plan_thread_id": "thread-plan-1",
            "status_message": "[holdouts AC-1..AC-2] Writing hidden tests…",
            "planning_workers": {
                "story S1": "Drafting story + ACs…",
                "contract": "Drafting interface contract…",
                "holdouts AC-1..AC-2": "Writing hidden tests…",
            },
            "turns": [
                {"role": "user", "text": "Plan this feature"},
                {
                    "role": "status",
                    "agent": "planner",
                    "text": "[lead] FAN OUT: story S1, contract, holdouts",
                },
                {
                    "role": "status",
                    "agent": "planner",
                    "text": "[story S1] Drafting story + ACs…",
                },
                {
                    "role": "status",
                    "agent": "planner",
                    "text": "[holdouts AC-1..AC-2] Writing hidden tests…",
                },
            ],
        },
    )
    app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    app.active_tasks = []
    app.active_events = []
    console = Console(width=140, record=True)
    console.print(app._build_overview_tab(run))
    activity = console.export_text()
    assert "Plan Orchestrator" in activity
    assert "%" in activity
    assert "0%" not in activity
    assert "Story agent" in activity
    assert "Drafting story + ACs" in activity
    assert "Drafting interface contract" in activity
    assert "Writing hidden tests…" in activity

    convo_console = Console(width=140, record=True)
    for block in app._build_conversation_blocks(run):
        convo_console.print(block)
    convo = convo_console.export_text()
    assert "▸ Plan Orchestrator" in convo
    assert "FAN OUT: story S1, contract, holdouts" in convo
    assert "▸ Story S1 agent" in convo
    assert "Drafting story + ACs…" in convo
    assert "▸ Holdouts AC-1..AC-2 agent" in convo
    assert "Writing hidden tests…" in convo
    assert "Planner" not in convo


@pytest.mark.asyncio
async def test_tui_planner_turns_never_mark_ac_proofs_verified(tmp_path: Path) -> None:
    """Planner status updates mentioning AC IDs and 'complete' must stay pending."""
    from machina.models import AcceptanceCriterion, Story

    run = RunRecord(
        id="run-ac-pending",
        title="Trash icon",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc1234",
        integration_branch="pending",
        status=RunStatus.AWAITING_APPROVAL,
        baseline_metrics={
            "turns": [
                {
                    "role": "status",
                    "agent": "planner",
                    "text": "[story S1] Story S1 planning complete: drafted AC-01",
                },
                {
                    "role": "status",
                    "agent": "planner",
                    "text": "[holdouts AC-01] Finished authoring holdout test for AC-01",
                },
            ],
        },
    )
    app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]
    app.active_stories = [
        Story(
            id="S1",
            run_id=run.id,
            title="Trash control",
            story_text="As a user I want a trash icon.",
            acceptance_criteria=[
                AcceptanceCriterion(
                    id="AC-01",
                    given="a completed run",
                    when="sidebar renders",
                    then="trash icon appears",
                )
            ],
        )
    ]
    app.active_gates = []
    app.active_events = []
    proofs = app._resolve_ac_proofs(run)
    assert proofs["AC-01"] == ("pending", "Waiting for verification")


@pytest.mark.asyncio
async def test_engine_blocks_all_mutations_and_streams_on_aborted_run(tmp_path: Path) -> None:
    """Once a run is aborted, no engine/MCP call may claim, verify, merge, approve, or stream."""
    from langgraph.checkpoint.memory import MemorySaver

    from machina.engine import MachinaEngine

    store = InMemoryStore()
    run = RunRecord(
        id="run-abort-guard-1",
        title="Aborted run",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc1234",
        integration_branch="machina/run-abort-guard-1/integration",
        status=RunStatus.ABORTED,
        baseline_metrics={
            "aborted_by_user": True,
            "status_message": "User aborted run",
            "turns": [{"role": "abort", "text": "User aborted run"}],
        },
    )
    store.runs[run.id] = run
    store.tasks[run.id] = {
        "T1": TaskRecord(
            run_id=run.id,
            id="T1",
            title="Some task",
            allowed_files=["src/a.py"],
            status=TaskStatus.VERIFIED,
            branch_name="machina/run-abort-guard-1/T1",
            worktree_path=str(tmp_path),
        )
    }

    engine = MachinaEngine(store, checkpointer=MemorySaver())  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="aborted"):
        await engine.claim_task(run.id, "T1")
    with pytest.raises(ValueError, match="aborted"):
        await engine.verify_task(run.id, "T1")
    with pytest.raises(ValueError, match="aborted"):
        await engine.merge_task(run.id, "T1")
    with pytest.raises(ValueError, match="aborted"):
        await engine.approve_run(run.id, approved=True)

    res_status = await engine.update_task_status(run.id, "T1", "Should not stream")
    assert res_status["aborted"] is True
    assert store.tasks[run.id]["T1"].status_message != "Should not stream"

    res_plan_task = await engine.report_plan_task(run.id, "T2", "Should not appear")
    assert res_plan_task["aborted"] is True

    res_out = await engine.record_run_output(run.id, "Should not append")
    assert res_out["aborted"] is True
    assert len(store.runs[run.id].baseline_metrics["turns"]) == 1

    res_fast = await engine.update_fast_status(run.id, "Still going?")
    assert res_fast["status_message"] == "User aborted run"

    res_done = await engine.complete_fast_run(run.id, "Done anyway")
    assert res_done["status"] == RunStatus.ABORTED.value
    assert store.runs[run.id].status == RunStatus.ABORTED


@pytest.mark.asyncio
async def test_tui_aborted_run_is_terminal_retires_threads_and_cannot_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Aborting a run stops threads, clears reused slots, stays out of ONGOING, and blocks resume."""
    from rich.console import Console

    from machina.config import detect_repo_config, load_config, save_config

    cfg = detect_repo_config(tmp_path)
    cfg.defaults.t3_plan_thread_id = "mcp:plan-1"
    cfg.defaults.t3_exec_thread_id = "mcp:exec-1"
    save_config(tmp_path, cfg)

    store = InMemoryStore()
    run = RunRecord(
        id="run-abort-tui-1",
        title="Trash icon run",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc1234",
        integration_branch="machina/run-abort-tui-1/integration",
        status=RunStatus.INTEGRATING,
        baseline_metrics={
            "plan_thread_id": "mcp:plan-1",
            "exec_thread_id": "mcp:exec-1",
            "turns": [{"role": "user", "text": "Add trash icon"}],
        },
    )
    store.runs[run.id] = run

    interrupted: list[list[str]] = []
    monkeypatch.setattr(
        "machina.tui.interrupt_t3_threads",
        lambda tids, reason="": interrupted.append(list(tids)) or {t: True for t in tids},
    )
    dispatched: list[tuple[str, str, str]] = []

    async def _fake_t3(repo: str, title: str, prompt: str) -> str:
        dispatched.append((repo, title, prompt))
        return "mcp:should-not-launch"

    app = MachinaTUI(
        repo_path=tmp_path,
        store=store,  # type: ignore[arg-type]
        t3_launcher=_fake_t3,
    )
    async with app.run_test(size=(120, 42)) as pilot:
        await pilot.pause()
        app._new_run_page = False
        app.active_run_id = run.id
        app._sync_guided_bar()
        await pilot.pause()
        assert app._t3_plan_thread_id == "mcp:plan-1"
        assert app._t3_exec_thread_id == "mcp:exec-1"

        await app._stop_turn_only(run)
        await pilot.pause()

        assert interrupted == [["mcp:plan-1", "mcp:exec-1"]]
        assert store.runs[run.id].status == RunStatus.ABORTED
        assert store.runs[run.id].baseline_metrics["aborted_by_user"] is True
        # Reused thread slots matching the aborted run are retired so future runs start fresh.
        assert app._t3_plan_thread_id == ""
        assert app._t3_exec_thread_id == ""
        reloaded = load_config(tmp_path)
        assert reloaded.defaults.t3_plan_thread_id is None
        assert reloaded.defaults.t3_exec_thread_id is None

        # Aborted run is terminal and never appears in ONGOING.
        ongoing, completed = app._partition_runs()
        assert all(r.id != run.id for r in ongoing)
        assert any(r.id == run.id for r in completed)

        # Prompt bar is read-only and continuing an aborted run is blocked.
        prompt = app.query_one("#prompt-input")
        assert "aborted" in prompt.placeholder.lower()
        await app._continue_active_run(store.runs[run.id], "keep going")
        await pilot.pause()
        assert dispatched == []
        assert store.runs[run.id].status == RunStatus.ABORTED

        # Even if a stale DB row had status=INTEGRATING with aborted_by_user=True,
        # Overview never renders shimmering "Integrating."
        stale = store.runs[run.id].model_copy(update={"status": RunStatus.INTEGRATING})
        assert app._is_completed_run(stale) is True
        console = Console(width=120, record=True)
        console.print(app._build_overview_tab(stale))
        rendered = console.export_text()
        assert "User aborted" in rendered
        assert "Integrating." not in rendered


async def test_tui_abort_launches_fresh_t3_helper_thread_for_failed_interrupts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When T3 refuses direct interrupt, abort starts a fresh helper thread with the IDs."""
    store = InMemoryStore()
    run = RunRecord(
        id="run-abort-helper-1",
        title="Trash icon helper run",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc1234",
        integration_branch="machina/run-abort-helper-1/integration",
        status=RunStatus.RUNNING,
        baseline_metrics={
            "plan_thread_id": "mcp:plan-live",
            "exec_thread_id": "mcp:exec-live",
            "turns": [{"role": "user", "text": "Add trash icon"}],
        },
    )
    store.runs[run.id] = run

    interrupted: list[list[str]] = []

    def _fake_interrupt(thread_ids: list[str], *, reason: str = "") -> dict[str, bool]:
        interrupted.append(list(thread_ids))
        return {"mcp:plan-live": False, "mcp:exec-live": True}

    monkeypatch.setattr("machina.tui.interrupt_t3_threads", _fake_interrupt)
    launched: list[tuple[str, str, str]] = []

    async def _fake_t3(repo: object, title: str, prompt: str) -> str:
        launched.append((str(repo), title, prompt))
        return "mcp:helper-stop-1"

    app = MachinaTUI(repo_path=tmp_path, store=store, t3_launcher=_fake_t3)
    async with app.run_test(size=(120, 42)) as pilot:
        await pilot.pause()
        app._new_run_page = False
        app.active_run_id = run.id
        await app._stop_turn_only(run)
        await pilot.pause()
        log_text = str(app.query_one("#command-log", Static).render())

    assert interrupted == [["mcp:plan-live", "mcp:exec-live"]]
    assert len(launched) == 1
    repo_arg, title, prompt = launched[0]
    assert repo_arg == str(tmp_path)
    assert "stop" in title.lower()
    assert "mcp:plan-live" in prompt
    assert "mcp:exec-live" not in prompt
    assert "t3_thread_interrupt" in prompt
    assert "mcp:helper-stop-1" in log_text
    assert store.runs[run.id].status == RunStatus.ABORTED


def test_dynamic_smooth_progress_is_monotonic_and_eased() -> None:
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    app = MachinaTUI(store=InMemoryStore())  # type: ignore[arg-type]

    # 1. Normal sprint: planning -> awaiting approval -> running -> completed never drops backwards
    run = RunRecord(
        id="run-prog-1",
        title="Smooth progress",
        repo_path="/tmp/demo",
        profile=RunProfile.FEATURE,
        base_commit="1234567890abcdef",
        integration_branch="feat/smooth",
        status=RunStatus.PLANNING,
        created_at=now - timedelta(seconds=20),
        updated_at=now,
        baseline_metrics={"title_generated": True, "planned_tasks": [{"id": "T1"}]},
    )
    p_plan, _ = app._pipeline_stages(run)
    assert 5 <= p_plan <= 22

    # Transition to AWAITING_APPROVAL with pending tasks must NOT drop backwards
    run = run.model_copy(update={"status": RunStatus.AWAITING_APPROVAL})
    app.active_tasks = [
        TaskRecord(run_id=run.id, id="T1", title="Task 1", status=TaskStatus.PENDING)
    ]
    p_wait, _ = app._pipeline_stages(run)
    assert p_wait >= p_plan

    # Running task advances smoothly over multiple ticks toward target
    run = run.model_copy(update={"status": RunStatus.RUNNING})
    app.active_tasks = [
        TaskRecord(
            run_id=run.id,
            id="T1",
            title="Task 1",
            status=TaskStatus.IN_PROGRESS,
            status_message="Implementing...",
            updated_at=now - timedelta(seconds=25),
        )
    ]
    p_run_1, _ = app._pipeline_stages(run)
    p_run_2, _ = app._pipeline_stages(run)
    assert p_run_1 >= p_wait
    assert p_run_2 >= p_run_1

    # Completed glides cleanly to 100%
    run = run.model_copy(update={"status": RunStatus.COMPLETED})
    app.active_tasks = [
        TaskRecord(run_id=run.id, id="T1", title="Task 1", status=TaskStatus.MERGED)
    ]
    pct = 0
    for _ in range(15):
        pct, _ = app._pipeline_stages(run)
    assert pct == 100

    # 2. Fast mode: advances dynamically with live turns and finishes at 100%
    fast_run = RunRecord(
        id="run-prog-fast",
        title="Fast smooth",
        repo_path="/tmp/demo",
        profile=RunProfile.FEATURE,
        base_commit="HEAD",
        integration_branch="fast",
        status=RunStatus.RUNNING,
        created_at=now - timedelta(seconds=15),
        updated_at=now,
        baseline_metrics={
            "mode": "fast",
            "turns": [{"role": "status", "text": "[tester T1] Drafting tests"}],
        },
    )
    f1, _ = app._pipeline_stages(fast_run)
    assert 10 <= f1 < 95
    fast_run = fast_run.model_copy(update={"status": RunStatus.COMPLETED})
    f_done = 0
    for _ in range(15):
        f_done, _ = app._pipeline_stages(fast_run)
    assert f_done == 100


@pytest.mark.asyncio
async def test_tui_multiline_paste_preserves_all_lines_and_bullets(tmp_path: Path) -> None:
    from textual import events

    store = InMemoryStore()
    launched_intents: list[str] = []

    async def _fake_plan_launcher(repo: str, title: str, msg: str) -> str:
        del repo, title
        launched_intents.append(msg)
        return "thread-ml-1"

    app = MachinaTUI(
        repo_path=tmp_path,
        store=store,  # type: ignore[arg-type]
        t3_launcher=_fake_plan_launcher,
    )
    multiline = (
        "Build HR analytics dashboard:\n"
        "- Attrition rate by department\n"
        "- Overtime vs satisfaction breakdown\n"
        "- Export CSV summary"
    )
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt-input")
        assert len(app.query("#prompt-preview")) == 0
        await pilot.click("#prof-feature")
        await pilot.pause()
        prompt.post_message(events.Paste(multiline))
        await pilot.pause()
        assert prompt.value == multiline
        assert int(prompt.styles.height.value) == 4
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert prompt.value == ""
        assert int(prompt.styles.height.value) == 1

    assert len(store.runs) == 1
    run = next(iter(store.runs.values()))
    turns = (run.baseline_metrics or {}).get("turns") or []
    assert turns and turns[0]["text"] == multiline


@pytest.mark.asyncio
async def test_tui_continue_completed_run_ui_and_state_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Continuing a COMPLETED run increments iteration, clears stale metrics, resets progress, and renders Round 2 UI."""
    from datetime import UTC, datetime, timedelta

    from rich.console import Console

    store = InMemoryStore()
    now = datetime.now(UTC)
    run = await store.create_run(
        RunRecord(
            id="run-cont-ui",
            title="Polish composer",
            repo_path=str(tmp_path),
            profile=RunProfile.FEATURE,
            base_commit="abc1234",
            integration_branch="feat/polish-composer",
            status=RunStatus.COMPLETED,
            created_at=now - timedelta(minutes=5),
            updated_at=now,
            baseline_metrics={
                "user_approved": True,
                "holdouts_status": "ready",
                "holdouts_ready_tasks": ["T1"],
                "orchestrator_tester_done": True,
                "planning_workers": {"t1": {"status": "done"}},
                "turns": [
                    {"role": "user", "text": "Initial prompt"},
                    {"role": "assistant", "text": "Round 1 done", "agent": "executor"},
                ],
            },
        )
    )
    from machina.models import TaskSpec

    await store.create_tasks(
        run.id,
        [TaskSpec(id="T1", title="Initial task")],
    )
    await store.update_task(run.id, "T1", status=TaskStatus.MERGED)

    launched: list[dict[str, object]] = []
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]

    def _fake_launch(run_id: str, **kwargs: object) -> None:
        launched.append({"run_id": run_id, **kwargs})

    monkeypatch.setattr(app, "_launch_langgraph_sprint", _fake_launch)

    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        app._new_run_page = False
        app.active_run_id = run.id
        app._display_pct[run.id] = 100.0
        await app._refresh_state(force=True)
        await pilot.pause()

        prompt = app.query_one("#prompt-input")
        assert "Round 2" in prompt.placeholder

        # Continue the completed run
        await app._continue_active_run(app._active_run(), "Add keyboard shortcut")  # type: ignore[arg-type]
        await pilot.pause()

        assert len(launched) == 1
        assert launched[0]["run_id"] == run.id
        assert launched[0]["auto_approve"] is False

        updated = await store.get_run(run.id)
        assert updated is not None
        assert updated.status == RunStatus.PLANNING
        m = updated.baseline_metrics or {}
        assert m["iteration"] == 2
        assert m.get("round_started_at")
        assert "user_approved" not in m
        assert "holdouts_status" not in m
        assert "orchestrator_tester_done" not in m
        assert "planning_workers" not in m
        assert any(t.get("role") == "divider" and t.get("text") == "Round 2" for t in m["turns"])
        assert app._display_pct.get(run.id, 0.0) < 100.0

        c = Console(record=True, width=120)
        c.print(app.query_one("#live-board", Static).content)
        board_text = c.export_text()
        assert "Round 2" in board_text

        c_sb = Console(record=True, width=40)
        c_sb.print(app.query_one("#sidebar-content", Static).content)
        assert "R2" in c_sb.export_text()


@pytest.mark.asyncio
async def test_tui_continue_completed_fast_run_reopens_and_renders_round_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Continuing a COMPLETED Fast Mode run reopens RUNNING, increments iteration, resets progress, and renders Round 2."""
    from datetime import UTC, datetime, timedelta

    from rich.console import Console

    store = InMemoryStore()
    now = datetime.now(UTC)
    run = await store.create_run(
        RunRecord(
            id="run-fast-ui-r2",
            title="Quick polish",
            repo_path=str(tmp_path),
            profile=RunProfile.FEATURE,
            base_commit="HEAD",
            integration_branch="fast",
            status=RunStatus.COMPLETED,
            created_at=now - timedelta(minutes=2),
            updated_at=now,
            baseline_metrics={
                "mode": "fast",
                "orchestrator_mode": "t3_langgraph_fast",
                "t3_thread_id": "thr-fast-saved",
                "orchestrator_workers": {"fast": {"status": "completed"}},
                "turns": [{"role": "user", "text": "Initial fast request"}],
            },
        )
    )

    launched_fast: list[dict[str, object]] = []
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]

    def _fake_launch_fast(run_id: str, **kwargs: object) -> None:
        launched_fast.append({"run_id": run_id, **kwargs})

    monkeypatch.setattr(app, "_launch_langgraph_fast", _fake_launch_fast)

    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        app._new_run_page = False
        app.active_run_id = run.id
        app._display_pct[run.id] = 100.0
        await app._refresh_state(force=True)
        await pilot.pause()

        prompt = app.query_one("#prompt-input")
        assert "Round 2" in prompt.placeholder

        await app._continue_active_run(app._active_run(), "Add subtle border glow")  # type: ignore[arg-type]
        await pilot.pause()

        assert len(launched_fast) == 1
        assert launched_fast[0]["run_id"] == run.id
        assert launched_fast[0]["existing_thread_id"] == "thr-fast-saved"

        updated = await store.get_run(run.id)
        assert updated is not None
        assert updated.status == RunStatus.RUNNING
        m = updated.baseline_metrics or {}
        assert m["iteration"] == 2
        assert m.get("round_started_at")
        assert "orchestrator_workers" not in m
        assert any(t.get("role") == "divider" and t.get("text") == "Round 2" for t in m["turns"])
        assert app._display_pct.get(run.id, 0.0) < 100.0

        c = Console(record=True, width=120)
        c.print(app.query_one("#live-board", Static).content)
        assert "Round 2" in c.export_text()


@pytest.mark.asyncio
async def test_tui_round2_confirm_bar_precedence_and_sidebar_resizer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 2 continuation auto-switches to Overview, shows Confirm/Reject even with pr_url, and sidebar resizer works."""
    from datetime import UTC, datetime, timedelta

    store = InMemoryStore()
    now = datetime.now(UTC)
    run = await store.create_run(
        RunRecord(
            id="run-r2-bar",
            title="Bin icon",
            repo_path=str(tmp_path),
            profile=RunProfile.FEATURE,
            base_commit="abc1234",
            integration_branch="feat/bin-icon",
            pr_url="https://github.com/org/repo/pull/40",
            status=RunStatus.COMPLETED,
            created_at=now - timedelta(minutes=3),
            updated_at=now,
            baseline_metrics={"turns": [{"role": "user", "text": "Round 1"}]},
        )
    )
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    monkeypatch.setattr(app, "_launch_langgraph_sprint", lambda *a, **kw: None)

    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        assert app.query_one("#sidebar-resizer", Static).display is True

        app._new_run_page = False
        app.active_run_id = run.id
        app.action_set_tab("report")
        await app._refresh_state(force=True)
        await pilot.pause()
        assert app.active_tab == "report"

        # Continuing from Report tab must auto-switch back to Overview
        await app._continue_active_run(app._active_run(), "Add toast")  # type: ignore[arg-type]
        await pilot.pause()
        assert app.active_tab == "overview"

        # When Round 2 reaches AWAITING_APPROVAL with existing pr_url, Confirm/Reject MUST show
        await store.update_run_status(run.id, RunStatus.AWAITING_APPROVAL)
        await app._refresh_state(force=True)
        await pilot.pause()
        assert app.query_one("#act-approve").display is True
        assert app.query_one("#act-reject").display is True
        assert "Plan ready:" in str(app.query_one("#action-label", Static).render())
        assert app.query_one("#prompt-send", Static).has_class("-stop") is False


@pytest.mark.asyncio
async def test_tui_paste_image_paths_preserve_draft_and_fallback(
    tmp_path: Path,
) -> None:
    from urllib.parse import quote

    from textual import events

    img1 = tmp_path / "shot.png"
    img2 = tmp_path / "screen two.jpg"
    notes = tmp_path / "notes.txt"
    img1.write_bytes(b"\x89PNG\r\n\x1a\nshot1")
    img2.write_bytes(b"\xff\xd8\xffshot2")
    notes.write_text("not an image", encoding="utf-8")

    store = InMemoryStore()
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt-input")
        bar = app.query_one("#attachments-bar")
        cmd_log = app.query_one("#command-log", Static)

        # Single pasted image path preserves existing draft text
        prompt.value = "Compare with "
        prompt.post_message(events.Paste(str(img1)))
        await pilot.pause()
        assert prompt.value == "Compare with "
        assert app._attached_images == [img1.resolve()]
        assert bar.display is True
        assert "🖼 shot.png ×" in str(app.query_one("#att-chip-0", Static).render())
        assert "Attached shot.png" in str(cmd_log.render())

        # Re-pasting same image via file:// URI reports already attached and does not duplicate
        prompt.post_message(events.Paste(f"file://{quote(str(img1))}"))
        await pilot.pause()
        assert app._attached_images == [img1.resolve()]
        assert "Already attached" in str(cmd_log.render())
        assert prompt.value == "Compare with "

        # Multiple newline-separated image paths (with duplicate) attach in first-seen order
        multi = f'"{img2}"\r\n{img1}\n{img2}'
        prompt.post_message(events.Paste(multi))
        await pilot.pause()
        assert app._attached_images == [img1.resolve(), img2.resolve()]
        assert prompt.value == "Compare with "
        assert "🖼 screen two.jpg ×" in str(app.query_one("#att-chip-1", Static).render())

        # Mixed valid image path + prose falls back to inline text paste (all-or-nothing)
        cmd_log.update("")
        prompt.value = ""
        mixed = f"{img1}\nFix this layout"
        prompt.post_message(events.Paste(mixed))
        await pilot.pause()
        assert prompt.value == mixed
        assert app._attached_images == [img1.resolve(), img2.resolve()]
        assert "Attach failed" not in str(cmd_log.render())

        # Multi-line prose paste inserts inline without attaching
        prompt.value = ""
        prose = "Build HR app\n- Item one\n- Item two"
        prompt.post_message(events.Paste(prose))
        await pilot.pause()
        assert prompt.value == prose
        assert app._attached_images == [img1.resolve(), img2.resolve()]

        # Non-existent image path and .txt file paste inline without attaching
        prompt.value = ""
        prompt.post_message(events.Paste(str(tmp_path / "missing.png")))
        await pilot.pause()
        assert prompt.value == str(tmp_path / "missing.png")
        assert "Attach failed" not in str(cmd_log.render())

        prompt.value = ""
        prompt.post_message(events.Paste(str(notes)))
        await pilot.pause()
        assert prompt.value == str(notes)
        assert app._attached_images == [img1.resolve(), img2.resolve()]


@pytest.mark.asyncio
async def test_tui_clipboard_image_paste_ctrl_v_empty_paste_and_submit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from textual import events

    import machina.tui as tui_mod

    clip1 = tmp_path / ".machina" / "attachments" / "pasted-111111111111.png"
    clip2 = tmp_path / ".machina" / "attachments" / "pasted-222222222222.png"
    clip1.parent.mkdir(parents=True, exist_ok=True)
    clip1.write_bytes(b"\x89PNGclip1")
    clip2.write_bytes(b"\x89PNGclip2")

    calls: list[Path] = []
    next_result: list[Path] = []

    def _fake_read_clipboard(dest_dir: Path) -> list[Path]:
        calls.append(dest_dir)
        return list(next_result)

    monkeypatch.setattr(tui_mod, "read_clipboard_image_paths", _fake_read_clipboard)

    store = InMemoryStore()
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        prompt = app.query_one("#prompt-input")
        bar = app.query_one("#attachments-bar")
        cmd_log = app.query_one("#command-log", Static)

        # Empty clipboard on empty paste shows informational message and leaves draft untouched
        next_result = []
        prompt.value = "Draft text"
        prompt.post_message(events.Paste(""))
        await pilot.pause()
        assert calls[-1] == tmp_path / ".machina" / "attachments"
        assert prompt.value == "Draft text"
        assert app._attached_images == []
        assert bar.display is False
        assert "No image found in clipboard" in str(cmd_log.render())

        # Empty bracketed paste with clipboard image attaches clip1
        next_result = [clip1]
        prompt.post_message(events.Paste(""))
        await pilot.pause()
        assert app._attached_images == [clip1.resolve()]
        assert prompt.value == "Draft text"
        assert bar.display is True
        assert f"🖼 {clip1.name} ×" in str(app.query_one("#att-chip-0", Static).render())
        assert f"Attached {clip1.name}" in str(cmd_log.render())

        # Ctrl+V with clipboard image attaches clip2
        next_result = [clip2]
        await pilot.press("ctrl+v")
        await pilot.pause()
        assert app._attached_images == [clip1.resolve(), clip2.resolve()]
        assert prompt.value == "Draft text"
        assert f"🖼 {clip2.name} ×" in str(app.query_one("#att-chip-1", Static).render())

        # Ctrl+V with empty clipboard keeps draft and existing attachments untouched
        next_result = []
        await pilot.press("ctrl+v")
        await pilot.pause()
        assert app._attached_images == [clip1.resolve(), clip2.resolve()]
        assert prompt.value == "Draft text"
        assert "No image found in clipboard" in str(cmd_log.render())

        # Click-to-remove works on pasted clipboard chip
        await pilot.click("#att-chip-0")
        await pilot.pause()
        assert app._attached_images == [clip2.resolve()]

        # Submit includes pasted clipboard attachment in Attached images section
        launched_prompts: list[str] = []

        async def _fake_plan_launcher(repo: str, title: str, msg: str) -> str:
            del repo, title
            launched_prompts.append(msg)
            return "thread-paste-1"

        app._injected_t3_launcher = _fake_plan_launcher
        await pilot.click("#prof-feature")
        await pilot.pause()
        prompt.value = "Implement from screenshot"
        await pilot.press("enter")
        await pilot.pause(0.2)

        assert len(launched_prompts) == 1
        assert f"Attached images:\n- {clip2.resolve()}" in launched_prompts[0]
        assert app._attached_images == []
        assert bar.display is False


@pytest.mark.asyncio
async def test_tui_sidebar_git_sync_status_and_non_repo_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typing import Any

    import machina.tui as tui_mod
    from machina.git_sync import GitSyncResult, GitSyncStatus

    status_box = [
        GitSyncStatus(is_repo=True, branch="main", ahead=1, behind=2, has_upstream=True)
    ]
    monkeypatch.setattr(
        tui_mod,
        "get_git_sync_status",
        lambda repo_path, fetch=True: status_box[0],
    )
    monkeypatch.setattr(
        tui_mod,
        "sync_git_branch",
        lambda repo_path: GitSyncResult(
            ok=False,
            action="none",
            message="Not a git repository.",
            status=status_box[0],
        ),
    )

    store = InMemoryStore()
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    notifications: list[tuple[str, str]] = []
    orig_notify = app.notify

    def _capture_notify(message: str, **kwargs: Any) -> None:
        notifications.append((str(message), str(kwargs.get("severity") or "information")))
        orig_notify(message, **kwargs)

    app.notify = _capture_notify  # type: ignore[method-assign]

    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause(0.2)
        sidebar_text = str(app.query_one("#sidebar-content", Static).render())
        assert "Docker" in sidebar_text
        assert "main ↓2 ↑1" in sidebar_text
        assert sidebar_text.index("Docker") < sidebar_text.index("main ↓2 ↑1")
        assert app._sidebar_git_sync_line is not None

        # Synced state
        status_box[0] = GitSyncStatus(
            is_repo=True, branch="main", ahead=0, behind=0, has_upstream=True
        )
        await app._refresh_git_sync(fetch=True)
        await pilot.pause()
        assert "main ✓" in str(app.query_one("#sidebar-content", Static).render())

        # Non-repo, detached, and no-upstream states (AC-1.4)
        for st, expected_label in [
            (GitSyncStatus(is_repo=False, branch="", error="not a repo"), "git (no repo)"),
            (GitSyncStatus(is_repo=True, branch="HEAD", has_upstream=False), "detached"),
            (
                GitSyncStatus(is_repo=True, branch="feature", has_upstream=False),
                "feature (no upstream)",
            ),
        ]:
            status_box[0] = st
            await app._refresh_git_sync(fetch=True)
            await pilot.pause()
            assert expected_label in str(app.query_one("#sidebar-content", Static).render())
            assert app._sidebar_git_sync_line is not None
            await pilot.click(
                "#sidebar-content", offset=(4, app._sidebar_git_sync_line)
            )
            await pilot.pause(0.2)
            assert app._git_syncing is False

        assert len(notifications) == 3
        assert all(sev == "error" for _, sev in notifications)


@pytest.mark.asyncio
async def test_tui_sidebar_git_sync_click_success_and_double_click_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    import machina.tui as tui_mod
    from machina.git_sync import GitSyncResult, GitSyncStatus

    initial = GitSyncStatus(
        is_repo=True, branch="main", ahead=1, behind=2, has_upstream=True
    )
    synced = GitSyncStatus(
        is_repo=True, branch="main", ahead=0, behind=0, has_upstream=True
    )
    gate = threading.Event()
    started = threading.Event()
    sync_calls = 0

    def _fake_status(repo_path: Path, fetch: bool = True) -> GitSyncStatus:
        return initial

    def _fake_sync(repo_path: Path) -> GitSyncResult:
        nonlocal sync_calls
        sync_calls += 1
        started.set()
        gate.wait(timeout=3.0)
        return GitSyncResult(
            ok=True,
            action="pull_and_push",
            message="Pulled 2 and pushed 1 commit(s) on main.",
            status=synced,
        )

    monkeypatch.setattr(tui_mod, "get_git_sync_status", _fake_status)
    monkeypatch.setattr(tui_mod, "sync_git_branch", _fake_sync)

    store = InMemoryStore()
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    notifications: list[tuple[str, str]] = []
    app.notify = lambda msg, **kw: notifications.append(  # type: ignore[method-assign]
        (str(msg), str(kw.get("severity") or "information"))
    )

    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause(0.2)
        git_line = app._sidebar_git_sync_line
        assert git_line is not None
        assert "main ↓2 ↑1" in str(app.query_one("#sidebar-content", Static).render())

        # First click triggers background sync and shows syncing indicator
        await pilot.click("#sidebar-content", offset=(4, git_line))
        await pilot.pause(0.05)
        assert started.wait(timeout=2.0)
        assert app._git_syncing is True
        assert "main ↻" in str(app.query_one("#sidebar-content", Static).render())

        # Second click while syncing is ignored (AC-1.5)
        await pilot.click("#sidebar-content", offset=(4, git_line))
        await pilot.pause(0.05)
        assert sync_calls == 1

        # Release background sync and verify UI refreshes and notifies (AC-1.2)
        gate.set()
        await pilot.pause(0.25)
        assert app._git_syncing is False
        assert "main ✓" in str(app.query_one("#sidebar-content", Static).render())
        assert notifications == [
            ("Pulled 2 and pushed 1 commit(s) on main.", "information")
        ]


@pytest.mark.asyncio
async def test_tui_sidebar_git_sync_click_failure_toast_and_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import machina.tui as tui_mod
    from machina.git_sync import GitSyncResult, GitSyncStatus

    behind_status = GitSyncStatus(
        is_repo=True, branch="main", ahead=0, behind=2, has_upstream=True
    )
    monkeypatch.setattr(
        tui_mod, "get_git_sync_status", lambda repo_path, fetch=True: behind_status
    )
    monkeypatch.setattr(
        tui_mod,
        "sync_git_branch",
        lambda repo_path: GitSyncResult(
            ok=False,
            action="pull",
            message="Pull failed: error: Your local changes would be overwritten",
            status=behind_status,
        ),
    )

    store = InMemoryStore()
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    notifications: list[tuple[str, str]] = []
    app.notify = lambda msg, **kw: notifications.append(  # type: ignore[method-assign]
        (str(msg), str(kw.get("severity") or "information"))
    )

    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause(0.2)
        git_line = app._sidebar_git_sync_line
        assert git_line is not None
        await pilot.click("#sidebar-content", offset=(4, git_line))
        await pilot.pause(0.25)
        assert app._git_syncing is False
        assert "main ↓2" in str(app.query_one("#sidebar-content", Static).render())
        assert notifications == [
            ("Pull failed: error: Your local changes would be overwritten", "error")
        ]


@pytest.mark.asyncio
async def test_tui_composer_vertical_spacing_with_attachment(tmp_path: Path) -> None:
    img = tmp_path / "preview.png"
    img.write_bytes(b"\x89PNGpreview")

    store = InMemoryStore()
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        await pilot.click("#prof-feature")
        await pilot.pause()
        app._attached_images = [img.resolve()]
        await app._refresh_attachments_bar()
        await pilot.pause()

        guided = app.query_one("#guided-bar")
        att = app.query_one("#attachments-bar")
        prompt_box = app.query_one("#prompt-box")

        assert guided.display is True
        assert att.display is True
        assert att.region.y - (guided.region.y + guided.region.height) == 1
        assert prompt_box.region.y - (att.region.y + att.region.height) == 1


@pytest.mark.asyncio
async def test_tui_user_turn_persists_attachments_and_renders_filenames(
    tmp_path: Path,
) -> None:
    from rich.console import Console

    img = tmp_path / "pasted-a72c3fb097f1.png"
    img.write_bytes(b"\x89PNGimg")

    store = InMemoryStore()
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    app._launch_langgraph_sprint = lambda *args, **kwargs: None  # type: ignore[method-assign]

    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        app._attached_images = [img.resolve()]
        await app._refresh_attachments_bar()
        await app._start_guided_run(RunProfile.FEATURE, "Fix sidebar layout")
        await pilot.pause()

        assert app.active_run_id is not None
        created = await store.get_run(app.active_run_id)
        assert created is not None
        turns = (created.baseline_metrics or {}).get("turns") or []
        assert len(turns) == 1
        assert turns[0]["role"] == "user"
        assert "Fix sidebar layout" in turns[0]["text"]
        assert f"Attached images:\n- {img.resolve()}" in turns[0]["text"]

        # Follow-up turn also persists formatted attachment section (AC-3.1)
        app._attached_images = [img.resolve()]
        await app._refresh_attachments_bar()
        await app._continue_active_run(created, "Also update spacing")
        await pilot.pause()

        updated = await store.get_run(created.id)
        assert updated is not None
        turns2 = (updated.baseline_metrics or {}).get("turns") or []
        assert turns2[-1]["role"] == "user"
        assert "Also update spacing" in turns2[-1]["text"]
        assert f"Attached images:\n- {img.resolve()}" in turns2[-1]["text"]

        # Rendering shows prompt + 🖼 <filename> (AC-3.2)
        console = Console(width=100, force_terminal=False, no_color=True)
        with console.capture() as cap:
            for blk in app._build_conversation_blocks(updated):
                console.print(blk)
        rendered = cap.get()
        assert "You ◂" in rendered
        assert "Fix sidebar layout" in rendered
        assert "Also update spacing" in rendered
        assert "🖼 pasted-a72c3fb097f1.png" in rendered

        # Empty prompt body with attachment still renders 🖼 <filename>
        # (including Windows backslash paths on POSIX hosts)
        empty_body_run = updated.model_copy(
            update={
                "baseline_metrics": {
                    "turns": [
                        {
                            "role": "user",
                            "text": f"Attached images:\n- {img.resolve()}",
                        },
                        {
                            "role": "user",
                            "text": "Fix button\n\nAttached images:\n- D:\\tmp\\win-only.png",
                        },
                    ]
                }
            }
        )
        with console.capture() as cap_empty:
            for blk in app._build_conversation_blocks(empty_body_run):
                console.print(blk)
        rendered_empty = cap_empty.get()
        assert "You ◂" in rendered_empty
        assert "🖼 pasted-a72c3fb097f1.png" in rendered_empty
        assert "🖼 win-only.png" in rendered_empty
        assert "D:\\tmp\\win-only.png" not in rendered_empty


@pytest.mark.asyncio
async def test_tui_plan_revision_interrupt_persists_divider_and_user_turn(
    tmp_path: Path,
) -> None:
    from typing import Any

    img = tmp_path / "revise.png"
    img.write_bytes(b"\x89PNGrevise")

    store = InMemoryStore()
    run = RunRecord(
        id="run-rev-1",
        title="Plan Revision Run",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc123",
        integration_branch="machina/run-rev-1",
        status=RunStatus.AWAITING_APPROVAL,
        baseline_metrics={"turns": [{"role": "user", "text": "Initial intent"}]},
    )
    await store.create_run(run)

    launched: list[dict[str, Any]] = []
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]

    async def _fake_has_interrupt(rid: str) -> bool:
        return rid == run.id

    def _fake_launch(rid: str, **kwargs: Any) -> None:
        launched.append({"rid": rid, **kwargs})

    app._has_sprint_interrupt = _fake_has_interrupt  # type: ignore[method-assign]
    app._launch_langgraph_sprint = _fake_launch  # type: ignore[method-assign]

    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        app.active_run_id = run.id
        app._attached_images = [img.resolve()]
        await app._refresh_attachments_bar()
        await app._submit_plan_revision(run, "Split auth task into two")
        await pilot.pause()

        saved = await store.get_run(run.id)
        assert saved is not None
        turns = (saved.baseline_metrics or {}).get("turns") or []
        assert turns[-2] == {"role": "divider", "text": "Plan Revision"}
        assert turns[-1]["role"] == "user"
        assert "Split auth task into two" in turns[-1]["text"]
        assert f"Attached images:\n- {img.resolve()}" in turns[-1]["text"]
        assert len(launched) == 1
        assert launched[0]["resume_value"]["action"] == "revise"
        assert "Split auth task into two" in launched[0]["resume_value"]["feedback"]


@pytest.mark.asyncio
async def test_tui_permanent_stop_confirm_lock_resizer_arrow_and_live_steering(
    tmp_path: Path,
) -> None:
    """Verify permanent Stop button, instant Confirm lock/hide, resizer ↔ arrow, and live mid-plan steering."""
    import asyncio
    from types import SimpleNamespace
    from typing import Any

    from textual import events

    store = InMemoryStore()
    run = RunRecord(
        id="run-ux-5",
        title="UX Upgrade",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc123",
        integration_branch="machina/run-ux-5",
        status=RunStatus.PLANNING,
        baseline_metrics={
            "iteration": 1,
            "plan_thread_id": "t3-plan-live",
            "turns": [{"role": "user", "text": "Initial plan request"}],
        },
    )
    await store.create_run(run)

    steered_calls: list[dict[str, Any]] = []

    class _FakeRuntime:
        async def dispatch(self, **kwargs: Any) -> Any:
            steered_calls.append(kwargs)
            return SimpleNamespace(thread_id=kwargs.get("existing_thread_id") or "t3-plan-live")

    app = MachinaTUI(repo_path=tmp_path, store=store, t3_runtime=_FakeRuntime())  # type: ignore[arg-type]

    confirm_calls = 0
    confirm_gate = asyncio.Event()

    async def _slow_confirm(_active: RunRecord) -> None:
        nonlocal confirm_calls
        confirm_calls += 1
        await confirm_gate.wait()

    app._confirm_plan_via_langgraph = _slow_confirm  # type: ignore[method-assign]

    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        app._new_run_page = False
        app.active_run_id = run.id
        await app._refresh_state(force=True)
        await pilot.pause()

        # 1. During PLANNING: Stop button is visible, #prompt-send stays ▶ (not -stop)
        assert app.query_one("#act-stop-run", Static).display is True
        assert app.query_one("#prompt-send", Static).has_class("-stop") is False

        # Live mid-planning steer sends to warm plan_thread_id without bumping Round 2
        prompt = app.query_one("#prompt-input")
        prompt.value = "Also add dark mode toggle"
        await prompt.action_submit()
        await pilot.pause()
        assert len(steered_calls) == 1
        assert steered_calls[0]["existing_thread_id"] == "t3-plan-live"
        assert "LIVE STEERING UPDATE" in steered_calls[0]["prompt_text"]
        saved_after_steer = await store.get_run(run.id)
        assert saved_after_steer is not None
        assert (saved_after_steer.baseline_metrics or {}).get("iteration") == 1
        assert any(
            t.get("text") == "Plan Steer"
            for t in ((saved_after_steer.baseline_metrics or {}).get("turns") or [])
        )

        # 2. During AWAITING_APPROVAL: Confirm, Reject, AND Stop are all visible
        await store.update_run_status(run.id, RunStatus.AWAITING_APPROVAL)
        await app._refresh_state(force=True)
        await pilot.pause()
        assert app.query_one("#act-approve", Static).display is True
        assert app.query_one("#act-reject", Static).display is True
        assert app.query_one("#act-stop-run", Static).display is True

        # Clicking Confirm hides both buttons immediately and blocks double-clicks
        t_first = asyncio.create_task(app._run_contextual_action("act-approve"))
        await asyncio.sleep(0)
        assert app.query_one("#act-approve", Static).display is False
        assert app.query_one("#act-reject", Static).display is False
        await app._run_contextual_action("act-approve")  # duplicate click ignored
        confirm_gate.set()
        await t_first
        assert confirm_calls == 1

        # 3. During RUNNING: Stop button stays visible, #prompt-send stays ▶
        await store.update_run_status(run.id, RunStatus.RUNNING)
        await app._refresh_state(force=True)
        await pilot.pause()
        assert app.query_one("#act-stop-run", Static).display is True
        assert app.query_one("#prompt-send", Static).has_class("-stop") is False

        # 4. When COMPLETED: Stop button hides
        await store.update_run_status(run.id, RunStatus.COMPLETED)
        await app._refresh_state(force=True)
        await pilot.pause()
        assert app.query_one("#act-stop-run", Static).display is False

        # 5. Sidebar resizer hover shows ↔ and clears on leave
        resizer = app.query_one("#sidebar-resizer", Static)
        reg = resizer.region
        move_over = events.MouseMove(
            widget=app,
            x=reg.x,
            y=reg.y,
            delta_x=0,
            delta_y=0,
            button=0,
            shift=False,
            meta=False,
            ctrl=False,
            screen_x=reg.x,
            screen_y=reg.y,
        )
        app.on_mouse_move(move_over)
        assert resizer.has_class("-hover") is True
        assert "↔" in str(resizer.render())
        move_out = events.MouseMove(
            widget=app,
            x=0,
            y=0,
            delta_x=0,
            delta_y=0,
            button=0,
            shift=False,
            meta=False,
            ctrl=False,
            screen_x=0,
            screen_y=0,
        )
        app.on_mouse_move(move_out)
        assert resizer.has_class("-hover") is False
        assert "↔" not in str(resizer.render())


@pytest.mark.asyncio
async def test_tui_fast_mode_active_placeholder_and_stop_button(tmp_path: Path) -> None:
    """Active Fast Mode runs show in-progress placeholder + Stop button; completed Fast runs show Round 2."""
    store = InMemoryStore()
    run = RunRecord(
        id="run-fast-ph",
        title="Fast Placeholder",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc123",
        integration_branch="fast",
        status=RunStatus.RUNNING,
        baseline_metrics={"mode": "fast", "iteration": 1},
    )
    await store.create_run(run)
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]

    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        app._new_run_page = False
        app.active_run_id = run.id
        await app._refresh_state(force=True)
        await pilot.pause()

        prompt = app.query_one("#prompt-input")
        assert "in progress" in prompt.placeholder.lower()
        assert "Round 2" not in prompt.placeholder
        assert app.query_one("#act-stop-run", Static).display is True

        await store.update_run_status(run.id, RunStatus.COMPLETED)
        await app._refresh_state(force=True)
        await pilot.pause()
        assert "Round 2" in prompt.placeholder
        assert app.query_one("#act-stop-run", Static).display is False


@pytest.mark.asyncio
async def test_tui_ask_mode_chip_slash_tab_and_escape(tmp_path: Path) -> None:
    """AC-3: #prof-ask, /ask, Tab cycling, and Escape toggle Ask mode cleanly."""
    store = InMemoryStore()
    run = RunRecord(
        id="run-ask-nav",
        title="Existing Run",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc123",
        integration_branch="main",
        status=RunStatus.RUNNING,
    )
    await store.create_run(run)
    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]

    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        board_text = str(app.query_one("#live-board", Static).render())
        assert "Ask" in board_text
        prompt = app.query_one("#prompt-input")
        assert prompt.placeholder == "Pick Feature / Bugfix / Optimize / Ask, or type / for commands"

        # Clicking #prof-ask enables Ask mode and clears profile selection
        app._set_guided_profile(RunProfile.BUGFIX)
        await pilot.click("#prof-ask")
        await pilot.pause()
        assert app._ask_mode is True
        assert app._selected_profile is None
        assert app.query_one("#prof-ask").has_class("-selected") is True
        assert app.query_one("#prof-bugfix").has_class("-selected") is False
        assert "read-only" in str(app.query_one("#guided-hint", Static).render())
        assert "read-only" in prompt.placeholder.lower()

        # Escape exits Ask mode and restores default placeholder
        await pilot.press("escape")
        await pilot.pause()
        assert app._ask_mode is False
        assert app.query_one("#prof-ask").has_class("-selected") is False
        assert prompt.placeholder == "Pick Feature / Bugfix / Optimize / Ask, or type / for commands"

        # Selecting a profile exits Ask mode
        app._set_ask_mode(True)
        await pilot.pause()
        assert app._ask_mode is True
        await pilot.click("#prof-feature")
        await pilot.pause()
        assert app._ask_mode is False
        assert app._selected_profile == RunProfile.FEATURE

        # Tab cycling across (Feature, Bugfix, Optimize, Ask)
        await pilot.press("tab")
        await pilot.pause()
        assert app._selected_profile == RunProfile.BUGFIX
        await pilot.press("tab")
        await pilot.pause()
        assert app._selected_profile == RunProfile.OPTIMIZE
        await pilot.press("tab")
        await pilot.pause()
        assert app._ask_mode is True
        assert app._selected_profile is None
        await pilot.press("tab")
        await pilot.pause()
        assert app._ask_mode is False
        assert app._selected_profile == RunProfile.FEATURE

        # /ask with no args from an existing run opens Ask mode on New Run page
        app._new_run_page = False
        app.active_run_id = run.id
        await app._refresh_state(force=True)
        await app._handle_slash_command("/ask")
        await pilot.pause()
        assert app._new_run_page is True
        assert app._ask_mode is True
        assert app.query_one("#prof-ask").has_class("-selected") is True


@pytest.mark.asyncio
async def test_tui_ask_mode_submit_and_slash_inline_launch_fresh_thread(tmp_path: Path) -> None:
    """AC-4: Enter in Ask mode and /ask <question> spawn a fresh read-only T3 thread."""
    from machina.workers.t3_prompts import build_ask_prompt, build_ask_title

    store = InMemoryStore()
    launched: list[tuple[Path, str, str]] = []

    async def fake_launcher(repo: Path, title: str, prompt_text: str) -> str:
        launched.append((repo, title, prompt_text))
        return f"ask-thread-{len(launched)}"

    app = MachinaTUI(repo_path=tmp_path, store=store, t3_launcher=fake_launcher)  # type: ignore[arg-type]

    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        app._set_ask_mode(True)
        await pilot.pause()
        inp = app.query_one("#prompt-input")
        question = "How does the DAG scheduler work?"
        inp.value = question
        await app._handle_prompt_submitted(inp, question)
        await pilot.pause()

        assert len(launched) == 1
        repo, title, prompt_text = launched[0]
        assert repo == tmp_path.resolve()
        assert title == build_ask_title(question)
        assert prompt_text == build_ask_prompt(repo_path=str(tmp_path.resolve()), question=question)
        assert app._ask_mode is False
        assert "ask-thread-1" in str(app.query_one("#command-log", Static).render())
        assert store.runs == {}

        # /ask <question> works directly even when viewing an existing run
        app._new_run_page = False
        inline_q = "Where is retry logic?"
        await app._handle_slash_command(f"/ask {inline_q}")
        await pilot.pause()
        assert len(launched) == 2
        assert launched[1][1] == build_ask_title(inline_q)
        assert launched[1][2] == build_ask_prompt(
            repo_path=str(tmp_path.resolve()), question=inline_q
        )
        assert "ask-thread-2" in str(app.query_one("#command-log", Static).render())
        assert store.runs == {}


@pytest.mark.asyncio
async def test_tui_ask_mode_offline_pg_fast_mode_and_preserves_thread_slots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-5: Offline Postgres, Fast Mode ON, and existing thread slots do not block or get mutated."""
    from types import SimpleNamespace

    import machina.tui as tui_mod

    dispatch_calls: list[dict[str, object]] = []

    def fake_dispatch(**kwargs: object) -> object:
        dispatch_calls.append(kwargs)
        return SimpleNamespace(thread_id="fresh-ask-99", reused=False, fell_back=False)

    monkeypatch.setattr(tui_mod, "dispatch_t3_prompt", fake_dispatch)

    app = MachinaTUI(repo_path=tmp_path, store=None)
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        app.pg_online = False
        app._set_fast_mode(True)
        app._t3_plan_thread_id = "plan-keep"
        app._t3_exec_thread_id = "exec-keep"
        app._t3_tester_thread_id = "tester-keep"
        app._t3_review_thread_id = "review-keep"

        await pilot.click("#prof-ask")
        await pilot.pause()
        assert app._fast_mode is True
        assert app._ask_mode is True

        await app._start_ask_thread("Explain the holdout gate")
        await pilot.pause()

        assert len(dispatch_calls) == 1
        assert dispatch_calls[0]["existing_thread_id"] is None
        assert dispatch_calls[0]["repo_path"] == tmp_path.resolve()
        assert app._fast_mode is True
        assert app.runs == []
        assert app._t3_plan_thread_id == "plan-keep"
        assert app._t3_exec_thread_id == "exec-keep"
        assert app._t3_tester_thread_id == "tester-keep"
        assert app._t3_review_thread_id == "review-keep"
        assert "fresh-ask-99" in str(app.query_one("#command-log", Static).render())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc",
    [
        FileNotFoundError("t3 not found"),
        RuntimeError("boom"),
        OSError("permission denied"),
    ],
)
async def test_tui_ask_mode_blank_input_and_launcher_errors(
    tmp_path: Path, exc: Exception
) -> None:
    """AC-6: Blank input shows amber warning; launcher errors render in #f38ba8 without crashing."""
    store = InMemoryStore()
    calls = 0

    async def failing_launcher(repo: Path, title: str, prompt_text: str) -> str:
        nonlocal calls
        calls += 1
        raise exc

    app = MachinaTUI(repo_path=tmp_path, store=store, t3_launcher=failing_launcher)  # type: ignore[arg-type]

    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        app._set_ask_mode(True)
        await pilot.pause()

        # Blank input via _start_ask_thread does not launch a thread
        await app._start_ask_thread("   \n\t ")
        await pilot.pause()
        assert calls == 0
        warn_text = str(app.query_one("#command-log", Static).render())
        assert "empty" in warn_text.lower()

        # Launcher error shows message in #f38ba8 without raising or creating a run
        await app._start_ask_thread("Valid question?")
        await pilot.pause()
        assert calls == 1
        log_widget = app.query_one("#command-log", Static)
        err_renderable = log_widget.render()
        assert "Could not start Ask thread" in str(err_renderable)
        assert str(exc) in str(err_renderable)
        assert any(str(getattr(sp, "style", "")) == "#f38ba8" for sp in getattr(err_renderable, "spans", ()))
        assert store.runs == {}


@pytest.mark.asyncio
async def test_tui_pipeline_stages_marks_merge_failed_instead_of_integrating(
    tmp_path: Path,
) -> None:
    store = InMemoryStore()
    run = RunRecord(
        id="run-merge-fail",
        title="Ask Mode Thread",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc1234",
        integration_branch="feat/ask-mode",
        status=RunStatus.FAILED,
        baseline_metrics={"exec_thread_id": "thr-exec"},
    )
    store.runs[run.id] = run
    store.tasks[run.id] = [
        TaskRecord(
            id="T1",
            run_id=run.id,
            title="Task 1",
            status=TaskStatus.MERGED,
            status_message="Verified & merged into integration branch",
        ),
        TaskRecord(
            id="T2",
            run_id=run.id,
            title="Task 2",
            status=TaskStatus.FAILED,
            status_message="Merge failed: Merge conflict merging T2 into feat/ask-mode",
        ),
    ]

    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        app.active_run_id = run.id
        app.active_tasks = list(store.tasks[run.id])
        _, stages = app._pipeline_stages(run)
        stage_map = dict(stages)
        assert stage_map["MERGE"] == "fail"


@pytest.mark.asyncio
async def test_ask_thread_slot_env_precedence_picker_and_slash_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ask thread slot resolves env > config, updates picker/5, and isolates orchestrator slots."""
    from textual.containers import Vertical

    from machina.config import detect_repo_config, load_config, save_config

    cfg = detect_repo_config(tmp_path)
    cfg.defaults.t3_plan_thread_id = "plan-1"
    cfg.defaults.t3_tester_thread_id = "test-1"
    cfg.defaults.t3_exec_thread_id = "exec-1"
    cfg.defaults.t3_review_thread_id = "bynd-1"
    cfg.defaults.t3_ask_thread_id = "ask-from-cfg"
    save_config(tmp_path, cfg)

    monkeypatch.setenv("MACHINA_T3_ASK_THREAD_ID", "ask-from-env")
    app = MachinaTUI(repo_path=tmp_path, store=InMemoryStore())  # type: ignore[arg-type]

    async with app.run_test(size=(120, 42)) as pilot:
        await pilot.pause()
        assert app._resolve_initial_t3_threads() == (
            "plan-1",
            "test-1",
            "exec-1",
            "bynd-1",
            "ask-from-env",
        )
        assert app._t3_ask_thread_id == "ask-from-env"
        assert "Threads 5/5" in str(app.query_one("#threads-picker-btn", Static).render())

        await pilot.click("#threads-picker-btn")
        assert app.query_one("#threads-picker-box", Vertical).display is True
        app.query_one("#tp-ask-input", Input).value = "ask-ui-77"
        app.query_one("#tp-ask-save").scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click("#tp-ask-save")
        await pilot.pause()
        assert app._t3_ask_thread_id == "ask-ui-77"
        assert load_config(tmp_path).defaults.t3_ask_thread_id == "ask-ui-77"
        assert app._t3_plan_thread_id == "plan-1"
        assert app._t3_exec_thread_id == "exec-1"
        assert app._t3_tester_thread_id == "test-1"
        assert app._t3_review_thread_id == "bynd-1"

        # /threads status displays ask slot
        await app._handle_slash_command("/threads")
        await pilot.pause()
        assert "ask  :" in str(app.query_one("#command-log", Static).render())
        assert "ask-ui-77" in str(app.query_one("#command-log", Static).render())

        # /threads ask <id> only modifies ask slot
        await app._handle_slash_command("/threads ask ask-cmd-99")
        await pilot.pause()
        assert app._t3_ask_thread_id == "ask-cmd-99"
        assert load_config(tmp_path).defaults.t3_ask_thread_id == "ask-cmd-99"
        assert load_config(tmp_path).defaults.t3_plan_thread_id == "plan-1"

        # #tp-ask-new clears only ask slot
        app.query_one("#tp-ask-new").scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click("#tp-ask-new")
        await pilot.pause()
        assert app._t3_ask_thread_id == ""
        assert "Threads 4/5" in str(app.query_one("#threads-picker-btn", Static).render())
        assert app._t3_plan_thread_id == "plan-1"

        # /threads ask clear works cleanly
        await app._handle_slash_command("/threads ask ask-rebound")
        await pilot.pause()
        assert app._t3_ask_thread_id == "ask-rebound"
        await app._handle_slash_command("/threads ask clear")
        await pilot.pause()
        assert app._t3_ask_thread_id == ""
        assert load_config(tmp_path).defaults.t3_ask_thread_id is None
        assert app._t3_exec_thread_id == "exec-1"

        # /threads ask (no arg) when cleared reports fresh ask message
        await app._handle_slash_command("/threads ask")
        await pilot.pause()
        assert "next ask starts fresh" in str(app.query_one("#command-log", Static).render())

        # #tp-clear-both clears all 5 slots
        await app._handle_slash_command("/threads ask ask-final")
        await pilot.pause()
        app.query_one("#tp-clear-both").scroll_visible(animate=False)
        await pilot.pause()
        await pilot.click("#tp-clear-both")
        await pilot.pause()
        assert app._t3_plan_thread_id == ""
        assert app._t3_tester_thread_id == ""
        assert app._t3_exec_thread_id == ""
        assert app._t3_review_thread_id == ""
        assert app._t3_ask_thread_id == ""
        assert "Threads: new" in str(app.query_one("#threads-picker-btn", Static).render())

        # /threads clear clears all 5 slots too
        app._persist_t3_thread("plan", "p2")
        app._persist_t3_thread("tester", "t2")
        app._persist_t3_thread("exec", "e2")
        app._persist_t3_thread("review", "r2")
        app._persist_t3_thread("ask", "a2")
        await app._handle_slash_command("/threads clear")
        await pilot.pause()
        assert (
            app._t3_plan_thread_id,
            app._t3_tester_thread_id,
            app._t3_exec_thread_id,
            app._t3_review_thread_id,
            app._t3_ask_thread_id,
        ) == ("", "", "", "", "")


@pytest.mark.asyncio
async def test_ask_conversation_tab_renders_all_kinds_truncation_and_degraded_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Conversation tab renders all 9 activity kinds, truncation notice, shimmer, and poll errors."""
    from types import SimpleNamespace

    import machina.tui as tui_mod
    from machina.t3_threads import T3ActivityItem, T3ActivityPage

    def fake_dispatch(**kwargs: object) -> object:
        return SimpleNamespace(thread_id="ask-live-1", reused=False, fell_back=False)

    monkeypatch.setattr(tui_mod, "dispatch_t3_prompt", fake_dispatch)

    items = (
        T3ActivityItem(item_id="u1", position=0, kind="user", text="Explain scheduler"),
        T3ActivityItem(item_id="th1", position=1, kind="thinking", text="Checking modules", status="completed"),
        T3ActivityItem(item_id="rd1", position=2, kind="read", title="src/engine.py", status="completed"),
        T3ActivityItem(item_id="sr1", position=3, kind="search", title="def schedule", status="completed"),
        T3ActivityItem(item_id="cm1", position=4, kind="command", title="pytest -q", status="running"),
        T3ActivityItem(item_id="tl1", position=5, kind="tool", tool_name="inspect_graph", title="nodes=4", status="completed"),
        T3ActivityItem(item_id="st1", position=6, kind="status", text="Synthesizing answer"),
        T3ActivityItem(item_id="er1", position=7, kind="error", text="minor read error", truncated=True),
        T3ActivityItem(item_id="as1", position=8, kind="assistant", text="Here is **how** it works.", truncated=True),
    )

    pages: list[T3ActivityPage] = [
        T3ActivityPage(
            thread_id="ask-live-1",
            items=items[:5],
            next_position=4,
            thread_status="running",
            active_run_id="r-1",
        ),
        T3ActivityPage(
            thread_id="ask-live-1",
            items=items[4:],
            next_position=8,
            thread_status="running",
            active_run_id="r-1",
            error="timeout on poll",
        ),
    ]
    poll_calls: list[tuple[str, int]] = []

    async def fake_reader(tid: str, *, after_position: int = -1) -> T3ActivityPage:
        poll_calls.append((tid, after_position))
        return pages.pop(0) if pages else T3ActivityPage(thread_id=tid, next_position=after_position, thread_status="completed")

    app = MachinaTUI(
        repo_path=tmp_path,
        store=InMemoryStore(),  # type: ignore[arg-type]
        ask_activity_reader=fake_reader,
    )

    async with app.run_test(size=(120, 42)) as pilot:
        await pilot.pause()
        assert app.query_one("#tab-conversation").display is False

        await app._start_ask_thread("Explain scheduler")
        await pilot.pause()

        assert app._ask_session_active is True
        assert app.active_tab == "conversation"
        assert app.query_one("#tab-bar").display is True
        assert app.query_one("#tab-conversation").display is True
        assert app.query_one("#tab-conversation").has_class("-active") is True
        for run_tab in ("overview", "stories", "gates", "events", "diff", "report", "pr"):
            assert app.query_one(f"#tab-{run_tab}").display is False

        # Agent thread status shows Ask running
        status_text = str(app.query_one("#agent-thread-status", Static).render())
        assert "Ask ✦ running" in status_text
        # Optimistic user turn reconciled with server u1 (no duplicate user bubble)
        user_items = [it for it in app._ask_activity_items if it.kind == "user"]
        assert len(user_items) == 1
        assert user_items[0].item_id == "u1"
        assert app._ask_activity_cursor == 4
        assert app.query_one("#act-stop-run").display is True

        # Second poll merges remaining kinds + updates cm1 without duplication + shows degraded error
        # While active, cursor stays at settled (-1) so in-place streaming updates are never dropped.
        await app._poll_ask_activity()
        await pilot.pause()
        assert poll_calls == [("ask-live-1", -1), ("ask-live-1", -1)]
        assert app._ask_activity_cursor == 8
        assert len([it for it in app._ask_activity_items if it.item_id == "cm1"]) == 1

        from rich.console import Console

        console = Console(width=120, record=True)
        console.print(app._build_ask_conversation_tab())
        board_str = console.export_text()
        assert "Explain scheduler" in board_str
        assert "Thinking" in board_str
        assert "Checking modules" in board_str
        assert "Reading" in board_str
        assert "src/engine.py" in board_str
        assert "Searching" in board_str
        assert "def schedule" in board_str
        assert "Running" in board_str
        assert "pytest -q" in board_str
        assert "inspect_graph" in board_str
        assert "Synthesizing answer" in board_str
        assert "minor read error" in board_str
        assert "Ask Assistant" in board_str
        assert "(truncated)" in board_str
        assert "Working" in board_str
        assert "Live poll degraded: timeout on poll" in board_str

        # Third poll marks completed, advances settled cursor, hides Stop, and auto-collapses work steps
        await app._poll_ask_activity()
        await pilot.pause()
        assert app._ask_thread_status == "completed"
        assert app._ask_active_run_id is None
        assert app._ask_settled_cursor == 8
        assert app.query_one("#act-stop-run").display is False

        # After completion, thinking/tool steps auto-collapse under "▸ Worked (6 steps)" while assistant stays visible
        done_console = Console(width=120, record=True)
        done_console.print(app._build_ask_conversation_tab())
        done_str = done_console.export_text()
        assert "▸ Worked (6 steps)" in done_str
        assert "Checking modules" not in done_str
        assert "Ask Assistant" in done_str
        assert "Here is how it works." in done_str
        assert "minor read error" in done_str

        # Clicking / toggling expands the collapsed work steps and toggling again re-collapses
        app.action_toggle_ask_work(0)
        exp_console = Console(width=120, record=True)
        exp_console.print(app._build_ask_conversation_tab())
        exp_str = exp_console.export_text()
        assert "▾ Worked (6 steps)" in exp_str
        assert "Checking modules" in exp_str
        app.action_toggle_ask_work(0)
        recol_console = Console(width=120, record=True)
        recol_console.print(app._build_ask_conversation_tab())
        assert "▸ Worked (6 steps)" in recol_console.export_text()
        assert "Checking modules" not in recol_console.export_text()


@pytest.mark.asyncio
async def test_ask_conversation_followup_stop_new_and_exit_to_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Follow-ups reuse Ask thread, Stop interrupts it, /ask new resets, sidebar run click exits cleanly."""
    from types import SimpleNamespace

    import machina.tui as tui_mod
    from machina.t3_threads import T3ActivityPage

    dispatch_calls: list[dict[str, object]] = []
    interrupt_calls: list[tuple[list[str], str]] = []

    def fake_dispatch(**kwargs: object) -> object:
        dispatch_calls.append(kwargs)
        existing = kwargs.get("existing_thread_id")
        tid = str(existing) if existing else f"ask-chat-{len(dispatch_calls)}"
        return SimpleNamespace(thread_id=tid, reused=bool(existing), fell_back=False)

    def fake_interrupt(thread_ids: list[str], *, reason: str = "") -> dict[str, bool]:
        interrupt_calls.append((list(thread_ids), reason))
        return {t: True for t in thread_ids}

    monkeypatch.setattr(tui_mod, "dispatch_t3_prompt", fake_dispatch)
    monkeypatch.setattr(tui_mod, "interrupt_t3_threads", fake_interrupt)

    async def fake_reader(tid: str, *, after_position: int = -1) -> T3ActivityPage:
        return T3ActivityPage(
            thread_id=tid,
            next_position=after_position,
            thread_status="running",
            active_run_id="active-run-1",
        )

    store = InMemoryStore()
    run = RunRecord(
        id="run-switch-1",
        title="Existing Run",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc123",
        integration_branch="main",
        status=RunStatus.RUNNING,
    )
    await store.create_run(run)

    app = MachinaTUI(
        repo_path=tmp_path,
        store=store,  # type: ignore[arg-type]
        ask_activity_reader=fake_reader,
    )

    async with app.run_test(size=(120, 42)) as pilot:
        await pilot.pause()
        app._t3_plan_thread_id = "plan-keep"
        app._t3_exec_thread_id = "exec-keep"
        app._t3_tester_thread_id = "test-keep"
        app._t3_review_thread_id = "bynd-keep"

        # Turn 1 creates fresh Ask thread
        await app._start_ask_thread("First question")
        await pilot.pause()
        assert len(dispatch_calls) == 1
        assert dispatch_calls[0]["existing_thread_id"] is None
        assert app._t3_ask_thread_id == "ask-chat-1"

        # Follow-up sent through #prompt-input reuses the same Ask thread
        inp = app.query_one("#prompt-input")
        inp.value = "Second follow-up"
        await app._handle_prompt_submitted(inp, "Second follow-up")
        await pilot.pause()
        assert len(dispatch_calls) == 2
        assert dispatch_calls[1]["existing_thread_id"] == "ask-chat-1"
        assert dispatch_calls[1]["prompt_text"] == "Second follow-up"
        assert "Sent follow-up to Ask thread ask-chat-1" in str(
            app.query_one("#command-log", Static).render()
        )
        assert store.runs.keys() == {"run-switch-1"}

        # Stop button interrupts active Ask thread
        assert app.query_one("#act-stop-run").display is True
        await pilot.click("#act-stop-run")
        await pilot.pause()
        assert interrupt_calls == [(["ask-chat-1"], "User stopped Ask turn")]
        assert app._ask_thread_status == "interrupted"
        assert app._ask_active_run_id is None
        assert app.query_one("#act-stop-run").display is False
        assert "Stopped Ask turn" in str(app.query_one("#command-log", Static).render())

        # Exiting to a run via /use exits Ask session while keeping persisted Ask thread ID
        await app._handle_slash_command("/use run-switch-1")
        await pilot.pause()
        assert app._ask_session_active is False
        assert app._t3_ask_thread_id == "ask-chat-1"
        assert app.active_tab == "overview"
        assert app.query_one("#tab-conversation").display is False
        assert app.query_one("#tab-overview").display is True

        # /ask new <question> resets Ask session and starts fresh thread
        await app._handle_slash_command("/ask new Brand new topic")
        await pilot.pause()
        assert len(dispatch_calls) == 3
        assert dispatch_calls[2]["existing_thread_id"] is None
        assert app._t3_ask_thread_id == "ask-chat-3"
        assert app._ask_session_active is True

        # /ask new (no question) resets Ask thread & opens New Run page with Ask mode
        await app._handle_slash_command("/ask new")
        await pilot.pause()
        assert app._ask_session_active is False
        assert app._t3_ask_thread_id == ""
        assert app._new_run_page is True
        assert app._ask_mode is True
        assert app.query_one("#tab-bar").display is False
        assert app.query_one("#tab-conversation").display is False
        assert app.query_one("#tab-conversation").has_class("-active") is False

        # Other 4 orchestrator thread slots untouched throughout
        assert app._t3_plan_thread_id == "plan-keep"
        assert app._t3_exec_thread_id == "exec-keep"
        assert app._t3_tester_thread_id == "test-keep"
        assert app._t3_review_thread_id == "bynd-keep"


@pytest.mark.asyncio
async def test_ask_poll_guards_and_sidebar_new_run_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Poll guard prevents overlap, degraded unknown polls preserve active run, and sidebar/New Run exit cleanly."""
    from types import SimpleNamespace

    import machina.tui as tui_mod
    from machina.t3_threads import T3ActivityPage

    def fake_dispatch(**kwargs: object) -> object:
        return SimpleNamespace(thread_id="ask-guard-1", reused=False, fell_back=False)

    monkeypatch.setattr(tui_mod, "dispatch_t3_prompt", fake_dispatch)

    poll_count = 0

    async def fake_reader(tid: str, *, after_position: int = -1) -> T3ActivityPage:
        nonlocal poll_count
        poll_count += 1
        if poll_count == 1:
            return T3ActivityPage(
                thread_id=tid,
                next_position=after_position,
                thread_status="running",
                active_run_id="run-live-1",
            )
        return T3ActivityPage(
            thread_id=tid,
            next_position=after_position,
            thread_status="unknown",
            active_run_id=None,
            error="transient timeout",
        )

    store = InMemoryStore()
    run = RunRecord(
        id="run-sb-1",
        title="Sidebar Run",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc123",
        integration_branch="main",
        status=RunStatus.RUNNING,
    )
    await store.create_run(run)

    app = MachinaTUI(
        repo_path=tmp_path,
        store=store,  # type: ignore[arg-type]
        ask_activity_reader=fake_reader,
    )

    async with app.run_test(size=(120, 42)) as pilot:
        await pilot.pause()
        await app._start_ask_thread("Check poll guard")
        await pilot.pause()
        assert poll_count == 1
        assert app._ask_active_run_id == "run-live-1"

        # Overlapping poll is skipped while _ask_poll_inflight is True
        app._ask_poll_inflight = True
        await app._poll_ask_activity()
        assert poll_count == 1
        app._ask_poll_inflight = False

        # Transient error with thread_status="unknown" preserves active run and Stop button
        await app._poll_ask_activity()
        await pilot.pause()
        assert poll_count == 2
        assert app._ask_poll_error == "transient timeout"
        assert app._ask_thread_status == "running"
        assert app._ask_active_run_id == "run-live-1"
        assert app.query_one("#act-stop-run").display is True

        # Clicking sidebar run exits Ask session while keeping _t3_ask_thread_id
        monkeypatch.setattr(app, "_click_hits_sidebar_run", lambda _ev: "run-sb-1")
        fake_event = SimpleNamespace(screen_x=0, screen_y=0, stop=lambda: None)
        app._click_hits_tab = lambda _ev: None  # type: ignore[method-assign]
        app._click_hits_handoff_input = lambda _ev: None  # type: ignore[method-assign]
        app._click_hits_sidebar_header = lambda _ev: None  # type: ignore[method-assign]
        app._click_hits_sidebar_delete = lambda _ev: None  # type: ignore[method-assign]
        await app.on_mouse_down(fake_event)  # type: ignore[arg-type]
        await pilot.pause()
        assert app._ask_session_active is False
        assert app._t3_ask_thread_id == "ask-guard-1"
        assert app.active_run_id == "run-sb-1"
        assert app.active_tab == "overview"
        assert app._ask_poll_timer is None
        assert str(app.query_one("#command-log", Static).render()) == ""

        # Re-enter Ask session and exit via + New Run
        app._ask_session_active = True
        app.active_tab = "conversation"
        app._ensure_ask_poll_timer()
        assert app._ask_poll_timer is not None
        app._open_new_run_page()
        await pilot.pause()
        assert app._ask_session_active is False
        assert app._new_run_page is True
        assert app.active_tab == "overview"
        assert app._t3_ask_thread_id == "ask-guard-1"
        assert app._ask_poll_timer is None
        assert app.query_one("#tab-bar").display is False
        assert app.query_one("#tab-conversation").display is False
        assert app.query_one("#tab-conversation").has_class("-active") is False

        # Non-Ask early-return branches in _render_live_board always hide #tab-conversation
        app._new_run_page = False
        app.active_run_id = None
        conv_tab = app.query_one("#tab-conversation", Static)
        conv_tab.display = True
        conv_tab.set_class(True, "-active")
        app._render_live_board(force=True)
        await pilot.pause()
        assert conv_tab.display is False
        assert conv_tab.has_class("-active") is False

        # _pending_handoff branch also hides/deactivates #tab-conversation
        conv_tab.display = True
        conv_tab.set_class(True, "-active")
        app._pending_handoff = (RunProfile.FEATURE, "Do something")
        app._pending_handoff_run_id = None
        app._render_live_board(force=True)
        await pilot.pause()
        assert conv_tab.display is False
        assert conv_tab.has_class("-active") is False
        app._pending_handoff = None


@pytest.mark.asyncio
async def test_ask_conversation_strips_system_prompt_dedupes_user_and_streams_full_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ASK MODE wrapper is stripped, user message never duplicates, and in-place streaming updates complete."""
    from rich.console import Console

    import machina.tui as tui_mod
    from machina.t3_threads import T3ActivityItem, T3ActivityPage
    from machina.workers.t3_prompts import build_ask_prompt

    monkeypatch.setattr(
        tui_mod,
        "dispatch_t3_prompt",
        lambda **_kw: type("R", (), {"thread_id": "ask-clean-1", "reused": False, "fell_back": False})(),
    )

    wrapped = build_ask_prompt(repo_path=str(tmp_path), question="hi")
    pages = [
        # Poll 1: active turn with wrapped user prompt + partial streamed assistant message at pos 2
        T3ActivityPage(
            thread_id="ask-clean-1",
            items=(
                T3ActivityItem(
                    item_id="u0",
                    position=0,
                    kind="user",
                    text=wrapped,
                    timestamp="2026-12-27T15:57:05.000Z",
                ),
                T3ActivityItem(
                    item_id="th1",
                    position=1,
                    kind="thinking",
                    text="Checking repo state",
                    timestamp="2026-12-27T15:57:08.000Z",
                ),
                T3ActivityItem(
                    item_id="as2",
                    position=2,
                    kind="assistant",
                    text="First line only:",
                    timestamp="2026-12-27T15:57:10.000Z",
                ),
            ),
            next_position=2,
            thread_status="running",
            active_run_id="r-1",
        ),
        # Poll 2: completed turn with full assistant message updated IN-PLACE at position 2
        T3ActivityPage(
            thread_id="ask-clean-1",
            items=(
                T3ActivityItem(
                    item_id="u0",
                    position=0,
                    kind="user",
                    text=wrapped,
                    timestamp="2026-12-27T15:57:05.000Z",
                ),
                T3ActivityItem(
                    item_id="th1",
                    position=1,
                    kind="thinking",
                    text="Checking repo state",
                    timestamp="2026-12-27T15:57:08.000Z",
                ),
                T3ActivityItem(
                    item_id="as2",
                    position=2,
                    kind="assistant",
                    text="First line only:\n\n### 1. Dogfood Ask Mode\nFull detailed answer here.",
                    timestamp="2026-12-27T15:57:28.000Z",
                ),
            ),
            next_position=2,
            thread_status="completed",
            active_run_id=None,
        ),
    ]

    async def fake_reader(tid: str, *, after_position: int = -1) -> T3ActivityPage:
        return pages.pop(0) if pages else T3ActivityPage(thread_id=tid, next_position=after_position, thread_status="completed")

    app = MachinaTUI(
        repo_path=tmp_path,
        store=InMemoryStore(),  # type: ignore[arg-type]
        ask_activity_reader=fake_reader,
    )
    async with app.run_test(size=(120, 42)) as pilot:
        await pilot.pause()
        await app._start_ask_thread("hi")
        await pilot.pause()
        # Only ONE user bubble, never duplicated, and no ASK MODE wrapper text
        user_items = [it for it in app._ask_activity_items if it.kind == "user"]
        assert len(user_items) == 1
        assert user_items[0].text == "hi"

        # Final poll receives full updated assistant text and auto-collapses work with duration
        await app._poll_ask_activity()
        await pilot.pause()
        console = Console(width=120, record=True)
        console.print(app._build_ask_conversation_tab())
        rendered = console.export_text()
        assert "STRICT READ-ONLY RULES" not in rendered
        assert "You are in **ASK MODE**" not in rendered
        assert rendered.count("You ◂") == 1
        assert "▸ Worked for 23s (1 step)" in rendered
        assert "Checking repo state" not in rendered
        assert "Dogfood Ask Mode" in rendered
        assert "Full detailed answer here." in rendered


def _build_valid_rgb_png(width: int = 32, height: int = 18) -> bytes:
    import struct
    import zlib

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    raw_rows = b"".join(b"\x00" + (b"\x8b\x5c\xf6" * width) for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw_rows))
        + _chunk(b"IEND", b"")
    )


def _install_sixel_test_stubs(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """Install minimal PIL + textual_image.widget.SixelImage stubs when absent on host."""
    import struct
    import sys
    import types
    from typing import Self

    from rich.text import Text
    from textual.widget import Widget

    mounted_images: list[object] = []

    class _StubImage:
        def __init__(self, data: bytes) -> None:
            if not data.startswith(b"\x89PNG\r\n\x1a\n") or b"IEND" not in data:
                raise OSError("invalid PNG")
            ihdr_idx = data.find(b"IHDR")
            self.size = struct.unpack(">II", data[ihdr_idx + 4 : ihdr_idx + 12])

        def load(self) -> None:
            return None

        def copy(self) -> Self:
            return self

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    class _StubSixelImage(Widget):
        def __init__(self, image: object) -> None:
            super().__init__()
            self._image = image
            mounted_images.append(image)

        @property
        def image(self) -> object:
            return self._image

        @image.setter
        def image(self, value: object) -> None:
            self._image = value
            mounted_images.append(value)

        def render(self) -> Text:
            return Text("")

    try:
        import PIL.Image  # noqa: F401
        import textual_image.widget  # noqa: F401
        has_real_deps = True
    except ImportError:
        has_real_deps = False
    if has_real_deps:
        # Avoid subclassing SixelImage (its __init_subclass__ requires Renderable).
        import textual_image.widget as real_ti_widget

        orig_sixel = real_ti_widget.SixelImage
        orig_init = orig_sixel.__init__
        orig_setattr = orig_sixel.__setattr__
        in_init = False

        def _counting_init(
            self: object, image: object = None, *args: object, **kwargs: object
        ) -> None:
            nonlocal in_init
            mounted_images.append(image)
            in_init = True
            try:
                orig_init(self, image, *args, **kwargs)
            finally:
                in_init = False

        def _counting_setattr(self: object, name: str, value: object) -> None:
            if name == "image" and not in_init:
                mounted_images.append(value)
            orig_setattr(self, name, value)

        monkeypatch.setattr(orig_sixel, "__init__", _counting_init)
        monkeypatch.setattr(orig_sixel, "__setattr__", _counting_setattr)
        return mounted_images

    image_mod = types.ModuleType("PIL.Image")
    image_mod.open = lambda buf: _StubImage(buf.read())  # type: ignore[attr-defined]
    pil_mod = types.ModuleType("PIL")
    pil_mod.Image = image_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "PIL", pil_mod)
    monkeypatch.setitem(sys.modules, "PIL.Image", image_mod)

    ti_widget_mod = types.ModuleType("textual_image.widget")
    ti_widget_mod.SixelImage = _StubSixelImage  # type: ignore[attr-defined]
    ti_mod = types.ModuleType("textual_image")
    ti_mod.widget = ti_widget_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "textual_image", ti_mod)
    monkeypatch.setitem(sys.modules, "textual_image.widget", ti_widget_mod)
    return mounted_images


@pytest.mark.asyncio
async def test_sixel_recording_row_renders_under_orchestrator_grid_and_preframe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-4.1 & AC-4.2: Recording row + caption stay visible with orchestrator grid; preview hidden pre-frame."""
    from rich.console import Console
    from rich.text import Text

    from machina.sixel_preview import SixelCapability

    store = InMemoryStore()
    run = await store.create_run(
        RunRecord(
            id="run-sixel-grid",
            title="Orchestrator video",
            repo_path=str(tmp_path),
            profile=RunProfile.FEATURE,
            base_commit="abc1234",
            integration_branch="main",
            status=RunStatus.RUNNING,
            baseline_metrics={
                "demo_recording": True,
                "planning_workers": {"pr-video": "Recording: Login flow…"},
            },
        )
    )
    app = MachinaTUI(
        repo_path=tmp_path,
        store=store,  # type: ignore[arg-type]
        sixel_capability_checker=lambda: SixelCapability(
            supported=True, reason="ok", terminal="Windows Terminal", backend="textual-image"
        ),
    )
    monkeypatch.setattr(
        app,
        "_build_orchestrator_grid",
        lambda _active, _avail_w: Text("ORCHESTRATOR_GRID_MOCK"),
    )

    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app._new_run_page = False
        app.active_run_id = run.id
        await app._refresh_state(force=True)
        await app._poll_live()
        await pilot.pause()

        c = Console(width=120, record=True)
        c.print(app.query_one("#live-board", Static).content)
        board = c.export_text()
        assert "ORCHESTRATOR_GRID_MOCK" in board
        assert board.count("Recording video…") == 1
        assert "Recording: Login flow…" in board
        assert app.query_one("#live-video-preview").display is False
        assert app.query_one("#live-board-tail").display is False


@pytest.mark.asyncio
async def test_sixel_unsupported_fails_loudly_without_halfblock_fallback(
    tmp_path: Path,
) -> None:
    """AC-4.4: Unsupported Sixel renders loud #f38ba8 error and never falls back to half-blocks."""
    from rich.console import Console

    from machina.sixel_preview import SixelCapability

    reason = "Sixel live preview requires Windows Terminal 1.22+; half-block fallback is disabled."
    store = InMemoryStore()
    run = await store.create_run(
        RunRecord(
            id="run-sixel-nosupp",
            title="No sixel run",
            repo_path=str(tmp_path),
            profile=RunProfile.FEATURE,
            base_commit="abc1234",
            integration_branch="main",
            status=RunStatus.RUNNING,
            baseline_metrics={"demo_recording": True, "demo_status": "Launching demo…"},
        )
    )
    app = MachinaTUI(
        repo_path=tmp_path,
        store=store,  # type: ignore[arg-type]
        sixel_capability_checker=lambda: SixelCapability(supported=False, reason=reason),
    )

    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app._new_run_page = False
        app.active_run_id = run.id
        await app._refresh_state(force=True)
        await app._poll_live()
        await pilot.pause()

        c = Console(width=120, record=True)
        c.print(app.query_one("#live-board", Static).content)
        board = c.export_text()
        assert "Recording video…" in board
        assert "Launching demo…" in board
        assert reason in " ".join(board.split())
        assert "▀" not in board and "▄" not in board
        assert app.query_one("#live-video-preview").display is False
        assert app.query_one("#live-board-tail").display is False


@pytest.mark.asyncio
async def test_sixel_live_preview_lifecycle_shimmer_resize_tab_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-4.3 & AC-4.5: mtime gating, render-key hygiene, shimmer stability, resize, tab switch, and end cleanup."""
    import os

    from machina.config import demos_dir
    from machina.sixel_preview import LIVE_PREVIEW_FILENAME, SixelCapability

    mounted_images = _install_sixel_test_stubs(monkeypatch)
    store = InMemoryStore()
    run = await store.create_run(
        RunRecord(
            id="run-sixel-live",
            title="Live Sixel preview",
            repo_path=str(tmp_path),
            profile=RunProfile.FEATURE,
            base_commit="abc1234",
            integration_branch="main",
            status=RunStatus.RUNNING,
            baseline_metrics={
                "demo_recording": True,
                "planning_workers": {"pr-video": "Recording: Feature flow…"},
            },
        )
    )
    app = MachinaTUI(
        repo_path=tmp_path,
        store=store,  # type: ignore[arg-type]
        sixel_capability_checker=lambda: SixelCapability(
            supported=True, reason="ok", terminal="Windows Terminal", backend="textual-image"
        ),
    )

    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app._new_run_page = False
        app.active_run_id = run.id
        await app._refresh_state(force=True)
        await pilot.pause()

        preview = app.query_one("#live-video-preview")
        tail = app.query_one("#live-board-tail", Static)
        assert preview.display is False

        preview_dir = demos_dir(tmp_path, run.id)
        preview_dir.mkdir(parents=True, exist_ok=True)
        preview_path = preview_dir / LIVE_PREVIEW_FILENAME
        png_bytes = _build_valid_rgb_png(32, 18)
        preview_path.write_bytes(png_bytes)

        base_key = app._active_run_render_key(app._active_run())  # type: ignore[arg-type]
        await app._poll_live()
        await pilot.pause()
        await pilot.pause()
        assert preview.display is True
        assert tail.display is True
        assert len(mounted_images) == 1
        board = app.query_one("#live-board", Static)
        from machina.sixel_preview import compute_preview_box_size

        valid_sizes = {
            compute_preview_box_size(board.size.width),
            compute_preview_box_size(board.size.width - 4),
        }
        assert (preview.size.width, preview.size.height) in valid_sizes
        first_mtime = app._live_preview_mtime_ns
        assert first_mtime is not None
        # _active_run_render_key must NOT contain preview mtime_ns or raw bytes
        after_key = app._active_run_render_key(app._active_run())  # type: ignore[arg-type]
        assert after_key == base_key
        assert str(first_mtime) not in str(after_key)

        # Polling again with identical mtime_ns skips re-decode/re-render
        await app._poll_live()
        await pilot.pause()
        assert len(mounted_images) == 1

        # Shimmer tick never clears or refreshes unchanged preview widget
        refresh_calls = 0
        real_refresh = preview.refresh

        def _counting_refresh(*args: object, **kwargs: object) -> object:
            nonlocal refresh_calls
            refresh_calls += 1
            return real_refresh(*args, **kwargs)

        monkeypatch.setattr(preview, "refresh", _counting_refresh)
        app._tick_shimmer()
        await pilot.pause()
        assert refresh_calls == 0

        # New mtime_ns updates frame cleanly
        newer_ns = first_mtime + 2_000_000
        os.utime(preview_path, ns=(newer_ns, newer_ns))
        await app._poll_live()
        await pilot.pause()
        assert len(mounted_images) == 2
        assert app._live_preview_mtime_ns == newer_ns

        # Resize recomputes 16:9 box dimensions cleanly to match new board width
        old_size = preview.box_size
        await pilot.resize_terminal(160, 44)
        await pilot.pause()
        await pilot.pause()
        assert preview.box_size != old_size
        resized_valid_sizes = {
            compute_preview_box_size(board.size.width),
            compute_preview_box_size(board.size.width - 4),
        }
        assert (preview.size.width, preview.size.height) in resized_valid_sizes

        # Switching away from Overview clears and hides preview & tail
        app.action_set_tab("events")
        await pilot.pause()
        assert preview.display is False
        assert tail.display is False
        assert app._live_preview_mtime_ns is None

        # Return to overview, re-show preview, then end recording -> clears & hides
        app.action_set_tab("overview")
        await app._poll_live()
        await pilot.pause()
        assert preview.display is True

        run.baseline_metrics = {"demo_recording": False, "demo_recorded": True}
        run.status = RunStatus.COMPLETED
        await store.create_run(run)
        # Even _refresh_state(force=True) alone (without _poll_live) clears & hides preview.
        await app._refresh_state(force=True)
        await pilot.pause()
        assert preview.display is False
        assert tail.display is False
        assert app._live_preview_mtime_ns is None
