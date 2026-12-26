"""Automated PR demo video recording (feature demo / bugfix before & after) and GitHub hosting."""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

from machina.config import DemoConfig, MachinaConfig, demos_dir
from machina.models import RunProfile, RunRecord
from machina.sandbox.worktree import WorktreeManager, slugify_branch_name


class DemoArtifact(BaseModel):
    """A recorded demo video (or explanatory note) attached to a Machina PR."""

    stage: Literal["before", "after"]
    title: str
    local_path: str | None = None
    remote_url: str | None = None
    recorder: str = ""
    notes: str = ""


def planned_demo_stages(profile: RunProfile, run: RunRecord) -> list[tuple[Literal["before", "after"], str, str]]:
    """Return `(stage, git_ref, heading)` tuples for a run profile.

    - Feature: records the implemented feature on `integration_branch`.
    - Bugfix: records before (on `base_commit`) and after (on `integration_branch`).
    - Optimize: records before (on `base_commit`) and after (on `integration_branch`).
    """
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
    """Locate a CLI tool even when the parent environment PATH is minimal (e.g. T3 MCP)."""
    found = shutil.which(name)
    if found:
        return found
    home = Path.home()
    local_app = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
    winget_globs = {
        "vhs": ("charmbracelet.vhs*", "vhs.exe"),
        "ffmpeg": ("Gyan.FFmpeg*", "ffmpeg.exe"),
        "ttyd": ("tsl0922.ttyd*", "ttyd.exe"),
    }
    if name in winget_globs:
        pattern, exe_name = winget_globs[name]
        roots = local_app / "Microsoft" / "WinGet" / "Packages"
        if roots.exists():
            matches = sorted(roots.glob(f"{pattern}/**/{exe_name}"), reverse=True)
            if matches:
                return str(matches[0])
    fallbacks = [
        local_app / "Microsoft" / "WinGet" / "Links" / f"{name}.exe",
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / name / f"{name}.exe",
        home / "scoop" / "shims" / f"{name}.exe",
        home / "go" / "bin" / f"{name}.exe",
        Path(r"C:\ProgramData\chocolatey\bin") / f"{name}.exe",
    ]
    for candidate in fallbacks:
        if candidate.exists():
            return str(candidate)
    return None


def _find_vhs() -> str | None:
    return _find_tool("vhs")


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
    mode = demo_cfg.mode
    has_exec_thread_target = bool(
        (provider or "").strip()
        and (model or "").strip()
        and (exec_thread_id or "").strip()
        and shutil.which("t3")
    )
    if mode == "command":
        return "command" if demo_cfg.command else None
    if mode == "playwright":
        return "playwright" if _has_playwright() else None
    if mode == "vhs":
        return "vhs" if _find_vhs() and _find_tape(worktree_path, demo_cfg, repo_path) else None

    if demo_cfg.command:
        return "command"
    if has_exec_thread_target:
        return "exec_thread"
    if (demo_cfg.url or (worktree_path / "package.json").exists()) and _has_playwright():
        return "playwright"
    if _find_vhs() and _find_tape(worktree_path, demo_cfg, repo_path):
        return "vhs"
    return None


def _has_playwright() -> bool:
    return importlib.util.find_spec("playwright") is not None


def _find_tape(
    worktree_path: Path, demo_cfg: DemoConfig, repo_path: Path | None = None
) -> Path | None:
    """Find the VHS tape in the worktree OR the local repo (`.machina/` is gitignored)."""
    roots = [worktree_path]
    if repo_path is not None and repo_path.resolve() != worktree_path.resolve():
        roots.append(repo_path)
    for root in roots:
        if demo_cfg.tape:
            candidate = (root / demo_cfg.tape).resolve()
            if candidate.exists():
                return candidate
        else:
            default_tape = root / ".machina" / "demo.tape"
            if default_tape.exists():
                return default_tape
    return None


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
    # Allow command to emit alternate video extensions with same stem
    for ext in (".mp4", ".webm", ".gif"):
        alt = out_path.with_suffix(ext)
        if alt.exists():
            return alt, ""
    return None, f"Demo command succeeded but did not produce {out_path.name}."


