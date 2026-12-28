"""Unit tests for consolidated and deduplicated T3 worker prompts (Task T2)."""

from __future__ import annotations

import pytest

from machina.workers import t3_prompts


def test_dead_build_title_prompt_is_removed() -> None:
    assert not hasattr(t3_prompts, "build_title_prompt")


def test_build_task_prompt_attempt_one_has_no_unreachable_retry_block() -> None:
    prompt = t3_prompts.build_task_prompt(
        run_id="run-1",
        brief={
            "task_id": "T1",
            "title": "Add helper",
            "description": "Implement helper cleanly",
            "worktree_path": "/wt/T1",
            "allowed_files": ["src/a.py"],
            "stories": ["US-1: Helper"],
            "acceptance_criteria": ["AC-1: Returns value"],
            "contract": "foo() -> int",
        },
        attempt=1,
        max_retries=3,
        sanitized_trace="stale trace that must not appear on attempt 1",
        code_review_hint="stale hint",
    )
    assert "You are Machina's Exec worker for task `T1` of run `run-1`." in prompt
    assert "RETRY ATTEMPT" not in prompt
    assert "stale trace" not in prompt
    assert "stale hint" not in prompt
    assert "US-1: Helper" in prompt
    assert "AC-1: Returns value" in prompt
    assert "foo() -> int" in prompt


def test_build_task_prompt_retry_preserves_concise_retry_and_hint() -> None:
    prompt = t3_prompts.build_task_prompt(
        run_id="run-1",
        brief={
            "task_id": "T1",
            "title": "Add helper",
            "worktree_path": "/wt/T1",
            "allowed_files": ["src/a.py"],
        },
        attempt=2,
        max_retries=3,
        sanitized_trace="AssertionError: expected 4",
        code_review_hint="Handle zero inputs too.",
    )
    assert prompt.startswith("RETRY ATTEMPT 2 for task `T1` in `/wt/T1`.")
    assert "AssertionError: expected 4" in prompt
    assert "Beyonder hint:\nHandle zero inputs too." in prompt
    assert "You are Machina's Exec worker" not in prompt


def test_build_plan_clarification_prompt_validates_and_formats() -> None:
    prompt = t3_prompts.build_plan_clarification_prompt(
        run_id="run-42",
        task_id="T3",
        question="  Should empty input return None or raise ValueError?  ",
    )
    assert "run-42" in prompt
    assert "T3" in prompt
    assert "Should empty input return None or raise ValueError?" in prompt

    for blank in ("", "   ", "\n\t"):
        with pytest.raises(ValueError, match="question must not be empty"):
            t3_prompts.build_plan_clarification_prompt(
                run_id="run-42", task_id="T3", question=blank
            )


def test_build_integration_fix_prompt_truncates_error_text_to_3000_chars() -> None:
    long_error = ("E" * 3000) + "TRUNCATED_TAIL_SENTINEL"
    prompt = t3_prompts.build_integration_fix_prompt(
        run_id="run-99",
        task_id="T5",
        worktree_path="/repo/.machina/runs/run-99/worktrees/T5",
        integration_branch="feat/modularize",
        error_text=long_error,
    )
    assert "run-99" in prompt
    assert "T5" in prompt
    assert "/repo/.machina/runs/run-99/worktrees/T5" in prompt
    assert "feat/modularize" in prompt
    assert "TRUNCATED_TAIL_SENTINEL" not in prompt
    assert ("E" * 3000) in prompt
    assert ("E" * 3001) not in prompt


def test_build_slop_rereview_prompt_validates_and_formats() -> None:
    prompt = t3_prompts.build_slop_rereview_prompt(
        run_id="run-7",
        task_id="T2",
        worktree_path="/wt/T2",
        allowed_files=["src/machina/workers/t3_prompts.py"],
        slop_summary="  Score dropped 24 -> 4; one long helper remains.  ",
    )
    assert "run-7" in prompt
    assert "T2" in prompt
    assert "/wt/T2" in prompt
    assert "src/machina/workers/t3_prompts.py" in prompt
    assert "Score dropped 24 -> 4; one long helper remains." in prompt
    assert "LGTM" in prompt
    assert "READ-ONLY" in prompt

    for blank in ("", "   ", "\n\t "):
        with pytest.raises(ValueError, match="slop_summary must not be empty"):
            t3_prompts.build_slop_rereview_prompt(
                run_id="run-7",
                task_id="T2",
                worktree_path="/wt/T2",
                allowed_files=["a.py"],
                slop_summary=blank,
            )


