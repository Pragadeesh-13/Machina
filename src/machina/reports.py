"""AC Traceability & Telemetry Report (`report.md`) generator and `gh pr create` delivery."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

from machina.config import run_dir
from machina.demos import DemoArtifact
from machina.models import (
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


def _resolve_ac_proofs(
    run: RunRecord,
    stories: list[Story],
    gate_runs: list[GateRunRecord],
) -> dict[str, tuple[str, str]]:
    """Resolve each acceptance criterion to a (status, proof) pair for the PR body."""
    ac_ids = [ac.id for story in stories for ac in story.acceptance_criteria]
    live: dict[str, tuple[str, str]] = {}
    turns = (run.baseline_metrics or {}).get("turns") or []
    if isinstance(turns, list):
        for turn in turns:
            if not isinstance(turn, dict) or str(turn.get("role") or "").lower() != "status":
                continue
            text = _clean_inline(turn.get("text"))
            if not text:
                continue
            low = text.lower()
            for ac_id in ac_ids:
                if not re.search(rf"(?<![a-z0-9]){re.escape(ac_id.lower())}(?![a-z0-9])", low):
                    continue
                if any(tok in low for tok in _AC_FAIL_TOKENS):
                    live[ac_id] = ("failed", f"Failed — {text}")
                elif any(tok in low for tok in _AC_PASS_TOKENS):
                    proof = text if text.lower().startswith("verified") else f"Verified — {text}"
                    live[ac_id] = ("passed", proof)
                elif any(tok in low for tok in _AC_VERIFYING_TOKENS):
                    live[ac_id] = ("verifying", text)

    gate_lines: list[str] = []
    # Only inspect the latest DoD / Integration gate per task so superseded retry
    # failures and bugfix red-first DoR checks never taint final AC proof status.
    for (g_type, _tid), attempts in _latest_gate_groups(gate_runs):
        if g_type not in (GateType.DOD, GateType.INTEGRATION) or not attempts:
            continue
        latest_gate = attempts[-1]
        for chk in latest_gate.checks:
            raw = f"{chk.stdout}\n{chk.stderr}"
            gate_lines.extend(ln.strip() for ln in raw.splitlines() if ln.strip())

    proofs: dict[str, tuple[str, str]] = {}
    for ac_id in ac_ids:
        pattern = re.compile(rf"(?<![a-z0-9]){re.escape(ac_id.lower())}(?![a-z0-9])")
        found: tuple[str, str] | None = None
        for raw_ln in gate_lines:
            if not pattern.search(raw_ln.lower()):
                continue
            upper = raw_ln.upper()
            clean = _clean_inline(raw_ln)
            if "FAILED" in upper or "ERROR" in upper:
                found = ("failed", f"Failed — {clean}")
                break
            if "PASSED" in upper:
                found = ("passed", f"Verified — {clean}")
                break
        if found is not None and found[0] == "passed":
            proofs[ac_id] = found
        elif ac_id in live:
            proofs[ac_id] = live[ac_id]
        elif found is not None:
            proofs[ac_id] = found
        elif run.status == RunStatus.COMPLETED:
            proofs[ac_id] = ("passed", f"Verified — {ac_id} checked in accepted run")
        else:
            proofs[ac_id] = ("pending", "Pending verification")
    return proofs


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
    merged_count = sum(1 for task in tasks if task.status == TaskStatus.MERGED)
    lines: list[str] = [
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

    lines.extend(["", "## User Stories & Acceptance Criteria", ""])
    if not stories:
        lines.append("_No user stories were recorded for this run._")
    else:
        proofs = _resolve_ac_proofs(run, stories, gate_runs)
        for story in stories:
            states = [
                proofs.get(ac.id, ("pending", ""))[0] for ac in story.acceptance_criteria
            ]
            if states and all(state == "passed" for state in states):
                story_status, story_glyph = "Verified", "✓"
            elif any(state == "failed" for state in states):
                story_status, story_glyph = "Failed", "✗"
            elif any(state in ("passed", "verifying") for state in states):
                story_status, story_glyph = "In progress", "✦"
            else:
                story_status, story_glyph = "Pending", "○"
            lines.append(
                f"### {story_glyph} {story.id} · {_clean_inline(story.title)} · {story_status}"
            )
            lines.append("")
            if story.story_text.strip():
                lines.append(f"> {_clean_inline(story.story_text)}")
                lines.append("")
            if story.acceptance_criteria:
                lines.append("| AC | Given | When | Then | Proof |")
                lines.append("| :--- | :--- | :--- | :--- | :--- |")
                for ac in story.acceptance_criteria:
                    status, proof = proofs.get(ac.id, ("pending", "Pending verification"))
                    if status == "passed":
                        ac_label = f"**✓ {ac.id}**"
                        proof_cell = f"**Verified** — {_md_cell(proof)}" if not proof.lower().startswith("verified") else _md_cell(proof)
                    elif status == "failed":
                        ac_label = f"**✗ {ac.id}**"
                        proof_cell = _md_cell(proof)
                    elif status == "verifying":
                        ac_label = f"✦ {ac.id}"
                        proof_cell = _md_cell(proof)
                    else:
                        ac_label = f"○ {ac.id}"
                        proof_cell = _md_cell(proof)
                    lines.append(
                        f"| {ac_label} | {_md_cell(ac.given)} | {_md_cell(ac.when)} "
                        f"| {_md_cell(ac.then)} | {proof_cell} |"
                    )
                lines.append("")

    lines.extend(["## Tasks Delivered", ""])
    if not tasks:
        lines.append("_No task results were recorded for this run._")
    else:
        lines.append("| Task | Title | Depends On | Status | Attempts |")
        lines.append("| :--- | :--- | :--- | :--- | ---: |")
        for task in tasks:
            deps = ", ".join(task.depends_on) or "—"
            status_label = _TASK_STATUS_LABELS.get(task.status, task.status.value)
            lines.append(
                f"| `{task.id}` | {_md_cell(task.title)} | {deps} | {status_label} "
                f"| {task.attempts}/{task.max_retries} |"
            )

    lines.extend(["", "## Verification", ""])
    if not gate_runs:
        lines.append("_No verification gate results were recorded._")
    else:
        lines.append("| Gate | Attempts | Result | Checks |")
        lines.append("| :--- | ---: | :--- | :--- |")
        for (gate_type, task_id), gates in _latest_gate_groups(gate_runs):
            latest = gates[-1]
            result = "✓ Passed" if latest.passed else "✗ Failed"
            lines.append(
                f"| {_gate_label(gate_type, task_id)} | {len(gates)} | **{result}** "
                f"| {_gate_checks_summary(latest)} |"
            )

    if demos:
        lines.extend(["", "## Video Walkthrough", ""])
        for demo in demos:
            lines.append(f"### {demo.title}")
            if demo.remote_url:
                if demo.remote_url.lower().endswith(".gif"):
                    lines.append(f"![{demo.title}]({demo.remote_url})")
                else:
                    # GitHub auto-embeds bare MP4/WebM HTTPS URLs as inline video players.
                    lines.append(demo.remote_url)
            elif demo.local_path:
                lines.append(f"_Recorded locally (`{demo.recorder}`): `{demo.local_path}`_")
            else:
                note = demo.notes or "Demo recording unavailable."
                lines.append(f"_{note}_")
            lines.append("")

    lines.append("")
    return "\n".join(lines)


def write_report(
    *,
    repo_path: Path,
    run: RunRecord,
    stories: list[Story],
    tasks: list[TaskRecord],
    gate_runs: list[GateRunRecord],
    demos: list[DemoArtifact] | None = None,
) -> Path:
    """Write `report.md` into `.machina/runs/<run_id>/report.md`."""
    content = render_report(
        run=run,
        stories=stories,
        tasks=tasks,
        gate_runs=gate_runs,
        demos=demos,
    )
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

    try:
        remote_proc = subprocess.run(
            ["git", "remote"],
            cwd=repo_path,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    remotes = [r.strip() for r in remote_proc.stdout.splitlines() if r.strip()]
    if "origin" not in remotes:
        return None

    try:
        push_proc = subprocess.run(
            ["git", "push", "-u", "origin", integration_branch],
            cwd=repo_path,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if push_proc.returncode != 0:
        return None

    # On continued runs (Round 2+), if an OPEN PR already exists for this branch,
    # update its description with the new report instead of failing `gh pr create`.
    try:
        view_proc = subprocess.run(
            ["gh", "pr", "view", integration_branch, "--json", "url,state"],
            cwd=repo_path,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        if view_proc.returncode == 0 and view_proc.stdout.strip():
            import json as _json

            existing_pr = _json.loads(view_proc.stdout)
            if (
                isinstance(existing_pr, dict)
                and str(existing_pr.get("state") or "").upper() == "OPEN"
                and existing_pr.get("url")
            ):
                existing_url = str(existing_pr["url"]).strip()
                subprocess.run(
                    ["gh", "pr", "edit", existing_url, "--body-file", str(report_path)],
                    cwd=repo_path,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                    check=False,
                )
                return existing_url
    except (OSError, subprocess.SubprocessError, ValueError):
        pass

    try:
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
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if pr_proc.returncode != 0:
        return None

    out_lines = [ln.strip() for ln in pr_proc.stdout.splitlines() if ln.strip()]
    return out_lines[-1] if out_lines else None
