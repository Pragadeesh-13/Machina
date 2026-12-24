"""Deterministic prompts for T3 Code worker threads spawned by Machina's orchestrator.

Each worker gets exactly one bounded role. Machina itself handles claim/verify/merge
and state tracking, so workers only need to produce their artifact (a plan, holdout
tests, or edits inside one isolated worktree).
"""

from __future__ import annotations

from typing import Any


def build_plan_prompt(
    *,
    run_id: str,
    repo_path: str,
    profile: str,
    intent: str,
    title: str = "",
) -> str:
    """Prompt for the Planner T3 thread: submit one complete plan for `run_id`."""
    title_note = f"Suggested title: {title}\n" if title else ""
    return (
        f"You are Machina's Planner worker for pre-created run `{run_id}` "
        f"(`{profile}`) in `{repo_path}`.\n\n"
        f"User request:\n{intent}\n\n"
        f"{title_note}"
        "Inspect the repository (conventions, tests, entrypoints) and produce a complete Agile "
        "plan. Do not implement application code or run Docker gates.\n\n"
        "Required deliverables passed to `machina_submit_plan`:\n"
        "- `stories`: user stories with Given/When/Then acceptance criteria.\n"
        "- `contract`: exact interface contract (signatures, types, APIs, error shapes).\n"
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
        f"profile=\"{profile}\", intent=<request>, stories=..., contract=..., tasks=..., "
        "definition_of_ready=..., definition_of_done=...)` using the Machina MCP server "
        "(or the repository's local Machina bridge if AGENTS.md documents one).\n"
        "`machina_submit_plan` is the ONLY completion signal Machina waits for; after it "
        "returns successfully, reply with a one-sentence summary and stop."
    )


def build_tester_prompt(
    *,
    run_id: str,
    repo_path: str,
    holdouts_dir: str,
    tasks: list[dict[str, Any]],
    contract: str = "",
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
    ac_lines = list(acceptance_criteria or [])
    ac_text = "\n".join(f"- {ac}" for ac in ac_lines) or "- See .machina/runs/<run_id>/stories.yaml"
    contract_block = contract.strip() or "(see contract.md in the run directory)"
    return (
        f"You are Machina's Tester worker for APPROVED run `{run_id}` in `{repo_path}`.\n\n"
        "A separate Exec worker is implementing the tasks in parallel worktrees. You must NOT "
        "edit application code, worktrees, or commits. Your only job is to write hidden, "
        "behavioral holdout tests that verify the acceptance criteria.\n\n"
        f"Tasks in this run:\n{tasks_text}\n\n"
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
        "IMPORTANT: holdout tests focus on product behavior/contract, not on files created "
        "by another task. Each holdout file may be executed against every task worktree, so "
        "do NOT assert that another task's test files exist or inspect Machina internals. "
        "Work directly from the acceptance criteria and contract; do not read `machina` "
        "source code to design the tests. Keep it concise and finish promptly.\n\n"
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
) -> str:
    """Prompt for an Exec T3 worker: implement one task inside its isolated worktree."""
    task_id = str(brief.get("task_id") or "")
    worktree_path = str(brief.get("worktree_path") or "")
    allowed_files = brief.get("allowed_files") or []
    ac_lines = [str(ac) for ac in (brief.get("acceptance_criteria") or [])]
    ac_text = "\n".join(f"- {ac}" for ac in ac_lines) or "- See plan documents"
    contract = str(brief.get("contract") or "").strip() or "(see contract.md)"
    retry_block = ""
    if attempt > 1 or sanitized_trace:
        retry_block = (
            f"\n\nRETRY ATTEMPT {attempt}/{max_retries}. Previous Docker DoD verification "
            "FAILED. Fix the root cause of every failure below, then finish:\n"
            f"{sanitized_trace.strip()}\n"
        )
    return (
        f"You are Machina's Exec worker for task `{task_id}` of run `{run_id}`.\n\n"
        f"Task title: {brief.get('title', '')}\n"
        f"Task description: {brief.get('description', '')}\n"
        f"Allowed files: {allowed_files}\n\n"
        f"Interface contract:\n{contract}\n\n"
        f"Acceptance criteria:\n{ac_text}\n\n"
        f"Work ONLY inside this isolated git worktree: `{worktree_path}`\n"
        "Rules:\n"
        f"- Edit files only within the worktree and align changes with allowed_files={allowed_files}.\n"
        "- NEVER read, list, or inspect `.machina/runs/<run_id>/holdouts/` or any holdouts path.\n"
        "- Do not create commits with Machina metadata and do not touch other tasks' worktrees.\n"
        "- You may run local format/lint/unit checks inside the worktree, but do NOT call "
        "`machina_verify_task`, `machina_merge_task`, `machina_claim_task`, or "
        "`machina_release_task` — the deterministic orchestrator owns those gates.\n"
        "- When finished, reply with a concise list of changed files and what was implemented."
        f"{retry_block}"
    )
