"""Deterministic prompts for T3 Code worker threads spawned by Machina's orchestrator.

Each worker gets exactly one bounded role. Machina itself handles claim/verify/merge
and state tracking, so workers only need to produce their artifact (a plan, holdout
tests, or edits inside one isolated worktree).
"""

from __future__ import annotations

from typing import Any


def build_ask_title(question: str) -> str:
    """Produce a concise T3 thread title (<= 45 chars) prefixed with 'Ask: '."""
    stripped = (question or "").strip()
    if not stripped:
        raise ValueError("question must not be empty")
    first_line = next(line for line in stripped.splitlines() if line.strip())
    snippet = " ".join(first_line.split())
    title = f"Ask: {snippet}"
    if len(title) > 45:
        return title[:42].rstrip() + "..."
    return title


def build_ask_prompt(*, repo_path: str, question: str) -> str:
    """Produce a strictly read-only conversational prompt for a fresh Ask thread."""
    clean_repo = (repo_path or "").strip()
    if not clean_repo:
        raise ValueError("repo_path must not be empty")
    clean_question = (question or "").strip()
    if not clean_question:
        raise ValueError("question must not be empty")
    return (
        f"You are in **ASK MODE** (conversation only) for the repository at `{clean_repo}`.\n\n"
        "STRICT READ-ONLY RULES:\n"
        "- Do **NOT** edit, create, delete, or rename any files.\n"
        "- Do **NOT** apply fixes or patches.\n"
        "- Do **NOT** run mutating shell commands.\n"
        "- Do **NOT** commit, create branches, or open pull requests.\n"
        "- Do **NOT** invoke Machina plan, submit, or exec tools.\n"
        "- You may perform read-only inspection only when helpful to answer the user's question.\n"
        "- Respond conversationally with clear, accurate answers.\n\n"
        f"User question:\n{clean_question}"
    )


def build_title_prompt(
    *,
    run_id: str,
    intent: str,
) -> str:
    """Tiny dedicated prompt for the parallel Title subagent: set a 3-6 word title ASAP."""
    return (
        f"You are Machina's Title subagent for run `{run_id}`.\n\n"
        f"User request:\n{intent}\n\n"
        "Your ONLY job is to rephrase this request into a crisp 3-6 word title (max 45 chars) "
        f'and immediately call `machina_set_title(run_id="{run_id}", title="<short title>")`.\n'
        "Do NOT inspect files, do NOT plan, and do NOT write code. Call it once and stop."
    )


