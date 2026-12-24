---
name: machina
description: Playbook for using Machina's MCP server (and CLI fallback) to run deterministic Agile Software Factory workflows, Fast Mode bursts, live subagent status streaming, holdout verification, and PR delivery.
---

# Machina MCP Playbook

Machina enforces deterministic software-engineering gates in code (LangGraph + PostgreSQL + isolated Git worktrees + Docker-only holdout verification). Use the `machina` MCP server tools directly whenever available; fall back to the Python CLI only when the MCP server is unavailable in the current session.

## 0. Fast Mode vs. Full Plan Mode

- **Fast Mode** (prompt starts with `FAST MODE (...)`): Skip planning, DoR, and human approval. Run **Exec + Tester** in parallel (plus a silent **Title** subagent), stream per-worker updates via `machina_fast_status(..., worker=...)`, run tests, record the PR demo video, open the PR, and call `machina_complete_fast_run`.
- **Full Mode** (prompt asks to plan/execute a Machina run): Preserve **No Self-Grading** across the Planner/Tester and Coder phases below.

## 1. Live Status & Title Rules (Critical for the TUI)

1. **Silent Title subagent (start immediately, never block):**
   - Call `machina_set_title(run_id, title)` with a short 3–6 word title (`<= 45` chars).
   - **Never** call `machina_fast_status` for the title subagent.
2. **Always pass `worker` on parallel subagent updates:**
   - Call `machina_fast_status(run_id, message, worker="<label>")` so Machina routes progress to the right card and Conversation lane instead of dumping everything into **Exec Orchestrator**:
     - Tester lane: `worker="tester ..."` or `worker="holdouts T1"`, `worker="holdouts T2"`, ...
     - Exec lane: `worker="exec ..."` or `worker="task T1"`, `worker="task T2"`, ...
   - Keep each `message` concise and plain-English (one milestone per call).
   - **Always send a closing `✓` update when each worker finishes** (e.g. `worker="exec T1", message="✓ Done — ..."`, `worker="tester T1", message="✓ Tests passed"`), before moving on to the next phase.
3. **Demo & PR phase markers (exact phrasing lights up TUI indicators):**
   - Before recording: `machina_fast_status(run_id, "Recording PR video…")`
   - Before opening PR: `machina_fast_status(run_id, "Creating PR…")`
4. **Per-task progress during Full Mode execution:**
   - Call `machina_report_status(run_id, task_id, message)` with the exact `task_id` (or `task_id=""` for wave-level parent updates).

## 2. Full Mode: Planner Phase

1. Call `machina_set_title(run_id, title)` right away (or via a silent Title subagent).
2. Inspect the target repository structure, conventions, and existing tests.
3. If an interactive draft exists, load/update it with:
   - `machina_get_planning_session(repo_path, draft_id)`
   - `machina_publish_planning_doc(repo_path, draft_id, kind, items, user_stories?, acceptance_criteria?, scope?, risks_and_dependencies?, change_note?)` (`kind` is `"dor"` or `"dod"`)
4. Draft:
   - **User Stories** (`As a <role>, I want <X>, so that <Y>`)
   - **Acceptance Criteria** (`Given / When / Then`)
   - **Interface Contract** (types, signatures, API/error contracts)
   - **Task DAG** (prefer wide parallel waves; minimize `depends_on`; keep `allowed_files` non-overlapping across sibling tasks)
   - **Request-specific DoR & DoD** lists (name actual AC IDs, files, behaviors, commands — no boilerplate)
5. As soon as each task is drafted, report it progressively with:
   - `machina_plan_task(run_id, task_id, title, description="", depends_on?, allowed_files?, message?)`
6. Submit the plan (omitting `holdouts` lets the warm Plan thread write them in parallel with Exec after approval):
   - `machina_submit_plan(repo_path, profile, intent, stories, contract, tasks, holdouts?, title?, definition_of_ready?, definition_of_done?, run_id?)`
7. Check review status with `machina_get_dor_status(run_id)`. Stop and let the human approve in the TUI (or via `machina approve <run-id>`).

## 3. Full Mode: Tester Phase (Holdouts in Parallel with Exec)

- Write hidden holdout tests compiled 1-to-1 from ACs.
- Persist each task's (or full run's) holdouts with:
  - `machina_submit_holdouts(run_id, holdouts, task_id?)`
- Stream progress with `machina_fast_status(run_id, message, worker="holdouts T1")` (etc.).

## 4. Full Mode: Coder Phase (Zero Holdout Visibility)

