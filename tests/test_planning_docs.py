"""Unit tests for planning-stage DoR & DoD review documents."""

from __future__ import annotations

from pathlib import Path

import pytest

from machina.models import RunProfile
from machina.planning_docs import (
    ReviewDocument,
    apply_document_feedback,
    build_planning_agent_prompt,
    confirm_planning_stage,
    create_planning_session,
    default_dod_document,
    default_dor_document,
    format_review_docs_for_prompt,
    load_planning_session,
    load_review_docs,
    publish_planning_doc,
    save_planning_session,
    save_review_docs,
    submit_planning_feedback,
)


def test_default_documents_cover_profiles() -> None:
    feat_dor = default_dor_document(RunProfile.FEATURE)
    assert feat_dor.kind == "dor"
    assert feat_dor.version == 1
    assert feat_dor.confirmed is False
    assert feat_dor.change_notes == []
    assert any("ordered tasks" in item.lower() for item in feat_dor.items)
    assert any("separate areas" in item.lower() for item in feat_dor.items)
    assert any("verification checks" in item.lower() for item in feat_dor.items)

    bug_dor = default_dor_document(RunProfile.BUGFIX)
    assert any("reproduced" in item.lower() for item in bug_dor.items)

    opt_dor = default_dor_document(RunProfile.OPTIMIZE)
    assert any("baseline" in item.lower() for item in opt_dor.items)

    feat_dod = default_dod_document(RunProfile.FEATURE)
    assert feat_dod.kind == "dod"
    assert feat_dod.version == 1
    assert any("quality & style" in item.lower() for item in feat_dod.items)
    assert any("unbroken" in item.lower() for item in feat_dod.items)
    assert any("acceptance criterion" in item.lower() for item in feat_dod.items)
    assert any("integrate cleanly" in item.lower() for item in feat_dod.items)


def test_apply_document_feedback_blank_and_add_variants() -> None:
    doc = default_dor_document(RunProfile.FEATURE)
    unchanged = apply_document_feedback(doc, "   \n\t  ")
    assert unchanged is doc
    assert unchanged.version == 1

    v2 = apply_document_feedback(doc, "add security review before start")
    assert v2.version == 2
    assert v2.confirmed is False
    assert v2.items[-1] == "Security review before start"
    assert v2.change_notes == ["v2: add security review before start"]
    assert doc.version == 1  # original unchanged

    v3 = apply_document_feedback(v2, "include: API contract signed off")
    assert v3.version == 3
    assert v3.items[-1] == "API contract signed off"

    v4 = apply_document_feedback(v3, "confirm rollback plan")
    assert v4.version == 4
    assert v4.items[-1] == "Confirm rollback plan"


def test_apply_document_feedback_remove_and_multi_segment() -> None:
    doc = default_dod_document(RunProfile.FEATURE)
    original_second = doc.items[1]

    by_index = apply_document_feedback(doc, "remove 2")
    assert by_index.version == 2
    assert original_second not in by_index.items
    assert len(by_index.items) == len(doc.items) - 1

    by_substring = apply_document_feedback(doc, "drop: acceptance criterion")
    assert by_substring.version == 3 - 1
    assert not any("acceptance criterion" in item.lower() for item in by_substring.items)

    multi = apply_document_feedback(doc, "delete 1; add load test passes\ninclude: docs updated")
    assert multi.version == 2
    assert doc.items[0] not in multi.items
    assert "Load test passes" in multi.items
    assert "Docs updated" in multi.items
    assert len(multi.change_notes) == 1
    assert multi.change_notes[0].startswith("v2: delete 1;")


def test_save_load_and_format_review_docs(tmp_path: Path) -> None:
    dor_missing, dod_missing = load_review_docs(tmp_path, "run-missing")
    assert dor_missing is None
    assert dod_missing is None

    dor = apply_document_feedback(default_dor_document(RunProfile.FEATURE), "add: scope check")
    dor.confirmed = True
    dod = default_dod_document(RunProfile.FEATURE)
    dod.confirmed = True

    dor_path, dod_path = save_review_docs(tmp_path, "run-123", dor, dod)
    assert dor_path.name == "dor_review.json"
    assert dod_path.name == "dod_review.json"
    assert dor_path.is_file()
    assert dod_path.is_file()

    loaded_dor, loaded_dod = load_review_docs(tmp_path, "run-123")
    assert loaded_dor == dor
    assert loaded_dod == dod

    prompt_text = format_review_docs_for_prompt(dor, dod)
    assert "Definition of Ready (v2):" in prompt_text
    assert "Definition of Done (v1):" in prompt_text
    assert "1. " in prompt_text
    assert "Scope check" in prompt_text


def test_apply_document_feedback_preserves_rich_fields() -> None:
    doc = ReviewDocument(
        kind="dor",
        version=1,
        items=["Initial item"],
        user_stories=["As a user, I want fast search"],
        acceptance_criteria=["Search responds in <100ms"],
        scope=["src/search.py"],
        risks_and_dependencies=["Index rebuild lock"],
        source="agent",
    )
    updated = apply_document_feedback(doc, "add: benchmark baseline recorded")
    assert updated.version == 2
    assert updated.user_stories == doc.user_stories
    assert updated.acceptance_criteria == doc.acceptance_criteria
    assert updated.scope == doc.scope
    assert updated.risks_and_dependencies == doc.risks_and_dependencies
    assert updated.source == "agent"
    assert "Benchmark baseline recorded" in updated.items