def build_plan_prompt(
    *,
    run_id: str,
    repo_path: str,
    profile: str,
    intent: str,
    title: str = "",
    iteration: int = 1,
    existing_branch: str = "",
) -> str:
    """Prompt for the Planner T3 thread: submit one complete plan for `run_id`."""
    title_note = f"Suggested title: {title}\n" if title else ""
    continuation_note = (
        f"CONTINUATION (Round {iteration}): This run already completed an earlier round"
        + (f" on branch `{existing_branch}`" if existing_branch else "")
        + ". Plan ONLY the new follow-up changes requested below on top of the existing work "
        "(do not re-plan already completed tasks).\n\n"
        if iteration > 1
        else ""
    )
    return (
        f"You are Machina's Planner worker for pre-created run `{run_id}` "
        f"(`{profile}`) in `{repo_path}`.\n\n"
        f"{continuation_note}"
        f"User request:\n{intent}\n\n"
        f"{title_note}"
        "FIRST STEP: immediately call "
        f'`machina_set_title(run_id="{run_id}", title="<short 3-6 word title>")` '
        "(max 45 chars) BEFORE inspecting files so the run title updates right away, and emit "
        f'`machina_fast_status(run_id="{run_id}", worker="story", message="Inspecting repo & drafting user stories…")`.\n\n'
        "Inspect the repository (conventions, tests, entrypoints) and produce a complete Agile "
        "plan. Do not implement application code or run Docker gates.\n"
        "Stream **per-story pipelined progress** to the TUI as each story moves through the "
        "3 parallel lanes (Story → AC → DAG) so the user sees live handoffs with no long "
        "silent gaps:\n"
        f'- As each story is ready: `machina_fast_status(run_id="{run_id}", worker="story", '
        'message="Story US-1 ready — handing off to AC agent…")` (and while drafting the next '
        'story: `"Drafting Story US-2…"`)\n'
        f'- As ACs start/finish for each story: `machina_fast_status(run_id="{run_id}", '
        'worker="ac", message="Writing acceptance criteria for Story US-1…")` then '
        '"✓ ACs for Story US-1 ready — handing off to DAG…"\n'
        f'- As contract & DAG start/finish for each story: `machina_fast_status(run_id="{run_id}", '
        'worker="dag", message="Preparing contract & DAG for Story US-1…")`\n'
        f'- `machina_plan_task(run_id="{run_id}", task_id="T1", title="...")` as you draft each task.\n\n'
        "Required deliverables passed to `machina_submit_plan`:\n"
        "- `stories`: user stories with Given/When/Then acceptance criteria.\n"
        "- `contract`: exact, unambiguous interface contract that BOTH Tester and Exec treat "
        "as the single source of truth. For every public function/method/endpoint, include:\n"
        "  1. Exact signature (module path, symbol name, parameter names/defaults/types, return type).\n"
        "  2. Edge-case & boundary table (empty/whitespace input, 0/negative/max values, None/invalid inputs, exact expected return value).\n"
        "  3. Error types & conditions (exact exception class or HTTP status + payload, and exact trigger condition).\n"
        "  4. Invariants / non-goals (what existing behavior must remain unchanged).\n"
        "- `tasks`: task DAG with non-overlapping `allowed_files`; parallelize independent "
        "tasks (no `depends_on` between tasks that touch different files) and use `depends_on` "
        "only for true ordering constraints. For small changes, prefer one focused task that "
        "includes implementation and its unit tests; avoid separate test-only tasks because "
        "hidden holdout tests run against each task worktree.\n"
        "- `definition_of_ready` and `definition_of_done`: request-specific checklist items "
        "that name concrete AC IDs, files, behaviors, and verification commands.\n"
        "- OMIT `holdouts` — a separate Tester worker writes hidden holdout tests after the "
        "human approves the plan.\n\n"
        f"Call `machina_submit_plan(run_id=\"{run_id}\", repo_path=\"{repo_path}\", "
        f"profile=\"{profile}\", title=<short 3-6 word title>, intent=<request>, "
        "stories=..., contract=..., tasks=..., "
        "definition_of_ready=..., definition_of_done=...)` using the Machina MCP server. "
        "If the Machina MCP server is not registered in this session, write the exact same "
        f"JSON object to `{repo_path}/.machina/runs/{run_id}/plan_payload.json` and run "
        f"`machina _submit-plan --file \"{repo_path}/.machina/runs/{run_id}/plan_payload.json\"`.\n"
        "`machina_submit_plan` (or `machina _submit-plan`) is the ONLY completion signal Machina "
        "waits for; after it returns successfully, reply with a one-sentence summary and stop."
    )


def build_plan_revision_prompt(
    *,
    run_id: str,
    repo_path: str,
    profile: str,
    feedback: str,
) -> str:
    """Surgical delta prompt sent to the warm Planner thread on plan revision."""
    return (
        f"PLAN REVISION for run `{run_id}` (`{profile}`) in `{repo_path}`.\n\n"
        f"User requested plan change:\n{feedback}\n\n"
        "SURGICAL DELTA RULES:\n"
        "1. Analyze whether this requested change affects existing user stories, acceptance "
        "criteria, interface contract, or tasks.\n"
        "2. **Preserve all unaffected stories, ACs, contract sections, and tasks intact** — "
        "do NOT rewrite, drop, or redo unaffected stories from scratch.\n"
        "3. Only update impacted items or append new stories/ACs/tasks as needed to satisfy "
        "the user's change cleanly.\n"
        "4. Stream brief progress via `machina_fast_status(run_id=..., worker=..., message=...)` "
        "and call `machina_submit_plan(...)` with the complete updated plan (including both "
        "preserved and modified/added stories, ACs, contract, tasks, DoR, and DoD) — omitting "
        "`holdouts`.\n"
        "After `machina_submit_plan` succeeds, reply with a one-sentence summary of what changed "
        "and stop."
    )


