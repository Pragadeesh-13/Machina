"""Deterministic prompts for T3 Code worker threads spawned by Machina's orchestrator.

Each worker gets exactly one bounded role. Machina itself handles claim/verify/merge
and state tracking, so workers only need to produce their artifact (a plan, holdout
tests, or edits inside one isolated worktree).
"""

from __future__ import annotations

from typing import Any

_NO_HOLDOUTS_RULE = (
    "- NEVER read, list, or inspect `.machina/runs/<run_id>/holdouts/` or any holdouts path."
)

_PLAN_DELIVERABLES = (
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
    "human approves the plan."
)

_TESTER_CONTRACT_RULES = (
    "IMPORTANT: treat the Interface Contract (signatures, edge-case table, and error types) "
    "as the single source of truth. Do NOT invent stricter assertions outside the contract "
    "(e.g. unrequested exception messages or internal helper names). Before writing holdout "
    "tests, read the target repository's relevant source files and existing tests/fixtures "
    "so your imports, fixtures, and event/model types match the real codebase exactly. "
    "Drive real public APIs and real framework test harnesses (e.g. `app.run_test()` / "
    "`pilot.click()`, real HTTP clients, real typed event objects) instead of hand-rolled "
    "incomplete `SimpleNamespace` mocks that omit required attributes. Holdout tests focus "
    "on product behavior/contract, not on files created by another task, so do NOT assert "
    "that another task's test files exist. Keep it concise and finish promptly."
)

_FAST_BURST_LANES = (
    "FIRST STEP (Tester Orchestrator — spawn a tiny dedicated Title subagent immediately in parallel): "
    "have the Title subagent ONLY rephrase the user request into a short 3-6 word title "
    'and call `machina_set_title(run_id="<this run_id>", title="...")` right away while '
    "testing & coding start — do not block on it.\n\n"
    "Skip Machina planning, DoR, and human approval — go straight into **Exec + Tester "
    "in parallel**.\n"
    "1. Under THIS thread, orchestrate two parallel lanes using child subagents "
    "and stream EVERY subagent's live status "
    'via `machina_fast_status(run_id="<this run_id>", message="...", worker="<label>")` '
    '(e.g. worker="holdouts T1", worker="holdouts T2", worker="task T1", worker="task T2") '
    "— do NOT report status updates for the silent Title subagent:\n"
    "   - **Exec Orchestrator**: implement the change on a branch; as you start each "
    'task, call `machina_plan_task(run_id="<this run_id>", task_id="T1", title="...")` '
    "so it appears in the **Tasks** section, and report each task progress update via "
    '`worker="exec T1"`, `worker="exec T2"`, etc.\n'
    "   - **Tester Orchestrator**: in parallel, write targeted tests / verification checks "
    'for the requested behavior via `worker="tester T1"` (do NOT wait for coding to '
    "finish before drafting tests). Send a closing update with `✓` whenever each worker "
    'finishes (e.g. `worker="exec T1", message="✓ Done — ..."`, '
    '`worker="tester T1", message="✓ Tests passed"`).\n'
    "2. Once implementation finishes, wait for tests to be ready (if still running), run "
    "them, and fix any failures before proceeding.\n"
)

_INTEGRATION_ERROR_MAX_CHARS = 3000


def _require_non_empty(value: str | None, field_name: str) -> str:
    """Return stripped text or raise ValueError naming the required field."""
    cleaned = (value or "").strip()
    if not cleaned:
        raise ValueError(f"{field_name} must not be empty")
    return cleaned


def _format_bullets(
    items: list[Any] | None,
    *,
    fallback: str = "",
    backtick: bool = False,
) -> str:
    """Render non-empty items as a Markdown bullet list with an optional fallback."""
    lines: list[str] = []
    for raw in items or []:
        text = str(raw).strip()
        if not text:
            continue
        lines.append(f"- `{text}`" if backtick else f"- {text}")
    return "\n".join(lines) if lines else fallback


