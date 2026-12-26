"""Pure-stdlib helpers for inspecting and syncing a repository's git branch state."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

GitSyncAction = Literal["none", "pull", "push", "pull_and_push", "fetch"]
GitRunner = Callable[..., subprocess.CompletedProcess[str]]

_MAX_ERROR_CHARS = 240


@dataclass(frozen=True)
class GitSyncStatus:
    """Snapshot of the active repository branch and upstream ahead/behind counts."""

    is_repo: bool
    branch: str
    ahead: int = 0
    behind: int = 0
    has_upstream: bool = False
    error: str | None = None


@dataclass(frozen=True)
class GitSyncResult:
    """Outcome of attempting to synchronize the current branch with its upstream."""

    ok: bool
    action: GitSyncAction
    message: str
    status: GitSyncStatus


def format_git_sync_label(status: GitSyncStatus | None, *, syncing: bool = False) -> str:
    """Render a concise VS Code-style sidebar label for git sync state."""
    if syncing:
        if status is not None and status.branch:
            return f"{status.branch} ↻"
        return "git ↻"
    if status is None:
        return "git …"
    if not status.is_repo:
        return "git (no repo)"
    if status.branch == "HEAD":
        return "detached"
    if status.error and not status.has_upstream:
        return f"{status.branch} !"
    if not status.has_upstream:
        return f"{status.branch} (no upstream)"
    if status.behind == 0 and status.ahead == 0:
        return f"{status.branch} ✓"
    parts = [status.branch]
    if status.behind > 0:
        parts.append(f"↓{status.behind}")
    if status.ahead > 0:
        parts.append(f"↑{status.ahead}")
    return " ".join(parts)


def _summarize_git_error(raw: str, *, prefix: str) -> str:
    """Return a compact single-line error message preserving key git details."""
    lines = [line.strip() for line in (raw or "").splitlines() if line.strip()]
    if not lines:
        return f"{prefix}: unknown git error."
    summary = " | ".join(lines)
    if len(summary) > _MAX_ERROR_CHARS:
        summary = summary[: _MAX_ERROR_CHARS - 1].rstrip() + "…"
    return f"{prefix}: {summary}"


def _run_git(
    repo_path: Path,
    args: list[str],
    *,
    timeout: float,
    runner: GitRunner | None = None,
) -> tuple[subprocess.CompletedProcess[str] | None, str | None]:
    """Execute a git command safely without raising subprocess/OS exceptions."""
    run_fn: GitRunner = runner if runner is not None else subprocess.run
    try:
        proc = run_fn(
            ["git", *args],
            cwd=str(repo_path),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
        return proc, None
    except subprocess.TimeoutExpired:
        return None, f"git {' '.join(args)} timed out after {timeout:.1f}s"
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc) or exc.__class__.__name__


def get_git_sync_status(
    repo_path: Path,
    *,
    fetch: bool = True,
    timeout: float = 10.0,
    runner: GitRunner | None = None,
) -> GitSyncStatus:
    """Inspect the active branch and ahead/behind counts against its upstream."""
    branch_proc, branch_err = _run_git(
        repo_path,
        ["rev-parse", "--abbrev-ref", "HEAD"],
        timeout=timeout,
        runner=runner,
    )
    if branch_proc is None or branch_proc.returncode != 0:
        err = (
            branch_err
            or ((branch_proc.stderr or branch_proc.stdout).strip() if branch_proc else "")
            or "Not a git repository"
        )
        return GitSyncStatus(is_repo=False, branch="", error=err)

    branch = (branch_proc.stdout or "").strip()
    if not branch:
        return GitSyncStatus(is_repo=False, branch="", error="Could not determine current branch")
    if branch == "HEAD":
        return GitSyncStatus(is_repo=True, branch="HEAD", has_upstream=False)

    fetch_error: str | None = None
    if fetch:
        fetch_proc, fetch_exc = _run_git(
            repo_path,
            ["fetch", "--quiet"],
            timeout=timeout,
            runner=runner,
        )
        if fetch_proc is None or fetch_proc.returncode != 0:
            raw_fetch_err = fetch_exc or (
                (fetch_proc.stderr or fetch_proc.stdout) if fetch_proc is not None else ""
            )
            fetch_error = _summarize_git_error(raw_fetch_err, prefix="Fetch failed")

    rev_proc, rev_err = _run_git(
        repo_path,
        ["rev-list", "--left-right", "--count", "HEAD...@{u}"],
        timeout=timeout,
        runner=runner,
    )
    if rev_proc is None or rev_proc.returncode != 0:
        _ = rev_err
        return GitSyncStatus(
            is_repo=True,
            branch=branch,
            has_upstream=False,
            error=fetch_error,
        )

    raw_counts = (rev_proc.stdout or "").strip()
    parts = raw_counts.split()
    if len(parts) != 2:
        return GitSyncStatus(
            is_repo=True,
            branch=branch,
            has_upstream=False,
            error=fetch_error or f"Unexpected rev-list output: {raw_counts!r}",
        )

    try:
        ahead = max(0, int(parts[0]))
        behind = max(0, int(parts[1]))
    except ValueError:
        return GitSyncStatus(
            is_repo=True,
            branch=branch,
            has_upstream=False,
            error=fetch_error or f"Invalid rev-list counts: {raw_counts!r}",
        )

    return GitSyncStatus(
        is_repo=True,
        branch=branch,
        ahead=ahead,
        behind=behind,
        has_upstream=True,
        error=fetch_error,
    )


def sync_git_branch(
    repo_path: Path,
    *,
    timeout: float = 30.0,
    runner: GitRunner | None = None,
) -> GitSyncResult:
    """Fetch, fast-forward pull when behind, push when ahead, and refresh status."""
    status = get_git_sync_status(
        repo_path,
        fetch=True,
        timeout=min(timeout, 15.0),
        runner=runner,
    )
    if not status.is_repo:
        return GitSyncResult(
            ok=False,
            action="none",
            message="Not a git repository.",
            status=status,
        )
    if status.branch == "HEAD":
        return GitSyncResult(
            ok=False,
            action="none",
            message="Detached HEAD — checkout a branch to sync.",
            status=status,
        )
    if not status.has_upstream:
        return GitSyncResult(
            ok=False,
            action="none",
            message=f"Branch '{status.branch}' has no upstream configured.",
            status=status,
        )
    if status.behind == 0 and status.ahead == 0:
        return GitSyncResult(
            ok=True,
            action="none",
            message=f"{status.branch} is already up to date.",
            status=status,
        )

    did_pull = status.behind > 0
    did_push = status.ahead > 0

    if did_pull:
        pull_proc, pull_exc = _run_git(
            repo_path,
            ["pull", "--ff-only"],
            timeout=timeout,
            runner=runner,
        )
        if pull_proc is None or pull_proc.returncode != 0:
            raw_pull_err = pull_exc or (
                (pull_proc.stderr or pull_proc.stdout) if pull_proc is not None else ""
            )
            return GitSyncResult(
                ok=False,
                action="pull",
                message=_summarize_git_error(raw_pull_err, prefix="Pull failed"),
                status=status,
            )

    if did_push:
        push_proc, push_exc = _run_git(
            repo_path,
            ["push"],
            timeout=timeout,
            runner=runner,
        )
        if push_proc is None or push_proc.returncode != 0:
            raw_push_err = push_exc or (
                (push_proc.stderr or push_proc.stdout) if push_proc is not None else ""
            )
            return GitSyncResult(
                ok=False,
                action="push",
                message=_summarize_git_error(raw_push_err, prefix="Push failed"),
                status=status,
            )

    refreshed = get_git_sync_status(
        repo_path,
        fetch=False,
        timeout=min(timeout, 10.0),
        runner=runner,
    )

    if did_pull and did_push:
        action: GitSyncAction = "pull_and_push"
        message = f"Pulled {status.behind} and pushed {status.ahead} commit(s) on {status.branch}."
    elif did_pull:
        action = "pull"
        message = f"Pulled {status.behind} commit(s) on {status.branch}."
    else:
        action = "push"
        message = f"Pushed {status.ahead} commit(s) on {status.branch}."

    return GitSyncResult(
        ok=True,
        action=action,
        message=message,
        status=refreshed,
    )
