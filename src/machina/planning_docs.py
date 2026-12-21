"""Interactive planning-stage Definition of Ready & Definition of Done review documents."""

from __future__ import annotations

import re
import uuid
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
    user_stories: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    scope: list[str] = Field(default_factory=list)
    risks_and_dependencies: list[str] = Field(default_factory=list)
    source: Literal["default", "agent", "user"] = "default"
    change_notes: list[str] = Field(default_factory=list)
    confirmed: bool = False


class PlanningSession(BaseModel):
    """Persisted interactive planning session coordinated with T3 Code via MCP."""

    draft_id: str
    repo_path: str
    profile: RunProfile
    intent: str
    stage: Literal["dor", "dod", "confirmed", "cancelled"] = "dor"
    status: Literal["drafting", "ready_for_review", "revising", "confirmed", "cancelled"] = (
        "drafting"
    )
    dor: ReviewDocument | None = None
    dod: ReviewDocument | None = None
    pending_feedback: str | None = None
    t3_thread_id: str | None = None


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
        user_stories=list(doc.user_stories),
        acceptance_criteria=list(doc.acceptance_criteria),
        scope=list(doc.scope),
        risks_and_dependencies=list(doc.risks_and_dependencies),
        source=doc.source,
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


def _format_doc_for_prompt(title: str, doc: ReviewDocument) -> str:
    sections: list[str] = [f"{title} (v{doc.version}):"]
    if doc.user_stories:
        stories = "\n".join(f"- {item}" for item in doc.user_stories)
        sections.append(f"User Stories:\n{stories}")
    if doc.acceptance_criteria:
        acs = "\n".join(f"- {item}" for item in doc.acceptance_criteria)
        sections.append(f"Acceptance Criteria:\n{acs}")
    if doc.scope:
        scope_lines = "\n".join(f"- {item}" for item in doc.scope)
        sections.append(f"Scope:\n{scope_lines}")
    if doc.risks_and_dependencies:
        risks = "\n".join(f"- {item}" for item in doc.risks_and_dependencies)
        sections.append(f"Risks & Dependencies:\n{risks}")
    item_lines = "\n".join(f"{idx}. {item}" for idx, item in enumerate(doc.items, start=1))
    if item_lines:
        sections.append(item_lines)
    return "\n".join(sections)


def format_review_docs_for_prompt(dor: ReviewDocument, dod: ReviewDocument) -> str:
    """Format confirmed DoR and DoD documents for inclusion in planner/handoff prompts."""
    return (
        f"{_format_doc_for_prompt('Definition of Ready', dor)}\n\n"
        f"{_format_doc_for_prompt('Definition of Done', dod)}"
    )


def _planning_session_path(repo_path: Path, draft_id: str) -> Path:
    return repo_path / ".machina" / "planning" / f"{draft_id}.json"


