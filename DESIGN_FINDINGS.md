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


