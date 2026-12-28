"""Unit tests for modularized CLI, MCP server, DockerRunner, and DemoSandbox helpers (T4)."""

from __future__ import annotations

import io
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from machina import cli as cli_mod
from machina import mcp_server
from machina.config import DockerConfig
from machina.models import RunProfile, RunRecord, RunStatus
from machina.sandbox import demo_sandbox, docker_runner
from machina.sandbox.docker_runner import (
    DockerRunner,
    DockerUnavailableError,
    ReadinessProbeCache,
)

runner = CliRunner()


# ---------------------------------------------------------------------------
# CLI helpers and commands
# ---------------------------------------------------------------------------


def test_terminate_process_handles_exited_graceful_and_timeout() -> None:
    class _FakeProc:
        def __init__(self, *, poll_val: int | None, timeout_wait: bool = False) -> None:
            self._poll = poll_val
            self._timeout_wait = timeout_wait
            self.terminated = False
            self.killed = False
            self.waited_timeout: float | None = None

        def poll(self) -> int | None:
            return self._poll

        def terminate(self) -> None:
            self.terminated = True

        def wait(self, timeout: float | None = None) -> int:
            self.waited_timeout = timeout
            if self._timeout_wait:
                raise subprocess.TimeoutExpired(cmd=["x"], timeout=timeout or 0)
            return 0

        def kill(self) -> None:
            self.killed = True

    already_done = _FakeProc(poll_val=0)
    cli_mod._terminate_process(already_done)  # type: ignore[arg-type]
    assert not already_done.terminated
    assert not already_done.killed

    graceful = _FakeProc(poll_val=None)
    cli_mod._terminate_process(graceful, timeout=1.5)  # type: ignore[arg-type]
    assert graceful.terminated is True
    assert graceful.waited_timeout == 1.5
    assert graceful.killed is False

    stubborn = _FakeProc(poll_val=None, timeout_wait=True)
    cli_mod._terminate_process(stubborn, timeout=0.5)  # type: ignore[arg-type]
    assert stubborn.terminated is True
    assert stubborn.killed is True


def test_cli_text_and_resume_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_mod.sys, "stdin", io.StringIO("  from stdin \n"))
    assert cli_mod._resolve_stdin_or_text("-") == "from stdin"
    assert cli_mod._resolve_stdin_or_text("literal text") == "literal text"

    spec_file = tmp_path / "spec.md"
    spec_file.write_text("Spec from file", encoding="utf-8")
    assert cli_mod._resolve_spec_intent("") == ""
    assert cli_mod._resolve_spec_intent(str(spec_file)) == "Spec from file"
    assert cli_mod._resolve_spec_intent("inline spec") == "inline spec"

    assert cli_mod._resolve_resume_decision(" APPROVE ") == {"approved": True}
    assert cli_mod._resolve_resume_decision("confirm") == {"approved": True}
    assert cli_mod._resolve_resume_decision("reject") == {"approved": False, "action": "abort"}
    assert cli_mod._resolve_resume_decision("retry") == {"action": "retry"}
    assert cli_mod._resolve_resume_decision("abort") == {"action": "abort"}
    with pytest.raises(ValueError, match="Unknown --resume"):
        cli_mod._resolve_resume_decision("bogus")


def test_cli_doctor_renders_gracefully_when_services_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from machina import setup as setup_mod

    monkeypatch.setattr(
        DockerRunner,
        "ensure_available",
        lambda self, force_refresh=False: (_ for _ in ()).throw(
            DockerUnavailableError("daemon offline")
        ),
    )

    async def _fail_connect(*args: object, **kwargs: object) -> object:
        raise OSError("pg down")

    monkeypatch.setattr(cli_mod.psycopg.AsyncConnection, "connect", _fail_connect)
    monkeypatch.setattr(setup_mod, "find_t3_binary", lambda: None)
    monkeypatch.setattr(setup_mod, "is_t3_mcp_configured", lambda name="machina": (False, "not set"))
    monkeypatch.setattr(setup_mod, "docker_image_exists", lambda img: False)

    result = runner.invoke(cli_mod.app, ["doctor", str(tmp_path)])
    assert result.exit_code == 0
    assert "Machina Environment Check" in result.stdout
    assert "UNAVAILABLE" in result.stdout