def save_planning_session(repo_path: Path, session: PlanningSession) -> Path:
    """Persist a PlanningSession JSON file under `.machina/planning/<draft_id>.json`."""
    path = _planning_session_path(repo_path, session.draft_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(session.model_dump_json(indent=2), encoding="utf-8")
    return path


def load_planning_session(repo_path: Path, draft_id: str) -> PlanningSession | None:
    """Load a persisted PlanningSession if present, else return None."""
    path = _planning_session_path(repo_path, draft_id)
    if not path.is_file():
        return None
    return PlanningSession.model_validate_json(path.read_text(encoding="utf-8"))


def create_planning_session(
    repo_path: Path,
    *,
    profile: RunProfile,
    intent: str,
    draft_id: str | None = None,
) -> PlanningSession:
    """Create and persist a new interactive planning session for T3 Code."""
    resolved_id = draft_id or f"plan-{uuid.uuid4().hex[:8]}"
    session = PlanningSession(
        draft_id=resolved_id,
        repo_path=str(repo_path.resolve()),
        profile=profile,
        intent=intent,
    )
    save_planning_session(repo_path, session)
    return session


def publish_planning_doc(
    repo_path: Path,
    draft_id: str,
    kind: Literal["dor", "dod"],
    *,
    items: list[str],
    user_stories: list[str] | None = None,
    acceptance_criteria: list[str] | None = None,
    scope: list[str] | None = None,
    risks_and_dependencies: list[str] | None = None,
    change_note: str | None = None,
) -> PlanningSession:
    """Publish a new version of the DoR or DoD document for a planning session."""
    session = load_planning_session(repo_path, draft_id)
    if session is None:
        raise ValueError(f"Planning session not found: {draft_id}")

    prev = session.dor if kind == "dor" else session.dod
    new_version = 1 if prev is None else prev.version + 1
    notes = list(prev.change_notes) if prev is not None else []
    if change_note and change_note.strip():
        notes.append(f"v{new_version}: {change_note.strip()}")

    doc = ReviewDocument(
        kind=kind,
        version=new_version,
        items=list(items),
        user_stories=list(user_stories) if user_stories is not None else [],
        acceptance_criteria=list(acceptance_criteria) if acceptance_criteria is not None else [],
        scope=list(scope) if scope is not None else [],
        risks_and_dependencies=(
            list(risks_and_dependencies) if risks_and_dependencies is not None else []
        ),
        source="agent",
        change_notes=notes,
        confirmed=False,
    )
    if kind == "dor":
        session.dor = doc
    else:
        session.dod = doc
    session.pending_feedback = None
    session.status = "ready_for_review"
    save_planning_session(repo_path, session)
    return session


def submit_planning_feedback(
    repo_path: Path,
    draft_id: str,
    feedback: str,
) -> PlanningSession:
    """Record user revision feedback on a planning session and mark it revising."""
    session = load_planning_session(repo_path, draft_id)
    if session is None:
        raise ValueError(f"Planning session not found: {draft_id}")
    session.pending_feedback = feedback.strip()
    session.status = "revising"
    save_planning_session(repo_path, session)
    return session


def confirm_planning_stage(repo_path: Path, draft_id: str) -> PlanningSession:
    """Confirm the current planning stage (`dor` -> `dod`, `dod` -> `confirmed`)."""
    session = load_planning_session(repo_path, draft_id)
    if session is None:
        raise ValueError(f"Planning session not found: {draft_id}")
    if session.stage == "dor":
        if session.dor is not None:
            session.dor.confirmed = True
        session.stage = "dod"
    elif session.stage == "dod":
        if session.dod is not None:
            session.dod.confirmed = True
        session.stage = "confirmed"
        session.status = "confirmed"
    save_planning_session(repo_path, session)
    return session


def build_planning_agent_prompt(
    session: PlanningSession,
    *,
    feedback: str | None = None,
) -> str:
    """Build a prompt instructing T3 Code to draft or revise DoR/DoD via Machina MCP."""
    concise_rules = (
        "Speed & conciseness rules (STRICT):\n"
        "- Be fast and concise: do at most 1–2 quick lookups (do NOT exhaustively read large files).\n"
        "- Keep every single bullet to 1 short line (under 15 words) — no multi-sentence paragraphs.\n"
        "- Limits: max 2–3 User Stories, 3–4 crisp Acceptance Criteria (`AC-1: ...`), "
        "2–3 short Scope entries (`file.py — short role`), 2–3 short Risks, "
        "and 3–4 concise Readiness/Done checklist items.\n\n"
    )
    if feedback and feedback.strip():
        cleaned = feedback.strip()
        return (
            f"You are revising a Machina planning document in `{session.repo_path}`.\n\n"
            f"Draft ID: `{session.draft_id}`\n"
            f"Profile: `{session.profile.value}`\n"
            f"Original request: {session.intent}\n"
            f"Current stage: `{session.stage}`\n"
            f"User requested change: {cleaned}\n\n"
            f"{concise_rules}"
            "Instructions:\n"
            f"1. Call `machina_get_planning_session(repo_path=\"{session.repo_path}\", "
            f"draft_id=\"{session.draft_id}\")` to inspect the latest drafted documents.\n"
            "2. Do at most 1–2 quick lookups if needed so your revision is grounded in the codebase.\n"
            f"3. Call `machina_publish_planning_doc` with `repo_path=\"{session.repo_path}\"`, "
            f"`draft_id=\"{session.draft_id}\"`, `kind=\"{session.stage}\"`, updated `items`, "
            "and updated `user_stories`, `acceptance_criteria`, `scope`, `risks_and_dependencies`, "
            "plus a concise `change_note` summarizing the revision."
        )

    return (
        f"You are drafting tailored Agile planning documents for Machina in `{session.repo_path}`.\n\n"
        f"Draft ID: `{session.draft_id}`\n"
        f"Profile: `{session.profile.value}`\n"
        f"Request: {session.intent}\n\n"
        f"{concise_rules}"
        "Instructions:\n"
        "1. Do at most 1–2 quick lookups in "
        f"`{session.repo_path}` to identify key files (do NOT exhaustively read large files).\n"
        f"2. Optionally call `machina_get_planning_session(repo_path=\"{session.repo_path}\", "
        f"draft_id=\"{session.draft_id}\")` to verify session state.\n"
        "3. Call `machina_publish_planning_doc` with "
        f"`repo_path=\"{session.repo_path}\"`, `draft_id=\"{session.draft_id}\"`, `kind=\"dor\"` "
        "to publish a concise Definition of Ready including `user_stories` (max 2–3), "
        "`acceptance_criteria` (3–4 `AC-1: ...`), `scope` (2–3 `file.py — short role`), "
        "`risks_and_dependencies` (2–3), and `items` (3–4).\n"
        "4. Call `machina_publish_planning_doc` with "
        f"`repo_path=\"{session.repo_path}\"`, `draft_id=\"{session.draft_id}\"`, `kind=\"dod\"` "
        "to publish a concise Definition of Done including `items` (3–4) and any relevant "
        "`acceptance_criteria`."
    )
