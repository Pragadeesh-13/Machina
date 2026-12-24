"""Targeted pytest tests for deleting completed runs via the sidebar trash icon."""

from __future__ import annotations

from pathlib import Path

import pytest
from textual import events
from textual.widgets import Static

from machina.models import RunProfile, RunRecord, RunStatus
from machina.tui import MachinaTUI
from tests.test_mcp_and_workers import InMemoryStore


class RecordingStore(InMemoryStore):
    """InMemoryStore that records delete_run invocations."""

    def __init__(self) -> None:
        super().__init__()
        self.deleted_ids: list[str] = []

    async def delete_run(self, run_id: str) -> None:
        self.deleted_ids.append(run_id)
        await super().delete_run(run_id)


def _make_run(
    run_id: str,
    title: str,
    status: RunStatus,
    *,
    profile: RunProfile = RunProfile.FEATURE,
) -> RunRecord:
    return RunRecord(
        id=run_id,
        title=title,
        repo_path="/tmp/demo",
        profile=profile,
        base_commit="1234567890abcdef",
        integration_branch=f"machina/{run_id}/integration",
        status=status,
    )


def _sidebar_plain_text(app: MachinaTUI) -> str:
    return str(app.query_one("#sidebar-content", Static).render())


@pytest.mark.asyncio
async def test_sidebar_shows_trash_icon_only_for_completed_runs(tmp_path: Path) -> None:
    store = RecordingStore()
    store.runs["run-running"] = _make_run("run-running", "Ongoing work", RunStatus.RUNNING)
    store.runs["run-await"] = _make_run(
        "run-await", "Waiting plan", RunStatus.AWAITING_APPROVAL
    )
    store.runs["run-done"] = _make_run("run-done", "Shipped feature", RunStatus.COMPLETED)
    store.runs["run-fail"] = _make_run(
        "run-fail", "Broken migration", RunStatus.FAILED, profile=RunProfile.BUGFIX
    )
    store.runs["run-abort"] = _make_run("run-abort", "Cancelled task", RunStatus.ABORTED)

    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()

        # Collapsed COMPLETED section must not expose any trash icon or delete targets.
        app._completed_expanded = False
        app._update_sidebar(force=True)
        await pilot.pause()
        assert "🗑" not in _sidebar_plain_text(app)
        assert app._sidebar_delete_targets == []

        # Expanded COMPLETED section shows trash icon only for COMPLETED/FAILED/ABORTED.
        app._completed_expanded = True
        app._update_sidebar(force=True)
        await pilot.pause()

        sidebar_text = _sidebar_plain_text(app)
        target_ids = {rid for _, _, _, rid in app._sidebar_delete_targets}
        assert target_ids == {"run-done", "run-fail", "run-abort"}
        assert "run-running" not in target_ids
        assert "run-await" not in target_ids
        assert sidebar_text.count("🗑") == 3

        # Ensure lines for ongoing runs never contain the trash glyph.
        lines = sidebar_text.splitlines()
        for start_line, end_line, rid in app._sidebar_run_lines:
            if rid in {"run-running", "run-await"}:
                for idx in range(start_line, min(end_line + 1, len(lines))):
                    assert "🗑" not in lines[idx]


@pytest.mark.asyncio
async def test_click_hits_sidebar_delete_coordinate_matching(tmp_path: Path) -> None:
    store = RecordingStore()
    store.runs["run-running"] = _make_run("run-running", "Ongoing work", RunStatus.RUNNING)
    store.runs["run-done"] = _make_run("run-done", "Done work", RunStatus.COMPLETED)

    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        app._completed_expanded = True
        app._update_sidebar(force=True)
        await pilot.pause()

        sidebar_content = app.query_one("#sidebar-content", Static)
        line_idx, x_start, x_end, run_id = next(
            t for t in app._sidebar_delete_targets if t[3] == "run-done"
        )
        screen_y = sidebar_content.content_region.y + line_idx
        screen_x_hit = sidebar_content.content_region.x + x_start
        screen_x_miss = sidebar_content.content_region.x + max(0, x_start - 2)

        def _make_click(sx: int, sy: int) -> events.MouseDown:
            return events.MouseDown(
                sidebar_content,
                sx - sidebar_content.region.x,
                sy - sidebar_content.region.y,
                0,
                0,
                1,
                False,
                False,
                False,
                sx,
                sy,
            )

        assert app._click_hits_sidebar_delete(_make_click(screen_x_hit, screen_y)) == run_id
        assert app._click_hits_sidebar_delete(_make_click(screen_x_miss, screen_y)) is None

        # Clicking to the right of x_end must also miss.
        screen_x_after = sidebar_content.region.x + x_end + 1
        if sidebar_content.region.contains(screen_x_after, screen_y):
            assert app._click_hits_sidebar_delete(_make_click(screen_x_after, screen_y)) is None

        # Clicking on an ongoing run row must never match a delete target.
        ongoing_line = next(
            start for start, _, rid in app._sidebar_run_lines if rid == "run-running"
        )
        ongoing_y = sidebar_content.region.y + ongoing_line
        assert app._click_hits_sidebar_delete(_make_click(screen_x_hit, ongoing_y)) is None


