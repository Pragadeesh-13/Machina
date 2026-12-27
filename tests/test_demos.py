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


def test_playwright_recorder_resolves_for_web_repos_without_vhs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from machina import demos
    from machina.config import DemoConfig

    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / "package.json").write_text('{"name": "demo"}\n', encoding="utf-8")
    cfg = DemoConfig(enabled=True, mode="auto", upload_strategy="none")

    monkeypatch.setattr(demos, "_has_playwright", lambda: True)
    # Default use_docker=True refuses silent host Playwright fallback.
    assert demos.resolve_recorder(worktree, cfg, tmp_path) is None
    # Explicit use_docker=False permits host Playwright when requested.
    cfg_host = DemoConfig(enabled=True, mode="auto", use_docker=False, upload_strategy="none")
    assert demos.resolve_recorder(worktree, cfg_host, tmp_path) == "playwright"
    assert not hasattr(demos, "_find_vhs")
    assert not hasattr(demos, "_record_via_vhs")


def test_record_run_demos_uses_exec_thread_with_selected_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from machina import demos
    from machina.config import DefaultsConfig, demos_dir
    from machina.sandbox import demo_sandbox
    from machina.sandbox.docker_runner import DockerRunner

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
        DockerRunner, "ensure_available", lambda self, force_refresh=False: "fake-29.0"
    )
    monkeypatch.setattr(
        demo_sandbox, "ensure_demo_image", lambda image="machina-demo:latest": True
    )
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
    assert "Playwright" in prompt
    assert "STRICT PER-STORY STORYBOARD" in prompt
    assert "Do NOT use VHS" in prompt
    assert "HARD PLAYWRIGHT ASSERTIONS" in prompt
    assert "ACTUALLY OPEN AND VIEW EVERY EXTRACTED PNG FRAME" in prompt
    assert "git status --short" in prompt
    assert "When " in prompt or "AC-1: Clicking sync pulls commits" in prompt


def test_pr_video_prompt_fast_mode_uses_intent_and_tasks_without_agile_files(tmp_path: Path) -> None:
    """Fast Mode prompt uses intent.md + tasks.yaml descriptions and omits stories.yaml/contract.md."""
    from machina.demos import _build_pr_video_thread_prompt

    run_id = "run-fast-vid"
    plan_dir = tmp_path / ".machina" / "runs" / run_id
    plan_dir.mkdir(parents=True)
    (plan_dir / "intent.md").write_text("Add trash icon near completed runs to delete them", encoding="utf-8")
    (plan_dir / "tasks.yaml").write_text(
        "tasks:\n"
        "  - id: T1\n"
        "    title: Sidebar delete icon\n"
        "    description: Clicking the trash icon deletes the completed run and decrements count\n",
        encoding="utf-8",
    )
    run = RunRecord(
        id=run_id,
        title="Delete completed runs",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc123",
        integration_branch="machina/delete-runs",
        baseline_metrics={"mode": "fast"},
    )
    prompt = _build_pr_video_thread_prompt(
        run=run,
        stage="after",
        heading="Feature Demo",
        worktree_path=tmp_path,
        repo_path=tmp_path,
        out_path=tmp_path / "after.mp4",
    )
    assert "Original user request: Add trash icon near completed runs to delete them" in prompt
    assert "[T1] Sidebar delete icon" in prompt
    assert "Clicking the trash icon deletes the completed run" in prompt
    assert "`intent.md`, `tasks.yaml`" in prompt
    assert "`stories.yaml`" not in prompt
    assert "`contract.md`" not in prompt


def test_pr_video_prompt_before_stage_does_not_ask_to_fix_code(tmp_path: Path) -> None:
    """Baseline 'before' recording reproduces the bug without contradicting read-only baseline rules."""
    from machina.demos import _build_pr_video_thread_prompt

    run = RunRecord(
        id="run-bug-before",
        title="Fix sidebar click",
        repo_path=str(tmp_path),
        profile=RunProfile.BUGFIX,
        base_commit="base999",
        integration_branch="fix/sidebar-click",
    )
    prompt = _build_pr_video_thread_prompt(
        run=run,
        stage="before",
        heading="Before (Bug Reproduction)",
        worktree_path=tmp_path,
        repo_path=tmp_path,
        out_path=tmp_path / "before.mp4",
    )
    assert "BASELINE REPRODUCTION STORYBOARD" in prompt
    assert "Do NOT modify any tracked source files" in prompt
    assert "PHASE 4 — ROOT-CAUSE FIX" not in prompt


