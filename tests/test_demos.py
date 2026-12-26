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


def test_record_run_demos_uses_exec_thread_with_selected_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from machina import demos
    from machina.config import DefaultsConfig, demos_dir

    base_sha = _init_repo(tmp_path)
    wm = WorktreeManager(tmp_path)
    integration = wm.ensure_integration_branch(
        "run-vid1", base_sha, title="Add widget", profile="feature"
    )
    branch, wt = wm.create_worktree("run-vid1", "T1", integration)
    (wt / "app.py").write_text("STATE = 'feature'\n", encoding="utf-8")
    wm.commit_all(wt, "feat: add widget")
    wm.merge_task_branch("run-vid1", "T1", branch, integration)
    wm.remove_worktree(wt, branch_name=branch, delete_branch=True)

    run = RunRecord(
        id="run-vid1",
        title="Add widget",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit=base_sha,
        integration_branch=integration,
        status=RunStatus.INTEGRATING,
        baseline_metrics={"exec_thread_id": "thread-exec-1"},
    )
    cfg = MachinaConfig(
        defaults=DefaultsConfig(
            t3_provider="opencode",
            t3_model="opencode-go/deepseek-v4.1-flash",
        ),
        demo=DemoConfig(enabled=True, mode="auto", upload_strategy="none", timeout_seconds=5),
    )
    calls: list[dict[str, object]] = []
    real_which = demos.shutil.which

    def _fake_dispatch(**kwargs: object) -> object:
        calls.append(kwargs)
        out_path = demos_dir(tmp_path, run.id) / "after.mp4"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"fake-video")
        return type("Result", (), {"thread_id": "thread-video-1"})()

    monkeypatch.setattr(demos, "_default_t3_dispatch", _fake_dispatch)
    monkeypatch.setattr(
        demos.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in ("t3", "ffmpeg") else real_which(name),
    )

    results = record_run_demos(
        repo_path=tmp_path, run=run, config=cfg, worktree_manager=wm
    )
    assert len(results) == 1
    assert results[0].recorder == "exec_thread"
    assert results[0].local_path and Path(results[0].local_path).exists()
    assert calls, "exec thread was not asked to record the PR video"
    assert calls[0]["existing_thread_id"] == "thread-exec-1"
    assert calls[0]["provider"] == "opencode"
    assert calls[0]["model"] == "opencode-go/deepseek-v4.1-flash"
    prompt = str(calls[0]["prompt_text"])
    assert "Continue in this same execution thread" in prompt
    assert "do NOT spawn a separate/dedicated video-recording subagent" in prompt
    assert "actually launch and USE the implemented feature end-to-end" in prompt
    assert "Do NOT record a generic Machina tour" in prompt
    assert "no initial blank" in prompt.lower()
    assert str(demos_dir(tmp_path, run.id) / "after.mp4") in prompt


@pytest.mark.skipif(
    __import__("shutil").which("ffmpeg") is None,
    reason="ffmpeg is required to build and trim a video fixture",
)
def test_trim_leading_blank_removes_blank_intro(tmp_path: Path) -> None:
    from machina import demos

    video = tmp_path / "demo.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=0x1d1d2d:s=64x64:d=1.2",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=64x64:rate=10:duration=1.0",
            "-filter_complex",
            "[0:v][1:v]concat=n=2:v=1:a=0[v]",
            "-map",
            "[v]",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(video),
        ],
        check=True,
        capture_output=True,
    )

    def _duration() -> float:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=nw=1:nk=1",
                str(video),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        return float(proc.stdout.strip())

    before = _duration()
    demos._trim_leading_blank(video)
    after = _duration()
    assert after < before - 0.5
    assert after >= 0.5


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


def test_pr_video_prompt_includes_multi_story_checklist_and_zero_dead_air(tmp_path: Path) -> None:
    """PR video prompt embeds all stories from stories.yaml and mandates zero startup dead air."""
    from machina.demos import _build_pr_video_thread_prompt

    run_id = "run-multi-story"
    plan_dir = tmp_path / ".machina" / "runs" / run_id
    plan_dir.mkdir(parents=True)
    (plan_dir / "stories.yaml").write_text(
        "stories:\n"
        "  - id: US-1\n"
        "    title: Sidebar Git Sync control\n"
        "    acceptance_criteria:\n"
        "      - id: AC-1\n"
        "        then: Clicking sync pulls commits and shows a toast\n"
        "  - id: US-2\n"
        "    title: Composer spacing polish\n"
        "  - id: US-3\n"
        "    title: Persisted plan revision turns in Conversation\n",
        encoding="utf-8",
    )
    run = RunRecord(
        id=run_id,
        title="Multi-feature run",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc",
        integration_branch="machina/multi",
    )
    prompt = _build_pr_video_thread_prompt(
        run=run,
        stage="after",
        heading="Feature Demo",
        worktree_path=tmp_path,
        repo_path=tmp_path,
        out_path=tmp_path / "after.mp4",
    )
    assert "MANDATORY FEATURE CHECKLIST" in prompt
    assert "[US-1] Sidebar Git Sync control" in prompt
    assert "[US-2] Composer spacing polish" in prompt
    assert "[US-3] Persisted plan revision turns in Conversation" in prompt
    assert "ZERO STARTUP DEAD AIR" in prompt
    assert "`Hide`" in prompt and "`Show`" in prompt

