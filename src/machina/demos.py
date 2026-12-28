"""Automated PR demo video recording (feature demo / bugfix before & after) and GitHub hosting.

Thin orchestrator facade delegating prompt building to `machina.demo_prompts`,
video probing/validation/trimming to `machina.demo_video`, and GitHub uploads to
`machina.demo_upload`, while preserving all public symbols and monkeypatch hooks.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

from machina import demo_prompts, demo_upload, demo_video
from machina.config import DemoConfig, MachinaConfig, demos_dir
from machina.models import RunProfile, RunRecord
from machina.sandbox.worktree import WorktreeManager, is_transient_cache_path, slugify_branch_name


class DemoArtifact(BaseModel):
    """A recorded demo video (or explanatory note) attached to a Machina PR."""

    stage: Literal["before", "after"]
    title: str
    local_path: str | None = None
    remote_url: str | None = None
    recorder: str = ""
    notes: str = ""


def planned_demo_stages(
    profile: RunProfile,
    run: RunRecord,
) -> list[tuple[Literal["before", "after"], str, str]]:
    """Return `(stage, git_ref, heading)` tuples for a run profile."""
    if profile == RunProfile.BUGFIX:
        return [
            ("before", run.base_commit, "Before (Bug Reproduction)"),
            ("after", run.integration_branch, "After (Fix Verified)"),
        ]
    if profile == RunProfile.OPTIMIZE:
        return [
            ("before", run.base_commit, "Before (Baseline)"),
            ("after", run.integration_branch, "After (Optimized)"),
        ]
    return [("after", run.integration_branch, "Feature Demo")]


def _find_tool(name: str) -> str | None:
    """Locate a CLI tool even when the parent environment PATH is minimal."""
    return demo_video.find_tool(name)


def _has_playwright() -> bool:
    return importlib.util.find_spec("playwright") is not None


def _has_exec_thread_target(provider: str, model: str, exec_thread_id: str) -> bool:
    return bool(
        (provider or "").strip()
        and (model or "").strip()
        and (exec_thread_id or "").strip()
        and shutil.which("t3")
    )


def resolve_recorder(
    worktree_path: Path,
    demo_cfg: DemoConfig,
    repo_path: Path | None = None,
    *,
    provider: str = "",
    model: str = "",
    exec_thread_id: str = "",
) -> str | None:
    """Choose the best available recorder for `worktree_path` based on `demo_cfg`."""
    _ = repo_path
    if demo_cfg.mode == "command":
        return "command" if demo_cfg.command else None
    if demo_cfg.mode == "playwright":
        return "playwright" if _has_playwright() else None
    if demo_cfg.command:
        return "command"
    if _has_exec_thread_target(provider, model, exec_thread_id):
        return "exec_thread"
    can_host_pw = not demo_cfg.use_docker and (
        bool(demo_cfg.url) or (worktree_path / "package.json").exists()
    )
    return "playwright" if can_host_pw and _has_playwright() else None


# ---------------------------------------------------------------------------
# Prompt, video, and upload facade wrappers (preserving monkeypatch hooks)
# ---------------------------------------------------------------------------

_extract_story_checklist = demo_prompts.extract_story_checklist
_build_pr_video_thread_prompt = demo_prompts.build_pr_video_thread_prompt
_looks_like_video_file = demo_video.looks_like_video_file
_frame_has_content = demo_video.frame_has_content
_frames_differ = demo_video.frames_differ


def _build_pr_video_retry_prompt(
    *,
    run: RunRecord,
    stage: str,
    worktree_path: Path,
    out_path: Path,
    video_errors: list[str] | None = None,
    hygiene_errors: list[str] | None = None,
    beyonder_feedback: str = "",
    failure_reason: str = "",
    attempt: int = 1,
) -> str:
    issues = [f"- {msg}" for msg in [*(video_errors or []), *(hygiene_errors or [])]]
    if beyonder_feedback.strip():
        issues.append(
            f"- Beyonder independent vision review rejected the demo: {beyonder_feedback.strip()}"
        )
    if failure_reason.strip():
        issues.append(failure_reason.strip())
    return demo_prompts.build_pr_video_retry_prompt(
        run=run,
        stage=stage,
        worktree_path=worktree_path,
        out_path=out_path,
        failure_reason="\n".join(issues),
        attempt=attempt,
    )


def _build_beyonder_vision_review_prompt(
    *,
    run: RunRecord,
    stage: str,
    heading: str,
    video_path: Path,
    frame_paths: list[Path],
    repo_path: Path | None = None,
    story_checklist: str | None = None,
) -> str:
    checklist = story_checklist
    if checklist is None:
        checklist = (
            demo_prompts.extract_story_checklist(repo_path / ".machina" / "runs" / run.id)
            if repo_path is not None
            else ""
        )
    return demo_prompts.build_beyonder_vision_review_prompt(
        run=run,
        stage=stage,
        heading=heading,
        video_path=video_path,
        frame_paths=frame_paths,
        story_checklist=checklist,
    )


def _parse_beyonder_vision_verdict(text: str) -> tuple[bool, str, str]:
    """Parse Beyonder JSON verdict into `(approved, reason, fix_instructions)`."""
    verdict, reason, fix = demo_prompts.parse_beyonder_vision_verdict_details(text)
    return (verdict == "approve"), reason, fix


def _validate_demo_video(video_path: Path) -> list[str]:
    """Run deterministic programmatic quality gates on a recorded PR demo video."""
    return demo_video.collect_video_validation_errors(
        video_path,
        min_duration_s=1.5,
        min_width=640,
        min_height=360,
        find_tool=_find_tool,
        run_fn=subprocess.run,
    )


def _extract_review_frames(
    video_path: Path,
    out_dir: Path,
    *,
    count: int = 6,
) -> list[Path]:
    return demo_video.extract_review_frames(
        video_path,
        out_dir,
        count=count,
        find_tool=_find_tool,
        run_fn=subprocess.run,
    )


def _trim_leading_blank(video_path: Path) -> Path:
    demo_video.trim_leading_blank(video_path, find_tool=_find_tool, run_fn=subprocess.run)
    return video_path


def upload_demo_asset(
    *,
    repo_path: Path,
    stage: str,
    run: RunRecord | None = None,
    video_path: Path | None = None,
    demo_cfg: DemoConfig | None = None,
    run_id: str | None = None,
    local_path: Path | None = None,
    config: DemoConfig | None = None,
) -> str | None:
    """Upload a recorded demo asset and return a GitHub-embeddable HTTPS URL."""
    resolved_path = local_path if local_path is not None else video_path
    resolved_cfg = config if config is not None else demo_cfg
    if resolved_path is None or resolved_cfg is None:
        return None
    if run is not None:
        resolved_id = slugify_branch_name(run.title or run.integration_branch) or run.id
    else:
        resolved_id = run_id or "demo"
    return demo_upload.upload_demo_asset(
        repo_path=repo_path,
        run_id=resolved_id,
        stage=stage,
        local_path=resolved_path,
        config=resolved_cfg,
        run_fn=subprocess.run,
        find_tool=_find_tool,
    )


# ---------------------------------------------------------------------------
# Command & Playwright recorders
# ---------------------------------------------------------------------------


def _record_via_command(
    *,
    worktree_path: Path,
    out_path: Path,
    stage: str,
    run: RunRecord,
    demo_cfg: DemoConfig,
) -> tuple[Path | None, str]:
    assert demo_cfg.command is not None
    env = os.environ.copy()
    env.update(
        {
            "MACHINA_DEMO_OUT": str(out_path),
            "MACHINA_DEMO_STAGE": stage,
            "MACHINA_RUN_PROFILE": run.profile.value,
            "MACHINA_RUN_TITLE": run.title,
        }
    )
    proc = subprocess.run(
        demo_cfg.command,
        cwd=worktree_path,
        env=env,
        shell=True,
        capture_output=True,
        text=True,
        timeout=demo_cfg.timeout_seconds,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        return None, f"Demo command exited {proc.returncode}: {err[:300]}"
    if out_path.exists():
        return out_path, ""
    for ext in (".mp4", ".webm", ".gif"):
        alt = out_path.with_suffix(ext)
        if alt.exists():
            return alt, ""
    return None, f"Demo command succeeded but did not produce {out_path.name}."


def _build_playwright_recording_script() -> str:
    """Return the inline Python script run inside the Playwright subprocess."""
    return (
        "import pathlib, sys\n"
        "from playwright.sync_api import sync_playwright\n"
        "url, out_dir, overlay_path = sys.argv[1], sys.argv[2], sys.argv[3]\n"
        "overlay_js = pathlib.Path(overlay_path).read_text(encoding='utf-8')\n"
        "def _ease(t):\n"
        "    return 4*t*t*t if t < 0.5 else 1 - ((-2*t + 2)**3) / 2\n"
        "with sync_playwright() as p:\n"
        "    browser = p.chromium.launch()\n"
        "    ctx = browser.new_context(record_video_dir=out_dir, viewport={'width': 1280, 'height': 720})\n"
        "    ctx.add_init_script(overlay_js)\n"
        "    page = ctx.new_page()\n"
        "    page.goto(url, wait_until='networkidle', timeout=30000)\n"
        "    sx, sy, ex, ey = 240.0, 220.0, 640.0, 360.0\n"
        "    steps = 18\n"
        "    for i in range(1, steps + 1):\n"
        "        f = _ease(i / steps)\n"
        "        page.mouse.move(sx + (ex - sx) * f, sy + (ey - sy) * f)\n"
        "        page.wait_for_timeout(16)\n"
        "    page.evaluate('window.__machinaDemo && window.__machinaDemo.zoomTo(640, 360, 1.25, 550)')\n"
        "    page.wait_for_timeout(750)\n"
        "    page.evaluate('window.__machinaDemo && window.__machinaDemo.zoomOut(550)')\n"
        "    page.wait_for_timeout(650)\n"
        "    ctx.close()\n"
        "    browser.close()\n"
    )


def _transcode_webm_to_mp4(src_video: Path, out_path: Path) -> Path:
    """Transcode a recorded WebM file to H.264 MP4 when ffmpeg is available, else copy WebM."""
    ffmpeg_bin = _find_tool("ffmpeg")
    if ffmpeg_bin and out_path.suffix.lower() == ".mp4":
        ff = subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-i",
                str(src_video),
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(out_path),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if ff.returncode == 0 and out_path.exists():
            return out_path
    webm_out = out_path.with_suffix(".webm")
    shutil.copy2(src_video, webm_out)
    return webm_out


def _stop_server_process(server_proc: subprocess.Popen[str] | None) -> None:
    """Terminate a spawned demo server process cleanly, escalating to kill on timeout."""
    if server_proc is None:
        return
    server_proc.terminate()
    try:
        server_proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        server_proc.kill()


def _record_via_playwright(
    *,
    worktree_path: Path,
    out_path: Path,
    demo_cfg: DemoConfig,
) -> tuple[Path | None, str]:
    url = demo_cfg.url or "http://127.0.0.1:3000"
    server_proc: subprocess.Popen[str] | None = None
    try:
        if demo_cfg.start_server:
            server_proc = subprocess.Popen(
                demo_cfg.start_server,
                cwd=worktree_path,
                shell=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            time.sleep(2.0)

        with tempfile.TemporaryDirectory(prefix="machina-pw-") as tmp_dir:
            from machina.demo_effects import build_cinematic_overlay_script

            overlay_file = Path(tmp_dir) / "machina_overlay.js"
            overlay_file.write_text(build_cinematic_overlay_script(), encoding="utf-8")
            proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    _build_playwright_recording_script(),
                    url,
                    tmp_dir,
                    str(overlay_file),
                ],
                cwd=worktree_path,
                capture_output=True,
                text=True,
                timeout=demo_cfg.timeout_seconds,
                check=False,
            )
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout).strip()
                return None, f"Playwright recording failed: {err[:300]}"

            recordings = list(Path(tmp_dir).glob("*.webm"))
            if not recordings:
                return None, "Playwright produced no video file."
            return _transcode_webm_to_mp4(recordings[0], out_path), ""
    finally:
        _stop_server_process(server_proc)


# ---------------------------------------------------------------------------
# Worktree hygiene & T3 Exec / Beyonder vision orchestration
# ---------------------------------------------------------------------------


def _check_worktree_hygiene(worktree_path: Path, stage: str) -> list[str]:
    """Ensure Exec left no uncommitted fixes or stray temp files in the demo worktree."""
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=worktree_path,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []

    tracked_dirty: list[str] = []
    untracked: list[str] = []
    for raw_line in (proc.stdout or "").splitlines():
        if len(raw_line) < 4:
            continue
        code, rel = raw_line[:2], raw_line[3:].strip()
        if is_transient_cache_path(rel):
            continue
        (untracked if code == "??" else tracked_dirty).append(rel)

    errors: list[str] = []
    if tracked_dirty:
        sample = ", ".join(tracked_dirty[:5])
        if stage == "after":
            errors.append(
                f"Worktree has uncommitted tracked edits ({sample}) — commit your fix on the "
                "integration branch or revert them before finishing so teardown does not discard them."
            )
        else:
            errors.append(
                f"Baseline 'before' worktree has modified tracked files ({sample}) — revert them "
                "so the baseline stays clean."
            )
    if untracked:
        sample = ", ".join(untracked[:5])
        errors.append(
            f"Worktree has leftover untracked temp files ({sample}) — move demo scripts/PNGs/WebMs "
            "to an external OS temp directory and clean the worktree."
        )
    return errors


def _default_t3_dispatch(**kwargs: Any) -> Any:
    # Imported lazily to avoid the workers -> engine -> graphs -> demos import cycle.
    from machina.workers.planner import dispatch_t3_prompt

    return dispatch_t3_prompt(**kwargs)


_ORIG_DEFAULT_T3_DISPATCH = _default_t3_dispatch
_ORIG_SUBPROCESS_RUN = subprocess.run


def _default_t3_snapshot(thread_id: str) -> Any:
    from machina.t3_runtime import show_t3_thread_snapshot

    return show_t3_thread_snapshot(thread_id)


def _is_custom_dispatch(dispatch_fn: Any) -> bool:
    return dispatch_fn is not None or _default_t3_dispatch is not _ORIG_DEFAULT_T3_DISPATCH


def _read_prev_run_id(snap_reader: Any, thread_id: str) -> str:
    if snap_reader is None or not thread_id:
        return ""
    with suppress(Exception):
        snap = snap_reader(thread_id)
        if snap is not None and getattr(snap, "latest_run_id", None):
            return str(snap.latest_run_id)
    return ""


def _is_aborted(abort_check: Any) -> bool:
    if abort_check is None:
        return False
    with suppress(Exception):
        return bool(abort_check())
    return False


def _is_meaningful_snapshot(snap: Any) -> bool:
    if getattr(snap, "is_terminal", False) or getattr(snap, "is_active", False):
        return True
    status = str(getattr(snap, "status", "") or "").strip().lower()
    return bool(status and status != "unknown")


def _is_fresh_terminal_snapshot(snap: Any, previous_run_id: str) -> bool:
    stale = bool(
        previous_run_id
        and not getattr(snap, "is_active", False)
        and getattr(snap, "latest_run_id", None) == previous_run_id
    )
    return bool(getattr(snap, "is_terminal", False)) and not stale


def _read_snapshot_poll(snap_reader: Any, thread_id: str) -> tuple[Any | None, bool]:
    """Read a snapshot; returns `(snapshot_or_None, exhausted)`."""
    try:
        return snap_reader(thread_id), False
    except StopIteration:
        return None, True
    except Exception:  # noqa: BLE001
        return None, False


def _wait_for_beyonder_response(
    *,
    thread_id: str,
    previous_run_id: str,
    snap_reader: Any,
    has_custom_snapshot: bool,
    abort_check: Any,
    timeout_seconds: float | None,
) -> str:
    mocked_io = has_custom_snapshot or subprocess.run is not _ORIG_SUBPROCESS_RUN
    poll_interval = 0.05 if mocked_io else 2.5
    if timeout_seconds is not None:
        deadline: float | None = time.monotonic() + max(0.05, float(timeout_seconds))
    else:
        deadline = time.monotonic() + 5.0 if mocked_io else None

    while deadline is None or time.monotonic() < deadline:
        if _is_aborted(abort_check):
            return ""
        snap, exhausted = _read_snapshot_poll(snap_reader, thread_id)
        if exhausted:
            return ""
        if snap is not None and _is_fresh_terminal_snapshot(snap, previous_run_id):
            return str(
                getattr(snap, "latest_assistant_text", "")
                or getattr(snap, "last_message", "")
                or ""
            )
        time.sleep(poll_interval)
    return ""


def _dispatch_t3_prompt_safe(
    dispatcher: Any,
    *,
    worktree_path: Path,
    title: str,
    prompt_text: str,
    existing_thread_id: str | None,
    provider: str,
    model: str,
) -> tuple[Any | None, str]:
    try:
        res = dispatcher(
            repo_path=worktree_path,
            title=title,
            prompt_text=prompt_text,
            existing_thread_id=existing_thread_id,
            provider=provider,
            model=model,
            timeout=30,
            which_fn=shutil.which,
            run_fn=subprocess.run,
        )
        return res, ""
    except Exception as exc:  # noqa: BLE001
        return None, str(exc)


def _review_demo_with_beyonder(
    *,
    run: RunRecord,
    stage: str,
    heading: str,
    repo_path: Path,
    worktree_path: Path,
    video_path: Path,
    provider: str,
    model: str,
    beyonder_thread_id: str,
    dispatch_fn: Any = None,
    snapshot_fn: Any = None,
    abort_check: Any = None,
    timeout_seconds: float | None = None,
) -> tuple[bool, str, str]:
    """Run independent Beyonder vision review on extracted PNG frames from `video_path`."""
    with tempfile.TemporaryDirectory(prefix="machina-beyonder-vision-") as tmp_dir:
        frames = _extract_review_frames(video_path, Path(tmp_dir), count=6)
        if not frames:
            return True, "", ""
        prompt = _build_beyonder_vision_review_prompt(
            run=run,
            stage=stage,
            heading=heading,
            repo_path=repo_path,
            video_path=video_path,
            frame_paths=frames,
        )
        custom_dispatch = _is_custom_dispatch(dispatch_fn)
        dispatcher = dispatch_fn or _default_t3_dispatch
        snap_reader = snapshot_fn or (None if custom_dispatch else _default_t3_snapshot)
        previous_run_id = _read_prev_run_id(snap_reader, beyonder_thread_id)
        res, err = _dispatch_t3_prompt_safe(
            dispatcher,
            worktree_path=worktree_path,
            title=f"[beyonder:vision-{stage}] {(run.title or run.id)[:30]}",
            prompt_text=prompt,
            existing_thread_id=beyonder_thread_id or None,
            provider=provider,
            model=model,
        )
        if err or res is None:
            return True, "", ""
        tid = str(getattr(res, "thread_id", "") or beyonder_thread_id)
        if snap_reader is None or not tid:
            return True, "", ""
        last_text = _wait_for_beyonder_response(
            thread_id=tid,
            previous_run_id=previous_run_id,
            snap_reader=snap_reader,
            has_custom_snapshot=snapshot_fn is not None,
            abort_check=abort_check,
            timeout_seconds=timeout_seconds,
        )
        return _parse_beyonder_vision_verdict(last_text) if last_text.strip() else (True, "", "")


def _file_size_positive(path: Path) -> int:
    if not path.exists():
        return 0
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _check_thread_snapshot(
    snap_reader: Any,
    thread_id: str,
    previous_run_id: str,
) -> tuple[bool, bool, bool, bool]:
    """Return `(saw_live, is_terminal, is_stale_terminal, exhausted)` for one snapshot poll."""
    if snap_reader is None or not thread_id:
        return False, False, False, False
    snap, exhausted = _read_snapshot_poll(snap_reader, thread_id)
    if exhausted:
        return False, False, False, True
    if snap is None or not _is_meaningful_snapshot(snap):
        return False, False, False, False
    fresh = _is_fresh_terminal_snapshot(snap, previous_run_id)
    stale_terminal = bool(getattr(snap, "is_terminal", False)) and not fresh
    return True, fresh, stale_terminal, False


def _check_output_stability(
    out_path: Path,
    *,
    custom_dispatch: bool,
    snapshot_fn: Any,
    saw_live_thread: bool,
    last_seen_size: int,
    stable_ticks: int,
) -> tuple[bool, int, int]:
    cur_size = _file_size_positive(out_path)
    if cur_size <= 0:
        return False, last_seen_size, stable_ticks
    if custom_dispatch and snapshot_fn is None:
        return True, cur_size, stable_ticks
    if saw_live_thread:
        return False, last_seen_size, stable_ticks
    next_ticks = stable_ticks + 1 if cur_size == last_seen_size else 0
    return next_ticks >= 4, cur_size, next_ticks


def _deadline_expired(
    now: float,
    *,
    saw_live_thread: bool,
    hard_deadline: float | None,
    fallback_deadline: float | None,
) -> bool:
    if hard_deadline is not None and now >= hard_deadline:
        return True
    return not saw_live_thread and fallback_deadline is not None and now >= fallback_deadline


def _poll_snapshot_step(
    *,
    snap_reader: Any,
    thread_id: str,
    previous_run_id: str,
    out_path: Path,
    has_snapshot_fn: bool,
    saw_live: bool,
    stale_polls: int,
) -> tuple[bool | None, bool, int]:
    """Advance snapshot polling once; returns `(done_flag_or_None, saw_live, stale_polls)`."""
    live, finished, stale_terminal, exhausted = _check_thread_snapshot(
        snap_reader, thread_id, previous_run_id
    )
    saw_live = saw_live or live
    if finished or exhausted:
        return finished, saw_live, stale_polls
    next_stale = stale_polls + 1 if stale_terminal else 0
    if has_snapshot_fn and next_stale >= 10 and _file_size_positive(out_path) > 0:
        return True, saw_live, next_stale
    return None, saw_live, next_stale


def _poll_exec_thread_turn(
    *,
    thread_id: str,
    previous_run_id: str,
    out_path: Path,
    snap_reader: Any,
    custom_dispatch: bool,
    snapshot_fn: Any,
    hard_deadline: float | None,
    fallback_deadline: float | None,
    abort_check: Any,
) -> tuple[bool, bool, bool]:
    """Wait for an Exec recording turn to finish; returns `(aborted, turn_finished, saw_live)`."""
    last_thread_check = 0.0
    last_seen_size = -1
    stable_ticks = 0
    stale_polls = 0
    saw_live = False
    fast_poll = snapshot_fn is not None or custom_dispatch or subprocess.run is not _ORIG_SUBPROCESS_RUN
    poll_interval = 0.05 if fast_poll else 3.0
    sleep_step = 0.02 if fast_poll else 0.5

    while True:
        if _is_aborted(abort_check):
            return True, False, saw_live
        now = time.monotonic()
        if _deadline_expired(
            now, saw_live_thread=saw_live, hard_deadline=hard_deadline, fallback_deadline=fallback_deadline
        ):
            return False, False, saw_live
        if (now - last_thread_check) >= poll_interval:
            last_thread_check = now
            done, saw_live, stale_polls = _poll_snapshot_step(
                snap_reader=snap_reader,
                thread_id=thread_id,
                previous_run_id=previous_run_id,
                out_path=out_path,
                has_snapshot_fn=snapshot_fn is not None,
                saw_live=saw_live,
                stale_polls=stale_polls,
            )
            if done is not None:
                return False, done, saw_live
        ready, last_seen_size, stable_ticks = _check_output_stability(
            out_path,
            custom_dispatch=custom_dispatch,
            snapshot_fn=snapshot_fn,
            saw_live_thread=saw_live,
            last_seen_size=last_seen_size,
            stable_ticks=stable_ticks,
        )
        if ready:
            return False, True, saw_live
        time.sleep(sleep_step)


def _missing_output_error(
    out_path: Path,
    thread_id: str,
    turn_finished: bool,
    fallback_timeout: float | None,
) -> str:
    if turn_finished:
        return f"Exec agent (thread {thread_id}) finished without producing {out_path.name}."
    detail = f" (thread {thread_id})" if thread_id else ""
    return (
        f"Exec agent{detail} did not produce the PR video {out_path.name} within "
        f"{fallback_timeout}s."
    )


@dataclass(frozen=True)
class _ExecRecordContext:
    worktree_path: Path
    out_path: Path
    stage: str
    heading: str
    run: RunRecord
    repo_path: Path
    demo_cfg: DemoConfig
    provider: str
    model: str
    beyonder_thread_id: str
    dispatcher: Any
    snap_reader: Any
    custom_dispatch: bool
    dispatch_fn: Any
    snapshot_fn: Any
    beyonder_review_fn: Any
    abort_check: Any
    title: str
    fallback_timeout: float | None
    hard_deadline: float | None
    fallback_deadline: float | None


def _maybe_run_beyonder_review(ctx: _ExecRecordContext, *, saw_live_thread: bool) -> str:
    should_review = (
        ctx.demo_cfg.beyonder_review
        and ctx.stage == "after"
        and (
            ctx.beyonder_review_fn is not None
            or (
                not ctx.custom_dispatch
                and saw_live_thread
                and _looks_like_video_file(ctx.out_path)
            )
        )
    )
    if not should_review or _is_aborted(ctx.abort_check):
        return ""
    reviewer = ctx.beyonder_review_fn or _review_demo_with_beyonder
    approved, b_reason, b_fix = reviewer(
        run=ctx.run,
        stage=ctx.stage,
        heading=ctx.heading,
        repo_path=ctx.repo_path,
        worktree_path=ctx.worktree_path,
        video_path=ctx.out_path,
        provider=ctx.provider,
        model=ctx.model,
        beyonder_thread_id=ctx.beyonder_thread_id,
        dispatch_fn=ctx.dispatch_fn,
        snapshot_fn=ctx.snapshot_fn,
        abort_check=ctx.abort_check,
    )
    if approved:
        return ""
    parts = [p for p in (b_reason, b_fix) if p]
    return " — ".join(parts) or "Demo did not visibly prove the acceptance criteria."


def _evaluate_recording_gates(
    ctx: _ExecRecordContext,
    *,
    saw_live_thread: bool,
) -> tuple[list[str], list[str], str]:
    if _looks_like_video_file(ctx.out_path):
        _trim_leading_blank(ctx.out_path)
    run_video_gate = (
        saw_live_thread or ctx.snapshot_fn is not None or _looks_like_video_file(ctx.out_path)
    )
    video_errors = _validate_demo_video(ctx.out_path) if run_video_gate else []
    hygiene_errors = _check_worktree_hygiene(ctx.worktree_path, ctx.stage)
    beyonder_feedback = (
        ""
        if video_errors or hygiene_errors
        else _maybe_run_beyonder_review(ctx, saw_live_thread=saw_live_thread)
    )
    return video_errors, hygiene_errors, beyonder_feedback


def _format_final_gate_failure(
    out_path: Path,
    video_errors: list[str],
    hygiene_errors: list[str],
    beyonder_feedback: str,
) -> tuple[Path | None, str]:
    all_errors = [*video_errors, *hygiene_errors]
    if beyonder_feedback:
        all_errors.append(f"Beyonder vision review rejected demo: {beyonder_feedback}")
    if video_errors or beyonder_feedback:
        return None, f"PR video failed quality checks: {'; '.join(all_errors)}"
    return out_path, f"Worktree hygiene warning: {'; '.join(hygiene_errors)}"


def _run_exec_recording_attempt(
    ctx: _ExecRecordContext,
    *,
    attempt: int,
    prompt_text: str,
    target_thread_id: str,
) -> tuple[str, bool, str | None]:
    """Dispatch one recording attempt and wait for completion."""
    if _is_aborted(ctx.abort_check):
        return target_thread_id, False, "PR video recording cancelled because run was aborted."
    previous_run_id = _read_prev_run_id(ctx.snap_reader, target_thread_id)
    res, dispatch_err = _dispatch_t3_prompt_safe(
        ctx.dispatcher,
        worktree_path=ctx.worktree_path,
        title=ctx.title if attempt == 0 else f"{ctx.title} (retry)",
        prompt_text=prompt_text,
        existing_thread_id=target_thread_id,
        provider=ctx.provider,
        model=ctx.model,
    )
    if dispatch_err or res is None:
        return target_thread_id, False, f"PR video request to exec thread failed: {dispatch_err}"

    next_tid = str(getattr(res, "thread_id", "") or target_thread_id)
    if attempt > 0:
        time.sleep(0.2 if ctx.snapshot_fn is not None else 1.0)
    aborted, turn_finished, saw_live = _poll_exec_thread_turn(
        thread_id=next_tid,
        previous_run_id=previous_run_id,
        out_path=ctx.out_path,
        snap_reader=ctx.snap_reader,
        custom_dispatch=ctx.custom_dispatch,
        snapshot_fn=ctx.snapshot_fn,
        hard_deadline=ctx.hard_deadline,
        fallback_deadline=ctx.fallback_deadline,
        abort_check=ctx.abort_check,
    )
    if aborted:
        return next_tid, saw_live, "PR video recording cancelled because run was aborted."
    if _file_size_positive(ctx.out_path) <= 0:
        return next_tid, saw_live, _missing_output_error(
            ctx.out_path, next_tid, turn_finished, ctx.fallback_timeout
        )
    return next_tid, saw_live, None


def _run_exec_retry_loop(
    ctx: _ExecRecordContext,
    *,
    initial_prompt: str,
    exec_thread_id: str,
    max_attempts: int = 2,
) -> tuple[Path | None, str]:
    current_prompt = initial_prompt
    target_thread_id = exec_thread_id
    for attempt in range(max_attempts):
        target_thread_id, saw_live, fatal_err = _run_exec_recording_attempt(
            ctx, attempt=attempt, prompt_text=current_prompt, target_thread_id=target_thread_id
        )
        if fatal_err is not None:
            return None, fatal_err
        video_errors, hygiene_errors, beyonder_feedback = _evaluate_recording_gates(
            ctx, saw_live_thread=saw_live
        )
        if not video_errors and not hygiene_errors and not beyonder_feedback:
            return ctx.out_path, ""
        can_retry = (
            attempt + 1 < max_attempts
            and not _is_aborted(ctx.abort_check)
            and (saw_live or ctx.snapshot_fn is not None or ctx.beyonder_review_fn is not None)
        )
        if not can_retry:
            return _format_final_gate_failure(
                ctx.out_path, video_errors, hygiene_errors, beyonder_feedback
            )
        current_prompt = _build_pr_video_retry_prompt(
            run=ctx.run,
            stage=ctx.stage,
            worktree_path=ctx.worktree_path,
            out_path=ctx.out_path,
            video_errors=video_errors,
            hygiene_errors=hygiene_errors,
            beyonder_feedback=beyonder_feedback,
            attempt=attempt + 2,
        )
    return None, f"PR video recording exhausted retries for {ctx.out_path.name}."


def _resolve_exec_deadlines(
    *,
    timeout_seconds: float | None,
    cfg_timeout: int | None,
    custom_dispatch: bool,
    has_snapshot_fn: bool,
) -> tuple[float | None, float | None, float | None]:
    """Return `(display_timeout, hard_deadline, fallback_deadline)`.

    Live production threads with `timeout_seconds=None` keep `hard_deadline=None`
    (no artificial timer); explicit timeouts and test mocks get bounded deadlines.
    """
    now = time.monotonic()
    if timeout_seconds is not None:
        secs = max(0.05, float(timeout_seconds))
        dl = now + secs
        return secs, dl, dl

    mocked_io = custom_dispatch or has_snapshot_fn or subprocess.run is not _ORIG_SUBPROCESS_RUN
    if cfg_timeout is not None:
        secs = max(0.05, float(cfg_timeout))
        dl = now + secs
        return secs, (dl if mocked_io else None), dl
    if has_snapshot_fn:
        dl = now + 5.0
        return 5.0, dl, dl
    if mocked_io:
        dl = now + 2.0
        return 2.0, dl, dl
    return None, None, None


def _record_via_exec_thread(
    *,
    worktree_path: Path,
    out_path: Path,
    stage: str,
    heading: str,
    run: RunRecord,
    repo_path: Path,
    demo_cfg: DemoConfig,
    provider: str,
    model: str,
    exec_thread_id: str,
    beyonder_thread_id: str = "",
    dispatch_fn: Any = None,
    snapshot_fn: Any = None,
    beyonder_review_fn: Any = None,
    abort_check: Any = None,
    timeout_seconds: float | None = None,
) -> tuple[Path | None, str]:
    """Ask the existing executor thread to use the feature and record the PR video."""
    if dispatch_fn is None and _find_tool("ffmpeg") is None:
        return None, "PR video skipped: ffmpeg is not installed on PATH."
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.unlink(missing_ok=True)

    custom_dispatch = _is_custom_dispatch(dispatch_fn)
    fallback_timeout, hard_deadline, fallback_deadline = _resolve_exec_deadlines(
        timeout_seconds=timeout_seconds,
        cfg_timeout=demo_cfg.timeout_seconds,
        custom_dispatch=custom_dispatch,
        has_snapshot_fn=snapshot_fn is not None,
    )
    ctx = _ExecRecordContext(
        worktree_path=worktree_path,
        out_path=out_path,
        stage=stage,
        heading=heading,
        run=run,
        repo_path=repo_path,
        demo_cfg=demo_cfg,
        provider=provider,
        model=model,
        beyonder_thread_id=beyonder_thread_id,
        dispatcher=dispatch_fn or _default_t3_dispatch,
        snap_reader=snapshot_fn or (None if custom_dispatch else _default_t3_snapshot),
        custom_dispatch=custom_dispatch,
        dispatch_fn=dispatch_fn,
        snapshot_fn=snapshot_fn,
        beyonder_review_fn=beyonder_review_fn,
        abort_check=abort_check,
        title=f"[pr-video:{stage}] {(run.title or run.id)[:36]}",
        fallback_timeout=fallback_timeout,
        hard_deadline=hard_deadline,
        fallback_deadline=fallback_deadline,
    )
    prompt = _build_pr_video_thread_prompt(
        run=run, stage=stage, heading=heading, worktree_path=worktree_path, repo_path=repo_path, out_path=out_path
    )
    return _run_exec_retry_loop(ctx, initial_prompt=prompt, exec_thread_id=exec_thread_id)


# ---------------------------------------------------------------------------
# Top-level run demo orchestration
# ---------------------------------------------------------------------------


def _prepare_demo_worktree(
    wm: WorktreeManager,
    repo_path: Path,
    run_id: str,
    stage: str,
    git_ref: str,
) -> Path:
    if stage == "after" and wm.branch_exists(git_ref):
        from machina.config import worktrees_dir

        branch_wt = worktrees_dir(repo_path, run_id) / f"_demo_{stage}"
        branch_wt.parent.mkdir(parents=True, exist_ok=True)
        if branch_wt.exists():
            wm.remove_worktree(branch_wt)
        proc = wm._git(["worktree", "add", str(branch_wt), git_ref], check=False)
        if proc.returncode == 0 and branch_wt.exists():
            return branch_wt
    return wm.create_detached_worktree(run_id, f"_demo_{stage}", git_ref)


def _ensure_docker_demo_ready(config: MachinaConfig) -> str | None:
    if not config.demo.use_docker:
        return None
    from machina.sandbox.demo_sandbox import ensure_demo_image
    from machina.sandbox.docker_runner import DockerRunner, DockerUnavailableError

    try:
        DockerRunner(config.docker).ensure_available(force_refresh=True)
    except DockerUnavailableError:
        return (
            "Docker is offline — start Docker Desktop and restart the run "
            "to record PR demo videos (host Playwright fallback is disabled)."
        )
    if not ensure_demo_image(image=config.demo.docker_image):
        return (
            f"Mandatory Docker demo image `{config.demo.docker_image}` "
            "failed to build — fix Docker and restart the run "
            "(host Playwright fallback is disabled)."
        )
    return None


def _execute_stage_recorder(
    *,
    recorder: str,
    wt_path: Path,
    out_path: Path,
    stage: str,
    heading: str,
    run: RunRecord,
    repo_path: Path,
    config: MachinaConfig,
    thread_ctx: tuple[str, str, str, str],
    abort_check: Any,
) -> tuple[Path | None, str]:
    provider, model, exec_thread_id, beyonder_thread_id = thread_ctx
    if recorder == "exec_thread":
        docker_err = _ensure_docker_demo_ready(config)
        if docker_err is not None:
            return None, docker_err
        return _record_via_exec_thread(
            worktree_path=wt_path,
            out_path=out_path,
            stage=stage,
            heading=heading,
            run=run,
            repo_path=repo_path,
            demo_cfg=config.demo,
            provider=provider,
            model=model,
            exec_thread_id=exec_thread_id,
            beyonder_thread_id=beyonder_thread_id,
            abort_check=abort_check,
        )
    if recorder == "command":
        return _record_via_command(
            worktree_path=wt_path,
            out_path=out_path,
            stage=stage,
            run=run,
            demo_cfg=config.demo,
        )
    if recorder == "playwright":
        return _record_via_playwright(
            worktree_path=wt_path,
            out_path=out_path,
            demo_cfg=config.demo,
        )
    return None, ""


def _extract_run_thread_context(
    run: RunRecord,
    config: MachinaConfig,
) -> tuple[str, str, str, str]:
    metrics = run.baseline_metrics or {}
    provider = (config.defaults.t3_provider or "").strip() or str(metrics.get("provider") or "").strip()
    model = (config.defaults.t3_model or "").strip() or str(metrics.get("model") or "").strip()
    exec_tid = str(metrics.get("exec_thread_id") or "").strip() or str(metrics.get("t3_thread_id") or "").strip()
    beyonder_tid = str(metrics.get("beyonder_thread_id") or "").strip() or str(metrics.get("review_thread_id") or "").strip()
    return provider, model, exec_tid, beyonder_tid


_NO_RECORDER_NOTE = (
    "No video recorder configured or installed. "
    "Set `demo.command` in `.machina/config.yaml` (writing to `$MACHINA_DEMO_OUT`), "
    "keep a selected T3 provider/model plus active exec thread for in-thread "
    "recording, or install Playwright (`playwright install chromium`)."
)


def _record_single_stage(
    *,
    wm: WorktreeManager,
    repo_path: Path,
    out_dir: Path,
    run: RunRecord,
    config: MachinaConfig,
    stage: Literal["before", "after"],
    git_ref: str,
    heading: str,
    thread_ctx: tuple[str, str, str, str],
    abort_check: Any,
) -> DemoArtifact:
    provider, model, exec_tid, _ = thread_ctx
    wt_path = _prepare_demo_worktree(wm, repo_path, run.id, stage, git_ref)
    try:
        recorder = resolve_recorder(
            wt_path, config.demo, repo_path, provider=provider, model=model, exec_thread_id=exec_tid
        )
        if recorder is None:
            return DemoArtifact(stage=stage, title=heading, recorder="none", notes=_NO_RECORDER_NOTE)

        out_path = out_dir / f"{stage}.mp4"
        try:
            recorded, err = _execute_stage_recorder(
                recorder=recorder,
                wt_path=wt_path,
                out_path=out_path,
                stage=stage,
                heading=heading,
                run=run,
                repo_path=repo_path,
                config=config,
                thread_ctx=thread_ctx,
                abort_check=abort_check,
            )
        except subprocess.TimeoutExpired:
            recorded, err = None, f"Demo recorder timed out after {config.demo.timeout_seconds}s."

        remote_url: str | None = None
        if recorded is not None and recorded.exists():
            recorded = _trim_leading_blank(recorded)
            remote_url = upload_demo_asset(
                repo_path=repo_path, run=run, stage=stage, video_path=recorded, demo_cfg=config.demo
            )
        return DemoArtifact(
            stage=stage,
            title=heading,
            local_path=str(recorded) if recorded else None,
            remote_url=remote_url,
            recorder=recorder,
            notes=err,
        )
    finally:
        wm.remove_worktree(wt_path)


def record_run_demos(
    *,
    repo_path: Path,
    run: RunRecord,
    config: MachinaConfig,
    worktree_manager: WorktreeManager | None = None,
    abort_check: Any = None,
) -> list[DemoArtifact]:
    """Record profile-appropriate demo videos for a run and optionally upload them for PR embedding."""
    if not config.demo.enabled:
        return []

    repo_path = repo_path.resolve()
    wm = worktree_manager or WorktreeManager(repo_path)
    out_dir = demos_dir(repo_path, run.id)
    out_dir.mkdir(parents=True, exist_ok=True)
    thread_ctx = _extract_run_thread_context(run, config)

    return [
        _record_single_stage(
            wm=wm,
            repo_path=repo_path,
            out_dir=out_dir,
            run=run,
            config=config,
            stage=stage,
            git_ref=git_ref,
            heading=heading,
            thread_ctx=thread_ctx,
            abort_check=abort_check,
        )
        for stage, git_ref, heading in planned_demo_stages(run.profile, run)
    ]