def test_check_worktree_hygiene_detects_dirty_and_untracked_files(tmp_path: Path) -> None:
    from machina.demos import _check_worktree_hygiene

    _init_repo(tmp_path)
    assert _check_worktree_hygiene(tmp_path, "after") == []

    # Untracked temp script should fail hygiene
    (tmp_path / "record_demo.py").write_text("print('tmp')\n", encoding="utf-8")
    errs = _check_worktree_hygiene(tmp_path, "after")
    assert any("untracked temp files" in e and "record_demo.py" in e for e in errs)
    (tmp_path / "record_demo.py").unlink()

    # Uncommitted tracked edit should fail hygiene so teardown never loses a fix
    (tmp_path / "app.py").write_text("STATE = 'edited'\n", encoding="utf-8")
    errs = _check_worktree_hygiene(tmp_path, "after")
    assert any("uncommitted tracked edits" in e and "app.py" in e for e in errs)


def test_validate_demo_video_rejects_corrupt_static_short_and_lowres_and_accepts_good(
    tmp_path: Path,
) -> None:
    from machina.demos import _find_tool, _validate_demo_video

    ffmpeg = _find_tool("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg is required for real video validation tests")

    # 1. Corrupt non-video file
    corrupt = tmp_path / "corrupt.mp4"
    corrupt.write_text("not a video", encoding="utf-8")
    errs = _validate_demo_video(corrupt)
    assert any("not a valid MP4/WebM" in e for e in errs)

    # 2. Static frozen video (flat solid color -> blank)
    blank = tmp_path / "blank.mp4"
    subprocess.run(
        [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=0x111111:s=1280x720:d=2.5",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(blank),
        ],
        check=True,
        capture_output=True,
    )
    errs = _validate_demo_video(blank)
    assert any("blank/uniform" in e for e in errs)

    # 3. Frozen non-blank video (smptebars with 0 motion across 2.5s)
    frozen = tmp_path / "frozen.mp4"
    subprocess.run(
        [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "smptebars=size=1280x720:rate=10:duration=2.5",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(frozen),
        ],
        check=True,
        capture_output=True,
    )
    errs = _validate_demo_video(frozen)
    assert any("static/frozen" in e for e in errs)

    # 4. Too short + low-res
    tiny = tmp_path / "tiny.mp4"
    subprocess.run(
        [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10:duration=0.6",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(tiny),
        ],
        check=True,
        capture_output=True,
    )
    errs = _validate_demo_video(tiny)
    assert any("below minimum 640x360" in e for e in errs)
    assert any("too short" in e for e in errs)

    # 5. Valid 1280x720 animated video (>= 2s with real motion)
    good = tmp_path / "good.mp4"
    subprocess.run(
        [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=10:duration=2.5",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(good),
        ],
        check=True,
        capture_output=True,
    )
    assert _validate_demo_video(good) == []


def test_record_via_exec_thread_retries_on_validation_failure_and_ignores_stale_run(
    tmp_path: Path,
) -> None:
    from machina.demos import _find_tool, _record_via_exec_thread
    from machina.t3_runtime import T3ThreadSnapshot

    ffmpeg = _find_tool("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg is required for retry video test")

    _init_repo(tmp_path)
    out_path = tmp_path / ".machina" / "demos" / "after.mp4"
    run = RunRecord(
        id="run-retry1",
        title="Retry test",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="abc",
        integration_branch="machina/retry",
    )
    cfg = DemoConfig(enabled=True, mode="auto", upload_strategy="none", timeout_seconds=30)

    prompts_seen: list[str] = []
    # Attempt 1 writes a frozen/static video + leaves an untracked file; Attempt 2 fixes both.
    def _fake_dispatch(**kwargs: object) -> object:
        prompts_seen.append(str(kwargs["prompt_text"]))
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if len(prompts_seen) == 1:
            (tmp_path / "stray.png").write_bytes(b"png")
            subprocess.run(
                [
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "smptebars=size=1280x720:rate=10:duration=2.5",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(out_path),
                ],
                check=True,
                capture_output=True,
            )
        else:
            (tmp_path / "stray.png").unlink(missing_ok=True)
            subprocess.run(
                [
                    ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=10:duration=2.5",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(out_path),
                ],
                check=True,
                capture_output=True,
            )
        return type("Res", (), {"thread_id": "thread-exec-9"})()

    # First read returns previous terminal run ("run-old"), first poll still sees stale "run-old",
    # then sees new completed "run-v1", then on retry sees "run-v1" stale and finally "run-v2".
    snapshots = iter(
        [
            T3ThreadSnapshot(thread_id="thread-exec-9", status="completed", latest_run_id="run-old"),
            T3ThreadSnapshot(thread_id="thread-exec-9", status="completed", latest_run_id="run-old"),
            T3ThreadSnapshot(thread_id="thread-exec-9", status="completed", latest_run_id="run-v1"),
            T3ThreadSnapshot(thread_id="thread-exec-9", status="completed", latest_run_id="run-v1"),
            T3ThreadSnapshot(thread_id="thread-exec-9", status="completed", latest_run_id="run-v1"),
            T3ThreadSnapshot(thread_id="thread-exec-9", status="completed", latest_run_id="run-v2"),
        ]
    )

    recorded, err = _record_via_exec_thread(
        worktree_path=tmp_path,
        out_path=out_path,
        stage="after",
        heading="Feature Demo",
        run=run,
        repo_path=tmp_path,
        demo_cfg=cfg,
        provider="opencode",
        model="test-model",
        exec_thread_id="thread-exec-9",
        dispatch_fn=_fake_dispatch,
        snapshot_fn=lambda _tid: next(snapshots),
    )
    assert err == ""
    assert recorded == out_path
    assert len(prompts_seen) == 2
    assert "static/frozen" in prompts_seen[1]
    assert "stray.png" in prompts_seen[1]


