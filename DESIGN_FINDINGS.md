# Machina Design & Reliability Findings

Living log of key architectural, reliability, performance, and UX design findings discovered during live Machina runs and dogfooding. Agents working on Machina should append new root causes, invariants, and optimizations here whenever a real run surfaces one.

---

## 1. Subprocess Hygiene (`stdin=DEVNULL` + Explicit Timeouts)
- **Finding:** `gh release view` / `gh release create` / `gh release upload` in `src/machina/demos.py` ran without `stdin=subprocess.DEVNULL` or `timeout=...`. Inside a background thread under `textual-serve` / MCP on Windows, `gh` blocked indefinitely on inherited stdin (7+ minutes), leaving `demo_recording=True` permanently stuck.
- **Invariant:** Every `subprocess.run` / `subprocess.Popen` call across Machina (`demos.py`, `reports.py`, `worktree.py`, `setup.py`, `docker_runner.py`, `t3_catalog.py`) MUST pass `stdin=subprocess.DEVNULL` and an explicit `timeout=...`.

## 2. PR Video Visual Self-Review & Self-Fix Loop
- **Finding:** Without explicit visual self-inspection, Exec could accidentally record raw Python `repr()` / Rich `Segment(...)` dumps or broken UI states, and `_record_via_exec_thread` previously grabbed the MP4 after 2 seconds of stable file size (`stable_ticks >= 4`) before Exec finished inspecting it.
- **Invariant:**
  1. Check out the real `integration_branch` (not a detached worktree) for the `after` demo stage so Exec can fix any visual/runtime bug discovered while using the feature, re-run tests, commit onto `integration_branch`, re-record, and re-inspect.
  2. For real T3 threads (`show_t3_thread_snapshot` available), wait until `snap.is_terminal` before moving to `Preparing PR…`.
  3. Explicitly forbid raw object dumps (`Segment(...)`, `RichVisual(...)`, `repr()`, pytest logs) and require frame inspection before marking `✓ Visual verification & PR video ready`.
  4. Never show `"Preparing PR…"` until visual verification succeeds; stream live `pr-video` status updates (`Launching feature for visual verification…`, `Recording feature walkthrough…`, `Inspecting recorded video for visual issues…`, `Visual issue found — fixing & re-recording…`).

## 3. Completed-Run Continuation (Normal Sprints & Fast Mode)
- **Finding:** Continuing a `COMPLETED` run into Round 2+ broke in 9 ways: stale `user_approved=True` skipped Confirm, stale `holdouts_*` / `planning_workers` / `orchestrator_workers` polluted Round 2, LangGraph checkpoints (`sprint:<id>`, `run:<id>`, `task:<id>:<tid>`, `fast:<id>`) were already at `END`, `create_tasks` `ON CONFLICT` didn't reset `status`/`attempts`, `open_github_pr` failed `gh pr create` on an existing open PR, `_update_action_bar` hid `Confirm`/`Reject` behind `Pull request: [Open PR]`, and the TUI stayed stuck on the `Report` tab with progress glued at `100%`.
- **Invariant:**
  - Scope all LangGraph thread IDs by iteration (`:r<N>` for `iteration > 1`).
  - Clear all transient round metrics + reset `_display_pct` + switch to `Overview` tab + append `{"role": "divider", "text": "Round N"}` on continuation.
  - Always give `AWAITING_APPROVAL` priority over `Pull request:` in `_update_action_bar`.
  - Use `gh pr view` + `gh pr edit` when an open PR already exists on the branch, and branch fresh if the prior PR was merged.
  - Slice Fast Mode progress turns after the latest `divider` and anchor elapsed time to `round_started_at`.

## 4. Eliminating Awkward Silent Time Gaps
- **Finding:** Users stared at static messages for 50s–180s during planning (`story` → `ac` → `dag`), task implementation (`Implementing task…`), slop cleanup re-verification (`Refining code quality (pass 1/2)…`), and PR video recording.
- **Invariant:**
  - **Planning:** Stream **per-story pipelined handoffs** (`Story US-1 ready — handing off to AC agent…` → `Writing acceptance criteria for Story US-1…` → `Preparing contract & DAG for Story US-1…`).
  - **Execution:** Stream lightweight `machina_report_status` milestones (`Reading target files…`, `Implementing changes…`, `Running local tests…`).
  - **Slop Cleanup:** Emit explicit sub-step transitions (`Refining code quality (pass N/2)…` → `Re-checking quality & tests after cleanup (pass N/2)…`).

