"""Unit tests for shared core utilities (`machina.utils`) and unified T3 transport (`machina.t3_transport`)."""

from __future__ import annotations

import inspect
import json
import subprocess
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self

import pytest

from machina import postgres_bootstrap, setup, t3_runtime, t3_transport
from machina.db import store as store_mod
from machina.models import TaskStatus
from machina.t3_transport import (
    T3DispatchResult,
    dispatch_t3_prompt,
    find_t3_binary,
    header_value,
    mcp_http_request,
    parse_t3_thread_id,
    t3_origin,
)
from machina.utils import (
    mutate_store_metrics,
    normalize_rel_path,
    parse_docker_port_output,
    parse_json_object,
    strip_json_fences,
)
from machina.workers import autonomous, planner


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, ""),
        ("", ""),
        ("   ", ""),
        ("./", ""),
        ("///", ""),
        (".", ""),
        ("././src\\machina/cli.py ", "src/machina/cli.py"),
        ("/src/a.py", "src/a.py"),
        (Path("src/machina/utils.py"), "src/machina/utils.py"),
    ],
)
def test_normalize_rel_path_boundaries(raw: str | Path | None, expected: str) -> None:
    assert normalize_rel_path(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, ""),
        ("", ""),
        ("   ", ""),
        ('```json\n{"a": 1}\n```', '{"a": 1}'),
        ('{"a": 1}', '{"a": 1}'),
        ("```", ""),
    ],
)
def test_strip_json_fences_boundaries(raw: str | None, expected: str) -> None:
    assert strip_json_fences(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, {}),
        ("", {}),
        ("   ", {}),
        ("not json", {}),
        ("[1, 2]", {}),
        ('{"ok": true}', {"ok": True}),
        ('log line\ndata: {"threadId": "t-1"}\n', {"threadId": "t-1"}),
        ('prefix\n{"nested": {"id": 7}}\n', {"nested": {"id": 7}}),
    ],
)
def test_parse_json_object_boundaries(raw: str | None, expected: dict[str, Any]) -> None:
    assert parse_json_object(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        ("invalid", None),
        ("0.0.0.0:5433\n[::]:5433", 5433),
        ("127.0.0.1:0", None),
        (":99999", None),
        ("127.0.0.1:65535", 65535),
    ],
)
def test_parse_docker_port_output_boundaries(raw: str | None, expected: int | None) -> None:
    assert parse_docker_port_output(raw) == expected


@pytest.mark.asyncio
async def test_mutate_store_metrics_delegates_when_atomic_method_exists() -> None:
    seen: list[str] = []

    class _AtomicStore:
        async def mutate_run_metrics(
            self, run_id: str, mutator: Any
        ) -> dict[str, Any]:
            seen.append(run_id)
            data = {"count": 1}
            updated = mutator(data)
            return data if updated is None else updated

    result = await mutate_store_metrics(
        _AtomicStore(),
        "run-1",
        lambda m: {**m, "count": m["count"] + 1},
    )
    assert seen == ["run-1"]
    assert result == {"count": 2}