def test_planning_session_lifecycle_and_prompt(tmp_path: Path) -> None:
    assert load_planning_session(tmp_path, "plan-missing") is None

    session = create_planning_session(
        tmp_path,
        profile=RunProfile.FEATURE,
        intent="Add webhook retries",
        draft_id="plan-abc12345",
    )
    assert session.draft_id == "plan-abc12345"
    assert session.stage == "dor"
    assert session.status == "drafting"
    assert (tmp_path / ".machina" / "planning" / "plan-abc12345.json").is_file()

    reloaded = load_planning_session(tmp_path, "plan-abc12345")
    assert reloaded == session

    initial_prompt = build_planning_agent_prompt(session)
    assert "plan-abc12345" in initial_prompt
    assert "Add webhook retries" in initial_prompt
    assert "feature" in initial_prompt
    assert "machina_publish_planning_doc" in initial_prompt
    assert "machina_get_planning_session" in initial_prompt

    # Publish DoR v1
    s1 = publish_planning_doc(
        tmp_path,
        "plan-abc12345",
        "dor",
        items=["Retry backoff policy defined"],
        user_stories=["As an operator, failed webhooks retry automatically"],
        acceptance_criteria=["Retries 3 times with exponential backoff"],
        scope=["src/webhooks/delivery.py"],
        risks_and_dependencies=["Downstream idempotency keys"],
        change_note="Initial draft",
    )
    assert s1.status == "ready_for_review"
    assert s1.pending_feedback is None
    assert s1.dor is not None
    assert s1.dor.version == 1
    assert s1.dor.source == "agent"
    assert s1.dor.change_notes == ["v1: Initial draft"]

    # Submit feedback -> revising
    s_rev = submit_planning_feedback(tmp_path, "plan-abc12345", "  Include dead-letter queue  ")
    assert s_rev.status == "revising"
    assert s_rev.pending_feedback == "Include dead-letter queue"
    rev_prompt = build_planning_agent_prompt(s_rev, feedback=s_rev.pending_feedback)
    assert "Include dead-letter queue" in rev_prompt
    assert "dor" in rev_prompt

    # Publish DoR v2 clears pending_feedback
    s2 = publish_planning_doc(
        tmp_path,
        "plan-abc12345",
        "dor",
        items=["Retry backoff policy defined", "Dead-letter queue configured"],
        user_stories=s1.dor.user_stories,
        acceptance_criteria=s1.dor.acceptance_criteria,
        scope=s1.dor.scope,
        risks_and_dependencies=s1.dor.risks_and_dependencies,
        change_note="Added DLQ item",
    )
    assert s2.status == "ready_for_review"
    assert s2.pending_feedback is None
    assert s2.dor is not None
    assert s2.dor.version == 2
    assert s2.dor.change_notes == ["v1: Initial draft", "v2: Added DLQ item"]

    # Publish DoD v1
    s3 = publish_planning_doc(
        tmp_path,
        "plan-abc12345",
        "dod",
        items=["Webhook retry tests pass"],
        change_note="Initial DoD",
    )
    assert s3.dod is not None and s3.dod.version == 1

    # Confirm DoR -> stage moves to dod
    s4 = confirm_planning_stage(tmp_path, "plan-abc12345")
    assert s4.stage == "dod"
    assert s4.dor is not None and s4.dor.confirmed is True

    # Confirm DoD -> stage & status become confirmed
    s5 = confirm_planning_stage(tmp_path, "plan-abc12345")
    assert s5.stage == "confirmed"
    assert s5.status == "confirmed"
    assert s5.dod is not None and s5.dod.confirmed is True

    # Save round-trip preserves t3_thread_id
    s5.t3_thread_id = "thread-xyz"
    save_planning_session(tmp_path, s5)
    assert load_planning_session(tmp_path, "plan-abc12345") == s5

    # Missing session raises ValueError
    with pytest.raises(ValueError, match="Planning session not found"):
        publish_planning_doc(tmp_path, "plan-nope", "dor", items=["x"])


def test_format_review_docs_for_prompt_includes_rich_sections() -> None:
    dor = ReviewDocument(
        kind="dor",
        version=2,
        items=["Task DAG has no overlap"],
        user_stories=["As a user, I can export CSV"],
        acceptance_criteria=["Export includes header row"],
        scope=["src/export.py"],
        risks_and_dependencies=["Large datasets may need streaming"],
        source="agent",
    )
    dod = ReviewDocument(
        kind="dod",
        version=1,
        items=["All tests pass"],
        source="agent",
    )
    formatted = format_review_docs_for_prompt(dor, dod)
    assert "Definition of Ready (v2):" in formatted
    assert "User Stories:\n- As a user, I can export CSV" in formatted
    assert "Acceptance Criteria:\n- Export includes header row" in formatted
    assert "Scope:\n- src/export.py" in formatted
    assert "Risks & Dependencies:\n- Large datasets may need streaming" in formatted
    assert "1. Task DAG has no overlap" in formatted
    assert "Definition of Done (v1):\n1. All tests pass" in formatted


def test_build_planning_agent_prompt_instructs_fast_concise_bullets(tmp_path: Path) -> None:
    session = create_planning_session(
        tmp_path,
        profile=RunProfile.FEATURE,
        intent="Add webhook retries",
        draft_id="plan-fast123",
    )
    initial = build_planning_agent_prompt(session)
    assert "1–2 quick lookups" in initial
    assert "under 15 words" in initial
    assert "1 short line" in initial
    assert "2–3 User Stories" in initial
    assert "3–4" in initial
    assert "AC-1:" in initial

    revised = build_planning_agent_prompt(session, feedback="Add retry timeout")
    assert "1–2 quick lookups" in revised
    assert "under 15 words" in revised
    assert "1 short line" in revised
    assert "Add retry timeout" in revised
