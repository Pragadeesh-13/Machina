"""Deduplicated PR demo video & Beyonder vision-review prompt builders."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml

from machina.models import RunRecord

_DOCKER_XVFB_CAPTURE_RULE = (
    "Run inside `machina.sandbox.demo_sandbox.DockerDemoSandbox` (`machina-demo:latest`, "
    "`Xvfb :99` at `1280×720` with isolated cursor, keyboard, `TERM=xterm-256color`/`COLORTERM=truecolor`, "
    "and clean state) and record via `xvfb_recorder('/demo_out/after.mp4')` (`ffmpeg -f x11grab`) "
    "starting *after* the app finishes mounting. **Do NOT fall back to host Playwright if Docker "
    "is offline. Do NOT use VHS.**"
)

_CINEMATIC_EFFECTS_RULE = (
    "Import and use `attach_cinematic_effects` + `CinematicPointer(..., auto_zoom_on_click=False)` "
    "(and `TerminalDriver` for TUIs/CLIs) from `machina.demo_effects` for smooth eased cursor "
    "movement, fading click ripples, and clean bottom **step caption pills** "
    "(`pointer.step('Step 1/3 · ...')`) — keep `auto_zoom_on_click=False` (no jarring zoom)."
)

_ZERO_FAKES_RULE = (
    "**NEVER FAKE THE DEMO:** Do NOT build a synthetic HTML showcase page or mock dashboard with "
    "fake 'Click to Test' cards instead of running the actual implemented app/TUI/feature."
)

_EXACT_OUTCOME_EXAMPLE = (
    "e.g., clicking a delete/trash button must remove the row and decrement the count, not open the item"
)

_CLEAN_PLAYBACK_RULE = (
    "Frame 0 opens immediately on live rendered UI; zero startup dead air, zero blank/loading "
    "lead-in, zero `Segment(...)`/`repr()` dumps, zero tracebacks, zero grayscale/no-color "
    "terminals, zero crashes, and zero frozen/static video."
)


def _fast_status_cmd(run_id: str, message: str) -> str:
    return f'`machina_fast_status(run_id="{run_id}", worker="pr-video", message="{message}")`'


def _load_yaml_safe(path: Path) -> Any:
    if not path.exists():
        return None
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:  # noqa: BLE001
        return None


def _format_ac_lines(acs: Any) -> list[str]:
    if not isinstance(acs, list):
        return []
    out: list[str] = []
    for ac in acs[:5]:
        if not isinstance(ac, dict):
            continue
        ac_id = str(ac.get("id") or "").strip()
        when_txt = " ".join(str(ac.get("when") or "").split())
        then_txt = " ".join(str(ac.get("then") or "").split())
        prefix = f"{ac_id}: " if ac_id else ""
        if when_txt and then_txt:
            out.append(f"     - {prefix}When {when_txt[:140]} -> Then {then_txt[:160]}")
        elif then_txt:
            out.append(f"     - {prefix}{then_txt[:180]}")
    return out


def _format_stories_checklist_lines(stories_file: Path) -> list[str]:
    raw = _load_yaml_safe(stories_file)
    items = raw.get("stories") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    lines: list[str] = []
    for idx, st in enumerate(items, start=1):
        if not isinstance(st, dict):
            continue
        sid = str(st.get("id") or f"US-{idx}").strip()
        title = str(st.get("title") or st.get("story_text") or "").strip()
        if not title:
            continue
        lines.append(f"  {idx}. [{sid}] {title}")
        lines.extend(_format_ac_lines(st.get("acceptance_criteria")))
    return lines


def _format_tasks_checklist_lines(tasks_file: Path) -> list[str]:
    raw = _load_yaml_safe(tasks_file)
    items = raw.get("tasks") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return []
    lines: list[str] = []
    for idx, tk in enumerate(items, start=1):
        if not isinstance(tk, dict):
            continue
        tid = str(tk.get("id") or f"T{idx}").strip()
        title = str(tk.get("title") or "").strip()
        if not title:
            continue
        desc = " ".join(str(tk.get("description") or "").split())
        lines.append(f"  {idx}. [{tid}] {title}")
        if desc and desc.lower() != title.lower():
            lines.append(f"     - Detail: {desc[:220]}")
    return lines


def extract_story_checklist(plan_dir: Path) -> str:
    """Build a lossless demo verification checklist from `intent.md` + `stories.yaml` or `tasks.yaml`."""
    intent_txt = ""
    intent_file = plan_dir / "intent.md"
    if intent_file.exists():
        raw_intent = intent_file.read_text(encoding="utf-8", errors="replace").strip()
        intent_txt = " ".join(raw_intent.split())

    lines = _format_stories_checklist_lines(plan_dir / "stories.yaml")
    if not lines:
        lines = _format_tasks_checklist_lines(plan_dir / "tasks.yaml")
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


def _build_after_stage_sections(
    *,
    run: RunRecord,
    stage: str,
    heading: str,
    worktree_path: Path,
    branch_name: str,
) -> tuple[str, str, str, str]:
    run_label = run.title or run.id
    stage_intro = (
        f"Machina run `{run.id}` (`{run.profile.value}`) — \"{run_label}\" — has merged all "
        f"tasks. Before Machina prepares the PR, YOU must run a **live visual verification & "
        f"demo recording** for the `{stage}` stage ({heading}) in this thread."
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
        "visible UI change and underlying persisted state where applicable (DB/file/API). If "
        "an assertion fails, **NEVER weaken/remove the assertion and NEVER fake the UI** — "
        "treat it as a REAL BUG in the feature code and fix it in Phase 4.\n"
        "     NEVER stop after demonstrating only 1 feature or record a passive/static screen. "
        "Do NOT record a generic Machina tour or fake demo unrelated to the feature.\n"
    )
    visual_outcome_gate = (
        "   - **Gate 2 — Exact intended outcome (NO rubber-stamping):** Every checklist item "
        "visibly transitioned from before-state to its **exact** intended after-state "
        f"({_EXACT_OUTCOME_EXAMPLE}). Do NOT pass the review just because 'something changed "
        "on screen' — any wrong behavior is a REAL BUG to fix in Phase 4.\n"
    )
    fix_status = _fast_status_cmd(run.id, "Visual issue found — fixing & re-recording…")
    fix_phase = (
        "4. **PHASE 4 — ROOT-CAUSE FIX, CLEAN COMMIT & RE-RECORD:** If ANY Playwright "
        "assertion fails OR ANY inspected frame shows a bug, hitbox miss, crash, layout "
        "glitch, clipping, missing icon/button, wrong behavior, missing checklist item, or "
        "broken recording:\n"
        f"   - Immediately report {fix_status}.\n"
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


def _build_before_stage_sections(
    *,
    run: RunRecord,
    stage: str,
    heading: str,
    worktree_path: Path,
    branch_name: str,
) -> tuple[str, str, str, str]:
    run_label = run.title or run.id
    stage_intro = (
        f"Machina run `{run.id}` (`{run.profile.value}`) — \"{run_label}\" — needs a **baseline "
        f"`{stage}` recording** ({heading}) on `{branch_name}` BEFORE the fix so reviewers can "
        "clearly compare before vs after in the PR."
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


def _build_capture_phase_block(worktree_path: Path, storyboard_rules: str) -> str:
    return (
        "Follow these mandatory phases — Machina also runs automated post-recording video & "
        "worktree checks and will reject blank, frozen/static, low-res, too-short, or dirty-worktree runs:\n\n"
        "1. **PHASE 1 — MANDATORY DOCKER XVFB SANDBOX & PRECISION CAPTURE (1280×720):**\n"
        f"   - **Isolated Docker Xvfb Sandbox (MANDATORY — NO host fallback):** {_DOCKER_XVFB_CAPTURE_RULE}\n"
        f"   - **Web apps:** Start the real server from `{worktree_path}` and drive it with "
        "semantic Playwright locators (`get_by_role`, `get_by_text`, `get_by_test_id`).\n"
        "   - **TUI / Textual apps:** Serve the worktree's real app on a free local port via "
        "`textual_serve.server.Server`, open it in Playwright (`1280×720`), and drive it with "
        "**`TerminalDriver`** from `machina.demo_effects` (`term.wait_for(...)`, "
        "`term.click_text(...)`, `term.type_text(...)`, `term.assert_text(...)`). **NO blind "
        "guessed pixel clicks.**\n"
        "   - **Pure CLI / library (no UI):** Execute the real worktree CLI/API end-to-end in a "
        "crisp `1280×720` terminal viewport.\n"
        f"   - {_ZERO_FAKES_RULE} Beyonder independently reviews the recorded frames and will "
        "reject any faked demo.\n"
        f"{storyboard_rules}"
        f"   - **Cursor, Click Ripples & Step Captions (No Zoom):** {_CINEMATIC_EFFECTS_RULE}\n"
        "   - **ZERO STARTUP DEAD AIR:** Wait until the live UI is fully mounted and rendered "
        "before starting capture (or trim leading black/blank/loading frames with `ffmpeg`) so "
        "frame 0 opens immediately on the live UI.\n"
        "   - **FORBIDDEN CONTENT:** NEVER record raw Python `repr()`, Rich `Segment(...)` / "
        "`RichVisual(...)` dumps, pytest stdout logs, tracebacks, grayscale/no-color TUIs, or "
        "static/blank screens.\n\n"
    )


def _build_audit_and_reply_block(
    *,
    worktree_path: Path,
    out_path: Path,
    visual_outcome_gate: str,
    fix_phase: str,
) -> str:
    return (
        "2. **PHASE 2 — CLEAN MP4 & EXTERNAL TEMP-DIR HYGIENE:**\n"
        "   - Put ALL temporary Playwright scripts, raw `.webm` videos, and extracted `.png` "
        "frames in an external OS temp directory (e.g. `tempfile.mkdtemp(prefix='machina-demo-')`), "
        f"**NEVER inside `{worktree_path}`**.\n"
        "   - Always stop any local server (`textual_serve` / dev server) cleanly in a `finally:` block.\n"
        "   - Convert WebM to H.264 `yuv420p` `+faststart` MP4 (`1280×720`, >= 3s and <= 45s "
        "depending on checklist count, no initial blank, black, or loading lead-in frames) at "
        f"exactly: `{out_path}`.\n\n"
        "3. **PHASE 3 — MANDATORY VISUAL FRAME AUDIT (ACTUALLY VIEW THE PIXELS):**\n"
        "   - Extract PNG frames into your external temp directory covering `t ≈ 0.2s` (frame 0 "
        "check) PLUS **before, interaction/hover, and after frames for EVERY checklist item**.\n"
        "   - **ACTUALLY OPEN AND VIEW EVERY EXTRACTED PNG FRAME** with your image/file reader "
        "tool (or inspect the MP4 directly if your tool supports video). Never claim a video "
        "passed without looking at the frames.\n"
        "   - Verify ALL 4 gates:\n"
        f"     - **Gate 1 — Clean playback:** {_CLEAN_PLAYBACK_RULE}\n"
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


def build_pr_video_thread_prompt(
    *,
    run: RunRecord,
    stage: str,
    heading: str,
    worktree_path: Path,
    repo_path: Path,
    out_path: Path,
) -> str:
    """Build the in-thread PR demo recording and visual verification prompt for Exec."""
    plan_dir = repo_path / ".machina" / "runs" / run.id
    branch_name = run.integration_branch if stage == "after" else run.base_commit
    can_fix = stage == "after"
    story_checklist = extract_story_checklist(plan_dir)
    plan_docs = ", ".join(f"`{name}`" for name in run.mode_policy.plan_doc_files)
    diff_hint = (
        f" and run `git diff --stat {run.base_commit}..HEAD` inside `{worktree_path}`"
        if can_fix and run.base_commit
        else ""
    )
    builder = _build_after_stage_sections if can_fix else _build_before_stage_sections
    stage_intro, storyboard_rules, visual_outcome_gate, fix_phase = builder(
        run=run,
        stage=stage,
        heading=heading,
        worktree_path=worktree_path,
        branch_name=branch_name,
    )
    phases = _build_capture_phase_block(worktree_path, storyboard_rules) + _build_audit_and_reply_block(
        worktree_path=worktree_path,
        out_path=out_path,
        visual_outcome_gate=visual_outcome_gate,
        fix_phase=fix_phase,
    )
    return (
        "Continue in this same execution thread — do NOT spawn a separate/dedicated "
        "video-recording subagent.\n\n"
        f"{stage_intro}\n\n"
        "Stream frequent, concise live progress updates to the Machina TUI throughout the entire "
        "recording and review (never go silent while setting up, recording, or inspecting) via "
        f'{_fast_status_cmd(run.id, "...")}:\n'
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


def build_pr_video_retry_prompt(
    *,
    run: RunRecord,
    stage: str,
    worktree_path: Path,
    out_path: Path,
    failure_reason: str,
    attempt: int,
) -> str:
    """Build the retry prompt sent to Exec when PR video quality, hygiene, or vision QA fails."""
    raw_reason = (failure_reason or "").strip() or "PR demo video failed automated quality checks."
    issue_lines = [
        line if line.lstrip().startswith("-") else f"- {line}"
        for line in raw_reason.splitlines()
        if line.strip()
    ]
    issues_block = "\n".join(issue_lines)
    ready_status = _fast_status_cmd(run.id, "✓ Visual verification & PR video ready")
    return (
        f"Machina's automated PR video quality & Beyonder vision gate rejected your `{stage}` "
        f"recording for `{run.id}` (attempt {attempt}) with the following concrete failures:\n"
        f"{issues_block}\n\n"
        "Fix EVERY failure above right now:\n"
        f"1. Re-record the REAL app/feature at `1280×720`: {_DOCKER_XVFB_CAPTURE_RULE} "
        f"{_CINEMATIC_EFFECTS_RULE} {_ZERO_FAKES_RULE} Overwrite `{out_path}` with a valid "
        "H.264 `yuv420p` MP4 (>= 3s, visible UI motion, zero blank/frozen frames).\n"
        "2. Extract PNG frames into an external OS temp directory (NOT inside the worktree) and "
        "actually open and inspect them to confirm the exact intended outcome.\n"
        f"3. Ensure `git status --short` inside `{worktree_path}` is 100% clean (commit any "
        "intentional bugfix on the branch and remove any untracked temp scripts/PNGs/WebMs).\n"
        f"4. Report {ready_status} once fixed."
    )


def build_beyonder_vision_review_prompt(
    *,
    run: RunRecord,
    stage: str,
    heading: str,
    video_path: Path,
    frame_paths: list[Path],
    story_checklist: str,
) -> str:
    """Build the independent Beyonder vision-review prompt for a recorded PR demo video."""
    frame_list = "\n".join(f"- `{p}`" for p in frame_paths)
    checklist_block = f"{story_checklist}\n" if story_checklist else ""
    return (
        f"You are **Beyonder** performing an **independent visual QA review** of the `{stage}` "
        f"PR demo video ({heading}) for Machina run `{run.id}` — \"{run.title or run.id}\".\n\n"
        "Exec recorded this video; you must grade it independently so Exec cannot rubber-stamp "
        "its own demo. Code review & anti-slop will run ONLY AFTER this visual demo is approved.\n\n"
        f"**Video path:** `{video_path}`\n"
        f"**Extracted PNG frames (OPEN AND INSPECT EVERY ONE):**\n{frame_list}\n\n"
        f"{checklist_block}"
        "Inspect every PNG frame above and reject the video if ANY of the following fail:\n"
        f"1. **Real app, zero fakes:** {_ZERO_FAKES_RULE}\n"
        "2. **Exact intended outcome:** Every story/checklist item must visibly show the real "
        f"interaction AND its exact intended result ({_EXACT_OUTCOME_EXAMPLE}).\n"
        f"3. **Clean, full-color, readable playback:** {_CLEAN_PLAYBACK_RULE}\n\n"
        "Reply with a single JSON object (and nothing else):\n"
        "```json\n"
        '{"verdict": "approve" | "reject", "reason": "<concise evidence from inspected frames>", '
        '"fix_instructions": "<exact code or recording fix required if rejected, else empty>"}\n'
        "```"
    )


def parse_beyonder_vision_verdict_details(text: str) -> tuple[str, str, str]:
    """Parse Beyonder JSON verdict into `("approve" | "reject", reason, fix_instructions)`."""
    raw = (text or "").strip()
    if not raw:
        return "reject", "Empty Beyonder vision review response.", ""

    candidates: list[str] = []
    candidates.extend(re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", raw, flags=re.DOTALL))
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
            if verdict == "approve":
                return "approve", reason, fix
            return "reject", reason or fix or f"Rejected with verdict={verdict!r}.", fix

    return "reject", "Unparseable Beyonder vision review response.", ""


def parse_beyonder_vision_verdict(text: str) -> tuple[str, str]:
    """Parse Beyonder's JSON vision-review verdict into `("approve" | "reject", reason)`.

    Empty or unparseable responses always return `("reject", ...)` and never silently approve.
    """
    verdict, reason, _ = parse_beyonder_vision_verdict_details(text)
    return verdict, reason
