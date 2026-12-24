"""Tests for the trash-icon delete action on completed runs in the Machina TUI sidebar."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from rich.text import Text
from textual.widgets import Static

from machina.models import RunProfile, RunRecord, RunStatus
from machina.tui import MachinaTUI
from tests.test_mcp_and_workers import InMemoryStore


class TrackingStore(InMemoryStore):
    """In-memory store that records delete_run invocations."""

    def __init__(self) -> None:
        super().__init__()
        self.deleted_ids: list[str] = []

    async def delete_run(self, run_id: str) -> None:
        self.deleted_ids.append(run_id)
        await super().delete_run(run_id)


def _make_run(
    rid: str,
    title: str,
    status: RunStatus,
    profile: RunProfile = RunProfile.FEATURE,
    baseline_metrics: dict[str, Any] | None = None,
) -> RunRecord:
    return RunRecord(
        id=rid,
        title=title,
        repo_path="/tmp/demo",
        profile=profile,
        base_commit="1234567890abcdef",
        integration_branch=f"machina/{rid}/integration",
        status=status,
        baseline_metrics=baseline_metrics or {},
    )


def _sidebar_plain_lines(app: MachinaTUI) -> list[str]:
    sb = app.query_one("#sidebar-content", Static)
    content = sb.content
    plain = content.plain if isinstance(content, Text) else str(sb.render())
    return plain.split("\n")


def _trash_hit_for_run(app: MachinaTUI, run_id: str) -> tuple[int, int, int]:
    """Return (line_idx, x_start, x_end) for a run's sidebar trash icon."""
    for line_idx, (x_start, x_end, rid) in app._sidebar_trash_hits.items():
        if rid == run_id:
            return line_idx, x_start, x_end
    raise AssertionError(f"No trash hit registered for run {run_id!r}: {app._sidebar_trash_hits!r}")


def _run_line(app: MachinaTUI, run_id: str) -> int:
    return next(start for start, _, rid in app._sidebar_run_lines if rid == run_id)


@pytest.mark.asyncio
async def test_trash_icon_rendered_only_on_completed_runs(tmp_path: Path) -> None:
    """🗑 is shown on COMPLETED, FAILED, ABORTED runs only when expanded, never on ongoing runs."""
    ongoing_runs = [
        _make_run("run-plan", "Planning item", RunStatus.PLANNING),
        _make_run("run-exec", "Running item", RunStatus.RUNNING),
        _make_run("run-wait", "Approval item", RunStatus.AWAITING_APPROVAL),
    ]
    completed_runs = [
        _make_run("run-ok", "Completed item", RunStatus.COMPLETED, RunProfile.BUGFIX),
        _make_run("run-fail", "Failed item", RunStatus.FAILED, RunProfile.OPTIMIZE),
        _make_run("run-abt", "Aborted item", RunStatus.ABORTED, RunProfile.FEATURE),
    ]
    all_runs = ongoing_runs + completed_runs

    store = TrackingStore()
    for r in all_runs:
        store.runs[r.id] = r
        store.tasks[r.id] = {}

    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app.runs = list(all_runs)
        app._completed_expanded = True
        app._update_sidebar(force=True)
        await pilot.pause()

        lines = _sidebar_plain_lines(app)
        plain = "\n".join(lines)
        assert "ONGOING (3)" in plain
        assert "COMPLETED (3)" in plain

        hit_run_ids = {rid for _, _, rid in app._sidebar_trash_hits.values()}
        assert hit_run_ids == {r.id for r in completed_runs}

        for r in ongoing_runs:
            line_idx = _run_line(app, r.id)
            assert "🗑" not in lines[line_idx], f"Unexpected trash icon on ongoing run {r.id}"
            assert line_idx not in app._sidebar_trash_hits

        for r in completed_runs:
            line_idx, x_start, x_end = _trash_hit_for_run(app, r.id)
            assert line_idx == _run_line(app, r.id)
            assert x_end >= x_start
            assert "🗑" in lines[line_idx], f"Missing trash icon on completed run {r.id}"


@pytest.mark.asyncio
async def test_click_trash_icon_deletes_completed_run(tmp_path: Path) -> None:
    """Clicking the trash icon calls delete_run, removes the run, and logs confirmation."""
    run_done = _make_run("run-done-1", "Old completed run", RunStatus.COMPLETED)
    store = TrackingStore()
    store.runs[run_done.id] = run_done
    store.tasks[run_done.id] = {}

    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(120, 38)) as pilot:
        await pilot.pause()
        app._completed_expanded = True
        app._update_sidebar(force=True)
        await pilot.pause()

        line_idx, x_start, _ = _trash_hit_for_run(app, run_done.id)
        await pilot.click("#sidebar-content", offset=(x_start, line_idx))
        await pilot.pause()

        assert store.deleted_ids == [run_done.id]
        assert run_done.id not in store.runs
        assert all(r.id != run_done.id for r in app.runs)

        sidebar_text = "\n".join(_sidebar_plain_lines(app))
        assert "Old completed run" not in sidebar_text
        assert "COMPLETED (0)" in sidebar_text

        log_text = str(app.query_one("#command-log", Static).render()).lower()
        assert "deleted" in log_text or "removed" in log_text