def test_record_via_playwright_injects_cinematic_overlay_and_motion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Built-in Playwright recorder injects demo_effects overlay JS and performs smooth motion/zoom."""
    from machina import demos

    captured: dict[str, object] = {}

    def _fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured["script"] = cmd[2]
        overlay_path = Path(cmd[5])
        captured["overlay_js"] = overlay_path.read_text(encoding="utf-8")
        out_dir = Path(cmd[4])
        (out_dir / "demo.webm").write_bytes(b"fake-webm")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(demos.subprocess, "run", _fake_run)
    monkeypatch.setattr(demos, "_find_tool", lambda _name: None)

    out_path = tmp_path / "demo.mp4"
    cfg = DemoConfig(enabled=True, mode="playwright", url="http://127.0.0.1:4173", upload_strategy="none")
    result, err = demos._record_via_playwright(worktree_path=tmp_path, out_path=out_path, demo_cfg=cfg)

    assert err == ""
    assert result == out_path.with_suffix(".webm")
    assert result.exists()
    script = str(captured["script"])
    overlay_js = str(captured["overlay_js"])
    assert "ctx.add_init_script(overlay_js)" in script
    assert "window.__machinaDemo" in overlay_js
    assert "__machina_cursor__" in overlay_js
    assert "__machina_ripple__" in overlay_js
    assert "time.sleep(3)" not in script
    assert "page.mouse.move" in script
    assert "zoomTo" in script
    assert "zoomOut" in script


def test_pr_video_prompt_and_retry_mandate_docker_xvfb_and_terminal_driver(tmp_path: Path) -> None:
    """Both after/before prompts and retry prompts require Docker Xvfb, TerminalDriver, captions, and no fakes."""
    from machina.demos import _build_pr_video_retry_prompt, _build_pr_video_thread_prompt

    for stage, heading in [("after", "Feature Demo"), ("before", "Before (Bug Reproduction)")]:
        run = RunRecord(
            id=f"run-cine-{stage}",
            title="Docker Xvfb prompt check",
            repo_path=str(tmp_path),
            profile=RunProfile.BUGFIX,
            base_commit="base123",
            integration_branch="fix/cine",
        )
        prompt = _build_pr_video_thread_prompt(
            run=run,
            stage=stage,
            heading=heading,
            worktree_path=tmp_path,
            repo_path=tmp_path,
            out_path=tmp_path / f"{stage}.mp4",
        )
        assert "DockerDemoSandbox" in prompt
        assert "xvfb_recorder" in prompt
        assert "TerminalDriver" in prompt
        assert "NEVER FAKE THE DEMO" in prompt
        assert "attach_cinematic_effects" in prompt
        assert "CinematicPointer" in prompt
        assert "machina.demo_effects" in prompt
        assert "auto_zoom_on_click=False" in prompt
        assert "step caption" in prompt.lower()

    retry_run = RunRecord(
        id="run-cine-retry",
        title="Retry vision check",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="base123",
        integration_branch="feat/cine",
    )
    retry_prompt = _build_pr_video_retry_prompt(
        run=retry_run,
        stage="after",
        worktree_path=tmp_path,
        out_path=tmp_path / "after.mp4",
        video_errors=["Video is completely static/frozen"],
        hygiene_errors=[],
        beyonder_feedback="Exec faked an HTML page instead of launching the real app",
    )
    assert "DockerDemoSandbox" in retry_prompt
    assert "TerminalDriver" in retry_prompt
    assert "Beyonder independent vision review rejected the demo" in retry_prompt
    assert "faked an HTML page" in retry_prompt
    assert "machina.demo_effects" in retry_prompt


def test_docker_demo_sandbox_build_command_and_dockerfile(tmp_path: Path) -> None:
    """DockerDemoSandbox configures Xvfb :99, truecolor env, mounts, and optional read-only workspace."""
    from machina.sandbox.demo_sandbox import DockerDemoSandbox, find_demo_dockerfile

    df = find_demo_dockerfile()
    assert df is not None and df.name == "Dockerfile.demo"

    out_dir = tmp_path / "out"
    script = tmp_path / "walkthrough.py"
    script.write_text("print('ok')\n", encoding="utf-8")

    sb = DockerDemoSandbox(image="machina-demo:latest", width=1280, height=720)
    cmd = sb.build_command(
        worktree_path=tmp_path,
        out_dir=out_dir,
        script_path=script,
        container_name="machina-demo-test",
        read_only_workspace=True,
    )
    assert cmd[:4] == ["docker", "run", "--rm", "--init"]
    assert "DISPLAY=:99" in cmd
    assert "TERM=xterm-256color" in cmd
    assert "COLORTERM=truecolor" in cmd
    assert "FORCE_COLOR=1" in cmd
    assert f"{tmp_path.resolve()}:/workspace:ro" in cmd
    assert f"{out_dir.resolve()}:/demo_out" in cmd
    assert "Xvfb :99 -screen 0 1280x720x24" in cmd[-1]


def test_terminal_driver_locate_click_and_assertions() -> None:
    """TerminalDriver finds exact text cells (including near-anchor disambiguation) and asserts screen state."""
    from machina.demo_effects import TerminalDriver, _locate_text_in_grid

    lines = [
        "MACHINA v0.1.0",
        "COMPLETED (2)",
        "✓ Payment webhook   ×",
        "✓ CSV export        ×",
        "Ask   Feature   Fast",
    ]
    # Near-anchor picks the × on the CSV export row (row 3), not row 2.
    assert _locate_text_in_grid(lines, "×", near="CSV export") == (20, 3)
    assert _locate_text_in_grid(lines, "×", near="Payment webhook") == (20, 2)

    clicked: list[tuple[float, float]] = []
    captions: list[str] = []

    class _FakeMouse:
        def move(self, x: float, y: float) -> None:
            pass

        def click(self, x: float, y: float) -> None:
            clicked.append((x, y))

    class _FakePage:
        def __init__(self) -> None:
            self.mouse = _FakeMouse()

        def evaluate(self, expr: str) -> object:
            if "setCaption" in expr:
                captions.append(expr)
                return ""
            return {
                "lines": lines,
                "cols": 80,
                "rows": 25,
                "rect": {"x": 0, "y": 0, "width": 800, "height": 500},
                "source": "xterm_buffer",
            }

        def wait_for_timeout(self, ms: int) -> None:
            pass

    driver = TerminalDriver(_FakePage())
    driver.assert_text("CSV export")
    driver.assert_not_text("DELETED")
    cx, cy = driver.click_text("×", near="CSV export", caption="Step 1 · Delete CSV export", hold_after_ms=0)
    # col=20 + 0.5 -> 20.5 * (800/80=10) = 205.0; row=3 + 0.5 -> 3.5 * (500/25=20) = 70.0
    assert cx == pytest.approx(205.0)
    assert cy == pytest.approx(70.0)
    assert clicked == [(pytest.approx(205.0), pytest.approx(70.0))]
    assert any("Step 1" in c for c in captions)


def test_beyonder_vision_verdict_parsing_and_retry_loop(tmp_path: Path) -> None:
    """Beyonder vision rejection loops Exec back with critique, then approves on clean re-record."""
    from types import SimpleNamespace

    from machina import demos
    from machina.demos import _parse_beyonder_vision_verdict, _record_via_exec_thread

    assert _parse_beyonder_vision_verdict('```json\n{"verdict": "approve", "reason": "ok"}\n```') == (True, "ok", "")
    assert _parse_beyonder_vision_verdict(
        '{"verdict": "reject", "reason": "Fake HTML page", "fix_instructions": "Run real TUI"}'
    ) == (False, "Fake HTML page", "Run real TUI")

    out_path = tmp_path / "after.mp4"
    run = RunRecord(
        id="run-beyonder-vis",
        title="Vision loop check",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit="base123",
        integration_branch="feat/vision",
    )
    cfg = DemoConfig(enabled=True, beyonder_review=True, upload_strategy="none")
    prompts_seen: list[str] = []
    review_calls = {"n": 0}

    def fake_dispatch(**kwargs: object) -> SimpleNamespace:
        prompts_seen.append(str(kwargs["prompt_text"]))
        # Write a minimal valid-looking MP4 header so _looks_like_video_file is False? No, keep bytes simple.
        out_path.write_bytes(b"fake-video-payload")
        return SimpleNamespace(thread_id="mcp:exec-1")

    def fake_snapshot(tid: str) -> SimpleNamespace:
        return SimpleNamespace(is_active=False, is_terminal=True, latest_run_id=f"r-{len(prompts_seen)}")

    def fake_beyonder_review(**kwargs: object) -> tuple[bool, str, str]:
        review_calls["n"] += 1
        if review_calls["n"] == 1:
            return False, "Clicked wrong row", "Use TerminalDriver.click_text"
        return True, "All ACs visibly verified", ""

    # Bypass ffmpeg validation on fake payload by patching _validate_demo_video
    orig_validate = demos._validate_demo_video
    demos._validate_demo_video = lambda p: []  # type: ignore[assignment]
    try:
        recorded, err = _record_via_exec_thread(
            worktree_path=tmp_path,
            out_path=out_path,
            stage="after",
            heading="Feature Demo",
            run=run,
            repo_path=tmp_path,
            demo_cfg=cfg,
            provider="antigravity",
            model="gemini-helium",
            exec_thread_id="mcp:exec-1",
            beyonder_thread_id="mcp:bynd-1",
            dispatch_fn=fake_dispatch,
            snapshot_fn=fake_snapshot,
            beyonder_review_fn=fake_beyonder_review,
        )
    finally:
        demos._validate_demo_video = orig_validate  # type: ignore[assignment]

    assert recorded == out_path
    assert err == ""
    assert len(prompts_seen) == 2
    assert review_calls["n"] == 2
    assert "Clicked wrong row" in prompts_seen[1]
    assert "Use TerminalDriver.click_text" in prompts_seen[1]


def test_build_progress_bar_and_buildkit_line_parsing() -> None:
    """DockerBuildProgress renders a clean bar + ETA and parses BuildKit milestones."""
    from machina.sandbox.demo_sandbox import (
        DockerBuildProgress,
        _parse_build_progress_line,
        format_build_progress_bar,
    )

    pct, stage = _parse_build_progress_line("#5 Downloading Chrome Headless Shell | 50% of 131 MiB", 10)
    assert pct >= 60
    assert stage and "Chromium" in stage

    pct2, stage2 = _parse_build_progress_line("#7 exporting layers 12.1s", pct)
    assert pct2 >= 82
    assert stage2 and "Exporting" in stage2

    bar = format_build_progress_bar(
        DockerBuildProgress(image="machina-demo:latest", percent=62, eta_seconds=85, stage="Downloading Chromium…")
    )
    assert "62%" in bar
    assert "~1m 25s left" in bar
    assert "█" in bar and "░" in bar


def test_record_run_demos_fails_loudly_when_docker_offline_no_host_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When use_docker=True and Docker is offline, record_run_demos fails loudly with zero host fallback."""
    from machina import demos
    from machina.config import MachinaConfig
    from machina.sandbox.docker_runner import DockerRunner, DockerUnavailableError

    # Minimal git repo
    subprocess.run(["git", "init", "-b", "main"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.dev"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, text=True
    ).stdout.strip()

    monkeypatch.setattr(
        DockerRunner,
        "ensure_available",
        lambda self, force_refresh=False: (_ for _ in ()).throw(DockerUnavailableError("daemon down")),
    )
    monkeypatch.setattr("shutil.which", lambda name: "t3" if name == "t3" else None)

    run = RunRecord(
        id="run-no-fallback",
        title="Mandatory Docker check",
        repo_path=str(tmp_path),
        profile=RunProfile.FEATURE,
        base_commit=head,
        integration_branch="main",
        baseline_metrics={"provider": "antigravity", "model": "gemini-helium", "exec_thread_id": "mcp:exec-1"},
    )
    cfg = MachinaConfig()
    cfg.demo.enabled = True
    cfg.demo.use_docker = True
    cfg.demo.upload_strategy = "none"

    artifacts = demos.record_run_demos(repo_path=tmp_path, run=run, config=cfg)
    assert len(artifacts) == 1
    assert artifacts[0].local_path is None
    assert "Docker is offline" in artifacts[0].notes
    assert "fallback is disabled" in artifacts[0].notes


def test_live_preview_constants() -> None:
    from machina.sandbox import demo_sandbox

    assert demo_sandbox.LIVE_PREVIEW_FILENAME == "live_preview.png"
    assert demo_sandbox.DEFAULT_PREVIEW_WIDTH == 800
    assert demo_sandbox.DEFAULT_PREVIEW_HEIGHT == 450
    assert demo_sandbox.DEFAULT_PREVIEW_FPS == 3


def test_publish_preview_frame_atomic_boundaries_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os as _os
    import re as _re

    from machina.sandbox import demo_sandbox

    missing_src = tmp_path / "missing.png"
    dst = tmp_path / "nested" / "live_preview.png"
    assert demo_sandbox.publish_preview_frame_atomic(missing_src, dst) is False
    assert not dst.exists()
    assert not dst.parent.exists()

    # 0-byte source does not create or overwrite dst
    empty_src = tmp_path / "empty.png"
    empty_src.write_bytes(b"")
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(b"existing-frame")
    assert demo_sandbox.publish_preview_frame_atomic(empty_src, dst) is False
    assert dst.read_bytes() == b"existing-frame"
    assert list(dst.parent.glob(".live_preview.*.tmp")) == []

    # Valid non-empty frame creates missing parent dir and leaves zero .tmp files
    nested_dst = tmp_path / "auto" / "dir" / "live_preview.png"
    src = tmp_path / "frame.png"
    payload = b"\x89PNG\r\n\x1a\nvalid-frame-bytes"
    src.write_bytes(payload)

    real_replace = _os.replace
    seen_tmp_names: list[str] = []

    def _spy_replace(a: str | Path, b: str | Path) -> None:
        seen_tmp_names.append(Path(a).name)
        assert Path(a).parent == nested_dst.parent
        assert Path(a).read_bytes() == payload
        real_replace(a, b)

    monkeypatch.setattr(demo_sandbox.os, "replace", _spy_replace)
    assert demo_sandbox.publish_preview_frame_atomic(src, nested_dst) is True
    assert nested_dst.read_bytes() == payload
    assert list(nested_dst.parent.glob(".live_preview.*.tmp")) == []
    assert len(seen_tmp_names) == 1
    assert _re.fullmatch(rf"\.live_preview\.{_os.getpid()}\.[0-9a-f]{{8}}\.tmp", seen_tmp_names[0])

    # Transient PermissionError retries and succeeds
    calls = {"n": 0}

    def _flaky_replace(a: str | Path, b: str | Path) -> None:
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError("locked by host reader")
        real_replace(a, b)

    monkeypatch.setattr(demo_sandbox.os, "replace", _flaky_replace)
    payload2 = b"\x89PNG\r\n\x1a\nsecond-frame"
    src.write_bytes(payload2)
    assert (
        demo_sandbox.publish_preview_frame_atomic(src, nested_dst, retries=3, retry_delay=0.0)
        is True
    )
    assert calls["n"] == 3
    assert nested_dst.read_bytes() == payload2
    assert list(nested_dst.parent.glob(".live_preview.*.tmp")) == []

    # Persistent OSError cleans up temp file, preserves previous dst, returns False
    fail_calls = {"n": 0}

    def _always_fail(a: str | Path, b: str | Path) -> None:
        fail_calls["n"] += 1
        raise OSError("persistent bind-mount error")

    monkeypatch.setattr(demo_sandbox.os, "replace", _always_fail)
    src.write_bytes(b"\x89PNG\r\n\x1a\nthird-frame")
    assert (
        demo_sandbox.publish_preview_frame_atomic(src, nested_dst, retries=3, retry_delay=0.0)
        is False
    )
    assert fail_calls["n"] == 3
    assert nested_dst.read_bytes() == payload2
    assert list(nested_dst.parent.glob(".live_preview.*.tmp")) == []


def test_cleanup_preview_files_boundaries_and_locked_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from machina.sandbox import demo_sandbox

    # Missing dir -> 0 without raising
    assert demo_sandbox.cleanup_preview_files(tmp_path / "does-not-exist") == 0

    out_dir = tmp_path / "demo_out"
    out_dir.mkdir()
    assert demo_sandbox.cleanup_preview_files(out_dir) == 0

    # Deletes live_preview.png + 2 .live_preview.*.tmp files, keeps after.mp4
    mp4 = out_dir / "after.mp4"
    mp4.write_bytes(b"mp4-data")
    preview = out_dir / demo_sandbox.LIVE_PREVIEW_FILENAME
    preview.write_bytes(b"png-data")
    tmp1 = out_dir / ".live_preview.101.aaaabbbb.tmp"
    tmp2 = out_dir / ".live_preview.102.ccccdddd.tmp"
    tmp1.write_bytes(b"t1")
    tmp2.write_bytes(b"t2")

    assert demo_sandbox.cleanup_preview_files(out_dir, retries=2, retry_delay=0.0) == 3
    assert mp4.exists()
    assert not preview.exists()
    assert not tmp1.exists()
    assert not tmp2.exists()

    # One locked file skipped across retries; remaining files still deleted
    preview.write_bytes(b"png-data")
    locked = out_dir / ".live_preview.200.locked01.tmp"
    locked.write_bytes(b"locked")
    removable = out_dir / ".live_preview.201.delete01.tmp"
    removable.write_bytes(b"ok")

    real_unlink = Path.unlink
    locked_attempts = {"n": 0}

    def _mock_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == locked:
            locked_attempts["n"] += 1
            raise PermissionError("file locked")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _mock_unlink)
    assert demo_sandbox.cleanup_preview_files(out_dir, retries=3, retry_delay=0.0) == 2
    assert locked_attempts["n"] == 3
    assert locked.exists()
    assert not preview.exists()
    assert not removable.exists()
    assert mp4.exists()


