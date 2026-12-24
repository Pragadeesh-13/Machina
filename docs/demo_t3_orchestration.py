"""Recordable end-to-end demo for Machina's T3-driven LangGraph orchestration.

Run from the Machina repository root with the project virtualenv:

    .\\.venv\\Scripts\\python.exe docs\\demo_t3_orchestration.py

The script executes the offline orchestration test suite, performs a real
`machina orchestrate` run against `Test_Projects/greeting-kit` using live T3 Code
threads, and prints the resulting DAG, worker registry, event timeline, T3 thread
states, and AC traceability report.
"""

from __future__ import annotations

import asyncio
import json
import os
import selectors
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
TARGET_REPO = ROOT / "Test_Projects" / "greeting-kit"
RECORDINGS = ROOT / ".machina" / "recordings"

ENV = os.environ.copy()
ENV["PYTHONUTF8"] = "1"
ENV["PYTHONIOENCODING"] = "utf-8"
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def banner(title: str) -> None:
    line = "=" * 78
    print(f"\n{line}\n  {title}\n{line}\n", flush=True)


def run(cmd: list[str], *, cwd: Path = ROOT, check: bool = True) -> None:
    print(f"$ {' '.join(cmd)}", flush=True)
    proc = subprocess.run(
        cmd,
        check=False,
        cwd=cwd,
        env=ENV,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and proc.returncode != 0:
        raise SystemExit(f"command failed ({proc.returncode}): {' '.join(cmd)}")


async def _query_run(run_id: str) -> dict[str, object]:
    from machina.config import run_dir
    from machina.db.store import MachinaStore

    async with MachinaStore() as store:
        run = await store.get_run(run_id)
        if run is None:
            raise SystemExit(f"Run not found: {run_id}")
        tasks = await store.list_tasks(run_id)
        events = await store.list_events(run_id, limit=200)
        report_path = run_dir(Path(run.repo_path), run_id) / "report.md"
        report_text = report_path.read_text(encoding="utf-8") if report_path.exists() else ""
        return {
            "run": run.model_dump(mode="json"),
            "tasks": [t.model_dump(mode="json") for t in tasks],
            "events": [
                {
                    "event_type": ev.event_type,
                    "task_id": ev.task_id,
                    "payload": ev.payload,
                }
                for ev in reversed(events)
            ],
            "report_path": str(report_path),
            "report_text": report_text,
        }


def query_run(run_id: str) -> dict[str, object]:
    return asyncio.run(
        _query_run(run_id),
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    )


def t3_thread_status(thread_id: str) -> str:
    if not thread_id:
        return "-"
    t3_bin = shutil.which("t3") or str(Path.home() / ".t3" / "bin" / "t3.cmd")
    proc = subprocess.run(
        [t3_bin, "thread", "show", thread_id, "--json", "--messages", "1"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        env=ENV,
    )
    if proc.returncode != 0:
        return f"error({proc.returncode})"
    try:
        data = json.loads(proc.stdout)
        thread = data.get("thread") or {}
        return (
            f"status={thread.get('status')} model={thread.get('model')} "
            f"runtimeMode={thread.get('runtimeMode')} items={thread.get('itemCount')}"
        )
    except ValueError:
        return "unparseable"


def main() -> None:
    RECORDINGS.mkdir(parents=True, exist_ok=True)
    timing_file = RECORDINGS / "t3-langgraph-demo-timing.json"
    started = time.time()

    banner("Machina - T3-Driven LangGraph Orchestration Demo")
    print("Branch: LangGraph owns orchestration; T3 Code runs Plan / Tester / Exec workers.", flush=True)
    print("New control plane: graphs/sprint_graph.py + t3_runtime.py + workers/t3_orchestrator.py", flush=True)

    banner("1. Branch & changed files")
    run(["git", "branch", "--show-current"])
    run(["git", "show", "--stat", "--oneline", "--format=%h %s", "HEAD"])

    banner("2. Offline orchestration proof (scripted T3 runtime, real git worktrees + tasks)")
    run(
        [
            str(PYTHON),
            "-m",
            "pytest",
            "tests/test_t3_orchestration.py",
            "-v",
            "--tb=short",
        ]
    )

    run_id = f"run-t3-demo-{time.strftime('%H%M%S')}"
    spec = (
        "Add a mask_email(email: str) -> str helper to greeting_kit.text. Keep the first "
        "character of the local part and mask the rest with '***' while preserving the "
        "domain, e.g. 'alice@example.com' -> 'a***@example.com'. If there is no '@', "
        "return '***'. Include unit tests for this behavior."
    )
    banner("3. REAL T3-orchestrated run (machina orchestrate, live T3 threads + Docker gates)")
    print(f"Run ID : {run_id}", flush=True)
    print(f"Repo   : {TARGET_REPO}", flush=True)
    print(f"Spec   : {spec}", flush=True)
    run(
        [
            str(PYTHON),
            "-m",
            "machina.cli",
            "orchestrate",
            run_id,
            "--repo",
            str(TARGET_REPO),
            "--type",
            "feature",
            "--spec",
            spec,
            "--auto-approve",
            "--timeout",
            "480",
            "--poll-interval",
            "1",
            "--max-parallel",
            "2",
        ]
    )

    data = query_run(run_id)
    run_rec = data["run"]
    tasks = data["tasks"]
    metrics = run_rec.get("baseline_metrics") or {}
    workers = metrics.get("orchestrator_workers") or {}

    banner("4. Run DAG after deterministic orchestration")
    run([str(PYTHON), "-m", "machina.cli", "status", run_id])
    print(f"Run status        : {run_rec.get('status')}", flush=True)
    print(f"Tasks             : {len(tasks)}", flush=True)
    print(f"Integration branch: {run_rec.get('integration_branch')}", flush=True)

    banner("5. Native orchestrator worker registry (DB-persisted, not LLM memory)")
    print(json.dumps(workers, indent=2, sort_keys=True), flush=True)

    banner("6. Event timeline (LangGraph nodes + deterministic gates)")
    interesting = {
        "orchestrator_run_created",
        "orchestrator_plan_dispatched",
        "orchestrator_plan_completed",
        "orchestrator_plan_approved",
        "orchestrator_tester_dispatched",
        "orchestrator_tester_completed",
        "orchestrator_wave_scheduled",
        "orchestrator_task_claimed",
        "orchestrator_worker_dispatched",
        "orchestrator_worker_finished",
        "orchestrator_task_verified",
        "orchestrator_task_merged",
        "orchestrator_completed",
    }
    for ev in data["events"]:
        if ev["event_type"] not in interesting:
            continue
        payload = ev.get("payload") or {}
        summary = {
            k: payload[k]
            for k in (
                "thread_id",
                "task_ids",
                "task_id",
                "attempt",
                "merged_sha",
                "status",
                "pr_url",
            )
            if k in payload
        }
        tid = f" [{ev['task_id']}]" if ev.get("task_id") else ""
        print(f"  {ev['event_type']}{tid}: {json.dumps(summary, ensure_ascii=False)}", flush=True)

    banner("7. Live T3 Code worker threads referenced by the run")
    plan_tid = metrics.get("plan_thread_id") or ""
    tester_tid = metrics.get("tester_thread_id") or ""
    print(f"  Planner : {plan_tid} -> {t3_thread_status(plan_tid)}", flush=True)
    print(f"  Tester  : {tester_tid} -> {t3_thread_status(tester_tid)}", flush=True)
    for key, worker in sorted(workers.items()):
        if not isinstance(worker, dict) or worker.get("role") != "exec":
            continue
        tid = worker.get("thread_id") or ""
        print(f"  Exec {key}: {tid} -> {t3_thread_status(tid)}", flush=True)

    banner("8. Implemented code on the run's integration branch")
    branch = run_rec.get("integration_branch") or "main"
    run(["git", "-C", str(TARGET_REPO), "show", f"{branch}:src/greeting_kit/text.py"])
    run(["git", "-C", str(TARGET_REPO), "log", "--oneline", "-3", branch])

    banner("9. AC Traceability & Telemetry Report")
    report_path = Path(str(data["report_path"]))
    print(f"Report: {report_path}", flush=True)
    report_lines = str(data.get("report_text") or "").splitlines()
    for line in report_lines[:80]:
        print(line, flush=True)
    if len(report_lines) > 80:
        print(f"... ({len(report_lines) - 80} more lines in report.md)", flush=True)

    banner("Demo complete: Plan -> Tester+Exec -> Docker DoD -> merge -> report")
    print(f"Run {run_id}: {run_rec.get('status')} | branch {branch}", flush=True)
    finished = time.time()
    timing_file.write_text(
        json.dumps({"run_id": run_id, "started": started, "finished": finished, "seconds": finished - started}),
        encoding="utf-8",
    )
    time.sleep(2.0)


if __name__ == "__main__":
    sys.exit(main())
