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


def _format_syncing_label(status: GitSyncStatus | None) -> str:
    """Render the in-progress label while a git sync is running."""
    if status is not None and status.branch:
        return f"{status.branch} ↻"
    return "git ↻"


def _format_ahead_behind(branch: str, ahead: int, behind: int) -> str:
    """Render branch name with optional behind/ahead counters."""
    if behind == 0 and ahead == 0:
        return f"{branch} ✓"
    parts = [branch]
    if behind > 0:
        parts.append(f"↓{behind}")
    if ahead > 0:
        parts.append(f"↑{ahead}")
    return " ".join(parts)


def format_git_sync_label(status: GitSyncStatus | None, *, syncing: bool = False) -> str:
    """Render a concise VS Code-style sidebar label for git sync state."""
    if syncing:
        return _format_syncing_label(status)
    if status is None:
        return "git …"
    if not status.is_repo:
        return "git (no repo)"
    if status.branch == "HEAD":
        return "detached"
    if not status.has_upstream:
        return f"{status.branch} !" if status.error else f"{status.branch} (no upstream)"
    return _format_ahead_behind(status.branch, status.ahead, status.behind)


def _summarize_git_error(raw: str, *, prefix: str) -> str:
    """Return a compact single-line error message preserving key git details."""
    lines = [line.strip() for line in (raw or "").splitlines() if line.strip()]
    if not lines:
        return f"{prefix}: unknown git error."
    summary = " | ".join(lines)
    if len(summary) > _MAX_ERROR_CHARS:
        summary = summary[: _MAX_ERROR_CHARS - 1].rstrip() + "…"
    return f"{prefix}: {summary}"


def _extract_git_error(
    proc: subprocess.CompletedProcess[str] | None,
    exc: str | None,
    *,
    prefix: str,
) -> str:
    """Build a summarized error message from a failed git subprocess or exception."""
    raw_err = exc or ((proc.stderr or proc.stdout) if proc is not None else "")
    return _summarize_git_error(raw_err, prefix=prefix)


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


def _resolve_branch(
    repo_path: Path,
    *,
    timeout: float,
    runner: GitRunner | None = None,
) -> tuple[str | None, GitSyncStatus | None]:
    """Resolve the current branch name, or return a terminal GitSyncStatus."""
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
        return None, GitSyncStatus(is_repo=False, branch="", error=err)

    branch = (branch_proc.stdout or "").strip()
    if not branch:
        return None, GitSyncStatus(
            is_repo=False, branch="", error="Could not determine current branch"
        )
    if branch == "HEAD":
        return None, GitSyncStatus(is_repo=True, branch="HEAD", has_upstream=False)
    return branch, None


def _try_fetch(
    repo_path: Path,
    *,
    timeout: float,
    runner: GitRunner | None = None,
) -> str | None:
    """Run non-fatal `git fetch --quiet`, returning a summarized error on failure."""
    fetch_proc, fetch_exc = _run_git(
        repo_path,
        ["fetch", "--quiet"],
        timeout=timeout,
        runner=runner,
    )
    if fetch_proc is None or fetch_proc.returncode != 0:
        return _extract_git_error(fetch_proc, fetch_exc, prefix="Fetch failed")
    return None


def _parse_rev_list_counts(raw_counts: str) -> tuple[int, int] | str:
    """Parse `git rev-list --left-right --count` output into `(ahead, behind)`."""
    parts = raw_counts.split()
    if len(parts) != 2:
        return f"Unexpected rev-list output: {raw_counts!r}"
    try:
        return max(0, int(parts[0])), max(0, int(parts[1]))
    except ValueError:
        return f"Invalid rev-list counts: {raw_counts!r}"


def get_git_sync_status(
    repo_path: Path,
    *,
    fetch: bool = True,
    timeout: float = 10.0,
    runner: GitRunner | None = None,
) -> GitSyncStatus:
    """Inspect the active branch and ahead/behind counts against its upstream."""
    branch, terminal_status = _resolve_branch(repo_path, timeout=timeout, runner=runner)
    if terminal_status is not None or branch is None:
        return terminal_status or GitSyncStatus(is_repo=False, branch="")

    fetch_error = _try_fetch(repo_path, timeout=timeout, runner=runner) if fetch else None

    rev_proc, _ = _run_git(
        repo_path,
        ["rev-list", "--left-right", "--count", "HEAD...@{u}"],
        timeout=timeout,
        runner=runner,
    )
    if rev_proc is None or rev_proc.returncode != 0:
        return GitSyncStatus(
            is_repo=True,
            branch=branch,
            has_upstream=False,
            error=fetch_error,
        )

    parsed = _parse_rev_list_counts((rev_proc.stdout or "").strip())
    if isinstance(parsed, str):
        return GitSyncStatus(
            is_repo=True,
            branch=branch,
            has_upstream=False,
            error=fetch_error or parsed,
        )

    ahead, behind = parsed
    return GitSyncStatus(
        is_repo=True,
        branch=branch,
        ahead=ahead,
        behind=behind,
        has_upstream=True,
        error=fetch_error,
    )


def _preflight_sync_guard(status: GitSyncStatus) -> GitSyncResult | None:
    """Return an early GitSyncResult when no pull/push should be executed."""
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
    return None


def _run_sync_step(
    repo_path: Path,
    args: list[str],
    *,
    action: GitSyncAction,
    prefix: str,
    timeout: float,
    runner: GitRunner | None,
    status: GitSyncStatus,
) -> GitSyncResult | None:
    """Run a pull or push step, returning a failure GitSyncResult on error."""
    proc, exc = _run_git(repo_path, args, timeout=timeout, runner=runner)
    if proc is None or proc.returncode != 0:
        return GitSyncResult(
            ok=False,
            action=action,
            message=_extract_git_error(proc, exc, prefix=prefix),
            status=status,
        )
    return None


def _sync_success_result(
    status: GitSyncStatus,
    refreshed: GitSyncStatus,
    *,
    did_pull: bool,
    did_push: bool,
) -> GitSyncResult:
    """Build the success GitSyncResult describing what was pulled/pushed."""
    if did_pull and did_push:
        return GitSyncResult(
            ok=True,
            action="pull_and_push",
            message=(
                f"Pulled {status.behind} and pushed {status.ahead} commit(s) on {status.branch}."
            ),
            status=refreshed,
        )
    if did_pull:
        return GitSyncResult(
            ok=True,
            action="pull",
            message=f"Pulled {status.behind} commit(s) on {status.branch}.",
            status=refreshed,
        )
    return GitSyncResult(
        ok=True,
        action="push",
        message=f"Pushed {status.ahead} commit(s) on {status.branch}.",
        status=refreshed,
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
    guard = _preflight_sync_guard(status)
    if guard is not None:
        return guard

    did_pull = status.behind > 0
    did_push = status.ahead > 0

    if did_pull:
        pull_err = _run_sync_step(
            repo_path,
            ["pull", "--ff-only"],
            action="pull",
            prefix="Pull failed",
            timeout=timeout,
            runner=runner,
            status=status,
        )
        if pull_err is not None:
            return pull_err

    if did_push:
        push_err = _run_sync_step(
            repo_path,
            ["push"],
            action="push",
            prefix="Push failed",
            timeout=timeout,
            runner=runner,
            status=status,
        )
        if push_err is not None:
            return push_err

    refreshed = get_git_sync_status(
        repo_path,
        fetch=False,
        timeout=min(timeout, 10.0),
        runner=runner,
    )
    return _sync_success_result(status, refreshed, did_pull=did_pull, did_push=did_push)
