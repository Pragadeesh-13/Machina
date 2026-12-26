"""Git worktree manager, warn-only scope guard, and topological branch merging."""

from __future__ import annotations

import fnmatch
import re
import shutil
import subprocess
import uuid
from pathlib import Path

from machina.config import worktrees_dir

_PROFILE_BRANCH_PREFIX: dict[str, str] = {
    "feature": "feat",
    "bugfix": "fix",
    "refactor": "refactor",
    "perf": "perf",
}


def slugify_branch_name(title: str, *, max_len: int = 48) -> str:
    """Convert a feature title into a clean Git branch slug."""
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    if len(slug) > max_len:
        slug = slug[:max_len].rstrip("-")
    return slug


class WorktreeError(RuntimeError):
    """Raised when a Git worktree or branch operation fails."""


class MergeConflictError(WorktreeError):
    """Raised when merging a task branch into the integration branch hits a conflict."""

    def __init__(
        self,
        branch_name: str,
        target_branch: str,
        conflicting_files: list[str],
    ) -> None:
        self.branch_name = branch_name
        self.target_branch = target_branch
        self.conflicting_files = conflicting_files
        files_str = ", ".join(conflicting_files) if conflicting_files else "unknown files"
        super().__init__(
            f"Merge conflict merging {branch_name} into {target_branch}: {files_str}"
        )


