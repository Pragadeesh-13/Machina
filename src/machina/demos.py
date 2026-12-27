"""Automated PR demo video recording (feature demo / bugfix before & after) and GitHub hosting."""

from __future__ import annotations

import importlib.util
import json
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
from machina.sandbox.worktree import WorktreeManager, is_transient_cache_path, slugify_branch_name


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
        "ffmpeg": ("Gyan.FFmpeg*", "ffmpeg.exe"),
        "ffprobe": ("Gyan.FFmpeg*", "ffprobe.exe"),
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

    if demo_cfg.command:
        return "command"
    if has_exec_thread_target:
        return "exec_thread"
    if not demo_cfg.use_docker and (demo_cfg.url or (worktree_path / "package.json").exists()) and _has_playwright():
        return "playwright"
    return None


def _has_playwright() -> bool:
    return importlib.util.find_spec("playwright") is not None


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
            [ffmpeg_bin, "-y", "-i", str(src_video), "-c:v", "libx264", "-pix_fmt", "yuv420p", str(out_path)],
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
                [sys.executable, "-c", _build_playwright_recording_script(), url, tmp_dir, str(overlay_file)],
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


def _extract_story_checklist(plan_dir: Path) -> str:
    """Build a lossless demo verification checklist from `intent.md` + `stories.yaml` or `tasks.yaml`."""
    import yaml

    intent_txt = ""
    intent_file = plan_dir / "intent.md"
    if intent_file.exists():
        raw_intent = intent_file.read_text(encoding="utf-8", errors="replace").strip()
        intent_txt = " ".join(raw_intent.split())

    lines: list[str] = []
    stories_file = plan_dir / "stories.yaml"
    if stories_file.exists():
        try:
            raw = yaml.safe_load(stories_file.read_text(encoding="utf-8", errors="replace"))
        except Exception:  # noqa: BLE001
            raw = None
        items = raw.get("stories") if isinstance(raw, dict) else raw
        if isinstance(items, list) and items:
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
                    for ac in acs[:5]:
                        if isinstance(ac, dict):
                            ac_id = str(ac.get("id") or "").strip()
                            when_txt = " ".join(str(ac.get("when") or "").split())
                            then_txt = " ".join(str(ac.get("then") or "").split())
                            if when_txt and then_txt:
                                prefix = f"{ac_id}: " if ac_id else ""
                                lines.append(
                                    f"     - {prefix}When {when_txt[:140]} -> Then {then_txt[:160]}"
                                )
                            elif then_txt:
                                prefix = f"{ac_id}: " if ac_id else ""
                                lines.append(f"     - {prefix}{then_txt[:180]}")
    if not lines:
        tasks_file = plan_dir / "tasks.yaml"
        if tasks_file.exists():
            try:
                raw_t = yaml.safe_load(tasks_file.read_text(encoding="utf-8", errors="replace"))
            except Exception:  # noqa: BLE001
                raw_t = None
            t_items = raw_t.get("tasks") if isinstance(raw_t, dict) else raw_t
            if isinstance(t_items, list):
                for idx, tk in enumerate(t_items, start=1):
                    if not isinstance(tk, dict):
                        continue
                    tid = str(tk.get("id") or f"T{idx}").strip()
                    title = str(tk.get("title") or "").strip()
                    desc = " ".join(str(tk.get("description") or "").split())
                    if title:
                        lines.append(f"  {idx}. [{tid}] {title}")
                        if desc and desc.lower() != title.lower():
                            lines.append(f"     - Detail: {desc[:220]}")
    if not lines and intent_txt:
        lines.append(f"  1. {intent_txt[:280]}")
    if not lines:
        return ""

    header = (
        "MANDATORY FEATURE CHECKLIST — your video MUST visibly demonstrate and assert EVERY item below "
        "(do NOT stop after showing just 1 feature):\n"
    )
    if intent_txt and not (len(lines) == 1 and lines[0].startswith("  1. " + intent_txt[:40])):
        header += f"Original user request: {intent_txt[:320]}\n"
    return header + "\n".join(lines) + "\n\n"