@pytest.mark.asyncio
async def test_mutate_store_metrics_fallback_paths_and_errors() -> None:
    class _FallbackStore:
        def __init__(self, initial: dict[str, Any] | None) -> None:
            self.run = SimpleNamespace(baseline_metrics=initial) if initial is not None else None
            self.updates: list[tuple[str, dict[str, Any]]] = []

        async def get_run(self, _run_id: str) -> Any:
            return self.run

        async def update_run_metrics(self, run_id: str, metrics: dict[str, Any]) -> None:
            self.updates.append((run_id, dict(metrics)))
            if self.run is not None:
                self.run.baseline_metrics = dict(metrics)

    # Missing run -> returns None without calling update_run_metrics
    empty_store = _FallbackStore(None)
    assert await mutate_store_metrics(empty_store, "missing", lambda m: m) is None
    assert empty_store.updates == []

    # In-place mutation returning None
    inplace_store = _FallbackStore({"a": 1})

    def _mutate_inplace(m: dict[str, Any]) -> None:
        m["b"] = 2

    res_inplace = await mutate_store_metrics(inplace_store, "r-1", _mutate_inplace)
    assert res_inplace == {"a": 1, "b": 2}
    assert inplace_store.updates == [("r-1", {"a": 1, "b": 2})]

    # Replacement dict return
    res_replace = await mutate_store_metrics(inplace_store, "r-1", lambda _m: {"fresh": True})
    assert res_replace == {"fresh": True}
    assert inplace_store.updates[-1] == ("r-1", {"fresh": True})

    # Propagates storage exceptions
    class _FailingStore:
        async def get_run(self, _run_id: str) -> Any:
            raise RuntimeError("db offline")

    with pytest.raises(RuntimeError, match="db offline"):
        await mutate_store_metrics(_FailingStore(), "r-err", lambda m: m)


def test_t3_origin_env_and_runtime_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path))
    monkeypatch.setenv("MACHINA_T3_ORIGIN", " http://127.0.0.1:4321/ ")
    assert t3_origin(env_override=True) == "http://127.0.0.1:4321"
    assert t3_origin(env_override=False) == ""

    # Corrupt runtime file returns ""
    userdata = tmp_path / "userdata"
    userdata.mkdir(parents=True)
    (userdata / "server-runtime.json").write_text("{corrupt", encoding="utf-8")
    monkeypatch.delenv("MACHINA_T3_ORIGIN", raising=False)
    assert t3_origin() == ""

    # Valid runtime file returns normalized origin
    (userdata / "server-runtime.json").write_text(
        json.dumps({"origin": "http://127.0.0.1:3773/"}), encoding="utf-8"
    )
    assert t3_origin() == "http://127.0.0.1:3773"


def test_find_t3_binary_and_header_value(tmp_path: Path) -> None:
    assert find_t3_binary(which_fn=lambda _: "/usr/local/bin/t3") == "/usr/local/bin/t3"
    assert find_t3_binary(which_fn=lambda _: None, home=tmp_path) is None

    bin_dir = tmp_path / ".t3" / "bin"
    bin_dir.mkdir(parents=True)
    fake_t3 = bin_dir / "t3"
    fake_t3.write_text("#!/bin/sh\n", encoding="utf-8")
    assert find_t3_binary(which_fn=lambda _: None, home=tmp_path) == str(fake_t3)

    assert header_value({"Mcp-Session-Id": "abc"}, "mcp-session-id") == "abc"
    assert header_value({"Content-Type": "application/json"}, "x-missing") == ""


def test_mcp_http_request_success_and_url_error(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeResp:
        def __init__(self) -> None:
            self.status = 200
            self.headers = {"Mcp-Session-Id": "sess-9"}

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self) -> bytes:
            return b'{"ok": true}'

    monkeypatch.setattr(t3_transport.urllib.request, "urlopen", lambda _req, timeout=10.0: _FakeResp())
    status, headers, body = mcp_http_request("POST", "http://127.0.0.1:3773/mcp", {}, {"id": 1})
    assert status == 200
    assert headers == {"mcp-session-id": "sess-9"}
    assert body == '{"ok": true}'

    def _raise_url_error(_req: object, timeout: float = 10.0) -> Any:
        del timeout
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(t3_transport.urllib.request, "urlopen", _raise_url_error)
    with pytest.raises(urllib.error.URLError):
        mcp_http_request("POST", "http://127.0.0.1:3773/mcp", {}, {"id": 1})