## 5. Mandatory Code Review & Holdout Repair Loop
- **Finding:** When Code Review routed a contract ambiguity (`verdict == "planner"`), Planner's clarification previously went only to Exec and not Tester, leaving stale holdouts failing. Also, truncating failure traces from the front cut off pytest's `E   AssertionError:` lines at the end.
- **Invariant:**
  - Sync Tester's holdout thread with Planner's clarification whenever `"=== holdout"` failed under `verdict == "planner"`.
  - Keep both head and tail (especially the final assertion lines) when summarizing/sanitizing failure traces.

## 6. 4-Thread Architecture & TUI Ergonomics
- **Finding:** Machina orchestrates 4 distinct roles (`Plan`, `Exec`, `Test`, `Rev`) — tracking only 2/2 hid Tester and Code Review thread state. Additionally, `AWAITING_APPROVAL` showed a red `■` stop icon instead of `▶`, escalated status lines shimmered as if active, and the sidebar wasn't resizable.
- **Invariant:**
  - Track and display all 4 threads (`Threads x/4`: Plan, Exec, Test, Rev) with consistent spacing and scrollable picker.
  - Show `■` stop icon only during active execution (`PLANNING`, `DOR_PENDING`, `RUNNING`, `INTEGRATING`), never during `AWAITING_APPROVAL`.
  - Stop status shimmer whenever a task is `ESCALATED` or the run is `AWAITING_APPROVAL`.
  - Provide a draggable `#sidebar-resizer` handle (22–64 cols) and auto-launch Windows Docker Desktop from both `%LOCALAPPDATA%\Programs\DockerDesktop` and `Program Files`.

## 7. Code Review Capability Awareness & Out-of-Scope Self-Fix Authority
- **Finding:** When a pre-existing base-branch test outside `allowed_files` failed (`tests/test_t3_orchestration.py:966`), Code Review diagnosed the exact commit and root cause, but routed `verdict="planner"` because it wasn't told that Planner is read-only during execution and Exec is locked to `allowed_files`.
- **Invariant:**
  - `build_code_review_prompt` explicitly documents the exact permissions of **Exec** (only `allowed_files`), **Tester** (only `holdouts_dir`), and **Planner** (read-only text clarifications during execution).
  - When a failure is beyond Exec, Tester, and Planner's permissions (e.g. a pre-existing broken test outside `allowed_files`), Code Review has elevated authority to step in, apply the minimal fix directly inside the task worktree, and return `verdict="fixed"`, which triggers immediate re-verification in `sprint_graph.py`.

## 8. Post-Merge Pipeline Order (Visual Verification -> Beyonder Quality Review -> PR)
- **Finding:** Running Beyonder's code quality / slop review per-task *before* Visual Verification + PR Video meant any visual bugfix Exec committed while recording the demo skipped Beyonder's review and full Docker DoD, and multi-task sprints risked polishing code before the full feature was visually verified.
- **Invariant:** In `sprint_graph.py` `finalize_run_node`, after all tasks pass Docker DoD + holdouts and merge onto `integration_branch`:
  1. **Visual Verification + PR Video** runs first (`record_run_demos` on `integration_branch`, allowing Exec to fix visual bugs directly).
  2. **Beyonder 2-pass Code Quality / Slop Review + Docker DoD** runs next on the complete `integration_branch` diff (including any visual bugfixes), with Beyonder re-reviewing after Pass 1 (`LGTM` or Pass 2).
  3. **Write Report & Open/Update PR** runs last, only after both Visual Verification and Beyonder's quality review pass.

## 9. Continuous Parallel DAG Pool (No Wave Barriers)
- **Finding:** LangGraph's `Send("run_task", ...)` wave fan-out waits for *every* branch in a wave before re-entering `schedule_wave_node`. When `T1` merged in 2m39s and unlocked `T3` (`depends_on=["T1"]`), `T3` sat idle for ~2 full minutes until sibling `T2` finished at 4m32s.
- **Invariant:** `schedule_wave_node` uses a continuous `asyncio.wait(..., return_when=asyncio.FIRST_COMPLETED)` worker pool capped by `max_parallel` alongside `finish_tester`. Any newly-unlocked `READY` task dispatches immediately the millisecond its dependency merges.

