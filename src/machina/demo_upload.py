"""GitHub repository parsing and PR demo asset upload (release & media branch)."""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from machina.config import DemoConfig
from machina.sandbox.worktree import slugify_branch_name

_GITHUB_REMOTE_RE = re.compile(
    r"^(?:(?:https?|ssh)://(?:[^/@\s]+@)?|git@)github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$"
)


def parse_github_repo(remote_url: str) -> str | None:
    """Extract `owner/repo` from a GitHub HTTPS/SSH remote URL, or return `None`."""
    url = (remote_url or "").strip()
    if not url:
        return None
    match = _GITHUB_REMOTE_RE.match(url)
    return match.group(1) if match else None


def _run_cmd(
    cmd: list[str],
    *,
    cwd: Path,
    run_fn: Callable[..., Any],
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, Any] = {
        "cwd": cwd,
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "check": False,
    }
    effective_timeout = timeout if timeout is not None else (30 if run_fn is subprocess.run else None)
    if effective_timeout is not None:
        kwargs["timeout"] = effective_timeout
    return run_fn(cmd, **kwargs)


def detect_github_repo(
    repo_path: Path,
    *,
    run_fn: Callable[..., Any] | None = None,
) -> str | None:
    """Resolve `owner/repo` from `git remote get-url origin` in `repo_path`."""
    runner = run_fn or subprocess.run
    try:
        proc = _run_cmd(["git", "remote", "get-url", "origin"], cwd=repo_path, run_fn=runner)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return parse_github_repo(proc.stdout or "")


def _ensure_github_release(repo_path: Path, tag: str, run_fn: Callable[..., Any]) -> bool:
    view_proc = _run_cmd(["gh", "release", "view", tag], cwd=repo_path, run_fn=run_fn, timeout=30)
    if view_proc.returncode == 0:
        return True
    create_cmd = [
        "gh",
        "release",
        "create",
        tag,
        "--prerelease",
        "--title",
        "Machina PR Demo Videos",
        "--notes",
        "Automated demo video assets attached to Machina pull requests.",
    ]
    return _run_cmd(create_cmd, cwd=repo_path, run_fn=run_fn, timeout=30).returncode == 0


def _upload_to_release(
    *,
    repo_path: Path,
    repo_slug: str,
    tag: str,
    asset_name: str,
    local_path: Path,
    run_fn: Callable[..., Any],
    find_tool: Callable[[str], str | None],
) -> str | None:
    if not find_tool("gh"):
        return None
    try:
        if not _ensure_github_release(repo_path, tag, run_fn):
            return None
        with tempfile.TemporaryDirectory(prefix="machina-asset-") as tmp_dir:
            named_asset = Path(tmp_dir) / asset_name
            shutil.copy2(local_path, named_asset)
            up_proc = _run_cmd(
                ["gh", "release", "upload", tag, str(named_asset), "--clobber"],
                cwd=repo_path,
                run_fn=run_fn,
                timeout=90,
            )
            if up_proc.returncode != 0:
                return None
    except (OSError, subprocess.SubprocessError):
        return None
    return f"https://github.com/{repo_slug}/releases/download/{tag}/{asset_name}"


def _checkout_media_worktree(
    repo_path: Path,
    wt_path: Path,
    media_branch: str,
    runner: Callable[..., Any],
    *,
    allow_mock_mkdir: bool,
) -> bool:
    _run_cmd(["git", "fetch", "origin", media_branch], cwd=repo_path, run_fn=runner)
    remote_ref = f"refs/remotes/origin/{media_branch}"
    local_ref = f"refs/heads/{media_branch}"
    remote_exists = (
        _run_cmd(["git", "show-ref", "--verify", "--quiet", remote_ref], cwd=repo_path, run_fn=runner).returncode
        == 0
    )
    local_exists = (
        _run_cmd(["git", "show-ref", "--verify", "--quiet", local_ref], cwd=repo_path, run_fn=runner).returncode
        == 0
    )
    if remote_exists:
        add_cmd = ["git", "worktree", "add", "-B", media_branch, str(wt_path), f"origin/{media_branch}"]
    elif local_exists:
        add_cmd = ["git", "worktree", "add", str(wt_path), media_branch]
    else:
        add_cmd = ["git", "worktree", "add", "--orphan", "-b", media_branch, str(wt_path)]
    if _run_cmd(add_cmd, cwd=repo_path, run_fn=runner).returncode != 0:
        return False
    if not wt_path.exists():
        if not allow_mock_mkdir:
            return False
        wt_path.mkdir(parents=True, exist_ok=True)
    return True