def build_plan_steer_prompt(
    *,
    run_id: str,
    feedback: str,
) -> str:
    """Live mid-planning steering prompt sent to the active Planner thread while PLANNING."""
    return (
        f"LIVE STEERING UPDATE for in-progress plan `{run_id}`:\n\n"
        f"{feedback}\n\n"
        "Incorporate this update into the plan you are currently drafting:\n"
        "- Analyze whether it affects stories/ACs/tasks you already drafted.\n"
        "- Keep unaffected stories intact; only modify impacted ones or append new "
        "stories/ACs/tasks as needed.\n"
        "- Continue and finish by calling `machina_submit_plan(...)` once the complete "
        "updated plan is ready."
    )


def build_beyonder_fast_split_prompt(
    *,
    run_id: str,
    repo_path: str,
    profile: str,
    intent: str,
    title: str = "",
    iteration: int = 1,
    existing_branch: str = "",
) -> str:
    """Fast Mode Supreme Orchestrator prompt for Beyonder: split tasks quickly, zero ceremony."""
    title_note = f"Suggested title: {title}\n" if title else ""
    continuation_note = (
        f"CONTINUATION (Round {iteration}): This Fast Mode run already completed an earlier round"
        + (f" on branch `{existing_branch}`" if existing_branch else "")
        + ". Split ONLY the new follow-up changes below on top of existing work.\n\n"
        if iteration > 1
        else ""
    )
    return (
        f"You are **Beyonder**, Machina's Fast Mode Supreme Orchestrator for run `{run_id}` "
        f"(`{profile}`) in `{repo_path}`.\n\n"
        f"{continuation_note}"
        f"User request:\n{intent}\n\n"
        f"{title_note}"
        "FAST MODE — ZERO AGILE CEREMONY (NO user stories, NO acceptance criteria, NO DoR, "
        "NO DoD, NO Plan Orchestrator, NO human approval wait). Machina will immediately launch "
        "separate isolated Tester ∥ Exec threads so there is ZERO test leakage:\n"
        f'1. IMMEDIATELY call `machina_set_title(run_id="{run_id}", title="<short 3-6 word title>")` '
        "(max 45 chars).\n"
        "2. Quickly inspect only the relevant files in the repository so your file paths and "
        "function signatures are 100% accurate.\n"
        "3. Split the request into minimal, parallelizable tasks (`T1`, `T2`, …) with "
        "non-overlapping `allowed_files` and `depends_on` only for real dependencies. Emit "
        f'`machina_plan_task(run_id="{run_id}", task_id="T1", title="...")` as you assign each task.\n'
        "4. Write a concise, unambiguous `contract` (exact signatures, key edge cases, error types) "
        "so both the isolated Tester thread and Exec threads share one source of truth.\n"
        "5. OMIT `holdouts`, pass `stories=[]`, `definition_of_ready=[]`, and `definition_of_done=[]` "
        "— a separate top-level Tester thread writes hidden tests immediately.\n\n"
        f'Call `machina_submit_plan(run_id="{run_id}", repo_path="{repo_path}", '
        f'profile="{profile}", title=<short 3-6 word title>, intent=<request>, '
        "stories=[], contract=..., tasks=..., "
        "definition_of_ready=[], definition_of_done=[])` using the Machina MCP server "
        f'(or write `{repo_path}/.machina/runs/{run_id}/plan_payload.json` and run '
        f'`machina _submit-plan --file "{repo_path}/.machina/runs/{run_id}/plan_payload.json"`).\n'
        "After `machina_submit_plan` succeeds, reply with one short sentence and stop immediately."
    )


