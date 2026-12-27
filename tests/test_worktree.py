"""Tests for Git worktree isolation, warn-only scope guard, and branch merging."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from machina.sandbox.worktree import MergeConflictError, WorktreeManager


def _init_fixture_repo(repo_path: Path) -> str:
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@machina.local"], cwd=repo_path, check=True)
    subprocess.run(["git", "config", "user.name", "Machina Test"], cwd=repo_path, check=True)
    (repo_path / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
    (repo_path / "README.md").write_text("# Fixture\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_path, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo_path, check=True, capture_output=True)
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_path, check=True, capture_output=True, text=True
    )
    return proc.stdout.strip()


def test_worktree_lifecycle_and_scope_warnings(tmp_path: Path) -> None:
    base_commit = _init_fixture_repo(tmp_path)
    mgr = WorktreeManager(tmp_path)

    integration = mgr.ensure_integration_branch("run-1", base_commit)
    assert integration == "machina/run-1/integration"

    branch, wt = mgr.create_worktree("run-1", "T1", integration)
    assert branch == "machina/run-1/task/T1"
    assert wt.exists()
    assert (wt / "app.py").exists()

    (wt / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    (wt / "README.md").write_text("# Updated\n", encoding="utf-8")

    warnings = mgr.check_scope_warnings(wt, integration, allowed_files=["app.py"])
    assert warnings == ["README.md"]

    assert mgr.commit_all(wt, "feat: update greet")
    merged_sha = mgr.merge_task_branch("run-1", "T1", branch, integration)
    assert merged_sha != base_commit

    mgr.remove_worktree(wt, branch_name=branch, delete_branch=True)
    assert not wt.exists()
    assert not mgr.branch_exists(branch)


def test_merge_conflict_raises_cleanly(tmp_path: Path) -> None:
    base_commit = _init_fixture_repo(tmp_path)
    mgr = WorktreeManager(tmp_path)
    integration = mgr.ensure_integration_branch("run-2", base_commit)

    b1, wt1 = mgr.create_worktree("run-2", "T1", integration)
    b2, wt2 = mgr.create_worktree("run-2", "T2", integration)

    (wt1 / "app.py").write_text("def greet():\n    return 'one'\n", encoding="utf-8")
    mgr.commit_all(wt1, "t1 change")
    mgr.merge_task_branch("run-2", "T1", b1, integration)

    (wt2 / "app.py").write_text("def greet():\n    return 'two'\n", encoding="utf-8")
    mgr.commit_all(wt2, "t2 conflicting change")

    with pytest.raises(MergeConflictError) as exc_info:
        mgr.merge_task_branch("run-2", "T2", b2, integration)
    assert "app.py" in exc_info.value.conflicting_files

    mgr.remove_worktree(wt1, branch_name=b1, delete_branch=True)
    mgr.remove_worktree(wt2, branch_name=b2, delete_branch=True)


def test_integration_branch_uses_feature_slug_and_deduplicates(tmp_path: Path) -> None:
    base_commit = _init_fixture_repo(tmp_path)
    mgr = WorktreeManager(tmp_path)

    b1 = mgr.ensure_integration_branch(
        "run-1111aaaa", base_commit, title="Add Photo Path Attachments!", profile="feature"
    )
    assert b1 == "feat/add-photo-path-attachments"

    b2 = mgr.ensure_integration_branch(
        "run-2222bbbb", base_commit, title="Add Photo Path Attachments!", profile="feature"
    )
    assert b2 == "feat/add-photo-path-attachments-2"

    b3 = mgr.ensure_integration_branch(
        "run-3333cccc", base_commit, title="Fix TUI markup brackets", profile="bugfix"
    )
    assert b3 == "fix/fix-tui-markup-brackets"


def test_sync_integration_branch_merges_cleanly_and_detects_conflicts(tmp_path: Path) -> None:
    base_commit = _init_fixture_repo(tmp_path)
    mgr = WorktreeManager(tmp_path)

    integration = mgr.ensure_integration_branch(
        "run-sync1", base_commit, title="Add helper module", profile="feature"
    )
    b1, wt1 = mgr.create_worktree("run-sync1", "T1", integration)
    (wt1 / "helper.py").write_text("X = 1\n", encoding="utf-8")
    mgr.commit_all(wt1, "feat: add helper")
    mgr.merge_task_branch("run-sync1", "T1", b1, integration)
    mgr.remove_worktree(wt1, branch_name=b1, delete_branch=True)

    (tmp_path / "README.md").write_text("# Updated on main\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "docs: update readme"], cwd=tmp_path, check=True, capture_output=True)

    merged, _ = mgr.sync_integration_branch("run-sync1", integration, "main", fetch=False)
    assert merged is True

    b2, wt2 = mgr.create_worktree("run-sync1", "T2", integration)
    (wt2 / "app.py").write_text("def greet():\n    return 'from integration'\n", encoding="utf-8")
    mgr.commit_all(wt2, "feat: integration greet")
    mgr.merge_task_branch("run-sync1", "T2", b2, integration)
    mgr.remove_worktree(wt2, branch_name=b2, delete_branch=True)

    (tmp_path / "app.py").write_text("def greet():\n    return 'from main'\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "feat: main greet"], cwd=tmp_path, check=True, capture_output=True)

    with pytest.raises(MergeConflictError) as exc_info:
        mgr.sync_integration_branch("run-sync1", integration, "main", fetch=False)
    assert "app.py" in exc_info.value.conflicting_files

def test_merge_task_branch_uses_unique_merge_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base_commit = _init_fixture_repo(tmp_path)
    mgr = WorktreeManager(tmp_path)
    integration = mgr.ensure_integration_branch("run-u1", base_commit)
    branch, wt = mgr.create_worktree("run-u1", "T1", integration)
    (wt / "app.py").write_text("def greet():\n    return 'unique'\n", encoding="utf-8")
    mgr.commit_all(wt, "feat: unique merge path")

    added_paths: list[str] = []
    original_git = WorktreeManager._git

    def _spy_git(
        self: WorktreeManager,
        args: list[str],
        *,
        cwd: Path | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        if len(args) >= 3 and args[0] == "worktree" and args[1] == "add":
            added_paths.append(args[2])
        return original_git(self, args, cwd=cwd, check=check)

    monkeypatch.setattr(WorktreeManager, "_git", _spy_git)
    mgr.merge_task_branch("run-u1", "T1", branch, integration)
    assert added_paths
    assert Path(added_paths[0]).name.startswith("_merge_T1_")
    assert Path(added_paths[0]).name != "_integration"
    assert not Path(added_paths[0]).exists()


def test_commit_all_excludes_pycache_and_test_caches_preventing_parallel_merge_conflicts(
    tmp_path: Path,
) -> None:
    """Parallel tasks in repos without .gitignore must never commit __pycache__/*.pyc and collide on merge."""
    base_commit = _init_fixture_repo(tmp_path)
    mgr = WorktreeManager(tmp_path)
    integration = mgr.ensure_integration_branch("run-pyc", base_commit)

    b1, wt1 = mgr.create_worktree("run-pyc", "T1", integration)
    b2, wt2 = mgr.create_worktree("run-pyc", "T2", integration)

    # Both tasks write different source files AND conflicting binary .pyc files
    (wt1 / "a.py").write_text("A = 1\n", encoding="utf-8")
    (wt1 / "__pycache__").mkdir()
    (wt1 / "__pycache__" / "app.cpython-314.pyc").write_bytes(b"\x01\x02\x03T1")
    (wt1 / ".pytest_cache").mkdir()
    (wt1 / ".pytest_cache" / "README.md").write_text("cache", encoding="utf-8")

    (wt2 / "b.py").write_text("B = 2\n", encoding="utf-8")
    (wt2 / "__pycache__").mkdir()
    (wt2 / "__pycache__" / "app.cpython-314.pyc").write_bytes(b"\x09\x08\x07T2")

    assert mgr.commit_all(wt1, "feat: T1") is True
    assert mgr.commit_all(wt2, "feat: T2") is True

    # Both merges must succeed with zero binary .pyc conflicts!
    mgr.merge_task_branch("run-pyc", "T1", b1, integration)
    mgr.merge_task_branch("run-pyc", "T2", b2, integration)
    mgr.remove_worktree(wt1, branch_name=b1, delete_branch=True)
    mgr.remove_worktree(wt2, branch_name=b2, delete_branch=True)


def test_prepare_and_finalize_conflict_resolution_recovers_parallel_merge(
    tmp_path: Path,
) -> None:
    base_commit = _init_fixture_repo(tmp_path)
    mgr = WorktreeManager(tmp_path)
    integration = mgr.ensure_integration_branch("run-conf", base_commit)

    b1, wt1 = mgr.create_worktree("run-conf", "T1", integration)
    b2, wt2 = mgr.create_worktree("run-conf", "T2", integration)

    (wt1 / "app.py").write_text("def greet():\n    return 'from T1'\n", encoding="utf-8")
    mgr.commit_all(wt1, "feat: T1")
    mgr.merge_task_branch("run-conf", "T1", b1, integration)
    mgr.remove_worktree(wt1, branch_name=b1, delete_branch=True)

    (wt2 / "app.py").write_text("def greet():\n    return 'from T2'\n", encoding="utf-8")
    mgr.commit_all(wt2, "feat: T2")

    with pytest.raises(MergeConflictError) as exc_info:
        mgr.merge_task_branch("run-conf", "T2", b2, integration)
    assert exc_info.value.conflicting_files == ["app.py"]

    conflicts = mgr.prepare_conflict_resolution(wt2, integration)
    assert conflicts == ["app.py"]
    assert "<<<<<<<" in (wt2 / "app.py").read_text(encoding="utf-8")

    # Reject finalizing while raw conflict markers are still present.
    still_conflicted = mgr.finalize_conflict_resolution(wt2, "resolve")
    assert still_conflicted == ["app.py"]

    # Resolve cleanly and finalize, then merge into integration branch.
    (wt2 / "app.py").write_text("def greet():\n    return 'from T1 + T2'\n", encoding="utf-8")
    assert mgr.finalize_conflict_resolution(wt2, "resolve app.py conflict") == []

    merged_sha = mgr.merge_task_branch("run-conf", "T2", b2, integration)
    assert merged_sha
    mgr.remove_worktree(wt2, branch_name=b2, delete_branch=True)