def test_xvfb_recorder_live_preview_lifecycle_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    import time

    from machina.sandbox import demo_sandbox

    out_dir = tmp_path / "demo_out"
    out_mp4 = out_dir / "after.mp4"
    spawned: list[dict[str, object]] = []
    staging_paths: list[Path] = []

    class _FakeProc:
        def __init__(self, argv: list[str], **kwargs: object) -> None:
            self.argv = argv
            self.kwargs = kwargs
            self.stdin = io.BytesIO() if kwargs.get("stdin") == subprocess.PIPE else None
            self.stdout = None
            self.stderr = io.BytesIO() if kwargs.get("stderr") == subprocess.PIPE else None
            self.terminated = False
            self.killed = False
            self.waited = False
            self.wait_timeouts: list[float | None] = []
            self._rc: int | None = None
            # For preview ffmpeg, emit a staging PNG right away so publisher thread publishes it.
            if "-update" in argv:
                st_path = Path(argv[-1])
                staging_paths.append(st_path)
                st_path.write_bytes(b"\x89PNG\r\n\x1a\nfake-preview")

        def poll(self) -> int | None:
            return self._rc

        def wait(self, timeout: float | None = None) -> int:
            self.waited = True
            self.wait_timeouts.append(timeout)
            self._rc = 0
            return 0

        def terminate(self) -> None:
            self.terminated = True

        def send_signal(self, sig: int) -> None:
            pass

        def kill(self) -> None:
            self.killed = True
            self._rc = -9

    def _fake_popen(argv: list[str], **kwargs: object) -> _FakeProc:
        proc = _FakeProc(argv, **kwargs)
        spawned.append({"argv": argv, "kwargs": kwargs, "proc": proc})
        return proc

    monkeypatch.setattr(demo_sandbox.subprocess, "Popen", _fake_popen)

    # Normal exit: publishes preview while active, cleans up everything in finally
    with demo_sandbox.xvfb_recorder(out_mp4, display=":99") as target:
        assert target == out_mp4
        # Wait briefly for publisher thread to flush staging PNG into demo_out
        deadline = time.monotonic() + 2.0
        preview_file = out_dir / demo_sandbox.LIVE_PREVIEW_FILENAME
        while not preview_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert preview_file.exists()
        assert preview_file.read_bytes() == b"\x89PNG\r\n\x1a\nfake-preview"
        # Simulate a leftover temp file to verify cleanup
        (out_dir / ".live_preview.999.leftover.tmp").write_bytes(b"stray")

    assert len(spawned) == 2
    primary_argv = list(spawned[0]["argv"])  # type: ignore[arg-type]
    primary_kwargs = dict(spawned[0]["kwargs"])  # type: ignore[arg-type]
    preview_argv = list(spawned[1]["argv"])  # type: ignore[arg-type]
    preview_kwargs = dict(spawned[1]["kwargs"])  # type: ignore[arg-type]
    primary_proc = spawned[0]["proc"]
    preview_proc = spawned[1]["proc"]

    # Primary MP4 encoding flags untouched
    assert "libx264" in primary_argv
    assert "veryfast" in primary_argv
    assert "20" in primary_argv
    assert "yuv420p" in primary_argv
    assert "+faststart" in primary_argv
    assert primary_kwargs["stdin"] == subprocess.PIPE

    # Secondary preview tap uses DEVNULL stdin, lanczos 800x450 scale, local staging path
    assert preview_kwargs["stdin"] == subprocess.DEVNULL
    assert "scale=800:450:flags=lanczos" in preview_argv
    assert "3" in preview_argv
    assert "-update" in preview_argv
    assert len(staging_paths) == 1
    assert staging_paths[0].parent != out_dir
    assert not staging_paths[0].exists()

    assert preview_proc.terminated is True  # type: ignore[attr-defined]
    assert preview_proc.waited is True  # type: ignore[attr-defined]
    assert preview_proc.wait_timeouts == [3.0]  # type: ignore[attr-defined]
    assert primary_proc.waited is True  # type: ignore[attr-defined]
    assert not (out_dir / demo_sandbox.LIVE_PREVIEW_FILENAME).exists()
    assert list(out_dir.glob(".live_preview.*.tmp")) == []

    # Exception mid-recording still cleans up preview and temp files
    spawned.clear()
    staging_paths.clear()
    with (
        pytest.raises(RuntimeError, match="boom"),
        demo_sandbox.xvfb_recorder(out_mp4, display=":99"),
    ):
            deadline = time.monotonic() + 2.0
            while not (out_dir / demo_sandbox.LIVE_PREVIEW_FILENAME).exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            raise RuntimeError("boom")

    assert len(spawned) == 2
    assert not staging_paths[0].exists()
    assert not (out_dir / demo_sandbox.LIVE_PREVIEW_FILENAME).exists()
    assert list(out_dir.glob(".live_preview.*.tmp")) == []