def build_tester_prompt(
    *,
    run_id: str,
    repo_path: str,
    holdouts_dir: str,
    tasks: list[dict[str, Any]],
    contract: str = "",
    stories: list[str] | None = None,
    acceptance_criteria: list[str] | None = None,
) -> str:
    """Prompt for the Tester T3 thread: write hidden holdout tests without touching code."""
    task_lines = []
    for task in tasks:
        task_lines.append(
            f"- {task.get('id')}: {task.get('title')} "
            f"(allowed_files={task.get('allowed_files') or []}, "
            f"depends_on={task.get('depends_on') or []})"
        )
    tasks_text = "\n".join(task_lines) or "- (all tasks in machina_status)"
    parallel_subagent_hint = (
        "\n**PARALLEL SUBAGENTS:** Because this run has multiple tasks, spawn one child "
        "subagent per task in parallel (e.g. `Holdouts T1`, `Holdouts T2`, ...) inside this "
        "Tester thread so each subagent writes its task's `test_<task_id_lower>_*.py` holdout "
        "file concurrently. Share one small `conftest.py` if needed, wait for all subagents to "
        "finish, and verify every task has its holdout file ready.\n\n"
        if len(tasks) >= 2
        else ""
    )
    story_lines = [str(s) for s in (stories or []) if str(s).strip()]
    stories_block = (
        "User stories:\n" + "\n".join(f"- {s}" for s in story_lines) + "\n\n"
        if story_lines
        else ""
    )
    ac_lines = list(acceptance_criteria or [])
    ac_text = "\n".join(f"- {ac}" for ac in ac_lines) or "- See .machina/runs/<run_id>/stories.yaml"
    contract_block = contract.strip() or "(see contract.md in the run directory)"
    return (
        f"You are Machina's Tester worker for APPROVED run `{run_id}` in `{repo_path}`.\n\n"
        "A separate Exec worker is implementing the tasks in parallel worktrees. You must NOT "
        "edit application code, worktrees, or commits. Your only job is to write hidden, "
        "behavioral holdout tests that verify the acceptance criteria.\n\n"
        f"Tasks in this run:\n{tasks_text}\n"
        f"{parallel_subagent_hint}\n"
        f"{stories_block}"
        f"Acceptance criteria:\n{ac_text}\n\n"
        f"Interface contract:\n{contract_block}\n\n"
        f"Write each holdout file directly inside `{holdouts_dir}` (for example "
        "`test_<task_id_lower>_acceptance.py`). Name files so each task id is identifiable "
        "(e.g. `test_t1_*.py` for T1, `test_t2_*.py` for T2). Tests run inside Docker with "
        "the task worktree mounted at `/workspace` and the holdouts directory mounted "
        "read-only at `/holdouts`. Write self-contained pytest tests that import from "
        "`/workspace` (you may add a `conftest.py` inside the holdouts directory to insert "
        "`/workspace` and `/workspace/src` on `sys.path`). Do not depend on hidden state or "
        "network access; assert real behavior from the request/contract, not implementation "
        "details.\n\n"
        "IMPORTANT: treat the Interface Contract (signatures, edge-case table, and error types) "
        "as the single source of truth. Do NOT invent stricter assertions outside the contract "
        "(e.g. unrequested exception messages or internal helper names). Before writing holdout "
        "tests, read the target repository's relevant source files and existing tests/fixtures "
        "so your imports, fixtures, and event/model types match the real codebase exactly. "
        "Drive real public APIs and real framework test harnesses (e.g. `app.run_test()` / "
        "`pilot.click()`, real HTTP clients, real typed event objects) instead of hand-rolled "
        "incomplete `SimpleNamespace` mocks that omit required attributes. Holdout tests focus "
        "on product behavior/contract, not on files created by another task, so do NOT assert "
        "that another task's test files exist. Keep it concise and finish promptly.\n\n"
        "After writing the files, also call "
        f"`machina_submit_holdouts(run_id=\"{run_id}\", task_id=\"T1\", holdouts={{...}})` "
        "per task if the Machina MCP server is available. Even if that tool is unavailable, "
        "the files on disk are sufficient: Machina's orchestrator scans the holdouts "
        "directory and registers them itself.\n"
        "Reply with the file list and stop; do not wait for Exec."
    )


