"""Unit tests for the modular PR demo pipeline (`demo_prompts`, `demo_video`, `demo_upload`, `demos`)."""

from __future__ import annotations

import inspect
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from machina import demo_prompts, demo_upload, demo_video, demos
from machina.config import DemoConfig
from machina.models import RunProfile, RunRecord, RunStatus


def _make_run(
    run_id: str = "run-mod-1",
    title: str = "Modular demo pipeline",
    profile: RunProfile = RunProfile.FEATURE,
    repo_path: Path | None = None,
) -> RunRecord:
    return RunRecord(
        id=run_id,
        title=title,
        repo_path=str(repo_path or Path("/tmp/repo")),
        profile=profile,
        base_commit="base123",
        integration_branch="feat/modular-demos",
        status=RunStatus.INTEGRATING,
    )


def _rgb_frame(r: int, g: int, b: int, *, stripe_r: int | None = None, stripe_col: int = 0) -> bytes:
    """Build a 96x54 RGB24 frame, optionally with a contrasting vertical band."""
    width, height = 96, 54
    buf = bytearray(width * height * 3)
    for y in range(height):
        for x in range(width):
            idx = (y * width + x) * 3
            if stripe_r is not None and stripe_col <= x < stripe_col + 24:
                buf[idx] = stripe_r
                buf[idx + 1] = 240
                buf[idx + 2] = 240
            else:
                buf[idx] = r
                buf[idx + 1] = g
                buf[idx + 2] = b
    return bytes(buf)