## 10. Live Mid-Planning Steering, Warm Delta Revisions & Multi-Story Demo Checklist
- **Finding 1 (Planning UX):** Revising a plan previously spun up a fresh planner thread from scratch, and typing while `PLANNING` or `AWAITING_APPROVAL` without clicking `Reject` bumped the run to Round 2. Confirm could also be double-clicked before the action bar refreshed, and `■ Stop` disappeared during `AWAITING_APPROVAL`.
- **Invariant 1:** Typing during `PLANNING` steers the live `plan_thread_id` directly (`LIVE STEERING UPDATE`, no Round 2 bump); typing during `AWAITING_APPROVAL` sends a surgical delta (`SURGICAL DELTA RULES`) to the warm `plan_thread_id`; `Confirm`/`Reject` lock & hide immediately on first click; `#act-stop-run` (`■ Stop`) stays permanently in `#action-bar` across all ongoing states while `#prompt-send` stays `▶ `.
- **Finding 2 (PR Video Coverage):** Multi-feature runs only demoed 1 of 3 stories and wasted 7 seconds on shell launch dead air.
- **Invariant 2:** `_build_pr_video_thread_prompt` embeds the full numbered `stories.yaml` checklist (`MANDATORY FEATURE CHECKLIST`), requires VHS `Hide`/`Show` (zero startup dead air), and requires Exec's visual self-review to confirm every story is visibly demonstrated.

## 11. Never Commit Transient Cache Artifacts in Parallel Worktrees (`__pycache__/*.pyc`)
- **Finding:** During a live parallel 3-task run against `greeting-kit` (which lacks `__pycache__/` in `.gitignore`), both `T1` and `T2` ran `pytest` and generated binary `__pycache__/*.pyc` files. `WorktreeManager.commit_all` ran `git add -A` and only unstaged `.machina`, committing `.pyc` files into both branches and causing an immediate binary merge conflict when the second task merged.
- **Invariant:** `WorktreeManager.commit_all` and `changed_files` always exclude `.machina`, `__pycache__`, `.pytest_cache`, `.ruff_cache`, `.mypy_cache`, `.tox`, `.nox`, `*.pyc`, `*.pyo`, `*.pyd`, `.coverage`, and `*.egg-info` regardless of the target repo's `.gitignore`.

## 12. Beyonder as Fast Mode Supreme Orchestrator & Playwright-Only PR Demos
- **Finding 1 (Fast Mode Isolation):** Nested subagents inside a single Fast Mode thread leaked test files to Exec and skipped Beyonder code quality review and visual self-review PR demos.
- **Invariant 1:** Fast Mode runs through `sprint_graph.py` with `fast_mode=True, auto_approve=True`: Beyonder performs a lightweight fast task split (`[beyonder:fast-split]`, no human Confirm wait), then Machina's continuous DAG pool launches separate top-level Tester (hidden holdouts, zero test leakage) ∥ parallel Exec threads, Beyonder failure triage, Playwright PR video visual self-review, and a **1-pass** Beyonder code quality review (vs 2 passes in Normal Mode).
- **Finding 2 (Demo Quality):** VHS blind keystroke tapes produced low-res, passive recordings on mouse-driven TUIs.
- **Invariant 2:** VHS (`vhs`/`ttyd`) is removed from Machina's config/demos/installers; `playwright` + `textual-serve` are bundled in `pyproject.toml` and `playwright install chromium` runs in `install.ps1`/`install.sh`. PR demo prompts enforce `1280×720` Playwright recording with a strict per-story storyboard (`initial state → real user interaction → visible result held ~2s`) and zero startup dead air.

## 13. Centralize Mode Behavior in `RunModePolicy` (No Scattered `if is_fast` Checks)
- **Finding:** Scattering ad-hoc `if mode == "fast"` checks across `engine.py`, `sprint_graph.py`, and `tui.py` caused drift (stale `_ensure_not_fast_mode` guards, `Plan Orchestrator` turns leaking into Fast Mode, Agile tabs remaining visible).
- **Invariant:** `RunModePolicy` (`NORMAL_MODE_POLICY` / `FAST_MODE_POLICY`) + `get_run_mode_policy(run, fast_mode=...)` in `src/machina/models.py` is the single parent source of truth for `lead_agent`, `require_approval`, `show_agile_tabs`, `emit_plan_ready_msg`, `allow_live_plan_steer`, `max_slop_passes`, `task_assign_verb`, and `plan_doc_files`.

