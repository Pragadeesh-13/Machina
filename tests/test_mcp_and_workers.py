"""Tests for FastMCP server tools, LLMPlanner, and AutonomousWorker."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from machina.mcp_server import mcp
from machina.models import (
    GateRunRecord,
    RunProfile,
    RunRecord,
    RunStatus,
    Story,
    TaskRecord,
    TaskSpec,
)
from machina.workers.planner import LLMPlanner


class _FakeCompletions:
    def __init__(self, content: str) -> None:
        self._content = content

    async def create(self, **kwargs: object) -> object:
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=self._content))]
        )


class _FakeOpenAIClient:
    def __init__(self, content: str) -> None:
        self.chat = SimpleNamespace(completions=_FakeCompletions(content))


class InMemoryStore:
    """Lightweight in-memory store matching MachinaStore's async interface for fast unit tests."""

    def __init__(self) -> None:
        self.runs: dict[str, RunRecord] = {}
        self.stories: dict[str, list[Story]] = {}
        self.tasks: dict[str, dict[str, TaskRecord]] = {}
        self.gates: dict[str, list[GateRunRecord]] = {}
        self.events: dict[str, list[dict[str, object]]] = {}

    async def create_run(self, run: RunRecord) -> RunRecord:
        self.runs[run.id] = run
        return run

    async def get_run(self, run_id: str) -> RunRecord | None:
        return self.runs.get(run_id)

    async def list_runs(self, limit: int = 20) -> list[RunRecord]:
        return list(self.runs.values())[:limit]

    async def update_run_status(self, run_id: str, status: RunStatus) -> None:
        self.runs[run_id] = self.runs[run_id].model_copy(update={"status": status})

    async def update_run_metrics(self, run_id: str, metrics: dict[str, object]) -> None:
        self.runs[run_id] = self.runs[run_id].model_copy(update={"baseline_metrics": metrics})

    async def set_run_pr_url(self, run_id: str, pr_url: str) -> None:
        self.runs[run_id] = self.runs[run_id].model_copy(update={"pr_url": pr_url})

    async def delete_run(self, run_id: str) -> None:
        self.runs.pop(run_id, None)
        self.stories.pop(run_id, None)
        self.tasks.pop(run_id, None)
        self.gates.pop(run_id, None)
        self.events.pop(run_id, None)

    async def upsert_stories(self, run_id: str, stories: list[Story]) -> None:
        self.stories[run_id] = stories

    async def list_stories(self, run_id: str) -> list[Story]:
        return self.stories.get(run_id, [])

    async def create_tasks(self, run_id: str, tasks: list[TaskSpec]) -> list[TaskRecord]:
        created = [
            TaskRecord(run_id=run_id, **t.model_dump())
            for t in tasks
        ]
        self.tasks[run_id] = {t.id: t for t in created}
        return created

    async def get_task(self, run_id: str, task_id: str) -> TaskRecord | None:
        return self.tasks.get(run_id, {}).get(task_id)

    async def list_tasks(self, run_id: str) -> list[TaskRecord]:
        return list(self.tasks.get(run_id, {}).values())

    async def update_task(self, run_id: str, task_id: str, **kwargs: object) -> TaskRecord | None:
        t = self.tasks[run_id][task_id]
        updates = {k: v for k, v in kwargs.items() if v is not None}
        updated = t.model_copy(update=updates)
        self.tasks[run_id][task_id] = updated
        return updated

    async def record_gate_run(self, gate: GateRunRecord) -> GateRunRecord:
        self.gates.setdefault(gate.run_id, []).insert(0, gate)
        return gate

    async def list_gate_runs(
        self, run_id: str, task_id: str | None = None
    ) -> list[GateRunRecord]:
        items = self.gates.get(run_id, [])
        if task_id is None:
            return items
        return [g for g in items if g.task_id == task_id]

    async def get_latest_gate_run(
        self, run_id: str, task_id: str | None = None
    ) -> GateRunRecord | None:
        items = await self.list_gate_runs(run_id, task_id=task_id)
        return items[0] if items else None

    async def append_event(
        self,
        run_id: str,
        event_type: str,
        payload: dict[str, object] | None = None,
        task_id: str | None = None,
    ) -> object:
        ev = SimpleNamespace(
            id=len(self.events.get(run_id, [])) + 1,
            run_id=run_id,
            task_id=task_id,
            event_type=event_type,
            payload=payload or {},
            model_dump=lambda mode="json": {
                "id": 1,
                "run_id": run_id,
                "task_id": task_id,
                "event_type": event_type,
                "payload": payload or {},
            },
        )
        self.events.setdefault(run_id, []).insert(0, ev)
        return ev

    async def list_events(self, run_id: str, limit: int = 100) -> list[object]:
        return self.events.get(run_id, [])[:limit]


@pytest.mark.asyncio
async def test_fastmcp_registers_all_8_tools() -> None:
    tools = await mcp.list_tools()
    tool_names = {t.name for t in tools}
    expected = {
        "machina_submit_plan",
        "machina_get_dor_status",
        "machina_status",
        "machina_claim_task",
        "machina_verify_task",
        "machina_merge_task",
        "machina_get_trace",
        "machina_release_task",
    }
    assert expected.issubset(tool_names)


@pytest.mark.asyncio
async def test_llm_planner_parses_plan_bundle(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("print('hi')\n", encoding="utf-8")
    payload = {
        "stories": [
            {
                "id": "S1",
                "title": "Add multiply",
                "story_text": "As a user, I want multiply(), so that I can compute products.",
                "acceptance_criteria": [
                    {"id": "AC-1", "given": "2 and 3", "when": "multiply(2,3)", "then": "returns 6"}
                ],
            }
        ],
        "contract": "def multiply(a: int, b: int) -> int",
        "tasks": [
            {"id": "T1", "title": "Implement multiply", "depends_on": [], "allowed_files": ["app.py"]}
        ],
        "holdouts": {"test_ac_1.py": "from app import multiply\ndef test_m(): assert multiply(2, 3) == 6\n"},
    }
    planner = LLMPlanner(
        model="test-model",
        client=_FakeOpenAIClient(json.dumps(payload)),  # type: ignore[arg-type]
    )
    bundle = await planner.generate_plan(
        repo_path=tmp_path,
        profile=RunProfile.FEATURE,
        intent="Add multiply function",
    )
    assert len(bundle.stories) == 1
    assert len(bundle.tasks) == 1
    assert "test_ac_1.py" in bundle.holdouts