def _write_fake_mp4(path: Path) -> Path:
    path.write_bytes(b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2")
    return path


# ---------------------------------------------------------------------------
# machina.demo_prompts
# ---------------------------------------------------------------------------


def test_extract_story_checklist_sources_and_fallbacks(tmp_path: Path) -> None:
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    assert demo_prompts.extract_story_checklist(empty_dir) == ""

    # Intent-only fallback
    intent_only = tmp_path / "intent_only"
    intent_only.mkdir()
    (intent_only / "intent.md").write_text("Add dark mode toggle\n", encoding="utf-8")
    cl_intent = demo_prompts.extract_story_checklist(intent_only)
    assert "MANDATORY FEATURE CHECKLIST" in cl_intent
    assert "Add dark mode toggle" in cl_intent

    # Tasks.yaml fallback with intent.md
    tasks_dir = tmp_path / "tasks_only"
    tasks_dir.mkdir()
    (tasks_dir / "intent.md").write_text("Support export", encoding="utf-8")
    (tasks_dir / "tasks.yaml").write_text(
        "tasks:\n  - id: T1\n    title: CSV Export\n    description: Download CSV file\n",
        encoding="utf-8",
    )
    cl_tasks = demo_prompts.extract_story_checklist(tasks_dir)
    assert "Original user request: Support export" in cl_tasks
    assert "[T1] CSV Export" in cl_tasks
    assert "Download CSV file" in cl_tasks

    # Stories.yaml with When/Then and Then-only ACs
    stories_dir = tmp_path / "stories"
    stories_dir.mkdir()
    (stories_dir / "stories.yaml").write_text(
        "stories:\n"
        "  - id: US-1\n"
        "    title: Search filter\n"
        "    acceptance_criteria:\n"
        "      - id: AC-1\n"
        "        when: user types query\n"
        "        then: list filters live\n"
        "      - id: AC-2\n"
        "        then: clear button resets filter\n",
        encoding="utf-8",
    )
    cl_stories = demo_prompts.extract_story_checklist(stories_dir)
    assert "[US-1] Search filter" in cl_stories
    assert "AC-1: When user types query -> Then list filters live" in cl_stories
    assert "AC-2: clear button resets filter" in cl_stories

    # Corrupt YAML fails softly
    corrupt_dir = tmp_path / "corrupt"
    corrupt_dir.mkdir()
    (corrupt_dir / "stories.yaml").write_text(":::bad: [yaml", encoding="utf-8")
    assert demo_prompts.extract_story_checklist(corrupt_dir) == ""


def test_build_pr_video_prompts_and_beyonder_review_prompt(tmp_path: Path) -> None:
    run = _make_run(repo_path=tmp_path)
    out_path = tmp_path / "after.mp4"

    thread_prompt = demo_prompts.build_pr_video_thread_prompt(
        run=run,
        stage="after",
        heading="Feature Demo",
        worktree_path=tmp_path,
        repo_path=tmp_path,
        out_path=out_path,
    )
    assert "DockerDemoSandbox" in thread_prompt
    assert "xvfb_recorder" in thread_prompt
    assert "TerminalDriver" in thread_prompt
    assert "auto_zoom_on_click=False" in thread_prompt
    assert "NEVER FAKE THE DEMO" in thread_prompt
    assert str(out_path) in thread_prompt

    retry_prompt = demo_prompts.build_pr_video_retry_prompt(
        run=run,
        stage="after",
        worktree_path=tmp_path,
        out_path=out_path,
        failure_reason="Video is completely static/frozen",
        attempt=2,
    )
    assert "attempt 2" in retry_prompt
    assert "Video is completely static/frozen" in retry_prompt
    assert "DockerDemoSandbox" in retry_prompt
    assert "machina.demo_effects" in retry_prompt

    frame_paths = [tmp_path / "f1.png", tmp_path / "f2.png"]
    review_prompt = demo_prompts.build_beyonder_vision_review_prompt(
        run=run,
        stage="after",
        heading="Feature Demo",
        video_path=out_path,
        frame_paths=frame_paths,
        story_checklist="1. [US-1] Demo item",
    )
    assert "Beyonder" in review_prompt
    assert str(out_path) in review_prompt
    assert str(frame_paths[0]) in review_prompt
    assert "1. [US-1] Demo item" in review_prompt
    assert '"verdict": "approve" | "reject"' in review_prompt


def test_parse_beyonder_vision_verdict_never_silently_approves() -> None:
    # Empty / whitespace / garbage / missing verdict -> always reject
    for bad in ("", "   ", "looks good to me", '{"other": "value"}', '{"verdict": "maybe"}'):
        verdict, reason = demo_prompts.parse_beyonder_vision_verdict(bad)
        assert verdict == "reject"
        assert reason

    verdict, reason = demo_prompts.parse_beyonder_vision_verdict(
        '```json\n{"verdict": "approve", "reason": "All interactions clearly verified"}\n```'
    )
    assert verdict == "approve"
    assert reason == "All interactions clearly verified"

    verdict, reason = demo_prompts.parse_beyonder_vision_verdict(
        '{"verdict": "reject", "reason": "Blank frame 0", "fix_instructions": "Trim intro"}'
    )
    assert verdict == "reject"
    assert reason == "Blank frame 0"


# ---------------------------------------------------------------------------
# machina.demo_video
# ---------------------------------------------------------------------------


def test_looks_like_video_file_headers(tmp_path: Path) -> None:
    assert demo_video.looks_like_video_file(tmp_path / "missing.mp4") is False

    short = tmp_path / "short.mp4"
    short.write_bytes(b"abc")
    assert demo_video.looks_like_video_file(short) is False

    txt = tmp_path / "text.mp4"
    txt.write_text("not a video file at all", encoding="utf-8")
    assert demo_video.looks_like_video_file(txt) is False

    mp4 = _write_fake_mp4(tmp_path / "ok.mp4")
    assert demo_video.looks_like_video_file(mp4) is True

    webm = tmp_path / "ok.webm"
    webm.write_bytes(b"\x1a\x45\xdf\xa3\x93\x42\x82\x88matroska")
    assert demo_video.looks_like_video_file(webm) is True

    avi = tmp_path / "ok.avi"
    avi.write_bytes(b"RIFF\x24\x00\x00\x00AVI LIST")
    assert demo_video.looks_like_video_file(avi) is True


def test_probe_video_metadata_valid_and_failure_cases(tmp_path: Path) -> None:
    vid = _write_fake_mp4(tmp_path / "clip.mp4")

    # Missing ffprobe
    assert demo_video.probe_video_metadata(vid, find_tool=lambda _: None) == (0, 0, 0.0)

    # Valid ffprobe JSON
    payload = json.dumps(
        {
            "streams": [{"codec_type": "video", "width": 1280, "height": 720, "duration": "4.25"}],
            "format": {"duration": "4.25"},
        }
    )
    res = demo_video.probe_video_metadata(
        vid,
        find_tool=lambda _: "/usr/bin/ffprobe",
        run_fn=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=payload, stderr=""),
    )
    assert res == (1280, 720, 4.25)

    # Non-zero exit / corrupt JSON / OSError
    assert demo_video.probe_video_metadata(
        vid,
        find_tool=lambda _: "/usr/bin/ffprobe",
        run_fn=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="corrupt"),
    ) == (0, 0, 0.0)
    assert demo_video.probe_video_metadata(
        vid,
        find_tool=lambda _: "/usr/bin/ffprobe",
        run_fn=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="not-json", stderr=""),
    ) == (0, 0, 0.0)


