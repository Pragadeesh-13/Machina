"""Unit tests for pure-stdlib git sync helpers."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from machina.git_sync import (
    GitSyncResult,
    GitSyncStatus,
    format_git_sync_label,
    get_git_sync_status,
    sync_git_branch,
)


def _proc(
    args: list[str],
    *,
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=args,
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


class _ScriptedRunner:
    """Mock subprocess.run that asserts expected kwargs and returns scripted results."""

    def __init__(self, responses: list[subprocess.CompletedProcess[str] | Exception]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(args), dict(kwargs)))
        assert kwargs.get("stdin") == subprocess.DEVNULL
        assert kwargs.get("capture_output") is True
        assert kwargs.get("text") is True
        assert kwargs.get("check") is False
        assert "timeout" in kwargs
        if not self._responses:
            raise AssertionError(f"Unexpected extra command: {args}")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def test_format_git_sync_label_variants() -> None:
    # Loading / syncing
    assert format_git_sync_label(None) == "git …"
    assert format_git_sync_label(None, syncing=True) == "git ↻"
    assert (
        format_git_sync_label(
            GitSyncStatus(is_repo=False, branch="", error="nope"),
            syncing=True,
        )
        == "git ↻"
    )
    assert (
        format_git_sync_label(
            GitSyncStatus(is_repo=True, branch="main", has_upstream=True, behind=2),
            syncing=True,
        )
        == "main ↻"
    )

    # Non-repo / detached / no upstream / error
    assert format_git_sync_label(GitSyncStatus(is_repo=False, branch="")) == "git (no repo)"
    assert format_git_sync_label(GitSyncStatus(is_repo=True, branch="HEAD")) == "detached"
    assert (
        format_git_sync_label(GitSyncStatus(is_repo=True, branch="feat/x", has_upstream=False))
        == "feat/x (no upstream)"
    )
    assert (
        format_git_sync_label(
            GitSyncStatus(
                is_repo=True,
                branch="feat/x",
                has_upstream=False,
                error="Fetch failed: offline",
            )
        )
        == "feat/x !"
    )

    # In sync / behind / ahead / diverged
    assert (
        format_git_sync_label(
            GitSyncStatus(is_repo=True, branch="main", ahead=0, behind=0, has_upstream=True)
        )
        == "main ✓"
    )
    assert (
        format_git_sync_label(
            GitSyncStatus(is_repo=True, branch="main", ahead=0, behind=2, has_upstream=True)
        )
        == "main ↓2"
    )
    assert (
        format_git_sync_label(
            GitSyncStatus(is_repo=True, branch="main", ahead=1, behind=0, has_upstream=True)
        )
        == "main ↑1"
    )
    assert (
        format_git_sync_label(
            GitSyncStatus(is_repo=True, branch="main", ahead=1, behind=2, has_upstream=True)
        )
        == "main ↓2 ↑1"
    )


def test_get_git_sync_status_in_sync_and_counts(tmp_path: Path) -> None:
    runner = _ScriptedRunner(
        [
            _proc(["git", "rev-parse", "--abbrev-ref", "HEAD"], stdout="main\n"),
            _proc(["git", "fetch", "--quiet"]),
            _proc(["git", "rev-list", "--left-right", "--count", "HEAD...@{u}"], stdout="1\t2\n"),
        ]
    )
    status = get_git_sync_status(tmp_path, fetch=True, timeout=7.5, runner=runner)

    assert status == GitSyncStatus(
        is_repo=True,
        branch="main",
        ahead=1,
        behind=2,
        has_upstream=True,
        error=None,
    )
    assert format_git_sync_label(status) == "main ↓2 ↑1"
    assert [c[0] for c in runner.calls] == [
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        ["git", "fetch", "--quiet"],
        ["git", "rev-list", "--left-right", "--count", "HEAD...@{u}"],
    ]
    assert runner.calls[0][1]["cwd"] == str(tmp_path)
    assert runner.calls[0][1]["timeout"] == 7.5

    runner_no_fetch = _ScriptedRunner(
        [
            _proc(["git", "rev-parse", "--abbrev-ref", "HEAD"], stdout="main\n"),
            _proc(["git", "rev-list", "--left-right", "--count", "HEAD...@{u}"], stdout="0\t0\n"),
        ]
    )
    in_sync = get_git_sync_status(tmp_path, fetch=False, runner=runner_no_fetch)
    assert in_sync == GitSyncStatus(
        is_repo=True,
        branch="main",
        ahead=0,
        behind=0,
        has_upstream=True,
        error=None,
    )
    assert format_git_sync_label(in_sync) == "main ✓"


def test_get_git_sync_status_clamps_negative_counts_and_handles_spaces(tmp_path: Path) -> None:
    runner = _ScriptedRunner(
        [
            _proc(["git", "rev-parse", "--abbrev-ref", "HEAD"], stdout="dev\n"),
            _proc(["git", "rev-list", "--left-right", "--count", "HEAD...@{u}"], stdout="-1   3\n"),
        ]
    )
    status = get_git_sync_status(tmp_path, fetch=False, runner=runner)
    assert status.ahead == 0
    assert status.behind == 3
    assert status.has_upstream is True
    assert status.error is None


def test_get_git_sync_status_non_repo_detached_and_no_upstream(tmp_path: Path) -> None:
    # Not a git repo (non-zero returncode)
    runner_not_repo = _ScriptedRunner(
        [
            _proc(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                returncode=128,
                stderr="fatal: not a git repository",
            )
        ]
    )
    s1 = get_git_sync_status(tmp_path, runner=runner_not_repo)
    assert s1.is_repo is False
    assert s1.branch == ""
    assert s1.error == "fatal: not a git repository"
    assert format_git_sync_label(s1) == "git (no repo)"

    # Not a git repo (OSError)
    runner_os_err = _ScriptedRunner([FileNotFoundError("git not found")])
    s2 = get_git_sync_status(tmp_path, runner=runner_os_err)
    assert s2.is_repo is False
    assert "git not found" in (s2.error or "")

    # Detached HEAD
    runner_detached = _ScriptedRunner(
        [_proc(["git", "rev-parse", "--abbrev-ref", "HEAD"], stdout="HEAD\n")]
    )
    s3 = get_git_sync_status(tmp_path, runner=runner_detached)
    assert s3 == GitSyncStatus(is_repo=True, branch="HEAD", has_upstream=False)
    assert format_git_sync_label(s3) == "detached"
    assert len(runner_detached.calls) == 1

    # No upstream configured
    runner_no_up = _ScriptedRunner(
        [
            _proc(["git", "rev-parse", "--abbrev-ref", "HEAD"], stdout="topic\n"),
            _proc(["git", "fetch", "--quiet"]),
            _proc(
                ["git", "rev-list", "--left-right", "--count", "HEAD...@{u}"],
                returncode=128,
                stderr="fatal: no upstream configured",
            ),
        ]
    )
    s4 = get_git_sync_status(tmp_path, runner=runner_no_up)
    assert s4 == GitSyncStatus(is_repo=True, branch="topic", has_upstream=False, error=None)
    assert format_git_sync_label(s4) == "topic (no upstream)"


def test_get_git_sync_status_fetch_failure_is_non_fatal(tmp_path: Path) -> None:
    runner = _ScriptedRunner(
        [
            _proc(["git", "rev-parse", "--abbrev-ref", "HEAD"], stdout="main\n"),
            _proc(
                ["git", "fetch", "--quiet"],
                returncode=128,
                stderr="fatal: unable to access remote\nCould not resolve host",
            ),
            _proc(["git", "rev-list", "--left-right", "--count", "HEAD...@{u}"], stdout="2\t1\n"),
        ]
    )
    status = get_git_sync_status(tmp_path, fetch=True, runner=runner)
    assert status.is_repo is True
    assert status.branch == "main"
    assert status.has_upstream is True
    assert status.ahead == 2
    assert status.behind == 1
    assert status.error is not None
    assert "Fetch failed" in status.error
    assert "unable to access remote" in status.error


def test_get_git_sync_status_malformed_rev_list_output(tmp_path: Path) -> None:
    runner_bad_shape = _ScriptedRunner(
        [
            _proc(["git", "rev-parse", "--abbrev-ref", "HEAD"], stdout="main\n"),
            _proc(["git", "rev-list", "--left-right", "--count", "HEAD...@{u}"], stdout="onlyone\n"),
        ]
    )
    s1 = get_git_sync_status(tmp_path, fetch=False, runner=runner_bad_shape)
    assert s1.is_repo is True
    assert s1.has_upstream is False
    assert "Unexpected rev-list output" in (s1.error or "")

    runner_bad_int = _ScriptedRunner(
        [
            _proc(["git", "rev-parse", "--abbrev-ref", "HEAD"], stdout="main\n"),
            _proc(["git", "rev-list", "--left-right", "--count", "HEAD...@{u}"], stdout="x\t2\n"),
        ]
    )
    s2 = get_git_sync_status(tmp_path, fetch=False, runner=runner_bad_int)
    assert s2.is_repo is True
    assert s2.has_upstream is False
    assert "Invalid rev-list counts" in (s2.error or "")


def test_sync_git_branch_guard_cases(tmp_path: Path) -> None:
    # Not a repo
    r1 = sync_git_branch(
        tmp_path,
        runner=_ScriptedRunner(
            [
                _proc(
                    ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                    returncode=128,
                    stderr="not a repo",
                )
            ]
        ),
    )
    assert isinstance(r1, GitSyncResult)
    assert r1.ok is False
    assert r1.action == "none"
    assert r1.message == "Not a git repository."

    # Detached HEAD
    r2 = sync_git_branch(
        tmp_path,
        runner=_ScriptedRunner(
            [_proc(["git", "rev-parse", "--abbrev-ref", "HEAD"], stdout="HEAD\n")]
        ),
    )
    assert r2.ok is False
    assert r2.action == "none"
    assert "Detached HEAD" in r2.message

    # No upstream
    r3 = sync_git_branch(
        tmp_path,
        runner=_ScriptedRunner(
            [
                _proc(["git", "rev-parse", "--abbrev-ref", "HEAD"], stdout="feat\n"),
                _proc(["git", "fetch", "--quiet"]),
                _proc(
                    ["git", "rev-list", "--left-right", "--count", "HEAD...@{u}"],
                    returncode=128,
                    stderr="no upstream",
                ),
            ]
        ),
    )
    assert r3.ok is False
    assert r3.action == "none"
    assert r3.message == "Branch 'feat' has no upstream configured."

    # Already up to date
    r4 = sync_git_branch(
        tmp_path,
        runner=_ScriptedRunner(
            [
                _proc(["git", "rev-parse", "--abbrev-ref", "HEAD"], stdout="main\n"),
                _proc(["git", "fetch", "--quiet"]),
                _proc(
                    ["git", "rev-list", "--left-right", "--count", "HEAD...@{u}"],
                    stdout="0\t0\n",
                ),
            ]
        ),
    )
    assert r4.ok is True
    assert r4.action == "none"
    assert r4.message == "main is already up to date."


def test_sync_git_branch_pull_push_and_both(tmp_path: Path) -> None:
    # Pull only
    runner_pull = _ScriptedRunner(
        [
            _proc(["git", "rev-parse", "--abbrev-ref", "HEAD"], stdout="main\n"),
            _proc(["git", "fetch", "--quiet"]),
            _proc(["git", "rev-list", "--left-right", "--count", "HEAD...@{u}"], stdout="0\t2\n"),
            _proc(["git", "pull", "--ff-only"]),
            _proc(["git", "rev-parse", "--abbrev-ref", "HEAD"], stdout="main\n"),
            _proc(["git", "rev-list", "--left-right", "--count", "HEAD...@{u}"], stdout="0\t0\n"),
        ]
    )
    res_pull = sync_git_branch(tmp_path, runner=runner_pull)
    assert res_pull.ok is True
    assert res_pull.action == "pull"
    assert res_pull.status.ahead == 0
    assert res_pull.status.behind == 0
    assert ["git", "pull", "--ff-only"] in [c[0] for c in runner_pull.calls]
    assert ["git", "push"] not in [c[0] for c in runner_pull.calls]

    # Push only
    runner_push = _ScriptedRunner(
        [
            _proc(["git", "rev-parse", "--abbrev-ref", "HEAD"], stdout="main\n"),
            _proc(["git", "fetch", "--quiet"]),
            _proc(["git", "rev-list", "--left-right", "--count", "HEAD...@{u}"], stdout="3\t0\n"),
            _proc(["git", "push"]),
            _proc(["git", "rev-parse", "--abbrev-ref", "HEAD"], stdout="main\n"),
            _proc(["git", "rev-list", "--left-right", "--count", "HEAD...@{u}"], stdout="0\t0\n"),
        ]
    )
    res_push = sync_git_branch(tmp_path, runner=runner_push)
    assert res_push.ok is True
    assert res_push.action == "push"
    assert res_push.status.ahead == 0
    assert res_push.status.behind == 0
    assert ["git", "push"] in [c[0] for c in runner_push.calls]
    assert ["git", "pull", "--ff-only"] not in [c[0] for c in runner_push.calls]

    # Both pull and push
    runner_both = _ScriptedRunner(
        [
            _proc(["git", "rev-parse", "--abbrev-ref", "HEAD"], stdout="main\n"),
            _proc(["git", "fetch", "--quiet"]),
            _proc(["git", "rev-list", "--left-right", "--count", "HEAD...@{u}"], stdout="1\t2\n"),
            _proc(["git", "pull", "--ff-only"]),
            _proc(["git", "push"]),
            _proc(["git", "rev-parse", "--abbrev-ref", "HEAD"], stdout="main\n"),
            _proc(["git", "rev-list", "--left-right", "--count", "HEAD...@{u}"], stdout="0\t0\n"),
        ]
    )
    res_both = sync_git_branch(tmp_path, runner=runner_both)
    assert res_both.ok is True
    assert res_both.action == "pull_and_push"
    assert res_both.status.ahead == 0
    assert res_both.status.behind == 0
    assert [c[0] for c in runner_both.calls] == [
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        ["git", "fetch", "--quiet"],
        ["git", "rev-list", "--left-right", "--count", "HEAD...@{u}"],
        ["git", "pull", "--ff-only"],
        ["git", "push"],
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        ["git", "rev-list", "--left-right", "--count", "HEAD...@{u}"],
    ]


def test_sync_git_branch_pull_and_push_failures(tmp_path: Path) -> None:
    # Pull fails due to dirty working tree / non-ff
    runner_pull_fail = _ScriptedRunner(
        [
            _proc(["git", "rev-parse", "--abbrev-ref", "HEAD"], stdout="main\n"),
            _proc(["git", "fetch", "--quiet"]),
            _proc(["git", "rev-list", "--left-right", "--count", "HEAD...@{u}"], stdout="1\t2\n"),
            _proc(
                ["git", "pull", "--ff-only"],
                returncode=1,
                stderr="error: Your local changes to the following files would be overwritten by merge",
            ),
        ]
    )
    res_pull_fail = sync_git_branch(tmp_path, runner=runner_pull_fail)
    assert res_pull_fail.ok is False
    assert res_pull_fail.action == "pull"
    assert "Pull failed" in res_pull_fail.message
    assert "overwritten by merge" in res_pull_fail.message
    assert res_pull_fail.status.ahead == 1
    assert res_pull_fail.status.behind == 2

    # Push fails due to timeout
    runner_push_timeout = _ScriptedRunner(
        [
            _proc(["git", "rev-parse", "--abbrev-ref", "HEAD"], stdout="main\n"),
            _proc(["git", "fetch", "--quiet"]),
            _proc(["git", "rev-list", "--left-right", "--count", "HEAD...@{u}"], stdout="2\t0\n"),
            subprocess.TimeoutExpired(cmd=["git", "push"], timeout=30.0),
        ]
    )
    res_push_fail = sync_git_branch(tmp_path, timeout=30.0, runner=runner_push_timeout)
    assert res_push_fail.ok is False
    assert res_push_fail.action == "push"
    assert "Push failed" in res_push_fail.message
    assert "timed out" in res_push_fail.message
    assert res_push_fail.status.ahead == 2
