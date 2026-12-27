"""Autonomous coding worker loop driven by any OpenAI-compatible model endpoint."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from openai import AsyncOpenAI

from machina.config import run_dir
from machina.engine import MachinaEngine
from machina.graphs.state import TaskGraphState
from machina.graphs.task_graph import build_task_graph, task_thread_id
from machina.models import TaskStatus
from machina.utils import strip_json_fences

_CODER_SYSTEM_PROMPT = """You are Machina's Autonomous Coding Worker.
You are implementing a single task inside an isolated git worktree.
Return ONLY a strict JSON object with:
{
  "files": [
    {"path": "relative/path/to/file.py", "content": "full updated file content"}
  ],
  "summary": "brief description of changes"
}
Do not include markdown fences or commentary outside JSON."""


class AutonomousWorker:
    """Applies LLM-generated edits to a task worktree across bounded DoD retry loops."""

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

    async def implement_task(self, engine: MachinaEngine, state: TaskGraphState) -> None:
        run_id = state["run_id"]
        task_id = state["task_id"]
        wt_path = Path(state["worktree_path"]).resolve()
        repo_path = Path(state["repo_path"]).resolve()

        task = await engine.store.get_task(run_id, task_id)
        if task is None:
            raise ValueError(f"Task {task_id} not found in run {run_id}")

        r_dir = run_dir(repo_path, run_id)
        contract_text = (
            (r_dir / "contract.md").read_text(encoding="utf-8")
            if (r_dir / "contract.md").exists()
            else ""
        )

        file_snippets: list[str] = []
        for rel in task.allowed_files:
            candidate = (wt_path / rel).resolve()
            if candidate.is_file() and str(candidate).startswith(str(wt_path)):
                content = candidate.read_text(encoding="utf-8", errors="replace")
                file_snippets.append(f"--- {rel} ---\n{content}")

        trace = state.get("sanitized_trace", "")
        user_prompt = (
            f"Task {task.id}: {task.title}\n"
            f"Description: {task.description}\n"
            f"Allowed files: {task.allowed_files}\n\n"
            f"Interface Contract:\n{contract_text}\n\n"
            f"Current files:\n" + ("\n\n".join(file_snippets) if file_snippets else "(none)")
        )
        if trace:
            user_prompt += f"\n\nPrevious DoD failure trace (fix all errors):\n{trace}"

        response = await self.client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": _CODER_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.1,
        )
        raw = response.choices[0].message.content or "{}"
        payload = json.loads(strip_json_fences(raw))

        for file_edit in payload.get("files", []):
            rel_path = file_edit["path"]
            content = file_edit["content"]
            target = (wt_path / rel_path).resolve()
            if not str(target).startswith(str(wt_path)):
                raise ValueError(f"Autonomous worker attempted path traversal: {rel_path}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")


async def _execute_autonomous_task(
    engine: MachinaEngine,
    t_graph: Any,
    run: Any,
    task: Any,
    model: str,
) -> tuple[bool, bool]:
    """Run one READY task through the task graph; return `(completed, first_try)`."""
    await engine.store.update_task(
        run.id,
        task.id,
        claimed_by="autonomous",
        model_name=model,
        platform="autonomous",
        status_message="Generating implementation in worktree...",
    )
    config = {"configurable": {"thread_id": task_thread_id(run.id, task.id)}}
    await t_graph.ainvoke(
        {
            "run_id": run.id,
            "task_id": task.id,
            "repo_path": run.repo_path,
            "profile": run.profile.value,
            "integration_branch": run.integration_branch,
            "mode": "autonomous",
            "attempts": task.attempts,
            "max_retries": task.max_retries,
        },
        config=config,
    )
    refreshed = await engine.store.get_task(run.id, task.id)
    if refreshed and refreshed.status == TaskStatus.VERIFIED:
        await engine.merge_task(run.id, task.id)
        return True, refreshed.attempts == 1
    return False, False


async def run_autonomous_sprint(
    engine: MachinaEngine,
    run_id: str,
    worker: AutonomousWorker,
) -> dict[str, Any]:
    """Execute all READY tasks in topological wave order until complete or escalated."""
    run = await engine.store.get_run(run_id)
    if run is None:
        raise ValueError(f"Run not found: {run_id}")

    completed_tasks: list[str] = []
    escalated_tasks: list[str] = []
    first_try_passes = 0

    async def _implementer(state: TaskGraphState) -> None:
        await worker.implement_task(engine, state)

    t_graph = build_task_graph(
        engine.store,
        engine.checkpointer,
        docker_runner=engine.docker_runner,
        autonomous_implementer=_implementer,
    )

    while True:
        tasks = await engine.store.list_tasks(run_id)
        ready = [t for t in tasks if t.status == TaskStatus.READY]
        if not ready:
            break
        for task in ready:
            completed, first_try = await _execute_autonomous_task(
                engine, t_graph, run, task, worker.model
            )
            if completed:
                first_try_passes += int(first_try)
                completed_tasks.append(task.id)
            else:
                escalated_tasks.append(task.id)
        if escalated_tasks:
            break

    final_run = await engine.store.get_run(run_id)
    total = len(completed_tasks) + len(escalated_tasks)
    return {
        "run_id": run_id,
        "status": final_run.status.value if final_run else "unknown",
        "completed_tasks": completed_tasks,
        "escalated_tasks": escalated_tasks,
        "pass_at_1": (first_try_passes / total) if total else 0.0,
        "pass_at_k": (len(completed_tasks) / total) if total else 0.0,
        "pr_url": final_run.pr_url if final_run else None,
    }