def test_xvfb_recorder_disabled_and_spawn_failure_never_abort_mp4(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io

    from machina.sandbox import demo_sandbox

    out_dir = tmp_path / "demo_out"
    out_mp4 = out_dir / "after.mp4"
    spawned: list[list[str]] = []

    class _FakeProc:
        def __init__(self) -> None:
            self.stdin = io.BytesIO()
            self.stderr = io.BytesIO()

        def poll(self) -> int | None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return 0

        def send_signal(self, sig: int) -> None:
            pass

        def kill(self) -> None:
            pass

    def _fake_popen(argv: list[str], **kwargs: object) -> _FakeProc:
        spawned.append(argv)
        return _FakeProc()

    monkeypatch.setattr(demo_sandbox.subprocess, "Popen", _fake_popen)

    # Disabled via live_preview=False or preview_fps <= 0 or zero dimensions
    for kwargs in (
        {"live_preview": False},
        {"preview_fps": 0},
        {"preview_width": 0},
        {"preview_height": 0},
    ):
        spawned.clear()
        with demo_sandbox.xvfb_recorder(out_mp4, display=":99", **kwargs):
            pass
        assert len(spawned) == 1
        assert "libx264" in spawned[0]
        assert not (out_dir / demo_sandbox.LIVE_PREVIEW_FILENAME).exists()

    # Preview spawn failure does not abort primary MP4 recording
    spawned.clear()

    def _fail_preview_popen(argv: list[str], **kwargs: object) -> _FakeProc:
        spawned.append(argv)
        if "-update" in argv:
            raise OSError("preview ffmpeg failed")
        return _FakeProc()

    monkeypatch.setattr(demo_sandbox.subprocess, "Popen", _fail_preview_popen)
    with demo_sandbox.xvfb_recorder(out_mp4, display=":99") as target:
        assert target == out_mp4
    assert len(spawned) == 2
    assert not (out_dir / demo_sandbox.LIVE_PREVIEW_FILENAME).exists()