def test_check_video_motion_and_validate_demo_video(tmp_path: Path) -> None:
    # Missing, empty, non-video
    ok, msg = demo_video.validate_demo_video(tmp_path / "nope.mp4")
    assert not ok and "does not exist" in msg

    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")
    ok, msg = demo_video.validate_demo_video(empty)
    assert not ok and "empty" in msg

    bad_hdr = tmp_path / "bad.mp4"
    bad_hdr.write_bytes(b"not a container header")
    ok, msg = demo_video.validate_demo_video(bad_hdr)
    assert not ok and "not a valid MP4/WebM" in msg

    vid = _write_fake_mp4(tmp_path / "sample.mp4")
    blank_frames = _rgb_frame(16, 16, 16) * 3
    frozen_frames = _rgb_frame(16, 16, 16, stripe_r=240, stripe_col=10) * 3
    moving_frames = (
        _rgb_frame(16, 16, 16, stripe_r=240, stripe_col=10)
        + _rgb_frame(16, 16, 16, stripe_r=240, stripe_col=45)
    )

    # Motion checks directly
    ok, msg = demo_video.check_video_motion(
        vid,
        3.0,
        find_tool=lambda _: "/usr/bin/ffmpeg",
        run_fn=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=blank_frames, stderr=b""),
    )
    assert not ok and "blank/uniform" in msg

    ok, msg = demo_video.check_video_motion(
        vid,
        3.0,
        find_tool=lambda _: "/usr/bin/ffmpeg",
        run_fn=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=frozen_frames, stderr=b""),
    )
    assert not ok and "static/frozen" in msg

    ok, msg = demo_video.check_video_motion(
        vid,
        3.0,
        find_tool=lambda _: "/usr/bin/ffmpeg",
        run_fn=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=moving_frames, stderr=b""),
    )
    assert ok and msg == ""

    # validate_demo_video enforces default min_width=800, min_height=450, min_duration_s=2.0
    def _runner_for(width: int, height: int, duration: float, raw_frames: bytes) -> Any:
        def _run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[Any]:
            if "ffprobe" in cmd[0]:
                data = json.dumps(
                    {
                        "streams": [
                            {
                                "codec_type": "video",
                                "width": width,
                                "height": height,
                                "duration": str(duration),
                            }
                        ]
                    }
                )
                return subprocess.CompletedProcess(cmd, 0, stdout=data, stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout=raw_frames, stderr=b"")

        return _run

    ok, msg = demo_video.validate_demo_video(
        vid,
        find_tool=lambda name: f"/usr/bin/{name}",
        run_fn=_runner_for(640, 360, 1.5, moving_frames),
    )
    assert not ok
    assert "below minimum 800x450" in msg
    assert "too short (< 2s)" in msg

    ok, msg = demo_video.validate_demo_video(
        vid,
        find_tool=lambda name: f"/usr/bin/{name}",
        run_fn=_runner_for(1280, 720, 3.0, frozen_frames),
    )
    assert not ok and "static/frozen" in msg

    ok, msg = demo_video.validate_demo_video(
        vid,
        find_tool=lambda name: f"/usr/bin/{name}",
        run_fn=_runner_for(1280, 720, 3.0, moving_frames),
    )
    assert ok and msg == ""


