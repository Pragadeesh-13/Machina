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
from machina.workers.planner import (
    LLMPlanner,
    T3DispatchResult,
    dispatch_t3_prompt,
    parse_t3_thread_id,
    scan_repo_tree,
)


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
async def test_fastmcp_registers_all_tools() -> None:
    tools = await mcp.list_tools()
    tool_names = {t.name for t in tools}
    expected = {
        "machina_submit_plan",
        "machina_get_dor_status",
        "machina_status",
        "machina_claim_task",
        "machina_report_status",
        "machina_complete_fast_run",
        "machina_fast_status",
        "machina_plan_task",
        "machina_log_output",
        "machina_verify_task",
        "machina_merge_task",
        "machina_get_trace",
        "machina_release_task",
        "machina_get_planning_session",
        "machina_publish_planning_doc",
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


def test_parse_t3_thread_id_formats() -> None:
    assert parse_t3_thread_id('{"threadId": "thr-1"}') == "thr-1"
    assert parse_t3_thread_id('{"id": "thr-2"}') == "thr-2"
    assert parse_t3_thread_id('{"thread": {"id": "thr-3"}}') == "thr-3"
    assert parse_t3_thread_id('warning line\n{"threadId": "thr-4"}\n') == "thr-4"
    assert parse_t3_thread_id("  plain-thread-id \n") == "plain-thread-id"
    assert parse_t3_thread_id("   ") == ""


def test_dispatch_t3_prompt_start_reuse_and_stale_fallback(tmp_path: Path) -> None:
    import subprocess

    calls: list[tuple[list[str], dict[str, object]]] = []

    def _fake_which(name: str) -> str | None:
        return "/fake/t3" if name == "t3" else None

    def _run_start(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((list(cmd), dict(kwargs)))
        return subprocess.CompletedProcess(cmd, 0, stdout='{"threadId": "thr-new-1"}', stderr="")

    res_start = dispatch_t3_prompt(
        repo_path=tmp_path,
        title="[plan] Fast run",
        prompt_text="Line 1\nLine 2",
        provider="antigravity",
        model="gemini-4-neon",
        thought_level="low",
        which_fn=_fake_which,
        run_fn=_run_start,
    )
    assert res_start == T3DispatchResult(thread_id="thr-new-1", reused=False, fell_back=False)
    assert len(calls) == 1
    assert calls[0][0] == [
        "/fake/t3",
        "thread",
        "start",
        "--title",
        "[plan] Fast run",
        "--provider",
        "antigravity",
        "--model",
        "gemini-4-neon",
        "--option",
        "thought_level=low",
        "--json",
        str(tmp_path),
        "-",
    ]
    assert calls[0][1]["input"] == "Line 1\nLine 2"
    assert calls[0][1]["encoding"] == "utf-8"

    calls.clear()

    def _run_reuse(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((list(cmd), dict(kwargs)))
        return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}', stderr="")

    res_reuse = dispatch_t3_prompt(
        repo_path=tmp_path,
        title="[plan:dor] Revision",
        prompt_text="Add AC-5",
        existing_thread_id="thr-new-1",
        provider="antigravity",
        model="gemini-4-neon",
        thought_level="low",
        which_fn=_fake_which,
        run_fn=_run_reuse,
    )
    assert res_reuse == T3DispatchResult(thread_id="thr-new-1", reused=True, fell_back=False)
    assert len(calls) == 2
    assert calls[0][0] == [
        "/fake/t3",
        "thread",
        "configure",
        "thr-new-1",
        "--provider",
        "antigravity",
        "--model",
        "gemini-4-neon",
        "--option",
        "thought_level=low",
        "--json",
    ]
    assert calls[1][0] == ["/fake/t3", "thread", "send", "--json", "thr-new-1", "-"]
    assert calls[1][1]["input"] == "Add AC-5"

    calls.clear()

    def _run_stale(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((list(cmd), dict(kwargs)))
        if cmd[1:3] in (["thread", "configure"], ["thread", "send"]):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="thread not found")
        return subprocess.CompletedProcess(cmd, 0, stdout='{"threadId": "thr-fallback-2"}', stderr="")

    res_fb = dispatch_t3_prompt(
        repo_path=tmp_path,
        title="[plan:dor] Revision",
        prompt_text="Add AC-6",
        existing_thread_id="thr-expired",
        provider="codex",
        model="gpt-6-luna",
        which_fn=_fake_which,
        run_fn=_run_stale,
    )
    assert res_fb == T3DispatchResult(thread_id="thr-fallback-2", reused=False, fell_back=True)
    assert len(calls) == 2
    assert calls[0][0][:5] == ["/fake/t3", "thread", "configure", "thr-expired", "--provider"]
    assert calls[1][0][:4] == ["/fake/t3", "thread", "start", "--title"]

    with pytest.raises(FileNotFoundError):
        dispatch_t3_prompt(
            repo_path=tmp_path,
            title="t",
            prompt_text="p",
            which_fn=lambda _: None,
            run_fn=_run_start,
        )


def test_dispatch_t3_prompt_uses_dynamic_thinking_option_id(tmp_path: Path) -> None:
    import subprocess

    calls: list[tuple[list[str], dict[str, object]]] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((list(cmd), dict(kwargs)))
        return subprocess.CompletedProcess(cmd, 0, stdout='{"threadId": "thr-open"}', stderr="")

    res = dispatch_t3_prompt(
        repo_path=tmp_path,
        title="OpenCode reasoning",
        prompt_text="build",
        provider="opencode",
        model="opencode-go/deepseek-v4.1-flash",
        thought_option_id="variant",
        thought_level="t3:default",
        which_fn=lambda name: "/fake/t3" if name == "t3" else None,
        run_fn=_fake_run,
    )
    assert res.thread_id == "thr-open"
    cmd = calls[0][0]
    option_idx = cmd.index("--option")
    assert cmd[option_idx + 1] == "variant=t3:default"


def test_dispatch_t3_prompt_raises_on_rejected_thinking_option(
    tmp_path: Path,
) -> None:
    import subprocess

    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        calls.append(list(cmd))
        return subprocess.CompletedProcess(
            cmd,
            1,
            stdout="",
            stderr=(
                "Model x on provider opencode rejected options: "
                "Unknown option thought_level; supported options: variant."
            ),
        )

    with pytest.raises(RuntimeError, match="Unknown option thought_level"):
        dispatch_t3_prompt(
            repo_path=tmp_path,
            title="Fallback option",
            prompt_text="build",
            provider="opencode",
            model="opencode-go/deepseek-v4.1-flash",
            thought_option_id="thought_level",
            thought_level="medium",
            which_fn=lambda name: "/fake/t3" if name == "t3" else None,
            run_fn=_fake_run,
        )
    assert len(calls) == 1
    assert "--option" in calls[0]


def test_scan_repo_tree_prunes_ignored_directories(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# hi\n", encoding="utf-8")

    for ignored in (".git", ".machina", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"):
        d = tmp_path / ignored / "deep"
        d.mkdir(parents=True)
        for i in range(15):
            (d / f"file_{i}.py").write_text("ignored\n", encoding="utf-8")

    files = scan_repo_tree(tmp_path, max_files=50)
    assert len(files) == 2
    assert any(f.endswith("README.md") for f in files)
    assert any(f.endswith("main.py") for f in files)
    assert all(
        not any(part in Path(f).parts for part in (".git", ".machina", ".venv", "node_modules"))
        for f in files
    )
    assert scan_repo_tree(tmp_path, max_files=1) == [files[0]]
    assert scan_repo_tree(tmp_path, max_files=0) == []


def test_build_merge_conflict_prompt_includes_files_and_rules() -> None:
    from machina.workers.t3_prompts import build_merge_conflict_prompt

    prompt = build_merge_conflict_prompt(
        run_id="run-abc",
        task_id="T2",
        worktree_path="/tmp/wt/T2",
        integration_branch="feat/ask-mode",
        conflict_files=["tests/test_demos.py", "tests/test_mcp_and_workers.py"],
        allowed_files=["src/machina/t3_threads.py"],
        contract="Preserve public API",
        previous_error="Unresolved markers in tests/test_demos.py",
    )
    assert "tests/test_demos.py" in prompt
    assert "tests/test_mcp_and_workers.py" in prompt
    assert "feat/ask-mode" in prompt
    assert "git merge --abort" in prompt
    assert "Unresolved markers in tests/test_demos.py" in prompt