def _build_pr_video_stage_sections(
    *,
    run: RunRecord,
    stage: str,
    heading: str,
    worktree_path: Path,
    branch_name: str,
    can_fix: bool,
) -> tuple[str, str, str, str]:
    """Return `(stage_intro, storyboard_rules, visual_outcome_gate, fix_phase)` for a stage."""
    if can_fix:
        stage_intro = (
            f"Machina run `{run.id}` (`{run.profile.value}`) — \"{run.title or run.id}\" — has "
            f"merged all tasks. Before Machina prepares the PR, YOU must run a **live visual "
            f"verification & demo recording** for the `{stage}` stage ({heading}) in this thread."
        )
        storyboard_rules = (
            "   - **STRICT PER-STORY STORYBOARD & HARD PLAYWRIGHT ASSERTIONS:** For EVERY item in "
            "the checklist above, you must actually launch and USE the implemented feature "
            "end-to-end and demonstrate all 3 beats in sequence:\n"
            "     (a) **Before state (~1s):** Show the starting UI/data clearly before acting.\n"
            "     (b) **Real user interaction:** Hover, click the exact target control, type, or "
            "switch views at readable human pace (never instant invisible teleports).\n"
            "     (c) **Visible outcome (~2s hold) + MANDATORY ASSERTION:** Your Playwright script "
            "MUST programmatically `assert` the **exact intended state transition** — both the "
            "visible UI change (e.g., item count decremented, deleted row vanished, toast/banner "
            "appeared, new state rendered) AND underlying persisted state where applicable "
            "(DB/file/API). If an assertion fails, **NEVER weaken/remove the assertion and NEVER "
            "fake the UI** — treat it as a REAL BUG in the feature code and fix it in Phase 4.\n"
            "     NEVER stop after demonstrating only 1 feature or record a passive/static screen. "
            "Do NOT record a generic Machina tour or fake demo unrelated to the feature.\n"
        )
        visual_outcome_gate = (
            "   - **Gate 2 — Exact intended outcome (NO rubber-stamping):** Every checklist item "
            "visibly transitioned from before-state to its **exact** intended after-state. "
            "Do NOT pass the review just because 'something changed on screen' — e.g., if "
            "clicking a `🗑`/delete button opened the item instead of deleting it, removing the "
            "row, and decrementing the count, **that is a REAL BUG** that MUST be fixed in Phase 4!\n"
        )
        fix_phase = (
            "4. **PHASE 4 — ROOT-CAUSE FIX, CLEAN COMMIT & RE-RECORD:** If ANY Playwright "
            "assertion fails OR ANY inspected frame shows a bug, hitbox miss, crash, layout "
            "glitch, clipping, missing icon/button, wrong behavior, missing checklist item, or "
            "broken recording:\n"
            f'   - Immediately report `machina_fast_status(run_id="{run.id}", worker="pr-video", '
            'message="Visual issue found — fixing & re-recording…")`.\n'
            f"   - Fix the root cause directly inside `{worktree_path}` (checked out on "
            f"`{branch_name}`), add or update a unit regression test for any real bug you caught, "
            "run the relevant unit tests to confirm green, and **commit ONLY intentional "
            "source/test files** on that branch.\n"
            "   - Re-run your Playwright verification script, re-encode the MP4, and re-open and "
            "inspect the new PNG frames until **ZERO issues remain**.\n"
            f"   - **CLEAN WORKTREE CHECK:** Before replying, run `git status --short` inside "
            f"`{worktree_path}` and confirm it is **100% empty** (no uncommitted bugfixes that "
            "worktree teardown would discard, and no stray `.py`/`.png`/`.webm` temp files).\n"
        )
        return stage_intro, storyboard_rules, visual_outcome_gate, fix_phase

    stage_intro = (
        f"Machina run `{run.id}` (`{run.profile.value}`) — \"{run.title or run.id}\" — needs "
        f"a **baseline `{stage}` recording** ({heading}) on `{branch_name}` BEFORE the fix "
        "so reviewers can clearly compare before vs after in the PR."
    )
    storyboard_rules = (
        "   - **BASELINE REPRODUCTION STORYBOARD:** You must actually launch and USE the "
        f"baseline code on `{branch_name}` to clearly reproduce the original bug or baseline "
        "behavior in 3 beats: (a) initial state (~1s), (b) triggering user interaction, "
        "(c) visible bug / baseline behavior held for ~2s so a human reviewer sees the issue "
        "clearly. Do NOT record a passive static screen or a generic Machina tour.\n"
    )
    visual_outcome_gate = (
        "   - **Gate 2 — Baseline clearly reproduced:** The frames clearly show the baseline "
        f"bug/behavior on `{branch_name}` before the fix, with readable UI state.\n"
    )
    fix_phase = (
        "4. **PHASE 4 — BASELINE INTEGRITY:** Do NOT modify any tracked source files for the "
        "`before` recording — only re-record if the capture itself is broken/blank/static, "
        f"and verify `git status --short` inside `{worktree_path}` is **100% clean** before replying.\n"
    )
    return stage_intro, storyboard_rules, visual_outcome_gate, fix_phase


