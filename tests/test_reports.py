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
