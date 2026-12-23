"""Tests for PR video demo recording (feature demo, bugfix before/after) and report rendering."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from machina.config import DemoConfig, MachinaConfig
from machina.demos import DemoArtifact, planned_demo_stages, record_run_demos
from machina.models import RunProfile, RunRecord, RunStatus
from machina.reports import render_report
from machina.sandbox.worktree import WorktreeManager


def _init_repo(repo_path: Path) -> str:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@machina.local"], cwd=repo_path, check=True)
    subprocess.run(["git", "config", "user.name", "Machina Test"], cwd=repo_path, check=True)
    (repo_path / "app.py").write_text("STATE = 'buggy'\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_path, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo_path, check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_path, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_planned_demo_stages_by_profile() -> None:
    run = RunRecord(
        id="run-1234abcd",
        title="Fix login crash",
        repo_path="/tmp/repo",
        profile=RunProfile.BUGFIX,
        base_commit="base123",
        integration_branch="fix/fix-login-crash",
        status=RunStatus.INTEGRATING,
    )
    bugfix_stages = planned_demo_stages(RunProfile.BUGFIX, run)
    assert [s[0] for s in bugfix_stages] == ["before", "after"]
    assert bugfix_stages[0][1] == "base123"
    assert bugfix_stages[1][1] == "fix/fix-login-crash"

    feature_stages = planned_demo_stages(RunProfile.FEATURE, run)
    assert [s[0] for s in feature_stages] == ["after"]
    assert feature_stages[0][1] == "fix/fix-login-crash"


def test_record_run_demos_bugfix_before_and_after_command(tmp_path: Path) -> None:
    base_sha = _init_repo(tmp_path)
    wm = WorktreeManager(tmp_path)
    integration = wm.ensure_integration_branch(
        "run-bug1", base_sha, title="Fix login crash", profile="bugfix"
    )
    branch, wt = wm.create_worktree("run-bug1", "T1", integration)
    (wt / "app.py").write_text("STATE = 'fixed'\n", encoding="utf-8")
    wm.commit_all(wt, "fix: resolve login crash")
    wm.merge_task_branch("run-bug1", "T1", branch, integration)
    wm.remove_worktree(wt, branch_name=branch, delete_branch=True)

    run = RunRecord(
        id="run-bug1",
        title="Fix login crash",
        repo_path=str(tmp_path),
        profile=RunProfile.BUGFIX,
        base_commit=base_sha,
        integration_branch=integration,
        status=RunStatus.INTEGRATING,
    )
    # Custom command reads app.py from the checked-out worktree and writes it to $MACHINA_DEMO_OUT
    py_exe = sys.executable
    cmd = (
        f'"{py_exe}" -c "import os, pathlib; '
        "data = pathlib.Path('app.py').read_text(); "
        "pathlib.Path(os.environ['MACHINA_DEMO_OUT']).write_text(os.environ['MACHINA_DEMO_STAGE'] + ':' + data)\""
    )
    cfg = MachinaConfig(
        demo=DemoConfig(enabled=True, mode="command", command=cmd, upload_strategy="none")
    )

    demos = record_run_demos(repo_path=tmp_path, run=run, config=cfg, worktree_manager=wm)
    assert len(demos) == 2
    assert demos[0].stage == "before"
    assert demos[1].stage == "after"
    assert demos[0].local_path and Path(demos[0].local_path).read_text().startswith("before:STATE = 'buggy'")
    assert demos[1].local_path and Path(demos[1].local_path).read_text().startswith("after:STATE = 'fixed'")


def test_vhs_recorder_falls_back_to_repo_tape_and_finds_winget_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    from machina import demos
    from machina.config import DemoConfig

    repo = tmp_path / "repo"
    worktree = tmp_path / "worktree"
    (repo / ".machina").mkdir(parents=True)
    (repo / ".machina" / "demo.tape").write_text("Set Shell powershell\n", encoding="utf-8")
    worktree.mkdir()
    cfg = DemoConfig(enabled=True, mode="auto", upload_strategy="none")

    fake_vhs = tmp_path / "vhs.exe"
    fake_vhs.write_text("", encoding="utf-8")
    monkeypatch.setattr(demos, "_find_vhs", lambda: str(fake_vhs))
    monkeypatch.setattr(shutil, "which", lambda name: None if name == "vhs" else f"/bin/{name}")

    assert demos._find_tape(worktree, cfg, repo) == (repo / ".machina" / "demo.tape").resolve()
    assert demos.resolve_recorder(worktree, cfg, repo) == "vhs"


def test_render_report_embeds_video_walkthrough_urls() -> None:
    run = RunRecord(
        id="run-demo1",
        title="Fix login crash",
        repo_path="/tmp/repo",
        profile=RunProfile.BUGFIX,
        base_commit="abcdef123456",
        integration_branch="fix/fix-login-crash",
        status=RunStatus.INTEGRATING,
    )
    demos = [
        DemoArtifact(
            stage="before",
            title="Before (Bug Reproduction)",
            remote_url="https://github.com/org/repo/releases/download/machina-demos/fix-login-crash-before.mp4",
            recorder="playwright",
        ),
        DemoArtifact(
            stage="after",
            title="After (Fix Verified)",
            remote_url="https://github.com/org/repo/releases/download/machina-demos/fix-login-crash-after.mp4",
            recorder="playwright",
        ),
    ]
    md = render_report(run=run, stories=[], tasks=[], gate_runs=[], demos=demos)
    assert "## Video Walkthrough" in md
    assert "### Before (Bug Reproduction)" in md
    assert "fix-login-crash-before.mp4" in md
    assert "### After (Fix Verified)" in md
    assert "fix-login-crash-after.mp4" in md
