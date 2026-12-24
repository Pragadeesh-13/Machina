"""Tests for deleting completed/failed/aborted runs via the sidebar trash icon."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from textual.widgets import Static

from machina.models import RunProfile, RunRecord, RunStatus
from machina.tui import MachinaTUI
from tests.test_mcp_and_workers import InMemoryStore


class _SpyStore(InMemoryStore):
    """InMemoryStore subclass that records delete_run invocations."""

    def __init__(self) -> None:
        super().__init__()
        self.deleted_ids: list[str] = []

    async def delete_run(self, run_id: str) -> None:
        self.deleted_ids.append(run_id)
        await super().delete_run(run_id)


def _make_run(
    run_id: str,
    status: RunStatus,
    *,
    title: str | None = None,
    repo_path: Path | str = "/tmp/demo",
    profile: RunProfile = RunProfile.FEATURE,
) -> RunRecord:
    return RunRecord(
        id=run_id,
        title=title or f"Run {run_id}",
        repo_path=str(repo_path),
        profile=profile,
        base_commit="1234567890abcdef",
        integration_branch=f"machina/{run_id}/integration",
        status=status,
    )


def _sidebar_plain_text(app: MachinaTUI) -> str:
    return str(app.query_one("#sidebar-content", Static).render())


@pytest.mark.asyncio
async def test_completed_collapsed_hides_trash_and_clears_delete_targets(
    tmp_path: Path,
) -> None:
    store = _SpyStore()
    store.runs["run-done"] = _make_run("run-done", RunStatus.COMPLETED, repo_path=tmp_path)
    store.runs["run-fail"] = _make_run("run-fail", RunStatus.FAILED, repo_path=tmp_path)

    app = MachinaTUI(repo_path=tmp_path, store=store, t3_catalog=[])  # type: ignore[arg-type]
    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        app._completed_expanded = False
        app._update_sidebar(force=True)
        await pilot.pause()

        assert "🗑" not in _sidebar_plain_text(app)
        assert app._sidebar_delete_targets == []


@pytest.mark.asyncio
async def test_completed_expanded_shows_trash_only_for_terminal_statuses(
    tmp_path: Path,
) -> None:
    store = _SpyStore()
    store.runs["run-running"] = _make_run(
        "run-running", RunStatus.RUNNING, title="Active Run", repo_path=tmp_path
    )
    store.runs["run-await"] = _make_run(
        "run-await", RunStatus.AWAITING_APPROVAL, title="Awaiting Run", repo_path=tmp_path
    )
    store.runs["run-done"] = _make_run(
        "run-done", RunStatus.COMPLETED, title="Done Run", repo_path=tmp_path
    )
    store.runs["run-fail"] = _make_run(
        "run-fail", RunStatus.FAILED, title="Failed Run", repo_path=tmp_path
    )
    store.runs["run-abort"] = _make_run(
        "run-abort", RunStatus.ABORTED, title="Aborted Run", repo_path=tmp_path
    )

    app = MachinaTUI(repo_path=tmp_path, store=store, t3_catalog=[])  # type: ignore[arg-type]
    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        app._ongoing_expanded = True
        app._completed_expanded = True
        app._update_sidebar(force=True)
        await pilot.pause()

        sidebar_text = _sidebar_plain_text(app)
        assert "🗑" in sidebar_text

        target_ids = {run_id for _line, _xs, _xe, run_id in app._sidebar_delete_targets}
        assert target_ids == {"run-done", "run-fail", "run-abort"}
        assert "run-running" not in target_ids
        assert "run-await" not in target_ids


@pytest.mark.asyncio
async def test_click_hits_sidebar_delete_uses_content_region_padding(
    tmp_path: Path,
) -> None:
    store = _SpyStore()
    store.runs["run-done"] = _make_run(
        "run-done", RunStatus.COMPLETED, title="Done Run", repo_path=tmp_path
    )

    app = MachinaTUI(repo_path=tmp_path, store=store, t3_catalog=[])  # type: ignore[arg-type]
    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        app._completed_expanded = True
        app._update_sidebar(force=True)
        await pilot.pause()

        assert len(app._sidebar_delete_targets) == 1
        line_idx, x_start, x_end, run_id = app._sidebar_delete_targets[0]
        assert run_id == "run-done"

        sb = app.query_one("#sidebar-content", Static)
        cr = sb.content_region
        assert cr.x > sb.region.x  # confirms padding: 0 1;

        # Inside trash icon bounds relative to content_region -> hit.
        hit_event = SimpleNamespace(screen_x=cr.x + x_start, screen_y=cr.y + line_idx)
        assert app._click_hits_sidebar_delete(hit_event) == "run-done"  # type: ignore[arg-type]

        # Shifting by raw region instead of content_region when x_start == 0 or
        # clicking just before x_start -> miss.
        left_miss = SimpleNamespace(screen_x=cr.x + x_start - 1, screen_y=cr.y + line_idx)
        assert app._click_hits_sidebar_delete(left_miss) is None  # type: ignore[arg-type]

        # At or past x_end -> miss.
        right_miss = SimpleNamespace(screen_x=cr.x + x_end, screen_y=cr.y + line_idx)
        assert app._click_hits_sidebar_delete(right_miss) is None  # type: ignore[arg-type]

        # Wrong line -> miss.
        line_miss = SimpleNamespace(screen_x=cr.x + x_start, screen_y=cr.y + line_idx + 1)
        assert app._click_hits_sidebar_delete(line_miss) is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_click_hits_sidebar_delete_returns_none_when_sidebar_hidden(
    tmp_path: Path,
) -> None:
    store = _SpyStore()
    store.runs["run-done"] = _make_run(
        "run-done", RunStatus.COMPLETED, title="Done Run", repo_path=tmp_path
    )

    app = MachinaTUI(repo_path=tmp_path, store=store, t3_catalog=[])  # type: ignore[arg-type]
    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        app._completed_expanded = True
        app._update_sidebar(force=True)
        await pilot.pause()

        line_idx, x_start, _x_end, _run_id = app._sidebar_delete_targets[0]
        sb = app.query_one("#sidebar-content", Static)
        event = SimpleNamespace(
            screen_x=sb.content_region.x + x_start,
            screen_y=sb.content_region.y + line_idx,
        )

        app.query_one("#sidebar").display = False
        assert app._click_hits_sidebar_delete(event) is None  # type: ignore[arg-type]

        app.query_one("#sidebar").display = True
        sb.display = False
        assert app._click_hits_sidebar_delete(event) is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_delete_completed_run_removes_from_store_and_switches_to_remaining_run(
    tmp_path: Path,
) -> None:
    store = _SpyStore()
    store.runs["run-1"] = _make_run("run-1", RunStatus.COMPLETED, title="First", repo_path=tmp_path)
    store.runs["run-2"] = _make_run("run-2", RunStatus.COMPLETED, title="Second", repo_path=tmp_path)

    app = MachinaTUI(repo_path=tmp_path, store=store, t3_catalog=[])  # type: ignore[arg-type]
    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        app.active_run_id = "run-1"
        app._completed_expanded = True
        app._update_sidebar(force=True)
        await pilot.pause()

        await app._delete_completed_run("run-1")
        await pilot.pause()

        assert "run-1" in store.deleted_ids
        assert "run-1" not in store.runs
        assert all(r.id != "run-1" for r in app.runs)
        assert app.active_run_id == "run-2"
        assert "First" not in _sidebar_plain_text(app)
        assert "Second" in _sidebar_plain_text(app)


@pytest.mark.asyncio
async def test_delete_completed_run_last_run_sets_active_run_id_none(
    tmp_path: Path,
) -> None:
    store = _SpyStore()
    store.runs["run-only"] = _make_run(
        "run-only", RunStatus.COMPLETED, title="Only Run", repo_path=tmp_path
    )

    app = MachinaTUI(repo_path=tmp_path, store=store, t3_catalog=[])  # type: ignore[arg-type]
    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        app.active_run_id = "run-only"
        app._completed_expanded = True
        app._update_sidebar(force=True)
        await pilot.pause()

        await app._delete_completed_run("run-only")
        await pilot.pause()

        assert store.deleted_ids == ["run-only"]
        assert app.runs == []
        assert app.active_run_id is None
        assert "Only Run" not in _sidebar_plain_text(app)


@pytest.mark.asyncio
async def test_delete_completed_run_cleans_up_run_dir_and_ignores_missing_dir(
    tmp_path: Path,
) -> None:
    store = _SpyStore()
    store.runs["run-with-dir"] = _make_run(
        "run-with-dir", RunStatus.COMPLETED, title="With Dir", repo_path=tmp_path
    )
    store.runs["run-no-dir"] = _make_run(
        "run-no-dir", RunStatus.ABORTED, title="No Dir", repo_path=tmp_path
    )

    run_dir = tmp_path / ".machina" / "runs" / "run-with-dir"
    run_dir.mkdir(parents=True)
    (run_dir / "state.json").write_text("{}", encoding="utf-8")
    missing_dir = tmp_path / ".machina" / "runs" / "run-no-dir"
    assert not missing_dir.exists()

    app = MachinaTUI(repo_path=tmp_path, store=store, t3_catalog=[])  # type: ignore[arg-type]
    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        await app._delete_completed_run("run-with-dir")
        await app._delete_completed_run("run-no-dir")
        await pilot.pause()

        assert not run_dir.exists()
        assert not missing_dir.exists()
        assert set(store.deleted_ids) == {"run-with-dir", "run-no-dir"}


@pytest.mark.asyncio
async def test_delete_completed_run_refuses_ongoing_and_handles_unknown_id(
    tmp_path: Path,
) -> None:
    store = _SpyStore()
    store.runs["run-running"] = _make_run(
        "run-running", RunStatus.RUNNING, title="Still Running", repo_path=tmp_path
    )
    store.runs["run-await"] = _make_run(
        "run-await", RunStatus.AWAITING_APPROVAL, title="Waiting", repo_path=tmp_path
    )
    running_dir = tmp_path / ".machina" / "runs" / "run-running"
    running_dir.mkdir(parents=True)

    app = MachinaTUI(repo_path=tmp_path, store=store, t3_catalog=[])  # type: ignore[arg-type]
    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        app.active_run_id = "run-running"

        await app._delete_completed_run("run-running")
        await app._delete_completed_run("run-await")
        await app._delete_completed_run("does-not-exist")
        await pilot.pause()

        assert store.deleted_ids == []
        assert "run-running" in store.runs
        assert "run-await" in store.runs
        assert {r.id for r in app.runs} == {"run-running", "run-await"}
        assert app.active_run_id == "run-running"
        assert running_dir.exists()


@pytest.mark.asyncio
async def test_pilot_click_trash_icon_deletes_completed_run_end_to_end(
    tmp_path: Path,
) -> None:
    store = _SpyStore()
    store.runs["run-keep"] = _make_run(
        "run-keep", RunStatus.RUNNING, title="Keep Active", repo_path=tmp_path
    )
    store.runs["run-del"] = _make_run(
        "run-del", RunStatus.COMPLETED, title="Delete Me", repo_path=tmp_path
    )

    app = MachinaTUI(repo_path=tmp_path, store=store, t3_catalog=[])  # type: ignore[arg-type]
    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        app._completed_expanded = True
        app._update_sidebar(force=True)
        await pilot.pause()

        assert len(app._sidebar_delete_targets) == 1
        line_idx, x_start, _x_end, run_id = app._sidebar_delete_targets[0]
        assert run_id == "run-del"

        sb = app.query_one("#sidebar-content", Static)
        pad_x = sb.content_region.x - sb.region.x
        pad_y = sb.content_region.y - sb.region.y

        await pilot.click("#sidebar-content", offset=(x_start + pad_x, line_idx + pad_y))
        await pilot.pause()

        assert store.deleted_ids == ["run-del"]
        assert "run-del" not in store.runs
        assert all(r.id != "run-del" for r in app.runs)
        assert "Delete Me" not in _sidebar_plain_text(app)
        assert "Keep Active" in _sidebar_plain_text(app)