@pytest.mark.asyncio
async def test_delete_active_completed_run_clears_active_run_id(tmp_path: Path) -> None:
    """Deleting the currently active completed run clears active_run_id without crashing."""
    run_done = _make_run("run-active-done", "Active finished run", RunStatus.COMPLETED)
    store = TrackingStore()
    store.runs[run_done.id] = run_done
    store.tasks[run_done.id] = {}

    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(120, 38)) as pilot:
        await pilot.pause()
        app._new_run_page = False
        app.active_run_id = run_done.id
        app._completed_expanded = True
        app._update_sidebar(force=True)
        await pilot.pause()

        await app._delete_completed_run(run_done)
        await pilot.pause()

        assert not app.active_run_id
        assert store.deleted_ids == [run_done.id]
        assert run_done.id not in store.runs
        assert all(r.id != run_done.id for r in app.runs)


@pytest.mark.asyncio
async def test_delete_non_active_completed_run_preserves_active_run_id(tmp_path: Path) -> None:
    """Deleting a non-active completed run leaves active_run_id untouched."""
    run_active = _make_run("run-active", "Keep me selected", RunStatus.RUNNING)
    run_other = _make_run("run-other-done", "Delete me", RunStatus.FAILED)
    store = TrackingStore()
    store.runs[run_active.id] = run_active
    store.runs[run_other.id] = run_other
    store.tasks[run_active.id] = {}
    store.tasks[run_other.id] = {}

    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(120, 38)) as pilot:
        await pilot.pause()
        app._new_run_page = False
        app.active_run_id = run_active.id
        app._completed_expanded = True
        app._update_sidebar(force=True)
        await pilot.pause()

        line_idx, x_start, _ = _trash_hit_for_run(app, run_other.id)
        await pilot.click("#sidebar-content", offset=(x_start, line_idx))
        await pilot.pause()

        assert app.active_run_id == run_active.id
        assert store.deleted_ids == [run_other.id]
        assert run_other.id not in store.runs
        assert all(r.id != run_other.id for r in app.runs)
        assert run_active.id in store.runs
        assert any(r.id == run_active.id for r in app.runs)


@pytest.mark.asyncio
async def test_click_completed_run_label_selects_without_deleting(tmp_path: Path) -> None:
    """Clicking the completed run title (outside trash columns) selects it without deleting."""
    run_active = _make_run("run-ongoing-1", "Current run", RunStatus.RUNNING)
    run_done = _make_run("run-done-select", "Select me not delete", RunStatus.COMPLETED)
    store = TrackingStore()
    store.runs[run_active.id] = run_active
    store.runs[run_done.id] = run_done
    store.tasks[run_active.id] = {}
    store.tasks[run_done.id] = {}

    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(120, 38)) as pilot:
        await pilot.pause()
        app._new_run_page = False
        app.active_run_id = run_active.id
        app._completed_expanded = True
        app._update_sidebar(force=True)
        await pilot.pause()

        line_idx, x_start, _ = _trash_hit_for_run(app, run_done.id)
        click_x = 2
        assert click_x < x_start

        await pilot.click("#sidebar-content", offset=(click_x, line_idx))
        await pilot.pause()

        assert app.active_run_id == run_done.id
        assert store.deleted_ids == []
        assert run_done.id in store.runs
        assert any(r.id == run_done.id for r in app.runs)


@pytest.mark.asyncio
async def test_delete_completed_run_does_not_interrupt_t3_threads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deleting a completed run must not call interrupt_t3_threads."""
    interrupted: list[tuple[list[str], str]] = []

    def _fake_interrupt(thread_ids: Any, *, reason: str = "", **_kwargs: Any) -> dict[str, bool]:
        ids = list(thread_ids)
        interrupted.append((ids, reason))
        return {tid: True for tid in ids}

    monkeypatch.setattr("machina.tui.interrupt_t3_threads", _fake_interrupt)

    run_done = _make_run(
        "run-done-threads",
        "Finished with threads",
        RunStatus.COMPLETED,
        baseline_metrics={
            "plan_thread_id": "thread-plan-99",
            "exec_thread_id": "thread-exec-99",
        },
    )
    store = TrackingStore()
    store.runs[run_done.id] = run_done
    store.tasks[run_done.id] = {}

    app = MachinaTUI(repo_path=tmp_path, store=store)  # type: ignore[arg-type]
    async with app.run_test(size=(120, 38)) as pilot:
        await pilot.pause()
        app._completed_expanded = True
        app._update_sidebar(force=True)
        await pilot.pause()

        line_idx, x_start, _ = _trash_hit_for_run(app, run_done.id)
        await pilot.click("#sidebar-content", offset=(x_start, line_idx))
        await pilot.pause()

        assert interrupted == []
        assert store.deleted_ids == [run_done.id]
        assert run_done.id not in store.runs
        assert all(r.id != run_done.id for r in app.runs)