@pytest.mark.asyncio
async def test_delete_completed_run_removes_from_store_runs_and_sidebar(
    tmp_path: Path,
) -> None:
    store = RecordingStore()
    store.runs["run-done"] = _make_run("run-done", "Shipped feature", RunStatus.COMPLETED)
    store.runs["run-other"] = _make_run("run-other", "Other feature", RunStatus.FAILED)

    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        app.active_run_id = "run-done"
        app._completed_expanded = True
        app._update_sidebar(force=True)
        await pilot.pause()

        await app._delete_completed_run("run-done")
        await pilot.pause()

        assert store.deleted_ids == ["run-done"]
        assert "run-done" not in store.runs
        assert all(r.id != "run-done" for r in app.runs)
        assert app.active_run_id == "run-other"
        assert all(rid != "run-done" for _, _, _, rid in app._sidebar_delete_targets)
        assert "Shipped feature" not in _sidebar_plain_text(app)


@pytest.mark.asyncio
async def test_delete_completed_run_last_active_sets_active_run_id_none(
    tmp_path: Path,
) -> None:
    store = RecordingStore()
    store.runs["run-only"] = _make_run("run-only", "Sole run", RunStatus.ABORTED)

    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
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
        assert app._sidebar_delete_targets == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [RunStatus.RUNNING, RunStatus.AWAITING_APPROVAL])
async def test_delete_completed_run_refuses_ongoing_run(
    tmp_path: Path, status: RunStatus
) -> None:
    store = RecordingStore()
    store.runs["run-live"] = _make_run("run-live", "Live run", status)

    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        app.active_run_id = "run-live"

        await app._delete_completed_run("run-live")
        await pilot.pause()

        assert store.deleted_ids == []
        assert "run-live" in store.runs
        assert any(r.id == "run-live" for r in app.runs)
        assert app.active_run_id == "run-live"


@pytest.mark.asyncio
async def test_delete_completed_run_cleans_up_artifacts_dir_and_handles_missing(
    tmp_path: Path,
) -> None:
    store = RecordingStore()
    store.runs["run-with-dir"] = _make_run("run-with-dir", "Has dir", RunStatus.COMPLETED)
    store.runs["run-no-dir"] = _make_run("run-no-dir", "No dir", RunStatus.FAILED)

    run_dir = tmp_path / ".machina" / "runs" / "run-with-dir"
    run_dir.mkdir(parents=True)
    (run_dir / "artifact.txt").write_text("data", encoding="utf-8")
    assert run_dir.exists()

    missing_dir = tmp_path / ".machina" / "runs" / "run-no-dir"
    assert not missing_dir.exists()

    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()

        await app._delete_completed_run("run-with-dir")
        await pilot.pause()
        assert not run_dir.exists()
        assert "run-with-dir" in store.deleted_ids

        await app._delete_completed_run("run-no-dir")
        await pilot.pause()
        assert "run-no-dir" in store.deleted_ids


@pytest.mark.asyncio
async def test_delete_completed_run_unknown_id_is_graceful(tmp_path: Path) -> None:
    store = RecordingStore()
    store.runs["run-keep"] = _make_run("run-keep", "Keep me", RunStatus.COMPLETED)

    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()

        await app._delete_completed_run("does-not-exist")
        await pilot.pause()

        assert store.deleted_ids == []
        assert "run-keep" in store.runs
        assert any(r.id == "run-keep" for r in app.runs)


@pytest.mark.asyncio
async def test_delete_completed_run_via_pilot_trash_icon_click(tmp_path: Path) -> None:
    store = RecordingStore()
    store.runs["run-live"] = _make_run("run-live", "Still going", RunStatus.RUNNING)
    store.runs["run-done"] = _make_run("run-done", "Delete me", RunStatus.COMPLETED)

    run_dir = tmp_path / ".machina" / "runs" / "run-done"
    run_dir.mkdir(parents=True)
    (run_dir / "log.txt").write_text("done", encoding="utf-8")

    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        app._completed_expanded = True
        app._update_sidebar(force=True)
        await pilot.pause()

        line_idx, x_start, _, rid = next(
            t for t in app._sidebar_delete_targets if t[3] == "run-done"
        )
        assert rid == "run-done"

        sidebar_content = app.query_one("#sidebar-content", Static)
        pad_x = sidebar_content.content_region.x - sidebar_content.region.x
        pad_y = sidebar_content.content_region.y - sidebar_content.region.y
        await pilot.click("#sidebar-content", offset=(x_start + pad_x, line_idx + pad_y))
        await pilot.pause()

        assert store.deleted_ids == ["run-done"]
        assert "run-done" not in store.runs
        assert all(r.id != "run-done" for r in app.runs)
        assert all(target_rid != "run-done" for _, _, _, target_rid in app._sidebar_delete_targets)
        assert "Delete me" not in _sidebar_plain_text(app)
        assert not run_dir.exists()
        # Ongoing run remains untouched.
        assert "run-live" in store.runs
        assert any(r.id == "run-live" for r in app.runs)