def test_build_fast_burst_prompt_toggles_demo_video_instructions() -> None:
    with_video = t3_prompts.build_fast_burst_prompt(
        repo_path="/repo",
        profile="feature",
        intent="Add fast burst builder",
        demo_video_enabled=True,
    )
    assert "FAST MODE (feature) in `/repo`" in with_video
    assert "Add fast burst builder" in with_video
    assert "same thread" in with_video
    assert "do NOT spawn a separate/dedicated video-recording subagent" in with_video
    assert "Recording PR video" in with_video
    assert "Creating PR" in with_video
    assert "actually launch and use" in with_video
    assert 'worker="pr-video"' in with_video
    assert "DockerDemoSandbox" in with_video
    assert "xvfb_recorder" in with_video
    assert "after.mp4" in with_video
    assert "live_preview.png" in with_video
    assert "demos" in with_video
    assert "✓ PR video ready" in with_video
    assert with_video.index("✓ PR video ready") < with_video.index("Creating PR")

    without_video = t3_prompts.build_fast_burst_prompt(
        repo_path="/repo",
        profile="bugfix",
        intent="Fix typo",
        demo_video_enabled=False,
    )
    assert "FAST MODE (bugfix) in `/repo`" in without_video
    assert "skip recording a PR demo video" in without_video
    assert "Recording PR video" not in without_video
    assert "pr-video" not in without_video
    assert "DockerDemoSandbox" not in without_video
    assert "xvfb_recorder" not in without_video
    assert "live_preview.png" not in without_video


def test_build_abort_helper_prompt_validates_and_formats_thread_ids() -> None:
    prompt = t3_prompts.build_abort_helper_prompt(
        thread_ids=["  mcp:t1  ", "", "   ", "mcp:t2"]
    )
    assert "- mcp:t1" in prompt
    assert "- mcp:t2" in prompt
    assert "t3_thread_interrupt" in prompt
    assert "t3_thread_force_stop" in prompt

    for bad_ids in ([], ["", "   ", "\n\t"]):
        with pytest.raises(ValueError, match="thread_ids must not be empty"):
            t3_prompts.build_abort_helper_prompt(thread_ids=bad_ids)


def test_existing_prompt_builders_preserve_contract_invariants() -> None:
    plan = t3_prompts.build_plan_prompt(
        run_id="run-1",
        repo_path="/repo",
        profile="feature",
        intent="Build feature",
        title="Short Title",
        iteration=2,
        existing_branch="feat/base",
    )
    assert "Edge-case & boundary table" in plan
    assert "Error types & conditions" in plan
    assert "single source of truth" in plan
    assert "CONTINUATION (Round 2)" in plan
    assert "feat/base" in plan
    assert "Suggested title: Short Title" in plan

    rev = t3_prompts.build_plan_revision_prompt(
        run_id="run-1", repo_path="/repo", profile="feature", feedback="Split T2"
    )
    assert "PLAN REVISION" in rev and "Split T2" in rev

    steer = t3_prompts.build_plan_steer_prompt(run_id="run-1", feedback="Keep API stable")
    assert "LIVE STEERING UPDATE" in steer and "Keep API stable" in steer

    fast_split = t3_prompts.build_beyonder_fast_split_prompt(
        run_id="run-1",
        repo_path="/repo",
        profile="feature",
        intent="Ship quickly",
        iteration=2,
        existing_branch="feat/fast",
    )
    assert "Beyonder" in fast_split
    assert "CONTINUATION (Round 2)" in fast_split
    assert "feat/fast" in fast_split

    tester = t3_prompts.build_tester_prompt(
        run_id="run-1",
        repo_path="/repo",
        holdouts_dir="/h",
        tasks=[
            {"id": "T1", "title": "One", "allowed_files": ["a.py"], "depends_on": []},
            {"id": "T2", "title": "Two", "allowed_files": ["b.py"], "depends_on": []},
        ],
    )
    assert "PARALLEL SUBAGENTS" in tester
    assert "single source of truth" in tester
    assert "Do NOT invent stricter assertions outside the contract" in tester

    review = t3_prompts.build_code_review_prompt(
        run_id="run-1",
        task_id="T1",
        worktree_path="/wt",
        holdouts_dir="/h",
        allowed_files=["a.py"],
        contract="f() -> int",
        sanitized_trace="FAIL",
    )
    assert "verdict" in review and "READ-ONLY" in review

    repair = t3_prompts.build_tester_repair_prompt(
        run_id="run-1",
        task_id="T1",
        holdouts_dir="/h",
        contract="f() -> int",
        code_review_hint="Relax assertion",
    )
    assert "Relax assertion" in repair and "machina_submit_holdouts" in repair

    slop_rev = t3_prompts.build_slop_reviewer_prompt(
        run_id="run-1",
        task_id="T1",
        worktree_path="/wt",
        allowed_files=["a.py"],
        contract="f() -> int",
        slop_summary="Long function",
    )
    assert "Long function" in slop_rev and "READ-ONLY" in slop_rev

    slop_clean = t3_prompts.build_slop_cleanup_prompt(
        run_id="run-1",
        task_id="T1",
        worktree_path="/wt",
        allowed_files=["a.py"],
        reviewer_feedback="Extract helper",
    )
    assert "Extract helper" in slop_clean

    merge = t3_prompts.build_merge_conflict_prompt(
        run_id="run-1",
        task_id="T1",
        worktree_path="/wt",
        integration_branch="feat/int",
        conflict_files=["a.py"],
        allowed_files=["a.py"],
        contract="f() -> int",
    )
    assert "<<<<<<<" in merge and "feat/int" in merge

    ask = t3_prompts.build_ask_prompt(repo_path="/repo", question="How does it work?")
    assert "ASK MODE" in ask
    assert t3_prompts.build_ask_title("How does it work?") == "Ask: How does it work?"
