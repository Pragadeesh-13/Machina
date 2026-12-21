"""Tests for DockerRunner command construction, fail-fast checks, and trace sanitization."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Self
from unittest.mock import patch

import pytest

from machina.config import DockerConfig
from machina.models import CheckResult
from machina.sandbox.docker_runner import (
    DockerRunner,
    DockerUnavailableError,
    ReadinessProbeCache,
    invalidate_db_probe_cache,
    invalidate_docker_probe_cache,
    probe_postgres_ready,
    sanitize_trace,
)


def test_build_command_mounts_holdouts_read_only(tmp_path: Path) -> None:
    wt = tmp_path / "wt"
    holdouts = tmp_path / "holdouts"
    wt.mkdir()
    holdouts.mkdir()

    runner = DockerRunner(
        DockerConfig(
            image="python:3.12-slim",
            cpus=1.5,
            memory="1g",
            network="none",
            env={"PYTHONUNBUFFERED": "1"},
        )
    )
    argv = runner.build_command(
        worktree_path=wt,
        command="pytest /holdouts",
        container_name="machina-test",
        holdouts_path=holdouts,
        setup_commands=["pip install -e ."],
    )

    assert argv[:5] == ["docker", "run", "--rm", "--name", "machina-test"]
    assert "--cpus" in argv and "1.5" in argv
    assert "--memory" in argv and "1g" in argv
    assert "--network" in argv and "none" in argv
    assert f"{wt.resolve()}:/workspace" in argv
    assert f"{holdouts.resolve()}:/holdouts:ro" in argv
    assert argv[-3:] == ["sh", "-lc", "pip install -e . && pytest /holdouts"]


def test_ensure_available_fails_fast_when_daemon_down() -> None:
    runner = DockerRunner(DockerConfig())
    failed = subprocess.CompletedProcess(
        args=["docker", "info"],
        returncode=1,
        stdout="",
        stderr="Cannot connect to the Docker daemon",
    )
    with (
        patch("machina.sandbox.docker_runner.subprocess.run", return_value=failed),
        pytest.raises(DockerUnavailableError, match="Cannot connect to the Docker daemon"),
    ):
        runner.ensure_available()


def test_sanitize_trace_redacts_holdout_source_and_paths() -> None:
    checks = [
        CheckResult(
            name="holdout",
            command="pytest /holdouts",
            exit_code=1,
            passed=False,
            stdout=(
                "FAILED /holdouts/ac_01_test.py::test_secret_behavior\n"
                ">   assert compute(42) == 'secret_expected'\n"
                "E   AssertionError: assert 'wrong' == 'secret_expected'\n"
            ),
        )
    ]
    trace = sanitize_trace(checks)
    assert "secret_expected" in trace
    assert ">   assert compute(42)" not in trace
    assert "/holdouts/ac_01_test.py" not in trace
    assert "<holdout>::test_secret_behavior" in trace


def test_readiness_probe_cache_ttl_and_invalidation() -> None:
    now = [100.0]
    cache = ReadinessProbeCache(default_ttl_seconds=10.0, clock=lambda: now[0])

    assert cache.get("k") == (False, None)
    cache.set("k", "27.0.1")
    assert cache.get("k") == (True, "27.0.1")

    now[0] = 109.9
    assert cache.get("k") == (True, "27.0.1")

    # Expires at TTL boundary
    now[0] = 110.0
    assert cache.get("k") == (False, None)

    # Explicit invalidation
    cache.set("a", 1, ttl_seconds=30.0)
    cache.set("b", 2, ttl_seconds=30.0)
    cache.invalidate("a")
    assert cache.get("a") == (False, None)
    assert cache.get("b") == (True, 2)
    cache.invalidate()
    assert cache.get("b") == (False, None)


def test_docker_runner_caches_ensure_available_and_invalidates_on_daemon_error(
    tmp_path: Path,
) -> None:
    now = [50.0]
    cache = ReadinessProbeCache(default_ttl_seconds=30.0, clock=lambda: now[0])
    runner = DockerRunner(DockerConfig(), probe_ttl_seconds=30.0, probe_cache=cache)

    ok_info = subprocess.CompletedProcess(
        args=["docker", "info"], returncode=0, stdout="27.3.1\n", stderr=""
    )
    with patch("machina.sandbox.docker_runner.subprocess.run", return_value=ok_info) as mock_run:
        assert runner.ensure_available() == "27.3.1"
        assert runner.ensure_available() == "27.3.1"
        assert mock_run.call_count == 1

        # force_refresh bypasses cache
        assert runner.ensure_available(force_refresh=True) == "27.3.1"
        assert mock_run.call_count == 2

        # TTL expiry triggers fresh probe
        now[0] = 85.0
        assert runner.ensure_available() == "27.3.1"
        assert mock_run.call_count == 3

        # Explicit invalidation triggers fresh probe
        runner.invalidate_availability_cache()
        assert runner.ensure_available() == "27.3.1"
        assert mock_run.call_count == 4

    # Global invalidate helper works on default cache
    invalidate_docker_probe_cache()

    # Failure evicts cache immediately
    now[0] = 90.0
    failed_info = subprocess.CompletedProcess(
        args=["docker", "info"], returncode=1, stdout="", stderr="Cannot connect to the Docker daemon"
    )
    with patch("machina.sandbox.docker_runner.subprocess.run", side_effect=[ok_info, failed_info, ok_info]) as mock_run:
        assert runner.ensure_available() == "27.3.1"
        with pytest.raises(DockerUnavailableError):
            runner.ensure_available(force_refresh=True)
        # Cache was evicted on failure, so next normal call re-probes
        assert runner.ensure_available() == "27.3.1"
        assert mock_run.call_count == 3

    # run_command invalidates cache on daemon connectivity error, but keeps cache on normal check failure
    wt = tmp_path / "wt"
    wt.mkdir()
    normal_fail = subprocess.CompletedProcess(
        args=["docker", "run"], returncode=1, stdout="1 failed", stderr=""
    )
    daemon_fail = subprocess.CompletedProcess(
        args=["docker", "run"],
        returncode=125,
        stdout="",
        stderr="Cannot connect to the Docker daemon at unix:///var/run/docker.sock",
    )
    runner.invalidate_availability_cache()
    with patch(
        "machina.sandbox.docker_runner.subprocess.run",
        side_effect=[ok_info, normal_fail, daemon_fail, ok_info],
    ) as mock_run:
        res1 = runner.run_command(name="test", command="pytest", worktree_path=wt)
        assert res1.passed is False
        # Still cached after normal test failure -> next run_command skips docker info
        res2 = runner.run_command(name="test", command="pytest", worktree_path=wt)
        assert res2.passed is False
        assert mock_run.call_count == 3
        # Daemon failure invalidated cache -> ensure_available probes again
        assert runner.ensure_available() == "27.3.1"
        assert mock_run.call_count == 4


def test_probe_postgres_ready_caches_and_reduces_probe_latency() -> None:
    import time

    now = [10.0]
    cache = ReadinessProbeCache(default_ttl_seconds=15.0, clock=lambda: now[0])
    url = "postgresql://machina:machina@localhost:5432/machina"

    class _DummyConn:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    with patch(
        "machina.sandbox.docker_runner.socket.create_connection", return_value=_DummyConn()
    ) as mock_conn:
        assert probe_postgres_ready(url, cache=cache, ttl_seconds=15.0) is True
        assert probe_postgres_ready(url, cache=cache, ttl_seconds=15.0) is True
        assert mock_conn.call_count == 1

        # TTL expiry forces re-probe
        now[0] = 26.0
        assert probe_postgres_ready(url, cache=cache, ttl_seconds=15.0) is True
        assert mock_conn.call_count == 2

        # force_refresh bypasses cache
        assert probe_postgres_ready(url, cache=cache, ttl_seconds=15.0, force_refresh=True) is True
        assert mock_conn.call_count == 3

        # Error evicts cache immediately
        mock_conn.side_effect = OSError("connection refused")
        assert probe_postgres_ready(url, cache=cache, ttl_seconds=15.0, force_refresh=True) is False
        mock_conn.side_effect = None
        assert probe_postgres_ready(url, cache=cache, ttl_seconds=15.0) is True
        assert mock_conn.call_count == 5

    # Default cache invalidation helper
    invalidate_db_probe_cache(url)
    with patch(
        "machina.sandbox.docker_runner.socket.create_connection", return_value=_DummyConn()
    ) as mock_conn:
        assert probe_postgres_ready(url) is True
        invalidate_db_probe_cache(url)
        assert probe_postgres_ready(url) is True
        assert mock_conn.call_count == 2

    # Measurable latency reduction for repeated probe loops
    def _slow_connect(*args: object, **kwargs: object) -> _DummyConn:
        time.sleep(0.01)
        return _DummyConn()

    bench_cache = ReadinessProbeCache(default_ttl_seconds=30.0)
    with patch("machina.sandbox.docker_runner.socket.create_connection", side_effect=_slow_connect):
        t0 = time.perf_counter()
        for _ in range(10):
            assert probe_postgres_ready(url, cache=bench_cache, force_refresh=True) is True
        uncached_elapsed = time.perf_counter() - t0

        bench_cache.invalidate()
        t1 = time.perf_counter()
        for _ in range(10):
            assert probe_postgres_ready(url, cache=bench_cache) is True
        cached_elapsed = time.perf_counter() - t1

    assert cached_elapsed < uncached_elapsed * 0.5

