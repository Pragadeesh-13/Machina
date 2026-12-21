"""Git worktree manager, warn-only scope guard, and topological branch merging."""

from __future__ import annotations

import fnmatch
import shutil
import subprocess
from pathlib import Path

from machina.config import worktrees_dir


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
            capture_output=True,
            text=True,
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

    def branch_exists(self, branch_name: str) -> bool:
        proc = self._git(
            ["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"],
            check=False,
        )
        return proc.returncode == 0

    def ensure_integration_branch(self, run_id: str, base_commit: str) -> str:
        """Create `machina/<run_id>/integration` at `base_commit` if it does not exist yet."""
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

        return sorted(files)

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
        warnings: list[str] = []
        for path in changed:
            if not any(_matches_scope(path, pattern) for pattern in allowed_files):
                warnings.append(path)
        return warnings

    def commit_all(self, worktree_path: Path, message: str) -> bool:
        """Stage and commit all working tree changes in a worktree."""
        status = self._git(["status", "--porcelain"], cwd=worktree_path).stdout.strip()
        if not status:
            return False
        self._git(["add", "-A"], cwd=worktree_path)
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
        merge_wt = worktrees_dir(self.repo_path, run_id) / "_integration"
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
                raise MergeConflictError(branch_name, integration_branch, conflicts)

            return self._git(["rev-parse", "HEAD"], cwd=merge_wt).stdout.strip()
        finally:
            self.remove_worktree(merge_wt)


def _matches_scope(path: str, pattern: str) -> bool:
    """Match a relative repo file path against an exact path, directory prefix, or glob."""
    normalized_path = path.lstrip("./")
    normalized_pattern = pattern.lstrip("./")
    if normalized_pattern.endswith("/"):
        return normalized_path.startswith(normalized_pattern)
    if normalized_path == normalized_pattern:
        return True
    return fnmatch.fnmatch(normalized_path, normalized_pattern)
