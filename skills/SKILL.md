---
name: machina
description: Thin T3 Code playbook for running Machina's deterministic Agile Software Factory via MCP.
---

# Machina Playbook (T3 Code)

Machina enforces deterministic software-engineering gates in code (LangGraph + PostgreSQL + isolated Git worktrees + Docker-only holdout verification). Follow this two-session protocol to preserve **No Self-Grading**:

## 1. Planner Session (Authoring Stories, DAG & Hidden Holdouts)
0. When child subagents are available, use planning fan-out / fan-in under the same plan thread: lead defines the high-level story list + AC-ID boundaries, then child subagents draft per-story ACs, contract sections, DoR/DoD items, and (after ACs are finalized) hidden holdouts per AC batch; each streams progress with `machina_fast_status(run_id, message, worker="<label>")`; lead fans in and reconciles all results before one `machina_submit_plan`. Fall back to sequential if subagents are unavailable.
1. Inspect the target repository structure, conventions, and existing tests.
2. Draft:
   - **User Stories** (`As a <role>, I want <X>, so that <Y>`)
   - **Acceptance Criteria** (`Given / When / Then`)
   - **Interface Contract** (types, signatures, API/error contracts)
   - **Task DAG** (minimal tasks with `depends_on` and `allowed_files`)
   - **Hidden Holdout Tests** (compiled 1-to-1 from ACs)
3. Call `machina_submit_plan(repo_path, profile, intent, stories, contract, tasks, holdouts)`.
4. Stop there — Machina shows the plan (Stories & ACs, DoR & DoD) for human review; no automated checks run at planning time.
5. The human reviews the plan and clicks **Confirm** (or `machina approve <run-id>`) to unlock Wave 0.

## 2. Coder Session (Fresh Session / Subagent — Zero Holdout Visibility)
1. **NEVER** read, list, or inspect `.machina/runs/<id>/holdouts/`.
2. Call `machina_status(run_id)` to see unlocked `READY` tasks.
3. Call `machina_claim_task(run_id, task_id?)`. Machina creates an isolated git worktree and returns your brief, interface contract, AC summary, and `worktree_path`.
4. Implement the task **strictly inside `worktree_path`**, keeping edits aligned with `allowed_files`.
   - Whenever you switch focus, call `machina_report_status(run_id, task_id, message)` with a short, plain-English step update (e.g. `"Reading existing code…"`, `"Implementing changes…"`, `"Running tests…"`, `"Committing changes…"`).
5. Call `machina_verify_task(run_id, task_id)` to run the Docker DoD gate (lint, typecheck, unit tests, and read-only `:ro` holdouts).
   - If verification fails, inspect the returned `sanitized_trace` (or call `machina_get_trace`), fix the root cause, and re-verify.
   - Never claim completion until `machina_verify_task` returns `passed: true`.
6. Call `machina_merge_task(run_id, task_id)` to land your verified branch into the topological merge queue and unlock downstream tasks.
7. If blocked or handing off, call `machina_release_task(run_id, task_id, reason)`.

## 3. Concurrent Waves (Executor Subagents)
- The executor agent orchestrates parallel child subagents under its own T3 thread for independent `READY` tasks in the same DAG wave (DoR prevents overlapping `allowed_files`).
- Each child gets an explicit `task_id`, calls `machina_claim_task(run_id, task_id=...)`, works only in its isolated worktree, and streams milestones with `machina_report_status(run_id, task_id, message)` as its own per-task progress stream.
- The parent executor reports wave-level status with `machina_report_status(run_id, "", message)` and waits for the wave's children before checking `machina_status` for the next wave.
- Concurrent `machina_merge_task` calls are serialized safely by Machina; keep merges as the last step after Docker verification passes.
- A task lead may optionally split a large task into nested helper subagents inside its own worktree/allowed_files; only the lead claims, verifies, commits, and merges, and helpers report progress through the lead under the same task id stream.