def test_extract_review_frames_and_trim_leading_blank(tmp_path: Path) -> None:
    vid = _write_fake_mp4(tmp_path / "clip.mp4")
    frames_dir = tmp_path / "frames"

    assert demo_video.extract_review_frames(vid, frames_dir, find_tool=lambda _: None) == []

    def _fake_extract(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[Any]:
        Path(cmd[-1]).write_bytes(b"\x89PNG\r\n\x1a\nframe")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    extracted = demo_video.extract_review_frames(
        vid,
        frames_dir,
        duration=4.0,
        find_tool=lambda name: f"/usr/bin/{name}",
        run_fn=_fake_extract,
    )
    assert len(extracted) == 6
    assert all(p.exists() for p in extracted)

    # trim_leading_blank: unsupported extension returns False
    txt = tmp_path / "note.txt"
    txt.write_text("hi", encoding="utf-8")
    assert demo_video.trim_leading_blank(txt, find_tool=lambda _: "/usr/bin/ffmpeg") is False

    # trim_leading_blank: 5 blank frames (0.5s at 10fps) then content frame -> trims and returns True
    scan_bytes = (_rgb_frame(10, 10, 10) * 5) + _rgb_frame(10, 10, 10, stripe_r=250, stripe_col=20)
    calls: list[list[str]] = []

    def _fake_trim(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[Any]:
        calls.append(cmd)
        if "-f" in cmd and "rawvideo" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=scan_bytes, stderr=b"")
        # Write trimmed mp4 target
        Path(cmd[-1]).write_bytes(b"\x00\x00\x00\x18ftypisomtrimmed")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    assert (
        demo_video.trim_leading_blank(
            vid,
            find_tool=lambda name: f"/usr/bin/{name}",
            run_fn=_fake_trim,
        )
        is True
    )
    assert len(calls) == 2
    assert b"trimmed" in vid.read_bytes()


# ---------------------------------------------------------------------------
# machina.demo_upload
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("", None),
        ("   ", None),
        ("https://gitlab.com/org/repo.git", None),
        ("https://notgithub.com/org/repo.git", None),
        ("https://github.com/only-org", None),
        ("https://github.com/org/repo.git", "org/repo"),
        ("https://github.com/org/repo", "org/repo"),
        ("https://github.com/org/repo/", "org/repo"),
        ("https://token@github.com/org/repo.git", "org/repo"),
        ("git@github.com:org/repo.git", "org/repo"),
        ("git@github.com:org/repo", "org/repo"),
        ("ssh://git@github.com/org/repo.git", "org/repo"),
    ],
)
def test_parse_github_repo_variants(url: str, expected: str | None) -> None:
    assert demo_upload.parse_github_repo(url) == expected