def test_cli_run_and_orchestrate_preserve_no_timeout_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # autonomous=False exits 0 cleanly
    with pytest.raises(cli_mod.typer.Exit) as exc_info:
        cli_mod.run_autonomous("run-1", autonomous=False)
    assert exc_info.value.exit_code == 0

    # unknown engine exits 2
    bad_eng = runner.invoke(cli_mod.app, ["run", "run-1", "--engine", "unknown"])
    assert bad_eng.exit_code == 2

    # run --engine t3 forwards timeout_seconds=None by default
    captured: dict[str, Any] = {}

    async def _fake_run_t3_sprint(engine_obj: Any, run_id: str, **kwargs: Any) -> dict[str, object]:
        captured["run_id"] = run_id
        captured.update(kwargs)
        return {"run_id": run_id, "status": "completed", "orchestrator_workers": {}, "task_results": []}

    monkeypatch.setattr(cli_mod, "run_t3_sprint", _fake_run_t3_sprint)
    monkeypatch.setattr(
        cli_mod,
        "_run_with_engine",
        lambda fn, setup=False, database_url=None: cli_mod.asyncio.run(fn(object())),
    )

    ok_run = runner.invoke(cli_mod.app, ["run", "run-42"])
    assert ok_run.exit_code == 0
    assert captured["run_id"] == "run-42"
    assert captured["timeout_seconds"] is None

    # orchestrate also forwards timeout_seconds=None by default
    captured.clear()
    ok_orch = runner.invoke(cli_mod.app, ["orchestrate", "run-99", "--spec", "Build it"])
    assert ok_orch.exit_code == 0
    assert captured["run_id"] == "run-99"
    assert captured["timeout_seconds"] is None

    # orchestrate without run_id and without --spec fails with exit 1
    no_spec = runner.invoke(cli_mod.app, ["orchestrate"])
    assert no_spec.exit_code == 1
    assert "Provide --spec" in no_spec.stdout


# ---------------------------------------------------------------------------
# MCP server payload coercion & run lookup helpers
# ---------------------------------------------------------------------------


def test_mcp_coercion_helpers_boundaries() -> None:
    assert mcp_server._first_non_empty(None, "", "  ", "hello", "world") == "hello"
    assert mcp_server._first_non_empty(None, "   ", default="fallback") == "fallback"
    assert mcp_server._first_line_snippet(None) == ""
    assert mcp_server._first_line_snippet("   ") == ""
    assert mcp_server._first_line_snippet("First line\nSecond line", max_len=5) == "First"

    story = mcp_server._coerce_story_payload(
        {
            "description": "Line one of story\nMore details",
            "acceptance_criteria": [
                {"id": "AC-1", "given": "g", "when": "w", "then": "t"}
            ],
        },
        index=2,
    )
    assert story.id == "US-2"
    assert story.title == "Line one of story"
    assert story.story_text == "Line one of story\nMore details"
    assert len(story.acceptance_criteria) == 1

    story_min = mcp_server._coerce_story_payload({}, index=3)
    assert story_min.id == "US-3"
    assert story_min.title == "Story 3"
    assert story_min.story_text == "Story 3"

    task = mcp_server._coerce_task_payload(
        {"summary": "Refactor CLI", "max_retries": 9, "allowed_files": ["src/machina/cli.py"]},
        index=4,
    )
    assert task.id == "T4"
    assert task.title == "Refactor CLI"
    assert task.max_retries == 0

    profile, stories, tasks = mcp_server._coerce_plan_payload(
        "bugfix",
        [{"title": "Fix bug"}],
        [{"description": "Patch the handler\nExtra"}],
    )
    assert profile is RunProfile.BUGFIX
    assert stories[0].id == "US-1"
    assert tasks[0].id == "T1"
    assert tasks[0].title == "Patch the handler"

    with pytest.raises(ValueError):
        mcp_server._coerce_plan_payload("invalid-profile", [], [])