def _commit_and_push_media(
    wt_path: Path,
    local_path: Path,
    asset_name: str,
    media_branch: str,
    runner: Callable[..., Any],
) -> bool:
    rel_dest = Path("demos") / asset_name
    dest = wt_path / rel_dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(local_path, dest)
    if _run_cmd(["git", "add", str(rel_dest)], cwd=wt_path, run_fn=runner).returncode != 0:
        return False
    _run_cmd(["git", "commit", "-m", f"chore(demos): add {asset_name}"], cwd=wt_path, run_fn=runner)
    return _run_cmd(["git", "push", "-u", "origin", media_branch], cwd=wt_path, run_fn=runner).returncode == 0


def upload_to_media_branch(
    *,
    repo_path: Path,
    run_id: str,
    stage: str,
    local_path: Path,
    media_branch: str,
    repo_slug: str,
    run_fn: Callable[..., Any] | None = None,
) -> str | None:
    """Commit and push `local_path` to `media_branch` and return its GitHub raw URL."""
    runner = run_fn or subprocess.run
    slug = slugify_branch_name(run_id) or "demo"
    asset_name = f"{slug}-{stage}{local_path.suffix}"
    try:
        with tempfile.TemporaryDirectory(prefix="machina-media-") as tmp_dir:
            wt_path = Path(tmp_dir) / "wt"
            if not _checkout_media_worktree(
                repo_path, wt_path, media_branch, runner, allow_mock_mkdir=run_fn is not None
            ):
                return None
            try:
                if not _commit_and_push_media(wt_path, local_path, asset_name, media_branch, runner):
                    return None
                return f"https://github.com/{repo_slug}/raw/{media_branch}/demos/{asset_name}"
            finally:
                _run_cmd(["git", "worktree", "remove", "--force", str(wt_path)], cwd=repo_path, run_fn=runner)
                _run_cmd(["git", "worktree", "prune"], cwd=repo_path, run_fn=runner)
    except (OSError, subprocess.SubprocessError):
        return None


def upload_demo_asset(
    *,
    repo_path: Path,
    run_id: str,
    stage: str,
    local_path: Path,
    config: DemoConfig,
    run_fn: Callable[..., Any] | None = None,
    find_tool: Callable[[str], str | None] | None = None,
) -> str | None:
    """Upload `local_path` using `config.upload_strategy` and return a GitHub-embeddable HTTPS URL."""
    if config.upload_strategy == "none" or not local_path.exists():
        return None

    runner = run_fn or subprocess.run
    tool_finder = find_tool or shutil.which
    repo_slug = detect_github_repo(repo_path, run_fn=runner)
    if not repo_slug:
        return None

    slug = slugify_branch_name(run_id) or "demo"
    asset_name = f"{slug}-{stage}{local_path.suffix}"

    if config.upload_strategy == "release":
        return _upload_to_release(
            repo_path=repo_path,
            repo_slug=repo_slug,
            tag=config.release_tag,
            asset_name=asset_name,
            local_path=local_path,
            run_fn=runner,
            find_tool=tool_finder,
        )

    if config.upload_strategy == "media_branch":
        return upload_to_media_branch(
            repo_path=repo_path,
            run_id=slug,
            stage=stage,
            local_path=local_path,
            media_branch=config.media_branch,
            repo_slug=repo_slug,
            run_fn=runner,
        )

    return None