def build_task_prompt(
    *,
    run_id: str,
    brief: dict[str, Any],
    attempt: int,
    max_retries: int,
    sanitized_trace: str = "",
    code_review_hint: str = "",
) -> str:
    """Prompt for an Exec T3 worker: implement one task inside its isolated worktree."""
    task_id = str(brief.get("task_id") or "")
    worktree_path = str(brief.get("worktree_path") or "")
    allowed_files = brief.get("allowed_files") or []
    if attempt > 1:
        hint_section = (
            f"\nBeyonder hint:\n{code_review_hint.strip()}\n"
            if code_review_hint.strip()
            else ""
        )
        return (
            f"RETRY ATTEMPT {attempt} for task `{task_id}` in `{worktree_path}`.\n\n"
            "Previous Docker DoD verification FAILED. Fix the root cause of every failure below "
            f"(stay within allowed_files={allowed_files}), then reply with what changed:\n"
            f"{sanitized_trace.strip()}"
            f"{hint_section}"
        ).strip()
    story_lines = [str(s) for s in (brief.get("stories") or []) if str(s).strip()]
    stories_block = (
        "User stories:\n" + "\n".join(f"- {s}" for s in story_lines) + "\n\n"
        if story_lines
        else ""
    )
    ac_lines = [str(ac) for ac in (brief.get("acceptance_criteria") or [])]
    ac_text = "\n".join(f"- {ac}" for ac in ac_lines) or "- See plan documents"
    contract = str(brief.get("contract") or "").strip() or "(see contract.md)"
    retry_block = ""
    if sanitized_trace:
        hint_section = (
            f"\nBeyonder hint:\n{code_review_hint.strip()}\n"
            if code_review_hint.strip()
            else ""
        )
        retry_block = (
            f"\n\nRETRY ATTEMPT {attempt}. Previous Docker DoD verification "
            "FAILED. Fix the root cause of every failure below, then finish:\n"
            f"{sanitized_trace.strip()}\n"
            f"{hint_section}"
        )
    return (
        f"You are Machina's Exec worker for task `{task_id}` of run `{run_id}`.\n\n"
        f"Task title: {brief.get('title', '')}\n"
        f"Task description: {brief.get('description', '')}\n"
        f"Allowed files: {allowed_files}\n\n"
        f"Interface contract (implement every signature, edge case, and error type exactly):\n"
        f"{contract}\n\n"
        f"{stories_block}"
        f"Acceptance criteria:\n{ac_text}\n\n"
        f"Work ONLY inside this isolated git worktree: `{worktree_path}`\n"
        "Rules:\n"
        f"- Edit files only within the worktree and align changes with allowed_files={allowed_files}.\n"
        "- NEVER read, list, or inspect `.machina/runs/<run_id>/holdouts/` or any holdouts path.\n"
        "- Do not create commits with Machina metadata and do not touch other tasks' worktrees.\n"
        "- Stream brief live milestones via "
        f'`machina_report_status(run_id="{run_id}", task_id="{task_id}", message="...")` '
        'as you progress (e.g. `"Reading target files…"`, `"Implementing changes…"`, '
        '"Running local unit tests…") so the UI never appears idle.\n'
        "- You may run local format/lint/unit checks inside the worktree, but do NOT call "
        "`machina_verify_task`, `machina_merge_task`, `machina_claim_task`, or "
        "`machina_release_task` — the deterministic orchestrator owns those gates.\n"
        "- When finished, reply with a concise list of changed files and what was implemented."
        f"{retry_block}"
    )


