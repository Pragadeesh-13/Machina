"""Optional LLM planner using any OpenAI-compatible endpoint (LM Studio, Gemini, OpenRouter, Groq)."""

from __future__ import annotations

import json
import os
from pathlib import Path

from openai import AsyncOpenAI
from pydantic import BaseModel, Field

from machina.models import RunProfile, Story, TaskSpec

_PLANNER_SYSTEM_PROMPT = """You are Machina's Agile Software Factory Planner.
Given a repository file list and a user intent, produce a strict JSON object with:
- "stories": list of {id, title, story_text, acceptance_criteria: [{id, given, when, then}]}
- "contract": markdown string specifying exact function signatures, types, APIs, and error shapes
- "tasks": list of {id, title, description, depends_on: [task_ids], allowed_files: [paths], max_retries: 3}
- "holdouts": object mapping holdout test filename (e.g. "test_ac_01.py") to complete test source code
Return ONLY valid JSON with no markdown fences."""


class PlanBundle(BaseModel):
    stories: list[Story] = Field(default_factory=list)
    contract: str = ""
    tasks: list[TaskSpec] = Field(default_factory=list)
    holdouts: dict[str, str] = Field(default_factory=dict)


def scan_repo_tree(repo_path: Path, max_files: int = 120) -> list[str]:
    """Return a concise sorted list of tracked/non-ignored relative file paths."""
    repo_path = repo_path.resolve()
    ignored_dirs = {".git", ".machina", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"}
    files: list[str] = []
    for path in sorted(repo_path.rglob("*")):
        if len(files) >= max_files:
            break
        if path.is_dir():
            continue
        rel = path.relative_to(repo_path)
        if any(part in ignored_dirs for part in rel.parts):
            continue
        files.append(str(rel))
    return files


def _strip_json_fences(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 2:
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


class LLMPlanner:
    """Generates Stories, ACs, Interface Contract, Task DAG, and Holdout Tests via OpenAI-compatible API."""

    def __init__(
        self,
        *,
        model: str,
        base_url: str | None = None,
        api_key: str | None = None,
        client: AsyncOpenAI | None = None,
    ) -> None:
        self.model = model
        self.client = client or AsyncOpenAI(
            base_url=base_url or os.environ.get("MACHINA_LLM_BASE_URL", "http://localhost:1234/v1"),
            api_key=api_key or os.environ.get("MACHINA_LLM_API_KEY", "lm-studio"),
        )

    async def generate_plan(
        self,
        *,
        repo_path: Path,
        profile: RunProfile,
        intent: str,
    ) -> PlanBundle:
        files = scan_repo_tree(repo_path)
        user_prompt = (
            f"Profile: {profile.value}\n"
            f"Intent:\n{intent}\n\n"
            f"Repository files ({len(files)} shown):\n"
            + "\n".join(f"- {f}" for f in files)
        )
        response = await self.client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": _PLANNER_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.1,
        )
        raw = response.choices[0].message.content or "{}"
        payload = json.loads(_strip_json_fences(raw))

        stories = [
            Story.model_validate({**s, "run_id": s.get("run_id", "pending")})
            for s in payload.get("stories", [])
        ]
        tasks = [TaskSpec.model_validate(t) for t in payload.get("tasks", [])]
        return PlanBundle(
            stories=stories,
            contract=payload.get("contract", ""),
            tasks=tasks,
            holdouts=payload.get("holdouts", {}),
        )