def _format_optional_bullets(heading: str, items: list[Any] | None) -> str:
    """Render a titled bullet section followed by a blank line, or empty string."""
    body = _format_bullets(items)
    return f"{heading}:\n{body}\n\n" if body else ""


def _format_contract(contract: str | None, fallback: str = "(see contract.md)") -> str:
    """Return stripped interface contract text or a consistent fallback note."""
    return (contract or "").strip() or fallback


def _build_planning_envelope(
    role_intro: str,
    run_id: str,
    repo_path: str,
    profile: str,
    intent: str,
    title: str,
    iteration: int,
    existing_branch: str,
    *,
    run_label: str,
    continuation_action: str,
    body: str,
    plan_args: str,
    fallback_style: str,
    closing: str,
) -> str:
    """Assemble the shared header, continuation banner, body, and plan-submit instructions."""
    continuation = ""
    if iteration > 1:
        branch_part = f" on branch `{existing_branch}`" if existing_branch else ""
        continuation = (
            f"CONTINUATION (Round {iteration}): {run_label} already completed an earlier round"
            f"{branch_part}. {continuation_action}\n\n"
        )
    title_note = f"Suggested title: {title}\n" if title else ""
    payload_path = f"{repo_path}/.machina/runs/{run_id}/plan_payload.json"
    call_sig = (
        f'machina_submit_plan(run_id="{run_id}", repo_path="{repo_path}", '
        f'profile="{profile}", title=<short 3-6 word title>, intent=<request>, '
        f"{plan_args})"
    )
    if fallback_style == "inline":
        fallback = (
            f'using the Machina MCP server (or write `{payload_path}` and run '
            f'`machina _submit-plan --file "{payload_path}"`).'
        )
    else:
        fallback = (
            "using the Machina MCP server. If the Machina MCP server is not registered in "
            f"this session, write the exact same JSON object to `{payload_path}` and run "
            f'`machina _submit-plan --file "{payload_path}"`.'
        )
    return (
        f"{role_intro} (`{profile}`) in `{repo_path}`.\n\n"
        f"{continuation}"
        f"User request:\n{intent}\n\n"
        f"{title_note}"
        f"{body}\n\n"
        f"Call `{call_sig}` {fallback}\n{closing}"
    )


def _format_holdouts_submit_note(run_id: str, task_id: str, *, per_task: bool) -> str:
    """Render the shared `machina_submit_holdouts` completion instruction."""
    call = f'`machina_submit_holdouts(run_id="{run_id}", task_id="{task_id}", holdouts={{...}})`'
    if per_task:
        return (
            f"After writing the files, also call {call} per task if the Machina MCP server "
            "is available. Even if that tool is unavailable, the files on disk are sufficient: "
            "Machina's orchestrator scans the holdouts directory and registers them itself."
        )
    return f"- After updating the holdout file(s), call {call} if available (Machina also rescans disk)."


def build_ask_title(question: str) -> str:
    """Produce a concise T3 thread title (<= 45 chars) prefixed with 'Ask: '."""
    stripped = _require_non_empty(question, "question")
    first_line = next(line for line in stripped.splitlines() if line.strip())
    snippet = " ".join(first_line.split())
    title = f"Ask: {snippet}"
    if len(title) > 45:
        return title[:42].rstrip() + "..."
    return title