## 14. Assertion-Backed PR Video Verification + Programmatic Video & Worktree Quality Gates
- **Finding:** Exec's PR video prompt previously allowed blind coordinate clicks without programmatic assertions, rubber-stamped visual review whenever "something changed on screen" (missing an off-by-one hitbox bug where clicking `🗑` opened the run instead of deleting it), contradicted read-only baseline rules on `stage="before"`, referenced nonexistent `stories.yaml`/`contract.md` in Fast Mode, lacked `previous_run_id` tracking on reused Exec threads, and accepted any non-empty file without checking container validity, resolution, duration, motion, or dirty worktrees (where uncommitted bugfixes were silently discarded on `remove_worktree`).
- **Invariant:**
  - `_extract_story_checklist` preserves original `intent.md`, full `When -> Then` ACs (Normal Mode), and task descriptions (Fast Mode).
  - `_build_pr_video_thread_prompt` is mode-aware (`run.mode_policy.plan_doc_files`) and stage-aware (`before` baseline vs `after` verification), mandating Playwright `assert` checks on before->after UI + persisted state, external OS temp dirs for scripts/PNGs/WebMs, opening and inspecting every extracted PNG frame, and a clean `git status --short` before exit.
  - `_record_via_exec_thread` tracks `previous_run_id` to prevent stale-terminal races, runs deterministic `_validate_demo_video` (container header, `ffprobe` resolution >= `640x360`, duration >= `1.5s`, non-blank + real inter-frame motion) and `_check_worktree_hygiene` (uncommitted edits + untracked temp files, ignoring `is_transient_cache_path`), and triggers 1 automatic targeted retry when any gate fails.

## 15. T3 In-Place Streaming Items, Ask Prompt Stripping & Auto-Collapsing Work Activity
- **Finding:** T3 Code streams `assistant_message` and `reasoning` items **in-place** at the same `position`, emits internal `checkpoint` (`text="[]"`) items, and echoes the full `You are in **ASK MODE** ... User question:` prompt wrapper on `position=0`. Advancing `after_position` while a turn was still active caused Machina to skip finalized assistant replies forever (leaving only the first chunk + `· []`), and comparing raw wrapped text against optimistic user text caused duplicate user messages.
- **Invariant:**
  - `t3_threads.normalize_t3_activity_item` ignores `checkpoint` and `workspace-preparation` noise, reads `updatedAt` and `textTruncated`, and defaults `max_chars_per_item=20000`.
  - `tui.py` only advances `_ask_settled_cursor` after a turn settles (terminal + no error), strips the `ASK MODE` wrapper before optimistic reconciliation & rendering, and auto-collapses completed turns' thinking/command/tool steps under a clickable `▸ Worked for <dur> (<N> steps)` toggle right above `✦ Ask Assistant`.
  - `mcp_server.machina_submit_plan` always forces `max_retries=0` (unlimited) so Planner cannot inject retry caps or trigger human escalation pauses.

## 16. Reuse Saved T3 Thread Slots Across Plan, Tester, Exec, and Beyonder
- **Finding:** `sprint_graph.py` hardcoded `code_review_thread_id = ""`, `thread_id = ""`, and omitted `existing_thread_id` in `spawn_tester_node`, causing every task, failure triage, and holdout run to spawn fresh top-level T3 threads while ignoring configured `t3_*_thread_id` slots and losing prompt cache hits.
- **Invariant:**
  - `build_sprint_graph` resolves saved `t3_plan_thread_id`, `t3_tester_thread_id`, `t3_exec_thread_id`, and `t3_review_thread_id` via `_resolve_saved_slot`.
  - **Beyonder** shares one run-scoped `shared_review_tids[run_id]` (seeded from `t3_review_thread_id`) protected by `beyonder_lock` across Fast Mode split, per-task failure triage, merge-conflict recovery, and post-merge anti-slop passes (zero extra Beyonder threads, warm prompt cache).
  - **Tester** reuses `t3_tester_thread_id` (tracking `previous_run_id` across turns) and `build_tester_prompt` instructs parallel per-task holdout subagents inside that thread when `len(tasks) >= 2`.
  - **Exec** leases `t3_exec_thread_id` via `exec_slot_lock` to the first active task (released in `finally:` so sequential tasks reuse it) and only spawns overflow threads for simultaneous sibling tasks.