def _record_via_vhs(
    *,
    worktree_path: Path,
    out_path: Path,
    demo_cfg: DemoConfig,
    repo_path: Path | None = None,
) -> tuple[Path | None, str]:
    tape = _find_tape(worktree_path, demo_cfg, repo_path)
    if tape is None:
        return None, "No VHS tape file found (.machina/demo.tape)."
    vhs_exe = _find_vhs()
    if not vhs_exe:
        return None, "VHS executable not found."
    env = os.environ.copy()
    tool_dirs = [
        str(Path(exe).parent)
        for exe in (vhs_exe, _find_tool("ffmpeg"), _find_tool("ttyd"))
        if exe
    ]
    if tool_dirs:
        env["PATH"] = os.pathsep.join([*tool_dirs, env.get("PATH", "")])
    try:
        proc = subprocess.run(
            [vhs_exe, str(tape), "-o", str(out_path)],
            cwd=worktree_path,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=demo_cfg.timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None, f"VHS timed out after {demo_cfg.timeout_seconds}s."
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        return None, f"VHS exited {proc.returncode}: {err[:300]}"
    return (out_path if out_path.exists() else None), ""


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
            script = (
                "import sys, time\n"
                "from playwright.sync_api import sync_playwright\n"
                "url, out_dir = sys.argv[1], sys.argv[2]\n"
                "with sync_playwright() as p:\n"
                "    browser = p.chromium.launch()\n"
                "    ctx = browser.new_context(record_video_dir=out_dir, viewport={'width': 1280, 'height': 720})\n"
                "    page = ctx.new_page()\n"
                "    page.goto(url, wait_until='networkidle', timeout=30000)\n"
                "    time.sleep(3)\n"
                "    ctx.close()\n"
                "    browser.close()\n"
            )
            proc = subprocess.run(
                [sys.executable, "-c", script, url, tmp_dir],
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
            src_video = recordings[0]
            ffmpeg_bin = _find_tool("ffmpeg")
            if ffmpeg_bin and out_path.suffix.lower() == ".mp4":
                ff = subprocess.run(
                    [ffmpeg_bin, "-y", "-i", str(src_video), "-c:v", "libx264", "-pix_fmt", "yuv420p", str(out_path)],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                )
                if ff.returncode == 0 and out_path.exists():
                    return out_path, ""
            webm_out = out_path.with_suffix(".webm")
            shutil.copy2(src_video, webm_out)
            return webm_out, ""
    finally:
        if server_proc is not None:
            server_proc.terminate()
            try:
                server_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server_proc.kill()


def _extract_story_checklist(plan_dir: Path) -> str:
    """Read `stories.yaml` from `plan_dir` and return a concise checklist of stories & ACs."""
    stories_file = plan_dir / "stories.yaml"
    if not stories_file.exists():
        return ""
    try:
        import yaml

        raw = yaml.safe_load(stories_file.read_text(encoding="utf-8", errors="replace"))
    except Exception:  # noqa: BLE001
        return ""
    items = raw.get("stories") if isinstance(raw, dict) else raw
    if not isinstance(items, list) or not items:
        return ""
    lines: list[str] = []
    for idx, st in enumerate(items, start=1):
        if not isinstance(st, dict):
            continue
        sid = str(st.get("id") or f"US-{idx}").strip()
        title = str(st.get("title") or st.get("story_text") or "").strip()
        if not title:
            continue
        lines.append(f"  {idx}. [{sid}] {title}")
        acs = st.get("acceptance_criteria") or []
        if isinstance(acs, list):
            for ac in acs[:3]:
                if isinstance(ac, dict):
                    ac_id = str(ac.get("id") or "").strip()
                    then_txt = str(ac.get("then") or "").strip()
                    if then_txt:
                        prefix = f"{ac_id}: " if ac_id else ""
                        lines.append(f"     - {prefix}{then_txt[:140]}")
    if not lines:
        return ""
    return (
        "MANDATORY FEATURE CHECKLIST — your video MUST visibly demonstrate EVERY item below "
        "(do NOT stop after showing just 1 feature):\n"
        + "\n".join(lines)
        + "\n\n"
    )


def _build_pr_video_thread_prompt(
    *,
    run: RunRecord,
    stage: str,
    heading: str,
    worktree_path: Path,
    repo_path: Path,
    out_path: Path,
) -> str:
    plan_dir = repo_path / ".machina" / "runs" / run.id
    branch_name = run.integration_branch if stage == "after" else run.base_commit
    can_fix = stage == "after"
    story_checklist = _extract_story_checklist(plan_dir)
    fix_instructions = (
        "4. **FIX ANY ISSUES YOU SEE & RE-RECORD:** If while running the feature OR while "
        "visually inspecting the recorded video you spot ANY bug, crash, layout glitch, "
        "missing icon/button, wrong behavior, missing story from the checklist, or broken recording:\n"
        f'   - Immediately report `machina_fast_status(run_id="{run.id}", worker="pr-video", '
        'message="Visual issue found — fixing & re-recording…")`.\n'
        f"   - Fix the root cause directly inside `{worktree_path}` (checked out on `{branch_name}`), "
        "re-run the relevant unit tests to confirm green, commit your fix cleanly on that branch, "
        "re-record the demo video, and visually re-inspect it until ZERO issues remain.\n"
        if can_fix
        else (
            "4. Do NOT modify tracked source files for the baseline `before` recording — only "
            "record the existing behavior cleanly and visually inspect the video.\n"
        )
    )
    return (
        "Continue in this same execution thread — do NOT spawn a separate/dedicated "
        "video-recording subagent.\n\n"
        f"Machina run `{run.id}` (`{run.profile.value}`) — \"{run.title or run.id}\" — has "
        f"merged all tasks. Before Machina prepares the PR, YOU must run a **live visual "
        f"verification & demo recording** for the `{stage}` stage ({heading}) in this thread.\n\n"
        "Stream clear live progress updates to the Machina TUI at every step via "
        f'`machina_fast_status(run_id="{run.id}", worker="pr-video", message="...")` '
        f'(or `machina fast-status "{run.id}" --worker "pr-video" "..."` if MCP is unavailable):\n'
        '- `"Launching feature for visual verification…"`\n'
        '- `"Recording feature walkthrough…"`\n'
        '- `"Inspecting recorded video for visual issues…"`\n'
        '- (if an issue is found) `"Visual issue found — fixing & re-recording…"`\n'
        '- ONLY after visual inspection passes with zero issues: `"✓ Visual verification & PR video ready"`\n\n'
        f"The code is checked out in `{worktree_path}` at `{branch_name}`. "
        f"Read the run plan in `{plan_dir}` (`contract.md`, `stories.yaml`, and "
        f"`tasks.yaml`) to verify the exact behavior added or fixed. "
        f"Make sure the app/CLI you launch actually runs the code from `{worktree_path}` "
        f"(not `{repo_path}` — set cwd/PYTHONPATH as needed).\n\n"
        f"{story_checklist}"
        "Follow these mandatory rules:\n"
        "1. **LAUNCH THE REAL APP / UI & COVER EVERY FEATURE:** You must actually launch and "
        "USE the implemented feature end-to-end — covering **every implemented story/feature** "
        "in sequence — and record that real usage:\n"
        "   - Walk through each story/feature in the checklist above (click buttons, switch "
        "views/tabs, trigger actions/toasts, inspect updated UI states) — NEVER stop after "
        "demonstrating only 1 feature when multiple features/fixes were implemented.\n"
        "   - For web apps: start the real server and drive it with Playwright/browser capture.\n"
        "   - For TUI / Textual / CLI apps: launch the REAL interactive TUI/CLI inside VHS "
        "or `textual-serve` + Playwright so the video shows the actual rendered UI and user "
        "interaction.\n"
        "   - **ZERO STARTUP DEAD AIR:** In VHS tapes, ALWAYS wrap the app launch command in "
        "`Hide` ... `Sleep` (until the UI is mounted) ... `Show` so the video opens straight "
        "on the live rendered UI (never waste 5–7 seconds recording a shell prompt or command "
        "typing). In Playwright, wait until the UI is visible before recording or trim leading "
        "launch frames.\n"
        "   - **NEVER record raw Python `repr()`, Rich `Segment(...)` / `RichVisual(...)` "
        "dumps, pytest stdout logs, tracebacks, or static/blank screens.** Do NOT record a "
        "generic Machina tour or a fake demo unrelated to the feature.\n"
        f"2. **WRITE CLEAN MP4:** Keep the clip concise (10–40s depending on story count) with "
        f"no initial blank, black, or shell-launch frames, and write the H.264/yuv420p "
        f"MP4 to exactly: `{out_path}`.\n"
        "3. **MANDATORY VISUAL SELF-REVIEW:** After writing the MP4, extract key frames "
        "spanning **each demonstrated story** (e.g. via `ffmpeg` PNG snapshots at ~15%, 40%, "
        "65%, 90%) or read the MP4 directly and **inspect what the video actually shows** to confirm:\n"
        "   - The video opens immediately on the live rendered UI (zero shell-launch dead air, "
        "zero raw `Segment(...)`, `repr()`, blank frames, or crashes).\n"
        "   - **EVERY story in the checklist** is visibly demonstrated and works as specified in the ACs.\n"
        f"{fix_instructions}"
        "5. Do NOT push to remote or open/comment on a PR — Machina pushes and prepares the "
        "single PR immediately after your visual verification finishes with zero issues.\n\n"
        "Reply with the output path, a per-story checklist of what you visually verified in "
        "the frames, and whether any visual issue was fixed."
    )


def _default_t3_dispatch(**kwargs: Any) -> Any:
    # Imported lazily to avoid the workers -> engine -> graphs -> demos import cycle.
    from machina.workers.planner import dispatch_t3_prompt

    return dispatch_t3_prompt(**kwargs)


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
    dispatch_fn: Any = None,
) -> tuple[Path | None, str]:
    """Ask the existing executor thread to actually use the feature and record the PR video."""
    if dispatch_fn is None and _find_tool("ffmpeg") is None:
        return None, "PR video skipped: ffmpeg is not installed on PATH."
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.unlink(missing_ok=True)
    prompt = _build_pr_video_thread_prompt(
        run=run,
        stage=stage,
        heading=heading,
        worktree_path=worktree_path,
        repo_path=repo_path,
        out_path=out_path,
    )
    dispatcher = dispatch_fn or _default_t3_dispatch
    title = f"[pr-video:{stage}] {(run.title or run.id)[:36]}"
    try:
        result = dispatcher(
            repo_path=worktree_path,
            title=title,
            prompt_text=prompt,
            existing_thread_id=exec_thread_id,
            provider=provider,
            model=model,
            timeout=30,
            which_fn=shutil.which,
            run_fn=subprocess.run,
        )
    except Exception as exc:  # noqa: BLE001
        return None, f"PR video request to exec thread failed: {exc}"

    thread_id = str(getattr(result, "thread_id", "") or exec_thread_id)
    effective_timeout = max(1, int(demo_cfg.timeout_seconds))
    deadline = time.monotonic() + effective_timeout
    last_thread_check = 0.0
    last_seen_size = -1
    stable_ticks = 0
    saw_live_thread = False
    while time.monotonic() < deadline:
        now = time.monotonic()
        if dispatch_fn is None and thread_id and (now - last_thread_check) >= 3.0:
            last_thread_check = now
            snap = None
            with suppress(Exception):
                from machina.t3_runtime import show_t3_thread_snapshot

                snap = show_t3_thread_snapshot(thread_id)
            if snap is not None:
                saw_live_thread = True
                if snap.is_terminal:
                    if out_path.exists() and out_path.stat().st_size > 0:
                        return out_path, ""
                    return (
                        None,
                        f"Exec agent (thread {thread_id}) finished without producing {out_path.name}.",
                    )
        if out_path.exists():
            try:
                cur_size = out_path.stat().st_size
            except OSError:
                cur_size = 0
            if cur_size > 0:
                if dispatch_fn is not None:
                    return out_path, ""
                # Only fall back to file-size stability when no live T3 thread snapshot
                # is available (e.g. mocked unit tests); for real T3 threads, wait for
                # `snap.is_terminal` so Exec finishes visual inspection & any self-fix.
                if not saw_live_thread:
                    if cur_size == last_seen_size:
                        stable_ticks += 1
                    else:
                        last_seen_size = cur_size
                        stable_ticks = 0
                    if stable_ticks >= 4:
                        return out_path, ""
        time.sleep(0.5)
    if out_path.exists() and out_path.stat().st_size > 0:
        return out_path, ""
    detail = f" (thread {thread_id})" if thread_id else ""
    return (
        None,
        (
            f"Exec agent{detail} did not produce the PR video {out_path.name} within "
            f"{effective_timeout}s."
        ),
    )


def _looks_like_video_file(video_path: Path) -> bool:
    try:
        with video_path.open("rb") as fh:
            head = fh.read(16)
    except OSError:
        return False
    if len(head) < 8:
        return False
    return (
        b"ftyp" in head
        or head.startswith(b"\x1a\x45\xdf\xa3")  # WebM/Matroska
        or (head[:4] == b"RIFF" and head[8:12] == b"AVI ")
    )


def _frame_has_content(frame: bytes, width: int, height: int) -> bool:
    """Return True when a low-res RGB frame has more than a blank/flat background."""
    total = width * height
    if total <= 0 or len(frame) < total * 3:
        return False
    # Estimate the dominant background from the frame's average colour.
    red = green = blue = 0
    for idx in range(0, total * 3, 3):
        red += frame[idx]
        green += frame[idx + 1]
        blue += frame[idx + 2]
    avg_r = red / total
    avg_g = green / total
    avg_b = blue / total
    changed = 0
    for idx in range(0, total * 3, 3):
        diff = (
            abs(frame[idx] - avg_r)
            + abs(frame[idx + 1] - avg_g)
            + abs(frame[idx + 2] - avg_b)
        )
        if diff > 55:
            changed += 1
    # A blank terminal/demo intro is flat background; real UI/text has many contrasting pixels.
    return changed >= max(12, int(total * 0.004))


def _find_first_content_time(video_path: Path, ffmpeg: str) -> float:
    """Scan low-res frames from ffmpeg and return when visible content first appears."""
    scan_fps = 10
    width, height = 96, 54
    frame_bytes = width * height * 3
    proc = subprocess.Popen(
        [
            ffmpeg,
            "-v",
            "error",
            "-i",
            str(video_path),
            "-vf",
            f"fps={scan_fps},scale={width}:{height}",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert proc.stdout is not None
        index = 0
        while True:
            frame = proc.stdout.read(frame_bytes)
            if len(frame) < frame_bytes:
                break
            if _frame_has_content(frame, width, height):
                return index / scan_fps
            index += 1
    finally:
        if proc.poll() is None:
            proc.terminate()
        with suppress(Exception):
            proc.wait(timeout=5)
        if proc.stdout is not None:
            proc.stdout.close()
    return 0.0


def _trim_leading_blank(video_path: Path) -> Path:
    """Trim leading blank/uniform frames so PR demo videos start on visible content."""
    if video_path.suffix.lower() not in {".mp4", ".webm", ".mov", ".m4v", ".mkv"}:
        return video_path
    ffmpeg = _find_tool("ffmpeg")
    if not ffmpeg or not video_path.exists() or not _looks_like_video_file(video_path):
        return video_path

    try:
        content_time = _find_first_content_time(video_path, ffmpeg)
    except (OSError, subprocess.SubprocessError):
        return video_path
    if content_time <= 0.15:
        return video_path

    suffix = video_path.suffix.lower()
    if suffix == ".webm":
        codec_args = ["-c:v", "libvpx-vp9", "-b:v", "0", "-crf", "34"]
    else:
        codec_args = [
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
        ]
    trimmed = video_path.with_name(f".{video_path.stem}.trimmed{video_path.suffix}")
    try:
        proc = subprocess.run(
            [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{max(0.0, content_time - 0.05):.3f}",
                "-i",
                str(video_path),
                "-an",
                *codec_args,
                str(trimmed),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )
        if proc.returncode == 0 and trimmed.exists() and trimmed.stat().st_size > 0:
            os.replace(trimmed, video_path)
        else:
            trimmed.unlink(missing_ok=True)
    except (OSError, subprocess.SubprocessError):
        trimmed.unlink(missing_ok=True)
    return video_path


def _parse_github_repo(repo_path: Path) -> str | None:
    """Return `owner/repo` from `origin` remote URL, or `None`."""
    proc = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=repo_path,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        return None
    url = proc.stdout.strip()
    match = re.search(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$", url)
    return match.group(1) if match else None


def upload_demo_asset(
    *,
    repo_path: Path,
    run: RunRecord,
    stage: str,
    video_path: Path,
    demo_cfg: DemoConfig,
) -> str | None:
    """Upload `video_path` using the configured strategy and return a GitHub-embeddable HTTPS URL."""
    if demo_cfg.upload_strategy == "none":
        return None

    gh_repo = _parse_github_repo(repo_path)
    if not gh_repo:
        return None

    slug = slugify_branch_name(run.title or run.integration_branch) or "demo"
    asset_name = f"{slug}-{stage}{video_path.suffix}"

    if demo_cfg.upload_strategy == "release":
        if not shutil.which("gh"):
            return None
        tag = demo_cfg.release_tag
        try:
            view_proc = subprocess.run(
                ["gh", "release", "view", tag],
                cwd=repo_path,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
            )
            if view_proc.returncode != 0:
                create_proc = subprocess.run(
                    [
                        "gh",
                        "release",
                        "create",
                        tag,
                        "--prerelease",
                        "--title",
                        "Machina PR Demo Videos",
                        "--notes",
                        "Automated demo video assets attached to Machina pull requests.",
                    ],
                    cwd=repo_path,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=30,
                    check=False,
                )
                if create_proc.returncode != 0:
                    return None

            with tempfile.TemporaryDirectory(prefix="machina-asset-") as tmp_dir:
                named_asset = Path(tmp_dir) / asset_name
                shutil.copy2(video_path, named_asset)
                up_proc = subprocess.run(
                    ["gh", "release", "upload", tag, str(named_asset), "--clobber"],
                    cwd=repo_path,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=90,
                    check=False,
                )
                if up_proc.returncode != 0:
                    return None
        except (OSError, subprocess.SubprocessError):
            return None
        return f"https://github.com/{gh_repo}/releases/download/{tag}/{asset_name}"

    if demo_cfg.upload_strategy == "media_branch":
        return _upload_to_media_branch(
            repo_path=repo_path,
            gh_repo=gh_repo,
            branch=demo_cfg.media_branch,
            asset_name=asset_name,
            video_path=video_path,
        )

    return None


def _upload_to_media_branch(
    *,
    repo_path: Path,
    gh_repo: str,
    branch: str,
    asset_name: str,
    video_path: Path,
) -> str | None:
    wm = WorktreeManager(repo_path)
    wm._git(["fetch", "origin", branch], check=False)
    rel_dest = Path("demos") / asset_name
    with tempfile.TemporaryDirectory(prefix="machina-media-") as tmp_dir:
        wt_path = Path(tmp_dir) / "wt"
        if wm.remote_branch_exists(branch):
            wm._git(["worktree", "add", "-B", branch, str(wt_path), f"origin/{branch}"], check=False)
        elif wm.branch_exists(branch):
            wm._git(["worktree", "add", str(wt_path), branch], check=False)
        else:
            wm._git(["worktree", "add", "--orphan", "-b", branch, str(wt_path)], check=False)
        if not wt_path.exists():
            return None
        try:
            dest = wt_path / rel_dest
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(video_path, dest)
            wm._git(["add", str(rel_dest)], cwd=wt_path)
            wm._git(["commit", "-m", f"chore(demos): add {asset_name}"], cwd=wt_path, check=False)
            push = wm._git(["push", "-u", "origin", branch], cwd=wt_path, check=False)
            if push.returncode != 0:
                return None
            return f"https://github.com/{gh_repo}/raw/{branch}/demos/{asset_name}"
        finally:
            wm.remove_worktree(wt_path)


def record_run_demos(
    *,
    repo_path: Path,
    run: RunRecord,
    config: MachinaConfig,
    worktree_manager: WorktreeManager | None = None,
) -> list[DemoArtifact]:
    """Record profile-appropriate demo videos for a run and optionally upload them for PR embedding."""
    if not config.demo.enabled:
        return []

    repo_path = repo_path.resolve()
    wm = worktree_manager or WorktreeManager(repo_path)
    out_dir = demos_dir(repo_path, run.id)
    out_dir.mkdir(parents=True, exist_ok=True)

    metrics = run.baseline_metrics or {}
    provider = (config.defaults.t3_provider or "").strip() or str(
        metrics.get("provider") or ""
    ).strip()
    model = (config.defaults.t3_model or "").strip() or str(metrics.get("model") or "").strip()
    exec_thread_id = (
        str(metrics.get("exec_thread_id") or "").strip()
        or str(metrics.get("t3_thread_id") or "").strip()
    )

    artifacts: list[DemoArtifact] = []
    for stage, git_ref, heading in planned_demo_stages(run.profile, run):
        wt_path: Path | None = None
        if stage == "after" and wm.branch_exists(git_ref):
            # Check out the actual integration branch so Exec can commit any visual
            # bugfix discovered while recording/inspecting the demo video.
            from machina.config import worktrees_dir

            branch_wt = worktrees_dir(repo_path, run.id) / f"_demo_{stage}"
            branch_wt.parent.mkdir(parents=True, exist_ok=True)
            if branch_wt.exists():
                wm.remove_worktree(branch_wt)
            proc = wm._git(["worktree", "add", str(branch_wt), git_ref], check=False)
            if proc.returncode == 0 and branch_wt.exists():
                wt_path = branch_wt
        if wt_path is None:
            wt_path = wm.create_detached_worktree(run.id, f"_demo_{stage}", git_ref)
        try:
            recorder = resolve_recorder(
                wt_path,
                config.demo,
                repo_path,
                provider=provider,
                model=model,
                exec_thread_id=exec_thread_id,
            )
            if recorder is None:
                artifacts.append(
                    DemoArtifact(
                        stage=stage,
                        title=heading,
                        recorder="none",
                        notes=(
                            "No video recorder configured or installed. "
                            "Set `demo.command` in `.machina/config.yaml` (writing to `$MACHINA_DEMO_OUT`), "
                            "keep a selected T3 provider/model plus active exec thread for in-thread "
                            "recording, or install Playwright (web) / VHS (CLI/TUI)."
                        ),
                    )
                )
                continue

            out_path = out_dir / f"{stage}.mp4"
            recorded: Path | None = None
            err = ""
            try:
                if recorder == "exec_thread":
                    recorded, err = _record_via_exec_thread(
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
                    )
                elif recorder == "command":
                    recorded, err = _record_via_command(
                        worktree_path=wt_path,
                        out_path=out_path,
                        stage=stage,
                        run=run,
                        demo_cfg=config.demo,
                    )
                elif recorder == "vhs":
                    recorded, err = _record_via_vhs(
                        worktree_path=wt_path,
                        out_path=out_path,
                        demo_cfg=config.demo,
                        repo_path=repo_path,
                    )
                elif recorder == "playwright":
                    recorded, err = _record_via_playwright(
                        worktree_path=wt_path,
                        out_path=out_path,
                        demo_cfg=config.demo,
                    )
            except subprocess.TimeoutExpired:
                err = f"Demo recorder timed out after {config.demo.timeout_seconds}s."

            remote_url: str | None = None
            if recorded is not None and recorded.exists():
                recorded = _trim_leading_blank(recorded)
                remote_url = upload_demo_asset(
                    repo_path=repo_path,
                    run=run,
                    stage=stage,
                    video_path=recorded,
                    demo_cfg=config.demo,
                )

            artifacts.append(
                DemoArtifact(
                    stage=stage,
                    title=heading,
                    local_path=str(recorded) if recorded else None,
                    remote_url=remote_url,
                    recorder=recorder,
                    notes=err,
                )
            )
        finally:
            wm.remove_worktree(wt_path)

    return artifacts
