"""Unit tests for planning-stage DoR & DoD review documents."""

from __future__ import annotations

from pathlib import Path

from machina.models import RunProfile
from machina.planning_docs import (
    apply_document_feedback,
    default_dod_document,
    default_dor_document,
    format_review_docs_for_prompt,
    load_review_docs,
    save_review_docs,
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