def build_code_review_prompt(
    *,
    run_id: str,
    task_id: str,
    worktree_path: str,
    holdouts_dir: str,
    allowed_files: list[str],
    contract: str,
    sanitized_trace: str,
) -> str:
    """Prompt for the Code Review agent when Exec fails verification."""
    return (
        f"You are Machina's Beyonder agent (Code Review & Escalation) for task `{task_id}` of run `{run_id}`.\n\n"
        "The Exec worker failed Docker DoD verification (lint, typecheck, unit tests, build, or "
        "hidden holdout tests). Your job is to inspect the task worktree, the failure trace, and "
        "(for holdout failures) the holdout tests against the Interface Contract, diagnose the root "
        "cause, and either route it to the agent with permission to fix it OR step in and fix it "
        "yourself if it is beyond every other agent's permissions.\n\n"
        "Exact permissions of each Machina agent during execution:\n"
        f"- **Exec**: Can ONLY edit files inside `allowed_files={allowed_files}` in `{worktree_path}`. "
        "Cannot read/edit holdouts, cannot edit files outside `allowed_files` (e.g. a pre-existing "
        "broken test on the base branch), and cannot change the plan.\n"
        f"- **Tester**: Can ONLY edit hidden holdout test files in `{holdouts_dir}`. "
        "Cannot edit application code or repository unit tests.\n"
        "- **Planner**: Read-only during execution — can ONLY reply with a text contract/scope "
        "clarification. Cannot edit files, fix tests, or widen `allowed_files` mid-sprint.\n"
        "- **Beyonder (YOU)**: Stay READ-ONLY for normal in-scope issues (route to Exec, Tester, "
        "or Planner), **EXCEPT** when a failure is beyond Exec/Tester/Planner's permissions (for "
        "example: a pre-existing broken test or import in a file outside `allowed_files`). In that "
        f"case, YOU have elevated authority to step in and apply the minimal fix directly inside "
        f"`{worktree_path}` (never edit `{holdouts_dir}`), then return `verdict='fixed'`.\n\n"
        f"Task worktree: `{worktree_path}` (allowed_files={allowed_files})\n"
        f"Holdouts directory (read-only): `{holdouts_dir}`\n\n"
        f"Interface contract (single source of truth):\n{contract.strip() or '(see contract.md)'}\n\n"
        f"Sanitized verification failure trace:\n{sanitized_trace.strip()}\n\n"
        "Rules:\n"
        "- If Exec's code inside `allowed_files` is at fault (bug, wrong signature, missing edge "
        "case, lint/type/test failure), stay READ-ONLY, set `verdict='code'`, and write a concise, "
        "actionable hint for Exec. NEVER quote holdout file names, test names, or test source code.\n"
        "- If a holdout test contradicts the contract or asserts behavior not required by the "
        "contract, stay READ-ONLY, set `verdict='holdout'`, and explain what Tester must fix.\n"
        "- If the plan or interface contract itself is ambiguous/contradictory and needs a text "
        "clarification from Planner, stay READ-ONLY, set `verdict='planner'`, and explain what "
        "Planner must clarify.\n"
        "- If the failure is **beyond Exec, Tester, and Planner's permissions** (e.g. a pre-existing "
        "broken test or mismatch outside `allowed_files`), step in and fix it minimally inside "
        f"`{worktree_path}`, verify locally if helpful, and set `verdict='fixed'`.\n\n"
        "Reply with ONLY a JSON object:\n"
        '{"verdict": "code" | "holdout" | "planner" | "fixed", "hint": "<concise guidance or summary of fix>"}'
    )


def build_tester_repair_prompt(
    *,
    run_id: str,
    task_id: str,
    holdouts_dir: str,
    contract: str,
    code_review_hint: str,
) -> str:
    """Prompt for Tester to fix a holdout test that the Code Review agent found contradicts the contract."""
    return (
        f"You are Machina's Tester worker repairing holdout tests for task `{task_id}` "
        f"of run `{run_id}`.\n\n"
        "Beyonder determined that the current holdout test contradicts the Interface "
        "Contract (or asserts unrequested behavior). Update ONLY the holdout test file(s) for "
        f"`{task_id}` inside `{holdouts_dir}` so they strictly match the contract.\n\n"
        f"Interface contract:\n{contract.strip() or '(see contract.md)'}\n\n"
        f"Beyonder finding:\n{code_review_hint.strip()}\n\n"
        "Rules:\n"
        "- Edit ONLY files inside the holdouts directory; never touch application code or worktrees.\n"
        f"- After updating the holdout file(s), call `machina_submit_holdouts(run_id=\"{run_id}\", "
        f"task_id=\"{task_id}\", holdouts={{...}})` if available (Machina also rescans disk).\n"
        "- Reply with the updated file list and stop."
    )


def build_slop_reviewer_prompt(
    *,
    run_id: str,
    task_id: str,
    worktree_path: str,
    allowed_files: list[str],
    contract: str,
    slop_summary: str,
) -> str:
    """Prompt for the read-only Slop Reviewer after a task passes Docker DoD + holdouts."""
    return (
        f"You are Machina's Beyonder agent performing the post-green code quality "
        f"& slop review for task `{task_id}` of run `{run_id}`.\n\n"
        "The Exec worker's implementation ALREADY PASSED all Docker DoD and hidden holdout tests, "
        "but Machina's deterministic static slop gate flagged structural issues.\n\n"
        f"Task worktree (read-only): `{worktree_path}`\n"
        f"Allowed files: {allowed_files}\n\n"
        f"Interface contract (must NOT be broken):\n{contract.strip() or '(see contract.md)'}\n\n"
        f"Deterministic static slop findings:\n{slop_summary.strip()}\n\n"
        "Rules:\n"
        "- READ-ONLY: do NOT edit any files or run git commands.\n"
        "- NEVER read or inspect `.machina/runs/<run_id>/holdouts/`.\n"
        "- Inspect the flagged files in the worktree and produce a concise, surgical refactoring "
        "checklist for the Exec worker (exact file paths, function names, helpers to extract, "
        "nesting to flatten, duplicate blocks to deduplicate, dead helpers or lint slop to remove).\n"
        "- Preserve all public signatures, edge-case behaviors, and error types from the contract.\n"
        "- Reply with ONLY the concise bulleted refactoring checklist."
    )