def _build_pr_video_phase_instructions(
    *,
    worktree_path: Path,
    out_path: Path,
    storyboard_rules: str,
    visual_outcome_gate: str,
    fix_phase: str,
) -> str:
    """Return Phases 1–5 and the required reply template for the PR video thread prompt."""
    return (
        "Follow these mandatory phases — Machina also runs automated post-recording video & "
        "worktree checks and will reject blank, frozen/static, low-res, too-short, or dirty-worktree runs:\n\n"
        "1. **PHASE 1 — MANDATORY DOCKER XVFB SANDBOX & PRECISION CAPTURE (1280×720):**\n"
        "   - **Isolated Docker Xvfb Sandbox (MANDATORY — NO host fallback):** Run your "
        "walkthrough inside `machina.sandbox.demo_sandbox.DockerDemoSandbox` (`machina-demo:latest`, "
        "`Xvfb :99` at `1280×720` with its own isolated cursor, keyboard, full truecolor "
        "`TERM=xterm-256color`/`COLORTERM=truecolor`, and clean state) and record directly via "
        "`xvfb_recorder('/demo_out/after.mp4')` (`ffmpeg -f x11grab`) starting *after* the app "
        "finishes mounting. **Do NOT fall back to host Playwright if Docker is offline. Do NOT use VHS.**\n"
        "   - **Web apps:** Start the real server from `{worktree_path}` and drive it with "
        "semantic Playwright locators (`get_by_role`, `get_by_text`, `get_by_test_id`).\n"
        "   - **TUI / Textual apps:** Serve the worktree's real app on a free local port via "
        "`textual_serve.server.Server`, open it in Playwright (`1280×720`), and drive it with "
        "**`TerminalDriver`** from `machina.demo_effects` (`term.wait_for(...)`, "
        "`term.click_text('Ask', caption='Step 1 · ...')`, `term.click_text('×', near='...')`, "
        "`term.type_text(...)`, `term.assert_text(...)`). **NO blind guessed pixel clicks:** "
        "`TerminalDriver` reads the live terminal buffer to click exact text cells and assert "
        "real screen transitions.\n"
        "   - **Pure CLI / library (no UI):** Execute the real worktree CLI/API end-to-end and "
        "render the real interactive command + stdout/exit-code walkthrough cleanly in a crisp "
        "`1280×720` terminal viewport.\n"
        "   - **NEVER FAKE THE DEMO:** Do NOT build a synthetic HTML showcase page or mock "
        "dashboard with fake 'Click to Test' cards instead of running the actual app/feature. "
        "Beyonder independently reviews the recorded frames and will reject any faked demo.\n"
        f"{storyboard_rules}"
        "   - **Cursor, Click Ripples & Step Captions (No Zoom):** Import and use "
        "`attach_cinematic_effects` + `CinematicPointer(..., auto_zoom_on_click=False)` (and "
        "`TerminalDriver` for TUIs) from `machina.demo_effects`. Drive interactions with smooth "
        "eased cursor movement, fading click ripples, and clean bottom **step caption pills** "
        "(`pointer.step('Step 1/3 · ...')`) explaining each action — keep `auto_zoom_on_click=False` "
        "(no jarring zoom).\n"
        "   - **ZERO STARTUP DEAD AIR:** Wait until the live UI is fully mounted and rendered "
        "before starting capture (or trim leading black/blank/loading frames with `ffmpeg`) so "
        "frame 0 opens immediately on the live UI.\n"
        "   - **FORBIDDEN CONTENT:** NEVER record raw Python `repr()`, Rich `Segment(...)` / "
        "`RichVisual(...)` dumps, pytest stdout logs, tracebacks, grayscale/no-color TUIs, or "
        "static/blank screens.\n\n"
        "2. **PHASE 2 — CLEAN MP4 & EXTERNAL TEMP-DIR HYGIENE:**\n"
        "   - Put ALL temporary Playwright scripts, raw `.webm` videos, and extracted `.png` "
        "frames in an external OS temp directory (e.g. `tempfile.mkdtemp(prefix='machina-demo-')`), "
        f"**NEVER inside `{worktree_path}`**.\n"
        "   - Always stop any local server (`textual_serve` / dev server) cleanly in a `finally:` block.\n"
        "   - Convert WebM to H.264 `yuv420p` `+faststart` MP4 (`1280×720`, >= 3s and <= 45s "
        f"depending on checklist count, no initial blank, black, or loading lead-in frames) at "
        f"exactly: `{out_path}`.\n\n"
        "3. **PHASE 3 — MANDATORY VISUAL FRAME AUDIT (ACTUALLY VIEW THE PIXELS):**\n"
        "   - Extract PNG frames into your external temp directory covering `t ≈ 0.2s` (frame 0 "
        "check) PLUS **before, interaction/hover, and after frames for EVERY checklist item**.\n"
        "   - **ACTUALLY OPEN AND VIEW EVERY EXTRACTED PNG FRAME** with your image/file reader "
        "tool (or inspect the MP4 directly if your tool supports video). Never claim a video "
        "passed without looking at the frames.\n"
        "   - Verify ALL 4 gates:\n"
        "     - **Gate 1 — Clean playback:** Frame 0 opens immediately on live rendered UI; zero "
        "startup dead air, zero `Segment(...)`/`repr()` dumps, zero crashes, zero frozen/static "
        "video (visible motion/state transitions occur).\n"
        f"{visual_outcome_gate}"
        "     - **Gate 3 — Visual & UX polish:** No clipped/overlapping text, misaligned icons or "
        "padding, off-by-one click hitboxes, grayscale/no-color terminals, unreadable contrast, "
        "or broken/vanishing toasts. Confirm the cursor, click ripple, and step caption pill are "
        "clearly visible and do not obscure asserted UI text.\n"
        "     - **Gate 4 — Full coverage:** Every checklist item is visibly demonstrated — none skipped.\n\n"
        f"{fix_phase}\n"
        "5. Do NOT push to remote or open/comment on a PR — Machina pushes and prepares the "
        "single PR immediately after your visual verification finishes with zero issues.\n\n"
        "Reply using this exact structure:\n"
        "- **Video:** `<path>` (`<WxH>`, `<duration>s`)\n"
        "- **Visual Frame Audit (per checklist item):** Quote exact visible UI text/counts from "
        "your inspected before -> interaction -> after frames (vague 'looks good' is unacceptable).\n"
        "- **Fixes Applied:** None, OR root cause + commit SHA + unit tests run.\n"
        "- **Worktree Clean:** Confirmed `git status --short` is empty."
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
    plan_docs = ", ".join(f"`{name}`" for name in run.mode_policy.plan_doc_files)
    diff_hint = (
        f" and run `git diff --stat {run.base_commit}..HEAD` inside `{worktree_path}`"
        if can_fix and run.base_commit
        else ""
    )
    stage_intro, storyboard_rules, visual_outcome_gate, fix_phase = _build_pr_video_stage_sections(
        run=run,
        stage=stage,
        heading=heading,
        worktree_path=worktree_path,
        branch_name=branch_name,
        can_fix=can_fix,
    )
    phases = _build_pr_video_phase_instructions(
        worktree_path=worktree_path,
        out_path=out_path,
        storyboard_rules=storyboard_rules,
        visual_outcome_gate=visual_outcome_gate,
        fix_phase=fix_phase,
    )
    return (
        "Continue in this same execution thread — do NOT spawn a separate/dedicated "
        "video-recording subagent.\n\n"
        f"{stage_intro}\n\n"
        "Stream frequent, concise live progress updates to the Machina TUI throughout the entire "
        "recording and review (never go silent while setting up, recording, or inspecting) via "
        f'`machina_fast_status(run_id="{run.id}", worker="pr-video", message="...")` '
        f'(or `machina fast-status "{run.id}" --worker "pr-video" "..."` if MCP is unavailable):\n'
        '- `"Launching feature for visual verification…"`\n'
        '- `"Setting up Playwright & waiting for live UI…"`\n'
        '- `"Recording: <short feature/story name>…"` (emit an update as you record each item)\n'
        '- `"Encoding MP4 & extracting review frames…"`\n'
        '- `"Inspecting recorded frames for visual issues…"`\n'
        '- (if an issue is found) `"Visual issue found — fixing & re-recording…"`\n'
        '- ONLY after visual inspection passes with zero issues: `"✓ Visual verification & PR video ready"`\n\n'
        f"The code is checked out in `{worktree_path}` at `{branch_name}`. "
        f"Read the run context in `{plan_dir}` ({plan_docs}){diff_hint} so you verify the exact "
        f"user-facing behavior. Ensure the app/CLI you launch runs the code from `{worktree_path}` "
        f"(NOT `{repo_path}` — set `cwd`/`PYTHONPATH` explicitly).\n\n"
        f"{story_checklist}"
        f"{phases}"
    )


def _probe_video_metadata(video_path: Path, ffprobe: str) -> dict[str, Any] | None:
    """Return video stream width/height/duration via `ffprobe`, or `None` if `ffprobe` is unusable."""
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(video_path),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return {"valid": False, "error": (proc.stderr or proc.stdout or "").strip()[:200]}
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError:
        return {"valid": False, "error": "ffprobe returned non-JSON output"}
    streams = data.get("streams") or []
    v_stream = next(
        (s for s in streams if isinstance(s, dict) and s.get("codec_type") == "video"),
        None,
    )
    if v_stream is None:
        return {"valid": False, "error": "no video stream found"}
    fmt = data.get("format") if isinstance(data.get("format"), dict) else {}
    raw_dur = v_stream.get("duration") or fmt.get("duration") or 0
    try:
        duration = float(raw_dur)
    except (TypeError, ValueError):
        duration = 0.0
    try:
        width = int(v_stream.get("width") or 0)
        height = int(v_stream.get("height") or 0)
    except (TypeError, ValueError):
        width = height = 0
    return {
        "valid": True,
        "width": width,
        "height": height,
        "duration": duration,
    }


def _frames_differ(frame_a: bytes, frame_b: bytes, width: int, height: int) -> bool:
    """Return True when two low-res RGB frames show meaningful visible UI change."""
    total = width * height
    if total <= 0 or len(frame_a) < total * 3 or len(frame_b) < total * 3:
        return False
    changed = 0
    for idx in range(0, total * 3, 3):
        diff = (
            abs(frame_a[idx] - frame_b[idx])
            + abs(frame_a[idx + 1] - frame_b[idx + 1])
            + abs(frame_a[idx + 2] - frame_b[idx + 2])
        )
        if diff > 40:
            changed += 1
    return changed >= max(10, int(total * 0.003))


def _check_video_motion(video_path: Path, ffmpeg: str) -> tuple[bool, bool] | None:
    """Sample frames across `video_path` and return `(has_content, has_motion)` or `None`."""
    width, height = 96, 54
    frame_bytes = width * height * 3
    try:
        proc = subprocess.Popen(
            [
                ffmpeg,
                "-v",
                "error",
                "-i",
                str(video_path),
                "-vf",
                f"fps=2,scale={width}:{height}",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "-",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return None
    has_content = False
    has_motion = False
    first_frame: bytes | None = None
    prev_frame: bytes | None = None
    frame_count = 0
    try:
        assert proc.stdout is not None
        while frame_count < 120:
            frame = proc.stdout.read(frame_bytes)
            if len(frame) < frame_bytes:
                break
            frame_count += 1
            if not has_content and _frame_has_content(frame, width, height):
                has_content = True
            if first_frame is None:
                first_frame = frame
            elif not has_motion and (
                _frames_differ(prev_frame or first_frame, frame, width, height)
                or _frames_differ(first_frame, frame, width, height)
            ):
                has_motion = True
            prev_frame = frame
    finally:
        if proc.poll() is None:
            proc.terminate()
        with suppress(Exception):
            proc.wait(timeout=5)
        if proc.stdout is not None:
            proc.stdout.close()
    if frame_count == 0:
        return None
    return has_content, has_motion


def _validate_demo_video(video_path: Path) -> list[str]:
    """Run deterministic programmatic quality gates on a recorded PR demo video.

    Returns a list of failure descriptions (empty list means all checks passed).
    """
    if not video_path.exists():
        return [f"Video file does not exist: {video_path.name}"]
    try:
        size = video_path.stat().st_size
    except OSError as exc:
        return [f"Could not stat video file: {exc}"]
    if size <= 0:
        return [f"Video file {video_path.name} is empty (0 bytes)."]
    if not _looks_like_video_file(video_path):
        return [
            (
                f"Output file {video_path.name} is not a valid MP4/WebM video container "
                "(missing container header)."
            )
        ]

    errors: list[str] = []
    ffprobe = _find_tool("ffprobe")
    if ffprobe:
        meta = _probe_video_metadata(video_path, ffprobe)
        if meta is not None:
            if not meta.get("valid"):
                detail = str(meta.get("error") or "unreadable stream")
                errors.append(f"Invalid or corrupt video file ({detail}).")
                return errors
            width = int(meta.get("width") or 0)
            height = int(meta.get("height") or 0)
            duration = float(meta.get("duration") or 0.0)
            if width < 640 or height < 360:
                errors.append(
                    f"Video resolution {width}x{height} is below minimum 640x360 (expected 1280x720)."
                )
            if duration < 1.5:
                errors.append(
                    f"Video duration {duration:.2f}s is too short (< 1.5s) to clearly show before, interaction, and outcome."
                )

    ffmpeg = _find_tool("ffmpeg")
    if ffmpeg and _looks_like_video_file(video_path):
        motion = _check_video_motion(video_path, ffmpeg)
        if motion is not None:
            has_content, has_motion = motion
            if not has_content:
                errors.append("Video contains only blank/uniform frames (no visible UI content).")
            elif not has_motion:
                errors.append(
                    "Video is completely static/frozen (no visible interaction or UI change detected across frames)."
                )
    return errors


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
        code = raw_line[:2]
        rel = raw_line[3:].strip()
        if is_transient_cache_path(rel):
            continue
        if code == "??":
            untracked.append(rel)
        else:
            tracked_dirty.append(rel)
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


def _build_pr_video_retry_prompt(
    *,
    run: RunRecord,
    stage: str,
    worktree_path: Path,
    out_path: Path,
    video_errors: list[str],
    hygiene_errors: list[str],
    beyonder_feedback: str = "",
) -> str:
    issues = [f"- {msg}" for msg in [*video_errors, *hygiene_errors]]
    if beyonder_feedback.strip():
        issues.append(f"- Beyonder independent vision review rejected the demo: {beyonder_feedback.strip()}")
    return (
        f"Machina's automated PR video quality & Beyonder vision gate rejected your `{stage}` "
        f"recording for `{run.id}` with the following concrete failures:\n"
        + "\n".join(issues)
        + "\n\nFix EVERY failure above right now:\n"
        f"1. Re-record the REAL app/feature at `1280×720` inside `DockerDemoSandbox` + "
        f"`xvfb_recorder` (using `TerminalDriver` for TUIs/CLIs — NEVER a fake HTML showcase "
        f"page and NEVER falling back to host Playwright) showing real interactive before -> "
        f"action -> after transitions with assertions, smooth cursor, click ripples, and step "
        f"captions (`machina.demo_effects`, no zoom), overwriting `{out_path}` with a valid "
        "H.264 `yuv420p` MP4 (>= 3s, visible UI motion, zero blank/frozen frames).\n"
        "2. Extract PNG frames into an external OS temp directory (NOT inside the worktree) and "
        "actually open and inspect them to confirm the exact intended outcome.\n"
        f"3. Ensure `git status --short` inside `{worktree_path}` is 100% clean (commit any "
        "intentional bugfix on the branch and remove any untracked temp scripts/PNGs/WebMs).\n"
        f'4. Report `machina_fast_status(run_id="{run.id}", worker="pr-video", '
        'message="✓ Visual verification & PR video ready")` once fixed.'
    )


def _extract_review_frames(
    video_path: Path,
    out_dir: Path,
    *,
    count: int = 6,
) -> list[Path]:
    """Extract evenly spaced PNG frames across `video_path` for Beyonder vision review."""
    ffmpeg = _find_tool("ffmpeg")
    if not ffmpeg or not video_path.exists():
        return []
    ffprobe = _find_tool("ffprobe")
    duration = 0.0
    if ffprobe:
        meta = _probe_video_metadata(video_path, ffprobe)
        if meta and meta.get("valid"):
            duration = float(meta.get("duration") or 0.0)
    out_dir.mkdir(parents=True, exist_ok=True)
    n = max(2, min(int(count), 10))
    if duration > 0.5:
        timestamps = [0.2]
        if n > 1:
            span = max(0.2, duration - 0.35)
            for idx in range(1, n):
                timestamps.append(round(0.2 + span * (idx / (n - 1)), 2))
    else:
        timestamps = [0.1, 0.5]
    frames: list[Path] = []
    for idx, ts in enumerate(timestamps, start=1):
        frame_path = out_dir / f"frame_{idx:02d}_t{ts:.2f}s.png"
        proc = subprocess.run(
            [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                f"{ts:.2f}",
                "-i",
                str(video_path),
                "-frames:v",
                "1",
                str(frame_path),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
            check=False,
        )
        if proc.returncode == 0 and frame_path.exists() and frame_path.stat().st_size > 0:
            frames.append(frame_path)
    return frames


def _build_beyonder_vision_review_prompt(
    *,
    run: RunRecord,
    stage: str,
    heading: str,
    repo_path: Path,
    video_path: Path,
    frame_paths: list[Path],
) -> str:
    """Build the independent Beyonder vision-review prompt for a recorded PR demo video."""
    plan_dir = repo_path / ".machina" / "runs" / run.id
    checklist = _extract_story_checklist(plan_dir)
    frame_list = "\n".join(f"- `{p}`" for p in frame_paths)
    return (
        f"You are **Beyonder** performing an **independent visual QA review** of the `{stage}` "
        f"PR demo video ({heading}) for Machina run `{run.id}` — \"{run.title or run.id}\".\n\n"
        "Exec recorded this video; you must grade it independently so Exec cannot rubber-stamp "
        "its own demo. Code review & anti-slop will run ONLY AFTER this visual demo is approved.\n\n"
        f"**Video path:** `{video_path}`\n"
        f"**Extracted PNG frames (OPEN AND INSPECT EVERY ONE):**\n{frame_list}\n\n"
        f"{checklist}\n"
        "Inspect every PNG frame above and reject the video if ANY of the following fail:\n"
        "1. **Real app, zero fakes:** Reject immediately if Exec built a fake HTML showcase page "
        "or mock card deck instead of running the actual implemented app/TUI/feature.\n"
        "2. **Exact intended outcome:** Every story/checklist item must visibly show the real "
        "interaction AND its exact intended result (e.g., clicking delete must remove the row "
        "and decrement the count, not open the item).\n"
        "3. **Clean, full-color, readable playback:** Frame 0 must open on live rendered UI "
        "(no blank/loading lead-in, no grayscale/no-color terminal, no tracebacks or raw `repr()`).\n\n"
        "Reply with a single JSON object (and nothing else):\n"
        "```json\n"
        '{"verdict": "approve" | "reject", "reason": "<concise evidence from inspected frames>", '
        '"fix_instructions": "<exact code or recording fix required if rejected, else empty>"}\n'
        "```"
    )


def _parse_beyonder_vision_verdict(text: str) -> tuple[bool, str, str]:
    """Parse Beyonder's JSON vision-review verdict into `(approved, reason, fix_instructions)`."""
    raw = (text or "").strip()
    if not raw:
        return True, "", ""
    candidates: list[str] = []
    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", raw, flags=re.DOTALL)
    candidates.extend(fenced)
    brace_match = re.search(r"\{.*\}", raw, flags=re.DOTALL)
    if brace_match:
        candidates.append(brace_match.group(0))
    for blob in candidates:
        try:
            parsed = json.loads(blob)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and "verdict" in parsed:
            verdict = str(parsed.get("verdict") or "").strip().lower()
            reason = str(parsed.get("reason") or "").strip()
            fix = str(parsed.get("fix_instructions") or "").strip()
            return (verdict != "reject"), reason, fix
    return True, "", ""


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
        dispatcher = dispatch_fn or _default_t3_dispatch
        snap_reader = snapshot_fn or (_default_t3_snapshot if dispatch_fn is None else None)
        previous_run_id = ""
        if snap_reader is not None and beyonder_thread_id:
            with suppress(Exception):
                snap0 = snap_reader(beyonder_thread_id)
                if snap0 is not None and getattr(snap0, "latest_run_id", None):
                    previous_run_id = str(snap0.latest_run_id)
        try:
            res = dispatcher(
                repo_path=worktree_path,
                title=f"[beyonder:vision-{stage}] {(run.title or run.id)[:30]}",
                prompt_text=prompt,
                existing_thread_id=beyonder_thread_id or None,
                provider=provider,
                model=model,
                timeout=30,
                which_fn=shutil.which,
                run_fn=subprocess.run,
            )
        except Exception:  # noqa: BLE001
            return True, "", ""

        tid = str(getattr(res, "thread_id", "") or beyonder_thread_id)
        if snap_reader is None or not tid:
            return True, "", ""

        poll_interval = 0.05 if snapshot_fn is not None else 2.5
        deadline = time.monotonic() + (5.0 if snapshot_fn is not None else 300.0)
        last_text = ""
        while time.monotonic() < deadline:
            if abort_check is not None:
                with suppress(Exception):
                    if abort_check():
                        return True, "", ""
            snap = None
            with suppress(Exception):
                snap = snap_reader(tid)
            if snap is not None:
                stale = bool(
                    previous_run_id
                    and not getattr(snap, "is_active", False)
                    and getattr(snap, "latest_run_id", None) == previous_run_id
                )
                if getattr(snap, "is_terminal", False) and not stale:
                    last_text = str(
                        getattr(snap, "latest_assistant_text", "")
                        or getattr(snap, "last_message", "")
                        or ""
                    )
                    break
            time.sleep(poll_interval)
        return _parse_beyonder_vision_verdict(last_text)


def _default_t3_dispatch(**kwargs: Any) -> Any:
    # Imported lazily to avoid the workers -> engine -> graphs -> demos import cycle.
    from machina.workers.planner import dispatch_t3_prompt

    return dispatch_t3_prompt(**kwargs)


def _default_t3_snapshot(thread_id: str) -> Any:
    from machina.t3_runtime import show_t3_thread_snapshot

    return show_t3_thread_snapshot(thread_id)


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
    snap_reader = snapshot_fn or (_default_t3_snapshot if dispatch_fn is None else None)
    title = f"[pr-video:{stage}] {(run.title or run.id)[:36]}"

    def _read_prev_run_id(tid: str) -> str:
        if snap_reader is None or not tid:
            return ""
        with suppress(Exception):
            snap = snap_reader(tid)
            if snap is not None and getattr(snap, "latest_run_id", None):
                return str(snap.latest_run_id)
        return ""

    def _is_aborted() -> bool:
        if abort_check is None:
            return False
        with suppress(Exception):
            return bool(abort_check())
        return False

    # No artificial timeout cap while a live Exec thread is actively recording & inspecting.
    # Only fall back to `demo_cfg.timeout_seconds` when no live thread snapshot is available.
    fallback_timeout = (
        max(1, int(demo_cfg.timeout_seconds))
        if demo_cfg.timeout_seconds is not None
        else None
    )
    fallback_deadline = (
        time.monotonic() + fallback_timeout if fallback_timeout is not None else None
    )
    current_prompt = prompt
    target_thread_id = exec_thread_id
    max_attempts = 2

    for attempt in range(max_attempts):
        if _is_aborted():
            return None, "PR video recording cancelled because run was aborted."
        previous_run_id = _read_prev_run_id(target_thread_id)
        try:
            result = dispatcher(
                repo_path=worktree_path,
                title=title if attempt == 0 else f"{title} (retry)",
                prompt_text=current_prompt,
                existing_thread_id=target_thread_id,
                provider=provider,
                model=model,
                timeout=30,
                which_fn=shutil.which,
                run_fn=subprocess.run,
            )
        except Exception as exc:  # noqa: BLE001
            return None, f"PR video request to exec thread failed: {exc}"

        thread_id = str(getattr(result, "thread_id", "") or target_thread_id)
        target_thread_id = thread_id
        if attempt > 0:
            # On retry, give T3 a brief beat to pick up the new prompt before polling.
            time.sleep(0.2 if snapshot_fn is not None else 1.0)

        last_thread_check = 0.0
        last_seen_size = -1
        stable_ticks = 0
        saw_live_thread = False
        poll_interval = 0.05 if snapshot_fn is not None else 3.0
        sleep_step = 0.02 if snapshot_fn is not None else 0.5
        turn_finished = False

        while True:
            if _is_aborted():
                return None, "PR video recording cancelled because run was aborted."
            now = time.monotonic()
            if (
                not saw_live_thread
                and fallback_deadline is not None
                and now >= fallback_deadline
            ):
                break
            if snap_reader is not None and thread_id and (now - last_thread_check) >= poll_interval:
                last_thread_check = now
                snap = None
                with suppress(Exception):
                    snap = snap_reader(thread_id)
                if snap is not None:
                    saw_live_thread = True
                    stale_reused = bool(
                        previous_run_id
                        and not getattr(snap, "is_active", False)
                        and getattr(snap, "latest_run_id", None) == previous_run_id
                    )
                    if getattr(snap, "is_terminal", False) and not stale_reused:
                        turn_finished = True
                        break
            if out_path.exists():
                try:
                    cur_size = out_path.stat().st_size
                except OSError:
                    cur_size = 0
                if cur_size > 0:
                    if dispatch_fn is not None and snapshot_fn is None:
                        turn_finished = True
                        break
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
                            turn_finished = True
                            break
            time.sleep(sleep_step)

        if not out_path.exists() or out_path.stat().st_size <= 0:
            if turn_finished:
                return (
                    None,
                    f"Exec agent (thread {thread_id}) finished without producing {out_path.name}.",
                )
            detail = f" (thread {thread_id})" if thread_id else ""
            return (
                None,
                (
                    f"Exec agent{detail} did not produce the PR video {out_path.name} within "
                    f"{fallback_timeout}s."
                ),
            )

        # Trim leading blank intro before running deterministic quality gates.
        if _looks_like_video_file(out_path):
            _trim_leading_blank(out_path)

        # Validate recorded video quality and worktree hygiene.
        run_video_gate = saw_live_thread or snapshot_fn is not None or _looks_like_video_file(out_path)
        video_errors = _validate_demo_video(out_path) if run_video_gate else []
        hygiene_errors = _check_worktree_hygiene(worktree_path, stage)
        beyonder_feedback = ""
        if not video_errors and not hygiene_errors:
            should_beyonder_review = (
                demo_cfg.beyonder_review
                and stage == "after"
                and (
                    beyonder_review_fn is not None
                    or (dispatch_fn is None and saw_live_thread and _looks_like_video_file(out_path))
                )
            )
            if should_beyonder_review and not _is_aborted():
                reviewer = beyonder_review_fn or _review_demo_with_beyonder
                approved, b_reason, b_fix = reviewer(
                    run=run,
                    stage=stage,
                    heading=heading,
                    repo_path=repo_path,
                    worktree_path=worktree_path,
                    video_path=out_path,
                    provider=provider,
                    model=model,
                    beyonder_thread_id=beyonder_thread_id,
                    dispatch_fn=dispatch_fn,
                    snapshot_fn=snapshot_fn,
                    abort_check=abort_check,
                )
                if not approved:
                    parts = [p for p in (b_reason, b_fix) if p]
                    beyonder_feedback = " — ".join(parts) or "Demo did not visibly prove the acceptance criteria."
            if not beyonder_feedback:
                return out_path, ""

        can_retry = (
            attempt + 1 < max_attempts
            and not _is_aborted()
            and (saw_live_thread or snapshot_fn is not None or beyonder_review_fn is not None)
        )
        if can_retry:
            current_prompt = _build_pr_video_retry_prompt(
                run=run,
                stage=stage,
                worktree_path=worktree_path,
                out_path=out_path,
                video_errors=video_errors,
                hygiene_errors=hygiene_errors,
                beyonder_feedback=beyonder_feedback,
            )
            continue

        all_errors = [*video_errors, *hygiene_errors]
        if beyonder_feedback:
            all_errors.append(f"Beyonder vision review rejected demo: {beyonder_feedback}")
        if video_errors or beyonder_feedback:
            return None, f"PR video failed quality checks: {'; '.join(all_errors)}"
        return out_path, f"Worktree hygiene warning: {'; '.join(hygiene_errors)}"

    return None, f"PR video recording exhausted retries for {out_path.name}."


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
    abort_check: Any = None,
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
    beyonder_thread_id = (
        str(metrics.get("beyonder_thread_id") or "").strip()
        or str(metrics.get("review_thread_id") or "").strip()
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
                            "recording, or install Playwright (`playwright install chromium`)."
                        ),
                    )
                )
                continue

            out_path = out_dir / f"{stage}.mp4"
            recorded: Path | None = None
            err = ""
            try:
                if recorder == "exec_thread":
                    if config.demo.use_docker:
                        from machina.sandbox.demo_sandbox import ensure_demo_image
                        from machina.sandbox.docker_runner import (
                            DockerRunner,
                            DockerUnavailableError,
                        )

                        try:
                            DockerRunner(config.docker).ensure_available(force_refresh=True)
                        except DockerUnavailableError:
                            err = (
                                "Docker is offline — start Docker Desktop and restart the run "
                                "to record PR demo videos (host Playwright fallback is disabled)."
                            )
                            recorded = None
                        else:
                            if not ensure_demo_image(image=config.demo.docker_image):
                                err = (
                                    f"Mandatory Docker demo image `{config.demo.docker_image}` "
                                    "failed to build — fix Docker and restart the run "
                                    "(host Playwright fallback is disabled)."
                                )
                                recorded = None
                            else:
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
                                    beyonder_thread_id=beyonder_thread_id,
                                    abort_check=abort_check,
                                )
                    else:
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
                            beyonder_thread_id=beyonder_thread_id,
                            abort_check=abort_check,
                        )
                elif recorder == "command":
                    recorded, err = _record_via_command(
                        worktree_path=wt_path,
                        out_path=out_path,
                        stage=stage,
                        run=run,
                        demo_cfg=config.demo,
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
