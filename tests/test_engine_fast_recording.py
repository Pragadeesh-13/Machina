"""Unit tests for durable Fast Mode demo recording state in MachinaEngine."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from machina.engine import MachinaEngine, _sync_fast_demo_recording_flags
from machina.models import RunProfile, RunRecord, RunStatus


class _InMemoryStore:
    def __init__(self, run: RunRecord) -> None:
        self._runs: dict[str, RunRecord] = {run.id: run}
        self.events: list[tuple[str, str, dict[str, Any]]] = []

    async def get_run(self, run_id: str) -> RunRecord | None:
        return self._runs.get(run_id)

    async def mutate_run_metrics(
        self, run_id: str, mutator: Any
    ) -> dict[str, Any] | None:
        run = self._runs.get(run_id)
        if run is None:
            return None
        metrics = dict(run.baseline_metrics or {})
        result = mutator(metrics)
        final = dict(result) if isinstance(result, dict) else metrics
        self._runs[run_id] = run.model_copy(update={"baseline_metrics": final})
        return final

    async def append_event(
        self, run_id: str, event_type: str, payload: dict[str, Any]
    ) -> None:
        self.events.append((run_id, event_type, payload))


def _make_run(
    *,
    run_id: str = "run-fast-1",
    integration_branch: str = "fast",
    mode: str | None = "fast",
) -> RunRecord:
    metrics: dict[str, Any] = {}
    if mode is not None:
        metrics["mode"] = mode
    return RunRecord(
        id=run_id,
        repo_path=str(Path.cwd()),
        profile=RunProfile.BUGFIX,
        intent="Fix live preview state",
        base_commit="abc1234",
        integration_branch=integration_branch,
        status=RunStatus.RUNNING,
        baseline_metrics=metrics,
    )


@pytest.mark.asyncio
async def test_fast_status_recording_lifecycle_boundary_table() -> None:
    run = _make_run()
    store = _InMemoryStore(run)
    engine = MachinaEngine(store)  # type: ignore[arg-type]

    # 1. Start recording without worker="pr-video"
    await engine.update_fast_status(run.id, "Recording PR video…")
    m = (await store.get_run(run.id)).baseline_metrics  # type: ignore[union-attr]
    assert m["demo_recording"] is True
    assert m["demo_status"] == "Recording PR video…"

    # 2. Intermediate non-recording status preserves active recording state
    await engine.update_fast_status(run.id, "Launching app…")
    m = (await store.get_run(run.id)).baseline_metrics  # type: ignore[union-attr]
    assert m["demo_recording"] is True
    assert m["demo_status"] == "Recording PR video…"

    # 3. pr-video worker updates demo_status while staying active
    await engine.update_fast_status(run.id, "Capturing step 2", worker="pr-video")
    m = (await store.get_run(run.id)).baseline_metrics  # type: ignore[union-attr]
    assert m["demo_recording"] is True
    assert m["demo_status"] == "Capturing step 2"

    # 4. Creating PR clears recording flag and pops demo_status
    await engine.update_fast_status(run.id, "Creating PR…")
    m = (await store.get_run(run.id)).baseline_metrics  # type: ignore[union-attr]
    assert m["demo_recording"] is False
    assert m.get("demo_status") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "worker"),
    [
        ("✓ Video ready", "pr-video"),
        ("✗ Recording failed", "pr-video"),
        ("Preparing PR…", ""),
        ("✓ Recording PR video complete", ""),
        ("✗ Recording PR video failed", ""),
    ],
)
async def test_fast_status_clears_recording_on_completion_and_pr_phase(
    message: str, worker: str
) -> None:
    run = _make_run()
    store = _InMemoryStore(run)
    engine = MachinaEngine(store)  # type: ignore[arg-type]

    await engine.update_fast_status(run.id, "Recording PR video…")
    await engine.update_fast_status(run.id, message, worker=worker)

    m = (await store.get_run(run.id)).baseline_metrics  # type: ignore[union-attr]
    assert m["demo_recording"] is False
    assert m.get("demo_status") is None


@pytest.mark.asyncio
async def test_non_fast_run_only_syncs_when_pr_video_worker() -> None:
    run = _make_run(run_id="run-std-1", integration_branch="main", mode=None)
    store = _InMemoryStore(run)
    engine = MachinaEngine(store)  # type: ignore[arg-type]

    # Without worker="pr-video", non-fast run does not toggle demo_recording
    await engine.update_fast_status(run.id, "Recording PR video…")
    m = (await store.get_run(run.id)).baseline_metrics  # type: ignore[union-attr]
    assert "demo_recording" not in m
    assert "demo_status" not in m

    # With worker="pr-video", non-fast run DOES sync demo_recording/demo_status
    await engine.update_fast_status(run.id, "Capturing frames", worker="pr-video")
    m = (await store.get_run(run.id)).baseline_metrics  # type: ignore[union-attr]
    assert m["demo_recording"] is True
    assert m["demo_status"] == "Capturing frames"

    await engine.update_fast_status(run.id, "✓ Video ready", worker="pr-video")
    m = (await store.get_run(run.id)).baseline_metrics  # type: ignore[union-attr]
    assert m["demo_recording"] is False
    assert m.get("demo_status") is None


def test_sync_fast_demo_recording_flags_empty_pr_video_preserves_state() -> None:
    metrics: dict[str, Any] = {"demo_recording": True, "demo_status": "Recording PR video…"}
    _sync_fast_demo_recording_flags(metrics, clean="", clean_worker="pr-video")
    assert metrics["demo_recording"] is True
    assert metrics["demo_status"] == "Recording PR video…"
