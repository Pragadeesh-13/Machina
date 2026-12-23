"""Tests for feature-based PR titles and delivery report headings."""

from __future__ import annotations

from machina.models import RunProfile, RunRecord, RunStatus, Story
from machina.reports import build_pr_title, render_report


def _make_run(*, run_id: str = "run-8c3c1102", title: str = "", profile: RunProfile = RunProfile.FEATURE) -> RunRecord:
    return RunRecord(
        id=run_id,
        title=title,
        repo_path="/tmp/repo",
        profile=profile,
        base_commit="abcdef1234567890",
        integration_branch="feat/photo-attachments",
        status=RunStatus.INTEGRATING,
    )


def test_build_pr_title_prefers_feature_title_over_run_id() -> None:
    run = _make_run(title="Add photo path attachments")
    assert build_pr_title(run) == "Add photo path attachments"


def test_build_pr_title_falls_back_to_story_when_title_missing_or_run_id() -> None:
    story = Story(
        id="S1",
        run_id="run-8c3c1102",
        title="Harden photo attach in integrated TUI view",
        story_text="As a user...",
    )
    run_empty = _make_run(title="")
    run_with_id = _make_run(title="run-8c3c1102")
    assert build_pr_title(run_empty, [story]) == "Harden photo attach in integrated TUI view"
    assert build_pr_title(run_with_id, [story]) == "Harden photo attach in integrated TUI view"


def test_build_pr_title_never_exposes_random_run_id() -> None:
    run = _make_run(title="run-8c3c1102", profile=RunProfile.BUGFIX)
    title = build_pr_title(run, [])
    assert "run-8c3c1102" not in title
    assert title == "Bugfix update"


def test_render_report_uses_feature_title_heading() -> None:
    run = _make_run(title="Add dark mode toggle")
    md = render_report(run=run, stories=[], tasks=[], gate_runs=[])
    assert md.splitlines()[0] == "# Add dark mode toggle"


def test_render_report_is_clean_and_shows_story_ac_proofs() -> None:
    from machina.models import (
        AcceptanceCriterion,
        CheckResult,
        GateRunRecord,
        GateType,
        Story,
        TaskRecord,
        TaskStatus,
    )

    run = _make_run(title="Add farewell helper").model_copy(
        update={
            "baseline_metrics": {
                "turns": [
                    {
                        "role": "status",
                        "agent": "executor",
                        "task_id": "T1",
                        "text": "AC-1 verified: farewell() returns farewell machina",
                    }
                ],
                "definition_of_done": ["unnecessary raw metric data"],
            }
        }
    )
    story = Story(
        id="S1",
        run_id=run.id,
        title="Farewell helper",
        story_text="As a developer, I want farewell().",
        acceptance_criteria=[
            AcceptanceCriterion(id="AC-1", given="visible", when="called", then="returns farewell"),
            AcceptanceCriterion(id="AC-2", given="pending", when="called", then="still pending"),
        ],
    )
    tasks = [
        TaskRecord(
            id="T1",
            run_id=run.id,
            title="Implement farewell()",
            status=TaskStatus.MERGED,
            attempts=2,
        )
    ]
    gates = [
        GateRunRecord(
            id="g1",
            run_id=run.id,
            task_id="T1",
            gate_type=GateType.DOD,
            passed=False,
            checks=[CheckResult(name="test", command="pytest", exit_code=1, passed=False)],
        ),
        GateRunRecord(
            id="g2",
            run_id=run.id,
            task_id="T1",
            gate_type=GateType.DOD,
            passed=True,
            checks=[
                CheckResult(name="lint", command="ruff", exit_code=0, passed=True),
                CheckResult(name="test", command="pytest", exit_code=0, passed=True),
                CheckResult(name="holdout", command="pytest", exit_code=0, passed=True),
            ],
        ),
    ]
    md = render_report(run=run, stories=[story], tasks=tasks, gate_runs=gates)
    assert "## Summary" in md
    assert "## User Stories & Acceptance Criteria" in md
    assert "### ✓ S1 · Farewell helper · Verified" not in md  # AC-2 still has no proof
    assert "### ✦ S1 · Farewell helper · In progress" in md
    assert "**✓ AC-1**" in md
    assert "AC-1 verified: farewell() returns farewell machina" in md
    assert "○ AC-2" in md
    assert "## Tasks Delivered" in md
    assert "✓ Merged" in md
    assert "## Verification" in md
    assert "T1 · Definition of Done" in md
    assert "✓ Lint · ✓ Tests · ✓ Holdouts" in md
    assert "Baseline Metrics" not in md
    assert "unnecessary raw metric data" not in md