def test_parse_t3_thread_id_and_dispatch_t3_prompt_edges(tmp_path: Path) -> None:
    assert parse_t3_thread_id("") == ""
    assert parse_t3_thread_id("   ") == ""
    assert parse_t3_thread_id('{"thread": {"threadId": "mcp:123"}}') == "mcp:123"
    assert parse_t3_thread_id('warn line\n{"threadId": "mcp:456"}') == "mcp:456"
    assert parse_t3_thread_id("plain-id-789") == "plain-id-789"

    # Missing CLI raises exact FileNotFoundError
    with pytest.raises(FileNotFoundError, match="`t3` CLI not found on PATH."):
        dispatch_t3_prompt(
            repo_path=tmp_path,
            title="T",
            prompt_text="P",
            which_fn=lambda _: None,
        )

    # Reuse succeeds
    def _ok_reuse(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}', stderr="")

    res = dispatch_t3_prompt(
        repo_path=tmp_path,
        title="T",
        prompt_text="P",
        existing_thread_id="existing-1",
        which_fn=lambda _: "/bin/t3",
        run_fn=_ok_reuse,
    )
    assert res == T3DispatchResult(thread_id="existing-1", reused=True, fell_back=False)

    # Send fails -> falls back to fresh start
    def _fallback_on_send(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[1:3] == ["thread", "send"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="stale")
        return subprocess.CompletedProcess(cmd, 0, stdout='{"threadId": "fresh-2"}', stderr="")

    res_fb = dispatch_t3_prompt(
        repo_path=tmp_path,
        title="T",
        prompt_text="P",
        existing_thread_id="stale-1",
        which_fn=lambda _: "/bin/t3",
        run_fn=_fallback_on_send,
    )
    assert res_fb == T3DispatchResult(thread_id="fresh-2", reused=False, fell_back=True)

    # Fresh start non-zero -> RuntimeError
    def _fail_start(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="start failed")

    with pytest.raises(RuntimeError, match="start failed"):
        dispatch_t3_prompt(
            repo_path=tmp_path,
            title="T",
            prompt_text="P",
            which_fn=lambda _: "/bin/t3",
            run_fn=_fail_start,
        )


def test_backward_compat_exports_and_cleanup_invariants() -> None:
    # planner re-exports unified transport symbols and removed dead _t3_rejected_option
    assert planner.T3DispatchResult is T3DispatchResult
    assert planner.parse_t3_thread_id is parse_t3_thread_id
    assert planner.dispatch_t3_prompt is dispatch_t3_prompt
    assert not hasattr(planner, "_t3_rejected_option")

    # autonomous and postgres_bootstrap import public utils helpers
    assert autonomous.strip_json_fences is strip_json_fences
    assert postgres_bootstrap.parse_docker_port_output is parse_docker_port_output

    # store._parse_docker_port_output delegates cleanly
    assert store_mod._parse_docker_port_output("0.0.0.0:5439") == 5439
    assert store_mod._parse_docker_port_output("bad") is None

    # setup keeps monkeypatchable module-level functions
    assert callable(setup._t3_runtime_origin)
    assert callable(setup._mcp_post)
    assert callable(setup.find_t3_binary)

    # t3_runtime preserves timeout_seconds: float | None = None no-timer defaults
    wait_sig = inspect.signature(t3_runtime.T3ThreadRuntime.wait)
    assert wait_sig.parameters["timeout_seconds"].default is None
    wait_fn_sig = inspect.signature(t3_runtime.wait_for_t3_thread)
    assert wait_fn_sig.parameters["timeout_seconds"].default is None

    # MachinaStore._build_task_update_parts produces expected SQL fragments
    sets, params = store_mod.MachinaStore._build_task_update_parts(
        TaskStatus.IN_PROGRESS,
        {"branch_name": "b1", "worktree_path": None, "attempts": 2},
    )
    assert "updated_at = NOW()" in sets
    assert "status = %s" in sets
    assert "started_at = COALESCE(started_at, NOW())" in sets
    assert "branch_name = %s" in sets
    assert "attempts = %s" in sets
    assert "worktree_path = %s" not in sets
    assert params == [TaskStatus.IN_PROGRESS.value, "b1", 2]