def test_upload_demo_asset_release_and_media_branch(tmp_path: Path) -> None:
    video = _write_fake_mp4(tmp_path / "after.mp4")

    # Strategy none
    assert (
        demo_upload.upload_demo_asset(
            repo_path=tmp_path,
            run_id="run-1",
            stage="after",
            local_path=video,
            config=DemoConfig(upload_strategy="none"),
        )
        is None
    )

    # Release strategy: missing release -> creates release and uploads
    seen_cmds: list[list[str]] = []

    def _release_runner(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(cmd)
        if cmd[:3] == ["git", "remote", "get-url"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="git@github.com:acme/app.git\n", stderr="")
        if cmd[:3] == ["gh", "release", "view"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="not found")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    url = demo_upload.upload_demo_asset(
        repo_path=tmp_path,
        run_id="run-1",
        stage="after",
        local_path=video,
        config=DemoConfig(upload_strategy="release", release_tag="machina-demos"),
        run_fn=_release_runner,
        find_tool=lambda name: "/usr/bin/gh" if name == "gh" else None,
    )
    assert url == "https://github.com/acme/app/releases/download/machina-demos/run-1-after.mp4"
    assert any(c[:3] == ["gh", "release", "create"] for c in seen_cmds)
    assert any(c[:3] == ["gh", "release", "upload"] for c in seen_cmds)

    # Media branch strategy
    media_cmds: list[list[str]] = []

    def _media_runner(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        media_cmds.append(cmd)
        if cmd[:3] == ["git", "remote", "get-url"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="https://github.com/acme/app.git\n", stderr="")
        if cmd[:2] == ["git", "show-ref"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    media_url = demo_upload.upload_demo_asset(
        repo_path=tmp_path,
        run_id="run-1",
        stage="after",
        local_path=video,
        config=DemoConfig(upload_strategy="media_branch", media_branch="machina-media"),
        run_fn=_media_runner,
    )
    assert media_url == "https://github.com/acme/app/raw/machina-media/demos/run-1-after.mp4"
    assert any(c[:3] == ["git", "worktree", "add"] and "--orphan" in c for c in media_cmds)
    assert any(c[:2] == ["git", "push"] for c in media_cmds)
    assert any(c[:3] == ["git", "worktree", "remove"] for c in media_cmds)


# ---------------------------------------------------------------------------
# machina.demos facade & monkeypatch compatibility
# ---------------------------------------------------------------------------


def test_demos_facade_exports_defaults_and_monkeypatch_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected_symbols = [
        "DemoArtifact",
        "planned_demo_stages",
        "resolve_recorder",
        "record_run_demos",
        "upload_demo_asset",
        "_build_pr_video_thread_prompt",
        "_build_pr_video_retry_prompt",
        "_build_beyonder_vision_review_prompt",
        "_parse_beyonder_vision_verdict",
        "_validate_demo_video",
        "_check_worktree_hygiene",
        "_record_via_exec_thread",
        "_find_tool",
        "_has_playwright",
        "_default_t3_dispatch",
    ]
    for sym in expected_symbols:
        assert hasattr(demos, sym), f"machina.demos missing expected symbol {sym}"

    # Verify timeout_seconds defaults to None on exec & review thread functions
    for fn in (demos._record_via_exec_thread, demos._review_demo_with_beyonder):
        param = inspect.signature(fn).parameters["timeout_seconds"]
        assert param.default is None

    # Verify monkeypatching demos._find_tool and demos.subprocess.run intercepts facade calls
    vid = _write_fake_mp4(tmp_path / "hook.mp4")
    tool_lookups: list[str] = []
    subproc_cmds: list[list[str]] = []

    def _spy_find_tool(name: str) -> str | None:
        tool_lookups.append(name)
        return f"/fake/{name}"

    def _spy_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[Any]:
        subproc_cmds.append(cmd)
        if "ffprobe" in cmd[0]:
            out = json.dumps(
                {"streams": [{"codec_type": "video", "width": 1280, "height": 720, "duration": "3.0"}]}
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(demos, "_find_tool", _spy_find_tool)
    monkeypatch.setattr(demos.subprocess, "run", _spy_run)

    assert demos._validate_demo_video(vid) == []
    assert "ffprobe" in tool_lookups
    assert "ffmpeg" in tool_lookups
    assert any(c[0] == "/fake/ffprobe" for c in subproc_cmds)
    assert any(c[0] == "/fake/ffmpeg" for c in subproc_cmds)

    # Verify monkeypatching demos._find_tool and demos.subprocess.run intercepts upload_demo_asset
    def _spy_upload_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["git", "remote", "get-url"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="https://github.com/acme/demo-repo.git\n", stderr=""
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(demos.subprocess, "run", _spy_upload_run)
    monkeypatch.setattr(demos, "_find_tool", lambda name: "/fake/gh" if name == "gh" else None)
    uploaded_url = demos.upload_demo_asset(
        repo_path=tmp_path,
        run_id="run-hook",
        stage="after",
        local_path=vid,
        config=DemoConfig(upload_strategy="release", release_tag="machina-demos"),
    )
    assert uploaded_url == "https://github.com/acme/demo-repo/releases/download/machina-demos/run-hook-after.mp4"


def test_exec_thread_polling_deadlines_and_mock_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exec polling preserves no-timer production defaults while never hanging on mocks or explicit timeouts."""
    from types import SimpleNamespace

    # 1. Production live thread with default timeout_seconds=None has NO artificial deadline
    assert demos._resolve_exec_deadlines(
        timeout_seconds=None,
        cfg_timeout=None,
        custom_dispatch=False,
        has_snapshot_fn=False,
    ) == (None, None, None)

    run = _make_run(repo_path=tmp_path)
    out_path = tmp_path / "after.mp4"
    cfg = DemoConfig(enabled=True, upload_strategy="none", beyonder_review=False)

    # 2. Explicit timeout_seconds is enforced even when snapshot_fn stays active
    recorded, err = demos._record_via_exec_thread(
        worktree_path=tmp_path,
        out_path=out_path,
        stage="after",
        heading="Feature Demo",
        run=run,
        repo_path=tmp_path,
        demo_cfg=cfg,
        provider="antigravity",
        model="test-model",
        exec_thread_id="thread-active",
        dispatch_fn=lambda **kw: SimpleNamespace(thread_id="thread-active"),
        snapshot_fn=lambda _tid: SimpleNamespace(is_active=True, is_terminal=False, latest_run_id="r-1"),
        timeout_seconds=0.1,
    )
    assert recorded is None
    assert "did not produce" in err

    # 3. Exhausted snapshot_fn iterator exits cleanly instead of hanging
    snaps = iter([SimpleNamespace(is_active=True, is_terminal=False, latest_run_id="r-1")])
    recorded, err = demos._record_via_exec_thread(
        worktree_path=tmp_path,
        out_path=out_path,
        stage="after",
        heading="Feature Demo",
        run=run,
        repo_path=tmp_path,
        demo_cfg=cfg,
        provider="antigravity",
        model="test-model",
        exec_thread_id="thread-exhaust",
        dispatch_fn=lambda **kw: SimpleNamespace(thread_id="thread-exhaust"),
        snapshot_fn=lambda _tid: next(snaps),
    )
    assert recorded is None
    assert "did not produce" in err

    # 4. Monkeypatched _default_t3_dispatch + subprocess.run with timeout_seconds=None never hangs
    def _fake_dispatch(**kw: Any) -> SimpleNamespace:
        out_path.write_bytes(b"fake-video-bytes")
        return SimpleNamespace(thread_id="thread-patched")

    monkeypatch.setattr(demos, "_default_t3_dispatch", _fake_dispatch)
    monkeypatch.setattr(demos, "_find_tool", lambda name: f"/fake/{name}")
    monkeypatch.setattr(
        demos.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr=""),
    )
    recorded, err = demos._record_via_exec_thread(
        worktree_path=tmp_path,
        out_path=out_path,
        stage="after",
        heading="Feature Demo",
        run=run,
        repo_path=tmp_path,
        demo_cfg=cfg,
        provider="antigravity",
        model="test-model",
        exec_thread_id="thread-patched",
    )
    assert recorded == out_path
    assert err == ""