def build_ask_prompt(*, repo_path: str, question: str) -> str:
    """Produce a strictly read-only conversational prompt for a fresh Ask thread."""
    clean_repo = _require_non_empty(repo_path, "repo_path")
    clean_question = _require_non_empty(question, "question")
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
    body = (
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
        f"{_PLAN_DELIVERABLES}"
    )
    return _build_planning_envelope(
        f"You are Machina's Planner worker for pre-created run `{run_id}`",
        run_id, repo_path, profile, intent, title, iteration, existing_branch,
        run_label="This run",
        continuation_action=(
            "Plan ONLY the new follow-up changes requested below on top of the existing work "
            "(do not re-plan already completed tasks)."
        ),
        body=body,
        plan_args="stories=..., contract=..., tasks=..., definition_of_ready=..., definition_of_done=...",
        fallback_style="full",
        closing=(
            "`machina_submit_plan` (or `machina _submit-plan`) is the ONLY completion signal "
            "Machina waits for; after it returns successfully, reply with a one-sentence summary and stop."
        ),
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


def build_plan_steer_prompt(*, run_id: str, feedback: str) -> str:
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


def build_plan_clarification_prompt(*, run_id: str, task_id: str, question: str) -> str:
    """Prompt for the warm Planner thread when Beyonder flags a contract/scope ambiguity."""
    clean_question = _require_non_empty(question, "question")
    return (
        f"Beyonder flagged a plan/contract ambiguity on task `{task_id}` "
        f"of run `{run_id}`:\n{clean_question}\n\n"
        "Reply concisely with the exact clarified contract/scope requirement "
        "so Exec and Tester can align cleanly."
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
    body = (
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
        "— a separate top-level Tester thread writes hidden tests immediately."
    )
    return _build_planning_envelope(
        f"You are **Beyonder**, Machina's Fast Mode Supreme Orchestrator for run `{run_id}`",
        run_id, repo_path, profile, intent, title, iteration, existing_branch,
        run_label="This Fast Mode run",
        continuation_action="Split ONLY the new follow-up changes below on top of existing work.",
        body=body,
        plan_args="stories=[], contract=..., tasks=..., definition_of_ready=[], definition_of_done=[]",
        fallback_style="inline",
        closing="After `machina_submit_plan` succeeds, reply with one short sentence and stop immediately.",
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
    task_items = [
        f"{task.get('id')}: {task.get('title')} "
        f"(allowed_files={task.get('allowed_files') or []}, "
        f"depends_on={task.get('depends_on') or []})"
        for task in tasks
    ]
    tasks_text = _format_bullets(task_items, fallback="- (all tasks in machina_status)")
    parallel_subagent_hint = (
        "\n**PARALLEL SUBAGENTS:** Because this run has multiple tasks, spawn one child "
        "subagent per task in parallel (e.g. `Holdouts T1`, `Holdouts T2`, ...) inside this "
        "Tester thread so each subagent writes its task's `test_<task_id_lower>_*.py` holdout "
        "file concurrently. Share one small `conftest.py` if needed, wait for all subagents to "
        "finish, and verify every task has its holdout file ready.\n\n"
        if len(tasks) >= 2
        else ""
    )
    stories_block = _format_optional_bullets("User stories", stories)
    ac_text = _format_bullets(
        acceptance_criteria, fallback="- See .machina/runs/<run_id>/stories.yaml"
    )
    contract_block = _format_contract(contract, fallback="(see contract.md in the run directory)")
    submit_note = _format_holdouts_submit_note(run_id, "T1", per_task=True)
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
        f"{_TESTER_CONTRACT_RULES}\n\n"
        f"{submit_note}\n"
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
    del max_retries  # Retained in signature for backward compatibility.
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
    stories_block = _format_optional_bullets("User stories", brief.get("stories"))
    ac_text = _format_bullets(brief.get("acceptance_criteria"), fallback="- See plan documents")
    contract = _format_contract(brief.get("contract"))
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
        f"{_NO_HOLDOUTS_RULE}\n"
        "- Do not create commits with Machina metadata and do not touch other tasks' worktrees.\n"
        "- Stream brief live milestones via "
        f'`machina_report_status(run_id="{run_id}", task_id="{task_id}", message="...")` '
        'as you progress (e.g. `"Reading target files…"`, `"Implementing changes…"`, '
        '"Running local unit tests…") so the UI never appears idle.\n'
        "- You may run local format/lint/unit checks inside the worktree, but do NOT call "
        "`machina_verify_task`, `machina_merge_task`, `machina_claim_task`, or "
        "`machina_release_task` — the deterministic orchestrator owns those gates.\n"
        "- When finished, reply with a concise list of changed files and what was implemented."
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
        f"Interface contract (single source of truth):\n{_format_contract(contract)}\n\n"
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
    submit_rule = _format_holdouts_submit_note(run_id, task_id, per_task=False)
    return (
        f"You are Machina's Tester worker repairing holdout tests for task `{task_id}` "
        f"of run `{run_id}`.\n\n"
        "Beyonder determined that the current holdout test contradicts the Interface "
        "Contract (or asserts unrequested behavior). Update ONLY the holdout test file(s) for "
        f"`{task_id}` inside `{holdouts_dir}` so they strictly match the contract.\n\n"
        f"Interface contract:\n{_format_contract(contract)}\n\n"
        f"Beyonder finding:\n{code_review_hint.strip()}\n\n"
        "Rules:\n"
        "- Edit ONLY files inside the holdouts directory; never touch application code or worktrees.\n"
        f"{submit_rule}\n"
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
        f"Interface contract (must NOT be broken):\n{_format_contract(contract)}\n\n"
        f"Deterministic static slop findings:\n{slop_summary.strip()}\n\n"
        "Rules:\n"
        "- READ-ONLY: do NOT edit any files or run git commands.\n"
        f"{_NO_HOLDOUTS_RULE}\n"
        "- Inspect the flagged files in the worktree and produce a concise, surgical refactoring "
        "checklist for the Exec worker (exact file paths, function names, helpers to extract, "
        "nesting to flatten, duplicate blocks to deduplicate, dead helpers or lint slop to remove).\n"
        "- Preserve all public signatures, edge-case behaviors, and error types from the contract.\n"
        "- Reply with ONLY the concise bulleted refactoring checklist."
    )


def build_slop_rereview_prompt(
    *, run_id: str, task_id: str, worktree_path: str, allowed_files: list[str], slop_summary: str
) -> str:
    """Prompt for Beyonder to re-review refactored files after a slop cleanup pass."""
    clean_summary = _require_non_empty(slop_summary, "slop_summary")
    return (
        f"Slop re-review for task `{task_id}` of run `{run_id}`.\n\n"
        "The Exec worker's refactoring pass PASSED all Docker DoD & holdout tests.\n\n"
        f"Updated static slop summary:\n{clean_summary}\n\n"
        f"Inspect the refactored files in `{worktree_path}` "
        f"(allowed_files={allowed_files}).\n"
        "Rules:\n"
        "- READ-ONLY: do NOT edit any files or run git commands.\n"
        f"{_NO_HOLDOUTS_RULE}\n"
        "- If the code is now clean and ready for PR, reply with ONLY `LGTM`.\n"
        "- Otherwise, reply with a concise bulleted list of the final changes "
        "Exec should make."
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
    conflict_list = _format_bullets(
        conflict_files, fallback="- (check `git status`)", backtick=True
    )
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
        f"Interface contract (must NOT be broken):\n{_format_contract(contract)}\n\n"
        "Rules:\n"
        "- Resolve EVERY git conflict marker (`<<<<<<<`, `=======`, `>>>>>>>`) in the conflicted "
        f"files cleanly, preserving BOTH the already-merged work from `{integration_branch}` AND "
        f"task `{task_id}`'s intended changes.\n"
        "- If both branches independently fixed the same pre-existing test or helper, keep one "
        "clean, working version (do not duplicate tests or imports).\n"
        f"{_NO_HOLDOUTS_RULE}\n"
        "- Do NOT run `git merge --abort`, `git reset --hard`, or `machina_merge_task` — Machina "
        "will automatically commit the resolution, re-run Docker DoD, and finish merging.\n"
        "- Reply with a brief summary of how you resolved each conflicted file and stop."
    )


def build_integration_fix_prompt(
    *,
    run_id: str,
    task_id: str,
    worktree_path: str,
    integration_branch: str,
    error_text: str,
) -> str:
    """Prompt for Beyonder to diagnose and fix a merge/integration failure directly."""
    clipped_error = (error_text or "").strip()[:_INTEGRATION_ERROR_MAX_CHARS]
    return (
        "You are **Beyonder** (Supreme Orchestrator with elevated fix authority) "
        f"for Machina run `{run_id}`, task `{task_id}`.\n\n"
        f"Merging `{task_id}` into `{integration_branch}` failed with the "
        f"following error:\n```\n{clipped_error}\n```\n\n"
        f"Worktree path: `{worktree_path}` (branch `{task_id}`).\n"
        "Your job:\n"
        "1. Diagnose the exact root cause of the merge/integration failure.\n"
        f"2. Fix it directly inside `{worktree_path}` (you have elevated authority to "
        "edit any needed source or test file).\n"
        "3. Run the failing test/lint check to confirm it passes cleanly.\n"
        "4. Commit your fix cleanly on the task branch (no untracked temp files) "
        "and stop — Machina will immediately re-run the merge and integration check."
    )


def build_fast_burst_prompt(
    *,
    repo_path: str,
    profile: str,
    intent: str,
    demo_video_enabled: bool = True,
) -> str:
    """Build the single-thread Fast Mode burst prompt with optional PR demo recording."""
    demo_step = (
        "record the PR demo video yourself in this same thread while opening the single "
        "GitHub PR (do NOT spawn a separate/dedicated video-recording subagent). First call "
        '`machina_fast_status(run_id="<this run_id>", worker="pr-video", '
        'message="Recording PR video…")` — always pass `worker="pr-video"` for recording '
        "progress updates — then actually launch and use the implemented feature end-to-end "
        "(never a synthetic/canned demo tour). Record inside `DockerDemoSandbox` using "
        "`xvfb_recorder`, outputting to the run's `demos` directory (`after.mp4`) so "
        "`live_preview.png` is emitted atomically where the TUI live Sixel preview polls it. "
        "Keep a clean clip on the currently selected model/thread with no blank/black lead-in "
        "frames (trim with ffmpeg if needed). When recording completes, call "
        '`machina_fast_status(run_id="<this run_id>", worker="pr-video", '
        'message="✓ PR video ready")` before uploading it to the `machina-demos` release and '
        "embedding it in the ONE GitHub PR body with the summary. Before opening the PR, call "
        '`machina_fast_status(run_id="<this run_id>", message="Creating PR…")`.'
        if demo_video_enabled
        else "skip recording a PR demo video, then push and open ONE GitHub PR with the summary."
    )
    return (
        f"FAST MODE ({profile}) in `{repo_path}`.\n\n"
        f"Request: {intent}\n\n"
        f"{_FAST_BURST_LANES}"
        f"3. After tests pass, {demo_step} Report the PR URL back concisely."
    )


def build_abort_helper_prompt(*, thread_ids: list[str]) -> str:
    """Build the message for a fresh T3 Code thread that stops aborted threads."""
    clean_ids = [str(tid).strip() for tid in (thread_ids or []) if str(tid).strip()]
    if not clean_ids:
        raise ValueError("thread_ids must not be empty")
    id_lines = _format_bullets(clean_ids)
    return (
        "A Machina run was aborted by the user. Stop its active T3 Code thread(s) "
        "immediately using the T3 orchestration tools.\n\n"
        "Call `t3_thread_interrupt` for each thread id below with:\n"
        '  {"threadId": "<thread-id>", "reason": "User aborted run", "stop": true}\n\n'
        "Thread IDs to stop:\n"
        f"{id_lines}\n\n"
        "If `t3_thread_interrupt` fails for a thread, call `t3_thread_force_stop` for "
        "that same threadId (passing its active runId if available). Do not read or "
        "modify repository files, do not run shell commands, and do not start any other "
        "work. Reply DONE once every stop call has returned."
    )
