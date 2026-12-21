"""AC Traceability & Telemetry Report (`report.md`) generator and `gh pr create` delivery."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from machina.config import run_dir
from machina.models import GateRunRecord, RunRecord, Story, TaskRecord


def render_report(
    *,
    run: RunRecord,
    stories: list[Story],
    tasks: list[TaskRecord],
    gate_runs: list[GateRunRecord],
) -> str:
    """Render the AC Traceability & Telemetry Markdown report."""
    lines: list[str] = [
        f"# Machina Delivery Report — `{run.id}`",
        "",
        "## Run Summary",
        "",
        "| Field | Value |",
        "| :--- | :--- |",
        f"| **Run ID** | `{run.id}` |",
        f"| **Profile** | `{run.profile.value}` |",
        f"| **Status** | `{run.status.value}` |",
        f"| **Base Commit** | `{run.base_commit[:12]}` |",
        f"| **Integration Branch** | `{run.integration_branch}` |",
    ]
    if run.pr_url:
        lines.append(f"| **Pull Request** | {run.pr_url} |")
    if run.baseline_metrics:
        lines.append(f"| **Baseline Metrics** | `{run.baseline_metrics}` |")

    lines.extend(["", "## User Stories & Acceptance Criteria", ""])
    if not stories:
        lines.append("_No user stories recorded._")
    else:
        for story in stories:
            lines.append(f"### {story.id}: {story.title}")
            lines.append(f"> {story.story_text}")
            lines.append("")
            if story.acceptance_criteria:
                lines.append("| AC ID | Given | When | Then |")
                lines.append("| :--- | :--- | :--- | :--- |")
                for ac in story.acceptance_criteria:
                    lines.append(f"| `{ac.id}` | {ac.given} | {ac.when} | {ac.then} |")
                lines.append("")

    lines.extend(["## Task DAG Execution Summary", ""])
    lines.append("| Task ID | Title | Depends On | Status | Attempts |")
    lines.append("| :--- | :--- | :--- | :--- | :--- |")
    for task in tasks:
        deps = ", ".join(task.depends_on) or "-"
        lines.append(
            f"| `{task.id}` | {task.title} | {deps} | `{task.status.value}` "
            f"| {task.attempts}/{task.max_retries} |"
        )

    lines.extend(["", "## Gate Verification Telemetry", ""])
    if not gate_runs:
        lines.append("_No gate runs recorded._")
    else:
        lines.append("| Gate ID | Type | Task | Passed | Duration (ms) | Scope Warnings |")
        lines.append("| :--- | :--- | :--- | :--- | ---: | :--- |")
        for gate in gate_runs:
            warnings = ", ".join(gate.scope_warnings) if gate.scope_warnings else "-"
            status_badge = "PASS" if gate.passed else "FAIL"
            lines.append(
                f"| `{gate.id}` | `{gate.gate_type.value}` | `{gate.task_id or '-'}` "
                f"| **{status_badge}** | {gate.duration_ms} | {warnings} |"
            )

    lines.append("")
    return "\n".join(lines)


def write_report(
    *,
    repo_path: Path,
    run: RunRecord,
    stories: list[Story],
    tasks: list[TaskRecord],
    gate_runs: list[GateRunRecord],
) -> Path:
    """Write `report.md` into `.machina/runs/<run_id>/report.md`."""
    content = render_report(run=run, stories=stories, tasks=tasks, gate_runs=gate_runs)
    target = run_dir(repo_path, run.id) / "report.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def open_github_pr(
    *,
    repo_path: Path,
    integration_branch: str,
    base_branch: str,
    title: str,
    report_path: Path,
) -> str | None:
    """Push integration branch and open a GitHub PR via `gh pr create`.

    Returns the PR URL if created, or `None` gracefully if no git remote or `gh` CLI is available.
    """
    repo_path = repo_path.resolve()
    if not shutil.which("gh"):
        return None

    remote_proc = subprocess.run(
        ["git", "remote"],
        cwd=repo_path,
        capture_output=True,
        text=True,
        check=False,
    )
    remotes = [r.strip() for r in remote_proc.stdout.splitlines() if r.strip()]
    if "origin" not in remotes:
        return None

    push_proc = subprocess.run(
        ["git", "push", "-u", "origin", integration_branch],
        cwd=repo_path,
        capture_output=True,
        text=True,
        check=False,
    )
    if push_proc.returncode != 0:
        return None

    pr_proc = subprocess.run(
        [
            "gh",
            "pr",
            "create",
            "--base",
            base_branch,
            "--head",
            integration_branch,
            "--title",
            title,
            "--body-file",
            str(report_path),
        ],
        cwd=repo_path,
        capture_output=True,
        text=True,
        check=False,
    )
    if pr_proc.returncode != 0:
        return None

    return pr_proc.stdout.strip().splitlines()[-1].strip()
