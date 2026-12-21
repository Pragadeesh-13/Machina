"""Interactive planning-stage Definition of Ready & Definition of Done review documents."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from machina.config import run_dir
from machina.models import RunProfile

_REMOVE_PREFIX_RE = re.compile(r"^(?:remove|drop|delete)(?::\s*|\s+)", re.IGNORECASE)
_ADD_PREFIX_RE = re.compile(r"^(?:add|include)(?::\s*|\s+)", re.IGNORECASE)


class ReviewDocument(BaseModel):
    """Editable, versioned Agile review checklist for DoR or DoD."""

    kind: Literal["dor", "dod"]
    version: int = 1
    items: list[str]
    change_notes: list[str] = Field(default_factory=list)
    confirmed: bool = False


def default_dor_document(profile: RunProfile) -> ReviewDocument:
    """Build the default plain-English Definition of Ready checklist for a run profile."""
    items = [
        "The problem, goal, and user value are clearly understood",
        "Work is broken into clear, ordered tasks with no conflicts",
        "Parallel tasks cover separate areas so changes do not collide",
        "Acceptance criteria have verification checks ready before work starts",
    ]
    if profile == RunProfile.BUGFIX:
        items.append("The bug is reproduced with a failing check before applying a fix")
    elif profile == RunProfile.OPTIMIZE:
        items.append("Baseline measurements are captured before optimizing")
    return ReviewDocument(kind="dor", version=1, items=items)


def default_dod_document(profile: RunProfile) -> ReviewDocument:
    """Build the default plain-English Definition of Done checklist for a run profile."""
    items = [
        "Quality & style standards are met with zero linter or type errors",
        "Existing behavior is unbroken across the repository test suite",
        "Every acceptance criterion is verified by automated checks",
        "Changes integrate cleanly with no conflicts or leftover artifacts",
    ]
    if profile == RunProfile.BUGFIX:
        items.append("The previously failing bug check now passes")
    elif profile == RunProfile.OPTIMIZE:
        items.append("Post-change measurements confirm improvement against the baseline")
    return ReviewDocument(kind="dod", version=1, items=items)


def _capitalize_item(text: str) -> str:
    cleaned = text.strip()
    if not cleaned:
        return ""
    if cleaned[0].islower():
        return cleaned[0].upper() + cleaned[1:]
    return cleaned


def apply_document_feedback(doc: ReviewDocument, feedback: str) -> ReviewDocument:
    """Apply user revision feedback to a review document and bump its version.

    Blank or whitespace-only feedback returns the document unchanged.
    Multiple edits may be separated by semicolons or newlines.
    """
    cleaned_feedback = feedback.strip()
    if not cleaned_feedback:
        return doc

    segments = [seg.strip() for seg in re.split(r"[;\r\n]+", cleaned_feedback) if seg.strip()]
    if not segments:
        return doc

    items = list(doc.items)
    for seg in segments:
        remove_match = _REMOVE_PREFIX_RE.match(seg)
        if remove_match:
            target = seg[remove_match.end() :].strip()
            if not target:
                continue
            if target.isdigit():
                idx = int(target)
                if 1 <= idx <= len(items):
                    items.pop(idx - 1)
                continue
            needle = target.lower()
            items = [item for item in items if needle not in item.lower()]
            continue

        add_match = _ADD_PREFIX_RE.match(seg)
        if add_match:
            new_item = _capitalize_item(seg[add_match.end() :])
            if new_item:
                items.append(new_item)
            continue

        new_item = _capitalize_item(seg)
        if new_item:
            items.append(new_item)

    new_version = doc.version + 1
    return ReviewDocument(
        kind=doc.kind,
        version=new_version,
        items=items,
        change_notes=[*doc.change_notes, f"v{new_version}: {cleaned_feedback}"],
        confirmed=False,
    )


def save_review_docs(
    repo_path: Path,
    run_id: str,
    dor: ReviewDocument,
    dod: ReviewDocument,
) -> tuple[Path, Path]:
    """Persist DoR and DoD review documents under the run directory."""
    target_dir = run_dir(repo_path, run_id)
    target_dir.mkdir(parents=True, exist_ok=True)
    dor_path = target_dir / "dor_review.json"
    dod_path = target_dir / "dod_review.json"
    dor_path.write_text(dor.model_dump_json(indent=2), encoding="utf-8")
    dod_path.write_text(dod.model_dump_json(indent=2), encoding="utf-8")
    return dor_path, dod_path


def load_review_docs(
    repo_path: Path,
    run_id: str,
) -> tuple[ReviewDocument | None, ReviewDocument | None]:
    """Load persisted DoR and DoD review documents if present."""
    target_dir = run_dir(repo_path, run_id)
    dor_path = target_dir / "dor_review.json"
    dod_path = target_dir / "dod_review.json"
    dor = (
        ReviewDocument.model_validate_json(dor_path.read_text(encoding="utf-8"))
        if dor_path.is_file()
        else None
    )
    dod = (
        ReviewDocument.model_validate_json(dod_path.read_text(encoding="utf-8"))
        if dod_path.is_file()
        else None
    )
    return dor, dod


def format_review_docs_for_prompt(dor: ReviewDocument, dod: ReviewDocument) -> str:
    """Format confirmed DoR and DoD documents for inclusion in planner/handoff prompts."""
    dor_lines = "\n".join(f"{idx}. {item}" for idx, item in enumerate(dor.items, start=1))
    dod_lines = "\n".join(f"{idx}. {item}" for idx, item in enumerate(dod.items, start=1))
    return (
        f"Definition of Ready (v{dor.version}):\n{dor_lines}\n\n"
        f"Definition of Done (v{dod.version}):\n{dod_lines}"
    )
