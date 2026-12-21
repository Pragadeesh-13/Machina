"""Tests for DockerRunner command construction, fail-fast checks, and trace sanitization."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from machina.config import DockerConfig
from machina.models import CheckResult
from machina.sandbox.docker_runner import (
    DockerRunner,
    DockerUnavailableError,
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
