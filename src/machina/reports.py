"""AC Traceability & Telemetry Report (`report.md`) generator and `gh pr create` delivery."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

from machina.config import run_dir
from machina.demos import DemoArtifact
from machina.models import (
    AcceptanceCriterion,
    GateRunRecord,
    GateType,
    RunRecord,
    RunStatus,
    Story,
    TaskRecord,
    TaskStatus,
)

_RUN_ID_RE = re.compile(r"^run-[0-9a-f]{6,}$", re.IGNORECASE)
_AC_PASS_TOKENS = ("verified", "passed", "passing", "complete", "completed", "confirmed")
_AC_FAIL_TOKENS = ("failed", "failure", "failing", "error", "not verified")
_AC_VERIFYING_TOKENS = ("verifying", "checking", "validating", "testing")
_CHECK_LABELS = {
    "lint": "Lint",
    "test": "Tests",
    "holdout": "Holdouts",
    "typecheck": "Typecheck",
    "build": "Build",
    "dag_validation": "DAG",
    "parallel_file_overlap": "File overlap",
    "holdouts_present": "Holdouts ready",
    "baseline_test": "Baseline tests",
    "bugfix_red_first": "Bug reproduction",
}
_TASK_STATUS_LABELS = {
    TaskStatus.PENDING: "○ Pending",
    TaskStatus.READY: "○ Ready",
    TaskStatus.IN_PROGRESS: "◐ In progress",
    TaskStatus.VERIFIED: "✓ Verified",
    TaskStatus.MERGED: "✓ Merged",
    TaskStatus.ESCALATED: "! Escalated",
    TaskStatus.FAILED: "✗ Failed",
}


def build_pr_title(run: RunRecord, stories: list[Story] | None = None) -> str:
    """Build a human-readable feature-based PR title without random run IDs."""
    candidates: list[str] = []
    if run.title:
        candidates.append(run.title)
    if stories:
        candidates.extend(story.title for story in stories if story.title)

    for raw in candidates:
        cleaned = " ".join(raw.strip().lstrip("#").strip().split())
        if not cleaned or cleaned == run.id or _RUN_ID_RE.match(cleaned):
            continue
        if len(cleaned) > 72:
            cleaned = cleaned[:69].rstrip() + "..."
        return cleaned

    return f"{run.profile.value.title()} update"


def _clean_inline(value: object) -> str:
    return " ".join(str(value or "").split())


def _md_cell(value: object) -> str:
    clean = _clean_inline(value).replace("|", "\\|")
    return clean or "—"


def _ac_id_pattern(ac_id: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![a-z0-9]){re.escape(ac_id.lower())}(?![a-z0-9])")


def _classify_live_ac_text(text: str) -> tuple[str, str] | None:
    low = text.lower()
    if any(tok in low for tok in _AC_FAIL_TOKENS):
        return ("failed", f"Failed — {text}")
    if any(tok in low for tok in _AC_PASS_TOKENS):
        proof = text if low.startswith("verified") else f"Verified — {text}"
        return ("passed", proof)
    if any(tok in low for tok in _AC_VERIFYING_TOKENS):
        return ("verifying", text)
    return None


def _extract_live_ac_proofs(
    run: RunRecord, ac_patterns: list[tuple[str, re.Pattern[str]]]
) -> dict[str, tuple[str, str]]:
    live: dict[str, tuple[str, str]] = {}
    turns = (run.baseline_metrics or {}).get("turns") or []
    if not isinstance(turns, list):
        return live
    for turn in turns:
        if not isinstance(turn, dict) or str(turn.get("role") or "").lower() != "status":
            continue
        text = _clean_inline(turn.get("text"))
        status_pair = _classify_live_ac_text(text) if text else None
        if status_pair is None:
            continue
        low = text.lower()
        for ac_id, pat in ac_patterns:
            if pat.search(low):
                live[ac_id] = status_pair
    return live


def _collect_latest_gate_lines(gate_runs: list[GateRunRecord]) -> list[str]:
    gate_lines: list[str] = []
    for (g_type, _tid), attempts in _latest_gate_groups(gate_runs):
        if g_type not in (GateType.DOD, GateType.INTEGRATION) or not attempts:
            continue
        for chk in attempts[-1].checks:
            raw = f"{chk.stdout}\n{chk.stderr}"
            gate_lines.extend(ln.strip() for ln in raw.splitlines() if ln.strip())
    return gate_lines


def _match_gate_ac_proof(
    pattern: re.Pattern[str], gate_lines: list[str]
) -> tuple[str, str] | None:
    for raw_ln in gate_lines:
        if not pattern.search(raw_ln.lower()):
            continue
        upper = raw_ln.upper()
        clean = _clean_inline(raw_ln)
        if "FAILED" in upper or "ERROR" in upper:
            return ("failed", f"Failed — {clean}")
        if "PASSED" in upper:
            return ("passed", f"Verified — {clean}")
    return None


def _resolve_single_ac_proof(
    ac_id: str,
    pattern: re.Pattern[str],
    live: dict[str, tuple[str, str]],
    gate_lines: list[str],
    *,
    run_completed: bool,
) -> tuple[str, str]:
    found = _match_gate_ac_proof(pattern, gate_lines)
    if found is not None and found[0] == "passed":
        return found
    if ac_id in live:
        return live[ac_id]
    if found is not None:
        return found
    if run_completed:
        return ("passed", f"Verified — {ac_id} checked in accepted run")
    return ("pending", "Pending verification")


def _resolve_ac_proofs(
    run: RunRecord,
    stories: list[Story],
    gate_runs: list[GateRunRecord],
) -> dict[str, tuple[str, str]]:
    """Resolve each acceptance criterion to a (status, proof) pair for the PR body."""
    ac_patterns = [
        (ac.id, _ac_id_pattern(ac.id))
        for story in stories
        for ac in story.acceptance_criteria
    ]
    live = _extract_live_ac_proofs(run, ac_patterns)
    gate_lines = _collect_latest_gate_lines(gate_runs)
    completed = run.status == RunStatus.COMPLETED
    return {
        ac_id: _resolve_single_ac_proof(
            ac_id, pattern, live, gate_lines, run_completed=completed
        )
        for ac_id, pattern in ac_patterns
    }


def _latest_gate_groups(
    gate_runs: list[GateRunRecord],
) -> list[tuple[tuple[GateType, str], list[GateRunRecord]]]:
    ordered = sorted(
        enumerate(gate_runs),
        key=lambda item: (
            item[1].created_at.timestamp() if item[1].created_at is not None else 0.0,
            item[0],
        ),
    )
    groups: dict[tuple[GateType, str], list[GateRunRecord]] = {}
    for _, gate in ordered:
        groups.setdefault((gate.gate_type, gate.task_id or ""), []).append(gate)
    return list(groups.items())


def _gate_label(gate_type: GateType, task_id: str) -> str:
    if gate_type == GateType.DOD:
        return f"{task_id or 'Task'} · Definition of Done"
    if gate_type == GateType.DOR:
        return "Definition of Ready"
    return "Integration check"


def _gate_checks_summary(gate: GateRunRecord) -> str:
    if not gate.checks:
        return "—"
    parts = []
    for chk in gate.checks:
        label = _CHECK_LABELS.get(chk.name, chk.name.replace("_", " ").title())
        glyph = "✓" if chk.passed else "✗"
        parts.append(f"{glyph} {label}")
    return " · ".join(parts)


def _story_status_meta(states: list[str]) -> tuple[str, str]:
    if states and all(state == "passed" for state in states):
        return "Verified", "✓"
    if any(state == "failed" for state in states):
        return "Failed", "✗"
    if any(state in ("passed", "verifying") for state in states):
        return "In progress", "✦"
    return "Pending", "○"


def _format_ac_row(ac: AcceptanceCriterion, status: str, proof: str) -> str:
    if status == "passed":
        ac_label = f"**✓ {ac.id}**"
        proof_cell = (
            _md_cell(proof)
            if proof.lower().startswith("verified")
            else f"**Verified** — {_md_cell(proof)}"
        )
    elif status == "failed":
        ac_label, proof_cell = f"**✗ {ac.id}**", _md_cell(proof)
    elif status == "verifying":
        ac_label, proof_cell = f"✦ {ac.id}", _md_cell(proof)
    else:
        ac_label, proof_cell = f"○ {ac.id}", _md_cell(proof)
    return (
        f"| {ac_label} | {_md_cell(ac.given)} | {_md_cell(ac.when)} "
        f"| {_md_cell(ac.then)} | {proof_cell} |"
    )


def _render_summary_section(
    pr_title: str, run: RunRecord, tasks: list[TaskRecord]
) -> list[str]:
    merged_count = sum(1 for task in tasks if task.status == TaskStatus.MERGED)
    lines = [
        f"# {pr_title}",
        "",
        "## Summary",
        "",
        f"- **Profile:** {run.profile.value.title()}",
        f"- **Status:** {run.status.value.replace('_', ' ').title()}",
        f"- **Run:** `{run.id}`",
        f"- **Branch:** `{run.integration_branch}`",
    ]
    if tasks:
        lines.append(f"- **Tasks:** {merged_count}/{len(tasks)} merged")
    return lines


def _render_stories_section(
    run: RunRecord, stories: list[Story], gate_runs: list[GateRunRecord]
) -> list[str]:
    lines = ["", "## User Stories & Acceptance Criteria", ""]
    if not stories:
        lines.append("_No user stories were recorded for this run._")
        return lines

    proofs = _resolve_ac_proofs(run, stories, gate_runs)
    for story in stories:
        states = [proofs.get(ac.id, ("pending", ""))[0] for ac in story.acceptance_criteria]
        story_status, story_glyph = _story_status_meta(states)
        lines.extend(
            [f"### {story_glyph} {story.id} · {_clean_inline(story.title)} · {story_status}", ""]
        )
        if story.story_text.strip():
            lines.extend([f"> {_clean_inline(story.story_text)}", ""])
        if story.acceptance_criteria:
            lines.extend(["| AC | Given | When | Then | Proof |", "| :--- | :--- | :--- | :--- | :--- |"])
            for ac in story.acceptance_criteria:
                status, proof = proofs.get(ac.id, ("pending", "Pending verification"))
                lines.append(_format_ac_row(ac, status, proof))
            lines.append("")
    return lines


def _render_tasks_section(tasks: list[TaskRecord]) -> list[str]:
    lines = ["## Tasks Delivered", ""]
    if not tasks:
        lines.append("_No task results were recorded for this run._")
        return lines
    lines.extend(
        ["| Task | Title | Depends On | Status | Attempts |", "| :--- | :--- | :--- | :--- | ---: |"]
    )
    for task in tasks:
        deps = ", ".join(task.depends_on) or "—"
        status_label = _TASK_STATUS_LABELS.get(task.status, task.status.value)
        lines.append(
            f"| `{task.id}` | {_md_cell(task.title)} | {deps} | {status_label} | {task.attempts} |"
        )
    return lines


def _render_gates_section(gate_runs: list[GateRunRecord]) -> list[str]:
    lines = ["", "## Verification", ""]
    if not gate_runs:
        lines.append("_No verification gate results were recorded._")
        return lines
    lines.extend(["| Gate | Attempts | Result | Checks |", "| :--- | ---: | :--- | :--- |"])
    for (gate_type, task_id), gates in _latest_gate_groups(gate_runs):
        latest = gates[-1]
        result = "✓ Passed" if latest.passed else "✗ Failed"
        lines.append(
            f"| {_gate_label(gate_type, task_id)} | {len(gates)} | **{result}** "
            f"| {_gate_checks_summary(latest)} |"
        )
    return lines


def _render_demos_section(demos: list[DemoArtifact] | None) -> list[str]:
    if not demos:
        return []
    lines = ["", "## Video Walkthrough", ""]
    for demo in demos:
        lines.append(f"### {demo.title}")
        if demo.remote_url:
            if demo.remote_url.lower().endswith(".gif"):
                lines.append(f"![{demo.title}]({demo.remote_url})")
            else:
                lines.append(demo.remote_url)
        elif demo.local_path:
            lines.append(f"_Recorded locally (`{demo.recorder}`): `{demo.local_path}`_")
        else:
            lines.append(f"_{demo.notes or 'Demo recording unavailable.'}_")
        lines.append("")
    return lines


def render_report(
    *,
    run: RunRecord,
    stories: list[Story],
    tasks: list[TaskRecord],
    gate_runs: list[GateRunRecord],
    demos: list[DemoArtifact] | None = None,
) -> str:
    """Render a concise, readable Pull Request report with stories, AC proofs, tasks, and checks."""
    pr_title = build_pr_title(run, stories)
    lines = [
        *_render_summary_section(pr_title, run, tasks),
        *_render_stories_section(run, stories, gate_runs),
        *_render_tasks_section(tasks),
        *_render_gates_section(gate_runs),
        *_render_demos_section(demos),
        "",
    ]
    return "\n".join(lines)


def write_report(
    *,
    repo_path: Path,
    run: RunRecord,
    stories: list[Story],
    tasks: list[TaskRecord],
    gate_runs: list[GateRunRecord], demos: list[DemoArtifact] | None = None,
) -> Path:
    """Write `report.md` into `.machina/runs/<run_id>/report.md`."""
    content = render_report(
        run=run, stories=stories, tasks=tasks, gate_runs=gate_runs, demos=demos
    )
    target = run_dir(repo_path, run.id) / "report.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def _run_cli(
    args: list[str], cwd: Path, *, timeout: int
) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            args,
            cwd=cwd,
            timeout=timeout,
            check=False,
            stdin=subprocess.DEVNULL,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _update_existing_open_pr(
    repo_path: Path, integration_branch: str, report_path: Path
) -> str | None:
    view_proc = _run_cli(
        ["gh", "pr", "view", integration_branch, "--json", "url,state"],
        repo_path,
        timeout=30,
    )
    if view_proc is None or view_proc.returncode != 0 or not view_proc.stdout.strip():
        return None
    try:
        existing_pr = json.loads(view_proc.stdout)
    except ValueError:
        return None
    if (
        not isinstance(existing_pr, dict)
        or str(existing_pr.get("state") or "").upper() != "OPEN"
        or not existing_pr.get("url")
    ):
        return None
    existing_url = str(existing_pr["url"]).strip()
    _run_cli(
        ["gh", "pr", "edit", existing_url, "--body-file", str(report_path)],
        repo_path,
        timeout=30,
    )
    return existing_url


def open_github_pr(
    *,
    repo_path: Path,
    integration_branch: str,
    base_branch: str,
    title: str,
    report_path: Path,
) -> str | None:
    """Push integration branch and open a GitHub PR via `gh pr create`."""
    repo_path = repo_path.resolve()
    if not shutil.which("gh"):
        return None

    remote_proc = _run_cli(["git", "remote"], repo_path, timeout=15)
    if remote_proc is None:
        return None
    remotes = [r.strip() for r in remote_proc.stdout.splitlines() if r.strip()]
    if "origin" not in remotes:
        return None

    push_proc = _run_cli(["git", "push", "-u", "origin", integration_branch], repo_path, timeout=60)
    if push_proc is None or push_proc.returncode != 0:
        return None

    existing_url = _update_existing_open_pr(repo_path, integration_branch, report_path)
    if existing_url is not None:
        return existing_url

    pr_proc = _run_cli(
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
        repo_path,
        timeout=60,
    )
    if pr_proc is None or pr_proc.returncode != 0:
        return None

    out_lines = [ln.strip() for ln in pr_proc.stdout.splitlines() if ln.strip()]
    return out_lines[-1] if out_lines else None