1. **NEVER** read, list, or inspect `.machina/runs/<id>/holdouts/`.
2. Call `machina_status(run_id)` to see unlocked `READY` tasks, stories, ACs, and contract.
3. Call `machina_claim_task(run_id, task_id?, claimed_by="t3-mcp", model_name?, platform="t3-code")`. Machina creates an isolated git worktree and returns `worktree_path`, brief, contract, and AC summary.
4. Implement the task **strictly inside `worktree_path`**, keeping edits aligned with `allowed_files`.
   - Report milestones via `machina_report_status(run_id, task_id, message)`.
5. Run the Docker DoD gate with `machina_verify_task(run_id, task_id)`.
   - On failure, inspect `sanitized_trace` (or call `machina_get_trace(run_id, task_id)`), fix the root cause, and re-verify.
   - Never claim completion until `verify_task` returns `passed: true`.
6. Land the verified branch with `machina_merge_task(run_id, task_id)`.
7. If blocked or handing off, call `machina_release_task(run_id, task_id, reason)`.
8. Optionally append a final summary to the run's Conversation log with `machina_log_output(run_id, summary, task_id?, files_changed?, model?, agent?)`.

## 5. Fast Mode Completion

When implementation, tests, demo video, and PR are done:
- `machina_complete_fast_run(run_id, summary, status="completed", files_changed?, pr_url?)`

## 6. Complete MCP Tool Reference

| Tool | Purpose |
| --- | --- |
| `machina_set_title(run_id, title)` | Replace loading placeholder with short 3–6 word title |
| `machina_fast_status(run_id, message, worker="")` | Stream live status to Activity & Conversation (use `worker` for subagents) |
| `machina_plan_task(run_id, task_id, title, description="", depends_on?, allowed_files?, message?)` | Stream drafted tasks progressively before `submit_plan` |
| `machina_submit_plan(repo_path, profile, intent, stories, contract, tasks, holdouts?, title?, definition_of_ready?, definition_of_done?, run_id?)` | Persist plan & enter user review |
| `machina_get_dor_status(run_id)` | Check approval state and latest DoR gate |
| `machina_get_planning_session(repo_path, draft_id)` | Load persisted interactive planning draft |
| `machina_publish_planning_doc(repo_path, draft_id, kind, items, ...)` | Publish tailored `dor` or `dod` draft version |
| `machina_submit_holdouts(run_id, holdouts, task_id?)` | Persist hidden holdout tests for Docker verification |
| `machina_status(run_id)` | Inspect run state, stories, contract, DAG, and `READY` tasks |
| `machina_claim_task(run_id, task_id?, claimed_by?, model_name?, platform?)` | Claim `READY` task and create isolated git worktree |
| `machina_report_status(run_id, task_id, message)` | Stream per-task milestone update |
| `machina_verify_task(run_id, task_id)` | Run Docker-only DoD gate |
| `machina_get_trace(run_id, task_id)` | Fetch latest gate result, scope warnings, and sanitized trace |
| `machina_merge_task(run_id, task_id)` | Merge verified task and unlock downstream DAG tasks |
| `machina_release_task(run_id, task_id, reason?)` | Release claimed task back to `READY` |
| `machina_log_output(run_id, summary, task_id?, files_changed?, model?, agent?)` | Append assistant summary to Conversation log |
| `machina_complete_fast_run(run_id, summary, status="completed", files_changed?, pr_url?)` | Mark Fast Mode run finished with summary & PR URL |

## 7. CLI Fallback (When `machina` MCP Server Is Unavailable)

If the `machina` MCP server is not loaded in the current session, use the installed `uv` tool Python:

```powershell
$py = "C:\Users\tprag\AppData\Roaming\uv\tools\machina\Scripts\python.exe"

# Stream status WITH worker routing (never omit --worker for subagents)
& $py -m machina.cli fast-status <run_id> "<message>" --worker "holdouts T1"
& $py -m machina.cli fast-status <run_id> "<message>" --worker "task T1"

# Complete a Fast Mode run
& $py -m machina.cli complete-fast <run_id> --summary "<concise result>" --file <path> --pr-url "<url>"

# Append a Conversation output entry
& $py -m machina.cli log-output <run_id> --summary "<summary>"
```

If `machina` MCP tools are missing from T3 Code altogether, ensure `machina` is registered via `t3_mcp_server_update` with:
- `command`: `C:\Users\tprag\AppData\Roaming\uv\tools\machina\Scripts\python.exe`
- `args`: `["-m", "machina.cli", "mcp"]`
- `enabled`: `true`