class WorktreeManager:
    """Manages isolated Git worktrees, warn-only scope checks, and integration merges."""

    def __init__(self, repo_path: Path) -> None:
        self.repo_path = repo_path.resolve()

    def _git(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd or self.repo_path,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if check and proc.returncode != 0:
            raise WorktreeError(
                f"git {' '.join(args)} failed (exit {proc.returncode}): "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )
        return proc

    def get_head_commit(self) -> str:
        return self._git(["rev-parse", "HEAD"]).stdout.strip()

    def has_remote(self, remote: str = "origin") -> bool:
        proc = self._git(["remote"], check=False)
        if proc.returncode != 0:
            return False
        return remote in {r.strip() for r in proc.stdout.splitlines() if r.strip()}

    def is_ancestor(self, ancestor_ref: str, descendant_ref: str) -> bool:
        proc = self._git(
            ["merge-base", "--is-ancestor", ancestor_ref, descendant_ref],
            check=False,
        )
        return proc.returncode == 0

    def resolve_base_commit(
        self,
        base_branch: str,
        *,
        remote: str = "origin",
        fetch: bool = True,
    ) -> str:
        """Resolve the freshest safe base commit for a new run.

        Fetches `<remote>/<base_branch>` when a remote exists. Uses `<remote>/<base_branch>`
        unless local `HEAD` is strictly ahead of `<remote>/<base_branch>` (unpushed local work).
        Falls back to local `HEAD` when offline or when no remote is configured.
        """
        head_sha = self.get_head_commit()
        if not self.has_remote(remote):
            return head_sha

        if fetch:
            self._git(["fetch", remote, base_branch], check=False)

        remote_ref = f"refs/remotes/{remote}/{base_branch}"
        rev_proc = self._git(["rev-parse", "--verify", remote_ref], check=False)
        if rev_proc.returncode != 0:
            return head_sha

        remote_sha = rev_proc.stdout.strip()
        if remote_sha == head_sha:
            return remote_sha

        # If local HEAD is strictly ahead of remote, preserve local unpushed commits.
        if self.is_ancestor(remote_sha, head_sha):
            return head_sha

        # Otherwise remote is ahead or diverged (e.g. a prior PR merged on GitHub): use remote.
        return remote_sha

    def create_detached_worktree(self, run_id: str, label: str, ref: str) -> Path:
        """Create a detached read-only/ephemeral git worktree at `ref` without creating a branch."""
        wt_root = worktrees_dir(self.repo_path, run_id)
        wt_root.mkdir(parents=True, exist_ok=True)
        wt_path = wt_root / label
        if wt_path.exists():
            self.remove_worktree(wt_path)
        self._git(["worktree", "add", "--detach", str(wt_path), ref])
        return wt_path

    def sync_integration_branch(
        self,
        run_id: str,
        integration_branch: str,
        base_branch: str,
        *,
        remote: str = "origin",
        fetch: bool = True,
    ) -> tuple[bool, str]:
        """Sync `integration_branch` with the latest `<remote>/<base_branch>` before opening a PR.

        Returns `(merged, head_sha)`. Raises `MergeConflictError` if syncing hits a conflict.
        """
        target_ref: str | None = None
        if self.has_remote(remote):
            if fetch:
                self._git(["fetch", remote, base_branch], check=False)
            remote_ref = f"{remote}/{base_branch}"
            if self._git(["rev-parse", "--verify", f"refs/remotes/{remote_ref}"], check=False).returncode == 0:
                target_ref = remote_ref
        elif self.branch_exists(base_branch):
            target_ref = base_branch

        current_sha = self._git(["rev-parse", integration_branch]).stdout.strip()
        if not target_ref or self.is_ancestor(target_ref, integration_branch):
            return False, current_sha

        merge_wt = worktrees_dir(self.repo_path, run_id) / "_pr_sync"
        if merge_wt.exists():
            self.remove_worktree(merge_wt)

        merge_wt.parent.mkdir(parents=True, exist_ok=True)
        self._git(["worktree", "add", str(merge_wt), integration_branch])
        try:
            proc = self._git(
                [
                    "merge",
                    "--no-ff",
                    "-m",
                    f"chore: sync {integration_branch} with {target_ref}",
                    target_ref,
                ],
                cwd=merge_wt,
                check=False,
            )
            if proc.returncode != 0:
                conflicts_proc = self._git(
                    ["diff", "--name-only", "--diff-filter=U"],
                    cwd=merge_wt,
                    check=False,
                )
                conflicts = [
                    line.strip()
                    for line in conflicts_proc.stdout.splitlines()
                    if line.strip()
                ]
                self._git(["merge", "--abort"], cwd=merge_wt, check=False)
                combined_err = f"{proc.stdout or ''}\n{proc.stderr or ''}"
                if conflicts or "CONFLICT" in combined_err:
                    raise MergeConflictError(target_ref, integration_branch, conflicts)
                raise WorktreeError(
                    f"git merge {target_ref} into {integration_branch} failed: "
                    f"{(proc.stderr or proc.stdout or '').strip()}"
                )

            new_sha = self._git(["rev-parse", "HEAD"], cwd=merge_wt).stdout.strip()
            return True, new_sha
        finally:
            self.remove_worktree(merge_wt)

    def branch_exists(self, branch_name: str) -> bool:
        proc = self._git(
            ["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"],
            check=False,
        )
        return proc.returncode == 0

    def remote_branch_exists(self, branch_name: str, remote: str = "origin") -> bool:
        proc = self._git(
            ["show-ref", "--verify", "--quiet", f"refs/remotes/{remote}/{branch_name}"],
            check=False,
        )
        return proc.returncode == 0

    def ensure_integration_branch(
        self,
        run_id: str,
        base_commit: str,
        *,
        title: str | None = None,
        profile: str | None = None,
    ) -> str:
        """Create an integration branch at `base_commit` if it does not exist yet.

        When `title` is provided, creates a readable feature branch (e.g. `feat/<slug>`),
        deduplicating with `-2`, `-3`, ... if that branch already exists. Otherwise falls back
        to `machina/<run_id>/integration`.
        """
        slug = slugify_branch_name(title) if title else ""
        if slug:
            prefix = _PROFILE_BRANCH_PREFIX.get((profile or "").lower(), "feat")
            base_branch = f"{prefix}/{slug}"
            branch = base_branch
            suffix = 2
            while self.branch_exists(branch) or self.remote_branch_exists(branch):
                branch = f"{base_branch}-{suffix}"
                suffix += 1
            self._git(["branch", branch, base_commit])
            return branch

        branch = f"machina/{run_id}/integration"
        if not self.branch_exists(branch):
            self._git(["branch", branch, base_commit])
        return branch

    def create_worktree(
        self,
        run_id: str,
        task_id: str,
        base_ref: str,
    ) -> tuple[str, Path]:
        """Create an isolated git worktree and branch `machina/<run_id>/task/<task_id>`."""
        branch_name = f"machina/{run_id}/task/{task_id}"
        wt_root = worktrees_dir(self.repo_path, run_id)
        wt_root.mkdir(parents=True, exist_ok=True)
        wt_path = wt_root / task_id

        if wt_path.exists():
            # If the worktree is already registered and healthy, reuse it.
            if (wt_path / ".git").exists():
                return branch_name, wt_path
            shutil.rmtree(wt_path)

        self._git(["worktree", "prune"], check=False)
        if self.branch_exists(branch_name):
            self._git(["worktree", "add", str(wt_path), branch_name])
        else:
            self._git(["worktree", "add", "-b", branch_name, str(wt_path), base_ref])

        return branch_name, wt_path

    def remove_worktree(
        self,
        worktree_path: Path,
        *,
        branch_name: str | None = None,
        delete_branch: bool = False,
    ) -> None:
        """Remove a git worktree and optionally delete its branch."""
        if worktree_path.exists():
            self._git(["worktree", "remove", "--force", str(worktree_path)], check=False)
            if worktree_path.exists():
                shutil.rmtree(worktree_path, ignore_errors=True)
        self._git(["worktree", "prune"], check=False)
        if delete_branch and branch_name and self.branch_exists(branch_name):
            self._git(["branch", "-D", branch_name], check=False)

    def changed_files(self, worktree_path: Path, base_ref: str) -> list[str]:
        """Return all files changed relative to `base_ref`, including untracked files."""
        files: set[str] = set()

        diff_proc = self._git(
            ["diff", "--name-only", base_ref],
            cwd=worktree_path,
        )
        for line in diff_proc.stdout.splitlines():
            line = line.strip()
            if line:
                files.add(line)

        untracked_proc = self._git(
            ["ls-files", "--others", "--exclude-standard"],
            cwd=worktree_path,
        )
        for line in untracked_proc.stdout.splitlines():
            line = line.strip()
            if line:
                files.add(line)

        return sorted(f for f in files if not _is_transient_cache_path(f))

    def check_scope_warnings(
        self,
        worktree_path: Path,
        base_ref: str,
        allowed_files: list[str],
    ) -> list[str]:
        """Warn-only scope guard: returns changed files outside `allowed_files`."""
        if not allowed_files:
            return []

        changed = self.changed_files(worktree_path, base_ref)
        return [
            path
            for path in changed
            if not any(_matches_scope(path, pattern) for pattern in allowed_files)
        ]

    def branch_head_sha(self, branch_name: str) -> str:
        """Return the current commit SHA of `branch_name`."""
        return self._git(["rev-parse", f"refs/heads/{branch_name}"]).stdout.strip()

    def reset_branch_ref(self, branch_name: str, sha: str) -> None:
        """Move `refs/heads/<branch_name>` back to `sha` (used to roll back failed merges)."""
        self._git(["update-ref", f"refs/heads/{branch_name}", sha])

    def commit_all(self, worktree_path: Path, message: str) -> bool:
        """Stage and commit working tree changes in a worktree (excluding `.machina/` and transient caches)."""
        status = self._git(["status", "--porcelain"], cwd=worktree_path).stdout.strip()
        if not status:
            return False
        self._git(["add", "-A"], cwd=worktree_path)
        staged_names = self._git(
            ["diff", "--cached", "--name-only"], cwd=worktree_path, check=False
        ).stdout.splitlines()
        excluded = [
            p.strip()
            for p in staged_names
            if p.strip() and _is_transient_cache_path(p.strip())
        ]
        if excluded:
            self._git(["reset", "-q", "HEAD", "--", *excluded], cwd=worktree_path, check=False)
        staged = self._git(["diff", "--cached", "--quiet"], cwd=worktree_path, check=False)
        if staged.returncode == 0:
            return False
        self._git(["commit", "-m", message], cwd=worktree_path)
        return True

    def merge_task_branch(
        self,
        run_id: str,
        task_id: str,
        branch_name: str,
        integration_branch: str,
    ) -> str:
        """Merge a task branch into the integration branch using a dedicated merge worktree.

        This avoids touching the user's primary repository checkout.
        Returns the resulting commit SHA on `integration_branch`.
        """
        merge_root = worktrees_dir(self.repo_path, run_id)
        legacy_merge_wt = merge_root / "_integration"
        if legacy_merge_wt.exists():
            self.remove_worktree(legacy_merge_wt)
        merge_wt = merge_root / f"_merge_{task_id}_{uuid.uuid4().hex[:8]}"

        merge_wt.parent.mkdir(parents=True, exist_ok=True)
        self._git(["worktree", "add", str(merge_wt), integration_branch])
        try:
            proc = self._git(
                [
                    "merge",
                    "--no-ff",
                    "-m",
                    f"machina({run_id}): merge task {task_id}",
                    branch_name,
                ],
                cwd=merge_wt,
                check=False,
            )
            if proc.returncode != 0:
                conflicts_proc = self._git(
                    ["diff", "--name-only", "--diff-filter=U"],
                    cwd=merge_wt,
                    check=False,
                )
                conflicts = [
                    line.strip()
                    for line in conflicts_proc.stdout.splitlines()
                    if line.strip()
                ]
                self._git(["merge", "--abort"], cwd=merge_wt, check=False)
                combined_err = f"{proc.stdout or ''}\n{proc.stderr or ''}"
                if conflicts or "CONFLICT" in combined_err:
                    raise MergeConflictError(branch_name, integration_branch, conflicts)
                raise WorktreeError(
                    f"git merge {branch_name} into {integration_branch} failed: "
                    f"{(proc.stderr or proc.stdout or '').strip()}"
                )

            return self._git(["rev-parse", "HEAD"], cwd=merge_wt).stdout.strip()
        finally:
            self.remove_worktree(merge_wt)


_TRANSIENT_CACHE_DIRS = frozenset(
    {
        ".machina",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".tox",
        ".nox",
    }
)
_TRANSIENT_CACHE_SUFFIXES = (".pyc", ".pyo", ".pyd")
_TRANSIENT_CACHE_FILES = frozenset({".coverage"})


def is_transient_cache_path(raw: str) -> bool:
    """Return True for build/test cache artifacts that must never be committed by Machina."""
    clean = _strip_leading_rel_prefix(raw)
    if not clean:
        return False
    parts = clean.split("/")
    for part in parts:
        if part in _TRANSIENT_CACHE_DIRS or part.endswith(".egg-info"):
            return True
    name = parts[-1]
    return bool(name in _TRANSIENT_CACHE_FILES or name.endswith(_TRANSIENT_CACHE_SUFFIXES))


_is_transient_cache_path = is_transient_cache_path


def _strip_leading_rel_prefix(raw: str) -> str:
    clean = raw.strip().replace("\\", "/")
    while clean.startswith("./"):
        clean = clean[2:]
    return clean.lstrip("/")


def _matches_scope(path: str, pattern: str) -> bool:
    """Match a relative repo file path against an exact path, directory prefix, or glob."""
    normalized_path = _strip_leading_rel_prefix(path)
    normalized_pattern = _strip_leading_rel_prefix(pattern)
    if normalized_pattern.endswith("/"):
        return normalized_path.startswith(normalized_pattern)
    if normalized_path == normalized_pattern:
        return True
    return fnmatch.fnmatch(normalized_path, normalized_pattern)