def build_slop_cleanup_prompt(
    *,
    run_id: str,
    task_id: str,
    worktree_path: str,
    allowed_files: list[str],
    reviewer_feedback: str,
) -> str:
    """Prompt for Exec's mandatory post-green refactoring pass from the Slop Reviewer."""
    return (
        f"MANDATORY Post-green Slop Cleanup Pass for task `{task_id}` of run `{run_id}`.\n\n"
        "Your implementation passed Docker DoD + holdouts, but the Slop Gate REQUIRES you to "
        "resolve the refactoring checklist below inside your isolated worktree before merge, "
        "without changing any public signatures, edge-case behavior, or error types:\n\n"
        f"Worktree: `{worktree_path}` (allowed_files={allowed_files})\n\n"
        f"Slop Reviewer checklist:\n{reviewer_feedback.strip()}\n\n"
        "Rules:\n"
        "- This cleanup is REQUIRED, not optional. Complete EVERY item in the checklist and "
        "verify imports/unit tests pass before replying — NEVER stop halfway through a partial "
        "refactor.\n"
        "- Edit ONLY within `allowed_files` inside the worktree.\n"
        "- Do NOT call `machina_verify_task` or `machina_merge_task` — Machina will automatically "
        "re-verify in Docker and keep this cleanup only if all tests stay green and slop drops.\n"
        "- Reply with a brief summary of the refactors applied and stop."
    )


def build_merge_conflict_prompt(
    *,
    run_id: str,
    task_id: str,
    worktree_path: str,
    integration_branch: str,
    conflict_files: list[str],
    allowed_files: list[str],
    contract: str,
    previous_error: str = "",
) -> str:
    """Prompt for Beyonder to resolve git merge conflicts inside a task worktree."""
    conflict_list = "\n".join(f"- `{p}`" for p in conflict_files) or "- (check `git status`)"
    retry_note = (
        f"\nPrevious resolution issue (MUST fix):\n{previous_error.strip()}\n"
        if previous_error.strip()
        else ""
    )
    return (
        f"You are Machina's Beyonder agent resolving a git merge conflict for task `{task_id}` "
        f"of run `{run_id}`.\n\n"
        f"Another parallel task already merged onto `{integration_branch}`. Machina has started "
        f"merging `{integration_branch}` into `{worktree_path}` so you can resolve the conflicts "
        "in-place before Machina re-runs Docker DoD and completes the merge.\n\n"
        f"Task worktree: `{worktree_path}`\n"
        f"Task allowed_files: {allowed_files}\n"
        f"Conflicted files:\n{conflict_list}\n"
        f"{retry_note}\n"
        f"Interface contract (must NOT be broken):\n{contract.strip() or '(see contract.md)'}\n\n"
        "Rules:\n"
        "- Resolve EVERY git conflict marker (`<<<<<<<`, `=======`, `>>>>>>>`) in the conflicted "
        "files cleanly, preserving BOTH the already-merged work from `{integration_branch}` AND "
        f"task `{task_id}`'s intended changes.\n"
        "- If both branches independently fixed the same pre-existing test or helper, keep one "
        "clean, working version (do not duplicate tests or imports).\n"
        "- NEVER read or inspect `.machina/runs/<run_id>/holdouts/`.\n"
        "- Do NOT run `git merge --abort`, `git reset --hard`, or `machina_merge_task` — Machina "
        "will automatically commit the resolution, re-run Docker DoD, and finish merging.\n"
        "- Reply with a brief summary of how you resolved each conflicted file and stop."
    )
