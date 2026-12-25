"""Optional LLM planner using any OpenAI-compatible endpoint (LM Studio, Gemini, OpenRouter, Groq)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

from openai import AsyncOpenAI
from pydantic import BaseModel, Field

from machina.models import RunProfile, Story, TaskSpec

_PLANNER_SYSTEM_PROMPT = """You are Machina's Agile Software Factory Planner.
Given a repository file list and a user intent, produce a strict JSON object with:
- "stories": list of {id, title, story_text, acceptance_criteria: [{id, given, when, then}]}
- "contract": markdown string specifying exact function signatures, types, APIs, and error shapes
- "tasks": list of {id, title, description, depends_on: [task_ids], allowed_files: [paths], max_retries: 3}
  Prefer parallelizable DAG waves: independent tasks that touch different files/modules should have no `depends_on` between them and non-overlapping `allowed_files`. Add `depends_on` only for genuine ordering/output or shared-file constraints; never serialize independent work needlessly.
- "holdouts": object mapping holdout test filename (e.g. "test_ac_01.py") to complete test source code
Return ONLY valid JSON with no markdown fences."""


class T3DispatchResult(BaseModel):
    """Result of dispatching a prompt to T3 Code (reusing or starting a thread)."""

    thread_id: str
    reused: bool = False
    fell_back: bool = False


def parse_t3_thread_id(raw_stdout: str) -> str:
    """Extract a T3 Code thread identifier from JSON or plain-text stdout."""
    raw_out = raw_stdout.strip()
    if not raw_out:
        return ""

    def _extract_from_json(candidate: str) -> str | None:
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            return None
        if isinstance(parsed, dict):
            thread_obj = parsed.get("thread")
            nested_id = (
                (thread_obj.get("threadId") or thread_obj.get("id"))
                if isinstance(thread_obj, dict)
                else None
            )
            value = parsed.get("threadId") or parsed.get("id") or nested_id
            if value:
                return str(value)
        return None

    direct = _extract_from_json(raw_out)
    if direct is not None:
        return direct

    lines = [ln.strip() for ln in raw_out.splitlines() if ln.strip()]
    if len(lines) > 1:
        tail = _extract_from_json(lines[-1])
        if tail is not None:
            return tail

    return raw_out


def _t3_rejected_option(proc: subprocess.CompletedProcess[str]) -> bool:
    text = f"{proc.stderr or ''}\n{proc.stdout or ''}".lower()
    return "unknown option" in text or "rejected options" in text


def dispatch_t3_prompt(
    *,
    repo_path: str | Path,
    title: str,
    prompt_text: str,
    existing_thread_id: str | None = None,
    provider: str = "",
    model: str = "",
    thought_level: str | None = None,
    thought_option_id: str = "thought_level",
    timeout: int = 30,
    which_fn: Callable[[str], str | None] | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> T3DispatchResult:
    """Dispatch a prompt to T3 Code, reusing an existing thread with stale-thread fallback."""
    which = which_fn or shutil.which
    runner = run_fn or subprocess.run

    t3_bin = which("t3")
    if not t3_bin:
        raise FileNotFoundError("`t3` CLI not found on PATH.")

    existing = (existing_thread_id or "").strip()
    clean_prov = provider.strip()
    clean_model = model.strip()
    option_id = (thought_option_id or "thought_level").strip() or "thought_level"
    fell_back = False

    def _run_with_optional_thought_level(
        base_cmd: list[str], *, tail: list[str] | None = None, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        def _build(with_option: bool) -> list[str]:
            cmd = list(base_cmd)
            if with_option and thought_level:
                cmd.extend(["--option", f"{option_id}={thought_level}"])
            cmd.append("--json")
            if tail:
                cmd.extend(tail)
            return cmd

        proc = runner(_build(True), **kwargs)
        if proc.returncode != 0 and thought_level and _t3_rejected_option(proc):
            # Model catalogs vary: fall back without the thinking option if T3 rejects it.
            proc = runner(_build(False), **kwargs)
        return proc

    if existing:
        # Reused threads keep their original provider/model unless reconfigured first,
        # so explicitly apply the currently selected provider/model before sending.
        if clean_prov and clean_model:
            configure_base = [
                t3_bin,
                "thread",
                "configure",
                existing,
                "--provider",
                clean_prov,
                "--model",
                clean_model,
            ]
            cfg_proc = _run_with_optional_thought_level(
                configure_base,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=timeout,
            )
            if cfg_proc.returncode != 0:
                fell_back = True
                existing = ""
        if existing:
            send_cmd = [t3_bin, "thread", "send", "--json", existing, "-"]
            send_proc = runner(
                send_cmd,
                input=prompt_text,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=timeout,
            )
            if send_proc.returncode == 0:
                return T3DispatchResult(thread_id=existing, reused=True, fell_back=False)
            fell_back = True

    start_base = [t3_bin, "thread", "start", "--title", title]
    if clean_prov and clean_model:
        start_base.extend(["--provider", clean_prov, "--model", clean_model])

    start_proc = _run_with_optional_thought_level(
        start_base,
        tail=[str(repo_path), "-"],
        input=prompt_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=timeout,
    )
    if start_proc.returncode != 0:
        detail = (start_proc.stderr or start_proc.stdout).strip() or f"exit {start_proc.returncode}"
        raise RuntimeError(detail)

    new_thread_id = parse_t3_thread_id(start_proc.stdout)
    return T3DispatchResult(thread_id=new_thread_id, reused=False, fell_back=fell_back)


class PlanBundle(BaseModel):
    stories: list[Story] = Field(default_factory=list)
    contract: str = ""
    tasks: list[TaskSpec] = Field(default_factory=list)
    holdouts: dict[str, str] = Field(default_factory=dict)


def scan_repo_tree(repo_path: Path, max_files: int = 120) -> list[str]:
    """Return a concise sorted list of tracked/non-ignored relative file paths."""
    if max_files <= 0:
        return []
    repo_path = repo_path.resolve()
    ignored_dirs = {
        ".git",
        ".machina",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
    }
    files: list[str] = []
    for root, dirnames, filenames in os.walk(repo_path):
        dirnames[:] = sorted(d for d in dirnames if d not in ignored_dirs)
        root_path = Path(root)
        for fname in sorted(filenames):
            rel = (root_path / fname).relative_to(repo_path)
            files.append(str(rel))
            if len(files) >= max_files:
                files.sort()
                return files
    files.sort()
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