@pytest.mark.asyncio
async def test_mcp_submit_plan_and_require_run(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: dict[str, Any] = {}

    class _FakeStore:
        async def get_run(self, run_id: str) -> RunRecord | None:
            if run_id == "run-exists":
                return RunRecord(
                    id="run-exists",
                    repo_path="/tmp/repo",
                    profile=RunProfile.FEATURE,
                    base_commit="abc",
                    integration_branch="machina/test",
                    status=RunStatus.AWAITING_APPROVAL,
                )
            return None

        async def list_gate_runs(self, run_id: str) -> list[Any]:
            return []

    class _FakeEngine:
        store = _FakeStore()

        async def submit_plan(self, **kwargs: Any) -> dict[str, Any]:
            recorded.update(kwargs)
            return {"run_id": kwargs.get("run_id") or "run-new", "status": "awaiting_approval"}

    async def _fake_with_engine(fn: Any) -> Any:
        return await fn(_FakeEngine())

    monkeypatch.setattr(mcp_server, "_with_engine", _fake_with_engine)

    res = await mcp_server.machina_submit_plan(
        repo_path="/tmp/repo",
        profile="feature",
        intent="Modularize",
        stories=[{"story": "As a dev, I want clean code"}],
        contract="# Contract",
        tasks=[{"name": "Optimize sandbox", "max_retries": 5}],
        run_id="run-t4",
    )
    assert res["run_id"] == "run-t4"
    assert recorded["profile"] is RunProfile.FEATURE
    assert recorded["stories"][0].id == "US-1"
    assert recorded["tasks"][0].max_retries == 0

    dor_res = await mcp_server.machina_get_dor_status("run-exists")
    assert dor_res["awaiting_approval"] is True

    with pytest.raises(ValueError, match="Run not found: run-missing"):
        await mcp_server.machina_get_dor_status("run-missing")

    with pytest.raises(ValueError, match="Run not found: run-missing"):
        await mcp_server.machina_status("run-missing")


# ---------------------------------------------------------------------------
# DockerRunner unified repo-image builder & decomposed run_command
# ---------------------------------------------------------------------------


def test_docker_runner_unified_repo_image_builder_python_and_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from machina import setup as setup_mod

    wt = tmp_path / "repo"
    wt.mkdir()
    (wt / "pyproject.toml").write_text('[project]\nname = "demo"\ndependencies = ["rich"]\n', encoding="utf-8")
    (wt / "package.json").write_text('{"name": "web"}\n', encoding="utf-8")
    (wt / "package-lock.json").write_text('{"lockfileVersion": 3}\n', encoding="utf-8")

    runner_obj = DockerRunner(DockerConfig(image="machina-dev:latest"))
    monkeypatch.setattr(docker_runner, "_BUILT_REPO_IMAGES", set())

    build_calls: list[list[str]] = []
    dockerfiles_seen: list[str] = []

    def _fake_exec(argv: list[str], *, timeout: int) -> subprocess.CompletedProcess[str]:
        build_calls.append(list(argv))
        ctx_dir = Path(argv[-1])
        dockerfiles_seen.append((ctx_dir / "Dockerfile").read_text(encoding="utf-8"))
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    monkeypatch.setattr(setup_mod, "docker_image_exists", lambda tag: False)
    monkeypatch.setattr(runner_obj, "_ensure_dev_image_built", lambda: None)
    monkeypatch.setattr(runner_obj, "_execute_docker_argv", _fake_exec)

    py_tag = runner_obj._ensure_python_repo_image(wt)
    assert py_tag.startswith("machina-env-") and py_tag.endswith(":latest")
    assert len(build_calls) == 1
    assert "FROM machina-dev:latest" in dockerfiles_seen[0]
    assert "ENV PYTHONPATH=/workspace/src:/workspace" in dockerfiles_seen[0]

    # Second call hits _BUILT_REPO_IMAGES cache without invoking docker build again
    assert runner_obj._ensure_python_repo_image(wt) == py_tag
    assert len(build_calls) == 1

    # Node repo image builds with base_image + lockfile copies
    node_tag = runner_obj._ensure_node_repo_image(wt, "node:20-slim")
    assert node_tag.startswith("machina-node-") and node_tag.endswith(":latest")
    assert len(build_calls) == 2
    assert "FROM node:20-slim" in dockerfiles_seen[1]
    assert "COPY package.json ./" in dockerfiles_seen[1]
    assert "COPY package-lock.json ./" in dockerfiles_seen[1]

    # Failed docker build falls back cleanly and does not cache the tag
    monkeypatch.setattr(docker_runner, "_BUILT_REPO_IMAGES", set())
    monkeypatch.setattr(
        runner_obj,
        "_execute_docker_argv",
        lambda argv, *, timeout: subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom"),
    )
    assert runner_obj._ensure_node_repo_image(wt, "node:20-slim") == "node:20-slim"
    assert node_tag not in docker_runner._BUILT_REPO_IMAGES

    # pre_build raising DockerUnavailableError propagates instead of falling back
    monkeypatch.setattr(
        runner_obj,
        "_ensure_dev_image_built",
        lambda: (_ for _ in ()).throw(DockerUnavailableError("cannot build dev image")),
    )
    with pytest.raises(DockerUnavailableError, match="cannot build dev image"):
        runner_obj._ensure_python_repo_image(wt)


def test_docker_runner_run_command_retry_timeout_and_missing_cli(tmp_path: Path) -> None:
    wt = tmp_path / "wt"
    wt.mkdir()
    cache = ReadinessProbeCache(default_ttl_seconds=30.0)
    runner_obj = DockerRunner(
        DockerConfig(image="python:3.12-slim", timeout_seconds=15),
        probe_cache=cache,
    )

    ok_info = subprocess.CompletedProcess(["docker", "info"], 0, stdout="27.5.0\n", stderr="")
    missing_tool = subprocess.CompletedProcess(
        ["docker", "run"], 127, stdout="", stderr="sh: 1: pytest: not found"
    )
    retry_ok = subprocess.CompletedProcess(["docker", "run"], 0, stdout="2 passed", stderr="")

    with (
        patch(
            "machina.sandbox.docker_runner.subprocess.run",
            side_effect=[ok_info, missing_tool, retry_ok],
        ) as mock_run,
        patch.object(runner_obj, "_ensure_python_repo_image", return_value="machina-env-abc123:latest"),
    ):
        res = runner_obj.run_command(name="tests", command="pytest", worktree_path=wt)
        assert res.passed is True
        assert res.stdout == "2 passed"
        assert mock_run.call_count == 3
        assert "machina-env-abc123:latest" in mock_run.call_args_list[2].args[0]

    # Timeout force-removes the container and returns exit_code=124, timed_out=True
    timeout_exc = subprocess.TimeoutExpired(
        cmd=["docker", "run"], timeout=5, output=b"partial out", stderr=b"partial err"
    )
    rm_ok = subprocess.CompletedProcess(["docker", "rm"], 0, stdout="", stderr="")
    with patch(
        "machina.sandbox.docker_runner.subprocess.run",
        side_effect=[ok_info, timeout_exc, rm_ok],
    ) as mock_run:
        res_to = runner_obj.run_command(
            name="slow", command="sleep 99", worktree_path=wt, timeout_seconds=5
        )
        assert res_to.timed_out is True
        assert res_to.exit_code == 124
        assert res_to.passed is False
        assert res_to.stdout == "partial out"
        assert "Container timed out after 5s." in res_to.stderr
        assert mock_run.call_args_list[2].args[0][:3] == ["docker", "rm", "-f"]

    # Missing docker CLI during docker run invalidates cache and raises DockerUnavailableError
    with (
        patch(
            "machina.sandbox.docker_runner.subprocess.run",
            side_effect=[ok_info, FileNotFoundError("no docker")],
        ),
        pytest.raises(DockerUnavailableError, match="Docker CLI was not found"),
    ):
        runner_obj.run_command(name="tests", command="pytest", worktree_path=wt)
    assert cache.get(runner_obj._availability_cache_key()) == (False, None)


# ---------------------------------------------------------------------------
# DemoSandbox progress parsing, build streaming, and recorder teardown
# ---------------------------------------------------------------------------


def test_parse_build_progress_line_stages_and_monotonicity() -> None:
    assert demo_sandbox._parse_build_progress_line("   ", 10) == (10, None)

    pct, label = demo_sandbox._parse_build_progress_line("#1 load metadata for docker.io/library/python", 3)
    assert pct == 6 and label and "Pulling base" in label

    pct, label = demo_sandbox._parse_build_progress_line("#2 apt-get update && apt-get install ffmpeg", pct)
    assert pct == 16 and label and "Xvfb" in label

    pct, label = demo_sandbox._parse_build_progress_line("#3 pip install playwright textual-serve", pct)
    assert pct == 36 and label and "Playwright" in label

    # Generic download bar ignored below 45%
    assert demo_sandbox._parse_build_progress_line("something | 50%", 36) == (36, None)

    # Chromium line advances past 50% and parses download percentage
    pct, label = demo_sandbox._parse_build_progress_line("#4 Downloading Chromium | 50%", pct)
    assert pct == 64 and label == "Downloading Chromium (50%)…"

    # Generic download bar recognized once current_pct >= 45
    pct, label = demo_sandbox._parse_build_progress_line("assets | 80%", pct)
    assert pct == 72 and label == "Downloading browser assets (80%)…"

    pct, label = demo_sandbox._parse_build_progress_line("#8 exporting layers", pct)
    assert pct == 82 and label and "Exporting" in label

    pct, label = demo_sandbox._parse_build_progress_line("#9 naming to docker.io/library/machina-demo:latest", pct)
    assert pct == 90 and label and "Tagging" in label

    pct, label = demo_sandbox._parse_build_progress_line("#10 unpacking to docker.io/library/machina-demo:latest", pct)
    assert pct == 92 and label and "Unpacking" in label


def test_ensure_demo_image_cached_streamed_and_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[demo_sandbox.DockerBuildProgress] = []

    # 1. Existing image returns True immediately without Popen
    monkeypatch.setattr(demo_sandbox, "demo_image_exists", lambda image: True)
    assert demo_sandbox.ensure_demo_image(image="machina-demo:latest", on_progress=events.append) is True
    assert events[-1].done is True and events[-1].percent == 100

    # 2. Missing Dockerfile returns False
    monkeypatch.setattr(demo_sandbox, "demo_image_exists", lambda image: False)
    monkeypatch.setattr(demo_sandbox, "find_demo_dockerfile", lambda repo_path=None: None)
    assert demo_sandbox.ensure_demo_image(image="machina-demo:latest") is False

    # 3. Streams BuildKit output via monkeypatched demo_sandbox.subprocess.Popen
    df = tmp_path / "docker" / "Dockerfile.demo"
    df.parent.mkdir(parents=True)
    df.write_text("FROM python:3.12-slim\n", encoding="utf-8")

    class _FakeBuildProc:
        def __init__(self, lines: list[str], rc: int) -> None:
            self.stdout = io.StringIO("".join(lines))
            self._rc = rc
            self.killed = False

        def wait(self, timeout: float | None = None) -> int:
            return self._rc

        def kill(self) -> None:
            self.killed = True

    events.clear()
    monkeypatch.setattr(
        demo_sandbox.subprocess,
        "Popen",
        lambda *args, **kwargs: _FakeBuildProc(
            ["#1 apt-get install xvfb\n", "#2 exporting layers\n"], rc=0
        ),
    )
    assert (
        demo_sandbox.ensure_demo_image(
            image="machina-demo:latest",
            dockerfile_path=df,
            on_progress=events.append,
        )
        is True
    )
    assert events[0].percent == 3
    assert events[-1].done is True and events[-1].percent == 100

    # 4. Non-zero build exit returns False without done=True
    events.clear()
    monkeypatch.setattr(
        demo_sandbox.subprocess,
        "Popen",
        lambda *args, **kwargs: _FakeBuildProc(["#1 error\n"], rc=1),
    )
    assert (
        demo_sandbox.ensure_demo_image(
            image="machina-demo:latest",
            dockerfile_path=df,
            on_progress=events.append,
        )
        is False
    )
    assert all(not ev.done for ev in events)

    # 5. Missing docker binary returns False cleanly
    monkeypatch.setattr(
        demo_sandbox.subprocess,
        "Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(FileNotFoundError("docker missing")),
    )
    assert demo_sandbox.ensure_demo_image(image="machina-demo:latest", dockerfile_path=df) is False


def test_stop_primary_ffmpeg_escalates_to_sigint_and_kill() -> None:
    class _StubbornFfmpeg:
        def __init__(self) -> None:
            self.stdin = io.BytesIO()
            self.stderr = io.BytesIO()
            self.signals: list[int] = []
            self.killed = False
            self._wait_calls = 0

        def poll(self) -> int | None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            self._wait_calls += 1
            if self._wait_calls <= 2:
                raise subprocess.TimeoutExpired(cmd=["ffmpeg"], timeout=timeout or 0)
            return -9

        def send_signal(self, sig: int) -> None:
            self.signals.append(sig)

        def kill(self) -> None:
            self.killed = True

    proc = _StubbornFfmpeg()
    demo_sandbox._stop_primary_ffmpeg(proc)  # type: ignore[arg-type]
    assert proc.stdin.closed is True
    assert proc.stderr.closed is True
    assert len(proc.signals) == 1
    assert proc.killed is True
