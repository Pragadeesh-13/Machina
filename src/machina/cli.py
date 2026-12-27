"""Machina CLI (Typer + Rich)."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Annotated

os.environ.setdefault("ESCDELAY", "15")

import psycopg
import typer
from rich.console import Console
from rich.table import Table

from machina import __version__
from machina.config import (
    config_path,
    detect_repo_config,
    load_config,
    save_config,
)
from machina.db.store import MachinaStore, get_database_url
from machina.engine import MachinaEngine
from machina.mcp_server import run_mcp_server
from machina.models import RunProfile
from machina.reports import render_report, write_report
from machina.sandbox.docker_runner import DockerRunner, DockerUnavailableError
from machina.tui import run_tui
from machina.workers.autonomous import AutonomousWorker, run_autonomous_sprint
from machina.workers.planner import LLMPlanner
from machina.workers.t3_orchestrator import resume_t3_sprint, run_t3_sprint

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

app = typer.Typer(
    name="machina",
    help="Local-first, deterministic Software Factory Control Plane.",
)
console = Console()


@app.callback(invoke_without_command=True)
def main(ctx: typer.Context) -> None:
    """Launch the interactive Machina TUI when invoked with no subcommand."""
    if ctx.invoked_subcommand is None:
        run_tui()


@app.command()
def tui(
    repo_path: Annotated[
        Path,
        typer.Argument(help="Target repository path (defaults to current directory)."),
    ] = Path("."),
    watch: Annotated[
        bool,
        typer.Option("--watch", "-w", help="Auto-reload the TUI whenever Machina source files change."),
    ] = False,
) -> None:
    """Launch the interactive purple & black Machina Terminal UI."""
    if watch:
        from watchfiles import watch as watch_dir

        src_dir = Path(__file__).resolve().parent
        cmd = [sys.executable, "-m", "machina.cli", "tui", str(repo_path.resolve())]
        proc = subprocess.Popen(cmd)
        try:
            for _changes in watch_dir(src_dir):
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                proc = subprocess.Popen(cmd)
        except KeyboardInterrupt:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
        return
    run_tui(repo_path=repo_path)


@app.command()
def version() -> None:
    """Print the installed Machina version."""
    console.print(f"machina {__version__}")


@app.command()
def init(
    repo_path: Annotated[
        Path,
        typer.Argument(
            help="Target Git repository path (defaults to current directory).",
        ),
    ] = Path("."),
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            "-f",
            help="Overwrite an existing `.machina/config.yaml`.",
        ),
    ] = False,
) -> None:
    """Inspect a target repository and generate `.machina/config.yaml`."""
    resolved = repo_path.resolve()
    target = config_path(resolved)
    if target.exists() and not force:
        console.print(
            f"[yellow]Config already exists at {target}. Use --force to overwrite.[/yellow]"
        )
        raise typer.Exit(code=1)

    from machina.repo_setup import ensure_machina_git_excluded

    ensure_machina_git_excluded(resolved)
    cfg = detect_repo_config(resolved)
    saved = save_config(resolved, cfg)
    console.print(f"[green]Initialized Machina config:[/green] {saved}")
    console.print(f"  Docker image : {cfg.docker.image}")
    console.print(f"  Base branch  : {cfg.defaults.base_branch}")
    console.print(f"  Test command : {cfg.gates.test}")
    console.print(f"  Holdout cmd  : {cfg.gates.holdout}")


@app.command("db-init")
def db_init(
    database_url: Annotated[
        str | None,
        typer.Option(
            "--database-url",
            help="Override MACHINA_DATABASE_URL.",
        ),
    ] = None,
) -> None:
    """Initialize Machina relational tables and LangGraph checkpoint tables in PostgreSQL."""

    async def _run() -> None:
        async with MachinaStore(database_url=database_url) as store:
            await store.setup()

    try:
        asyncio.run(_run())
    except (psycopg.Error, OSError, RuntimeError) as exc:
        console.print(f"[red]Failed to initialize PostgreSQL schema:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    console.print(
        f"[green]PostgreSQL schema & LangGraph checkpointer initialized[/green] "
        f"({database_url or get_database_url()})"
    )


@app.command()
def doctor(
    repo_path: Annotated[
        Path,
        typer.Argument(
            help="Target repository to validate.",
        ),
    ] = Path("."),
) -> None:
    """Verify local Machina prerequisites (Docker, PostgreSQL, git, gh, repo config)."""
    table = Table(title="Machina Environment Check")
    table.add_column("Check", style="bold")
    table.add_column("Status")
    table.add_column("Details")

    git_bin = shutil.which("git")
    table.add_row("git", "[green]OK[/green]" if git_bin else "[red]MISSING[/red]", git_bin or "")

    gh_bin = shutil.which("gh")
    table.add_row(
        "gh CLI",
        "[green]OK[/green]" if gh_bin else "[yellow]MISSING[/yellow]",
        gh_bin or "Install GitHub CLI for automatic PR creation",
    )

    resolved = repo_path.resolve()
    try:
        cfg = load_config(resolved)
        table.add_row(
            ".machina/config.yaml",
            "[green]OK[/green]",
            f"image={cfg.docker.image}, network={cfg.docker.network}",
        )
        docker_cfg = cfg.docker
    except FileNotFoundError:
        table.add_row(
            ".machina/config.yaml",
            "[yellow]NOT FOUND[/yellow]",
            "Run `machina init` in target repo",
        )
        docker_cfg = detect_repo_config(resolved).docker

    try:
        server_version = DockerRunner(docker_cfg).ensure_available()
        table.add_row("Docker daemon", "[green]OK[/green]", f"Server {server_version}")
    except DockerUnavailableError as exc:
        table.add_row("Docker daemon", "[red]UNAVAILABLE[/red]", str(exc))

    async def _check_pg() -> None:
        async with await psycopg.AsyncConnection.connect(
            get_database_url(), connect_timeout=3
        ) as conn:
            await conn.execute("SELECT 1")

    try:
        asyncio.run(_check_pg())
        table.add_row("PostgreSQL", "[green]OK[/green]", get_database_url())
    except (psycopg.Error, OSError, RuntimeError) as exc:
        table.add_row("PostgreSQL", "[red]UNAVAILABLE[/red]", str(exc))

    from machina.setup import (
        DEFAULT_SANDBOX_IMAGE,
        docker_image_exists,
        find_t3_binary,
        is_t3_mcp_configured,
    )

    t3_bin = find_t3_binary()
    table.add_row(
        "T3 Code CLI",
        "[green]OK[/green]" if t3_bin else "[yellow]MISSING[/yellow]",
        t3_bin or "Install T3 Code and re-run `machina setup`",
    )

    mcp_ok, mcp_detail = is_t3_mcp_configured("machina")
    table.add_row(
        "T3 Code MCP",
        "[green]OK[/green]" if mcp_ok else "[yellow]NOT CONNECTED[/yellow]",
        mcp_detail,
    )

    sandbox_img = docker_cfg.image or DEFAULT_SANDBOX_IMAGE
    has_img = docker_image_exists(sandbox_img)
    table.add_row(
        "Sandbox image",
        "[green]OK[/green]" if has_img else "[yellow]NOT BUILT[/yellow]",
        sandbox_img if has_img else f"Run `machina setup` to build {DEFAULT_SANDBOX_IMAGE}",
    )

    console.print(table)


@app.command()
def setup(
    repo_path: Annotated[
        Path,
        typer.Argument(
            help="Optional repository path (defaults to current directory).",
        ),
    ] = Path("."),
    rebuild: Annotated[
        bool,
        typer.Option(
            "--rebuild",
            help="Force rebuilding the `machina-dev:latest` verification Docker image.",
        ),
    ] = False,
    skip_docker: Annotated[
        bool,
        typer.Option("--skip-docker", help="Skip building the sandbox Docker image."),
    ] = False,
    skip_mcp: Annotated[
        bool,
        typer.Option("--skip-mcp", help="Skip registering Machina's MCP server in T3 Code."),
    ] = False,
) -> None:
    """One-command setup: PostgreSQL, offline verification image, and T3 Code MCP registration."""
    from machina.setup import (
        DEFAULT_SANDBOX_IMAGE,
        StepResult,
        build_dev_sandbox_image,
        check_docker_ready,
        ensure_postgres_running,
        find_t3_binary,
        register_t3_mcp_server,
    )

    resolved = repo_path.resolve()
    results: list[StepResult] = []

    git_bin = shutil.which("git")
    results.append(
        StepResult(
            "Git",
            bool(git_bin),
            "ok" if git_bin else "failed",
            git_bin or "Install Git and ensure it is on PATH",
        )
    )

    docker_res = check_docker_ready()
    results.append(docker_res)

    if docker_res.ok:
        pg_res = ensure_postgres_running(resolved)
        results.append(pg_res)
        if pg_res.ok:
            try:
                async def _init_db() -> None:
                    async with MachinaStore() as store:
                        await store.setup()

                asyncio.run(_init_db())
                results.append(StepResult("Database schema", True, "ok", "Initialized"))
            except (psycopg.Error, OSError, RuntimeError) as exc:
                results.append(StepResult("Database schema", False, "failed", str(exc)))
        if not skip_docker:
            console.print(
                f"[dim]Checking verification Docker image ({DEFAULT_SANDBOX_IMAGE})...[/dim]"
            )
            results.append(
                build_dev_sandbox_image(rebuild=rebuild, repo_root=resolved)
            )
    else:
        results.append(
            StepResult("PostgreSQL", False, "skipped", "Start Docker first, then re-run `machina setup`")
        )

    if not skip_mcp:
        t3_bin = find_t3_binary()
        results.append(
            StepResult(
                "T3 Code CLI",
                bool(t3_bin),
                "ok" if t3_bin else "warn",
                t3_bin or "Install T3 Code (https://t3.codes) and sign in to a model provider",
            )
        )
        if t3_bin:
            results.append(register_t3_mcp_server(t3_bin=t3_bin))

    table = Table(title="Machina Setup Summary")
    table.add_column("Step", style="bold")
    table.add_column("Status")
    table.add_column("Details")

    color_map = {
        "ok": "[green]OK[/green]",
        "skipped": "[cyan]READY[/cyan]",
        "warn": "[yellow]WARN[/yellow]",
        "failed": "[red]FAILED[/red]",
    }
    for r in results:
        table.add_row(r.name, color_map.get(r.status, r.status), r.detail)
    console.print(table)

    if any(r.status == "failed" for r in results):
        raise typer.Exit(code=1)
    console.print(
        "\n[bold green]Machina is ready.[/bold green] Run [bold]machina tui[/bold] in any Git repository to start."
    )


@app.command()
def plan(
    profile: Annotated[
        RunProfile,
        typer.Option("--type", "-t", help="Run profile: feature, bugfix, or optimize."),
    ] = RunProfile.FEATURE,
    spec: Annotated[
        str,
        typer.Option("--spec", "-s", help="Spec text or path to a markdown/text spec file."),
    ] = "",
    repo_path: Annotated[
        Path,
        typer.Option("--repo", help="Target Git repository path."),
    ] = Path("."),
    model: Annotated[
        str,
        typer.Option("--model", "-m", help="OpenAI-compatible model name for autonomous planning."),
    ] = "local-model",
    base_url: Annotated[
        str | None,
        typer.Option("--base-url", help="OpenAI-compatible API base URL (e.g. LM Studio)."),
    ] = None,
) -> None:
    """Generate Stories, ACs, Contract, Task DAG, and Holdouts via an OpenAI-compatible LLM."""
    if not spec:
        console.print("[red]Provide --spec with a feature/bug/optimization description or file.[/red]")
        raise typer.Exit(code=1)

    spec_path = Path(spec)
    intent = spec_path.read_text(encoding="utf-8") if spec_path.is_file() else spec

    async def _run() -> dict[str, object]:
        planner = LLMPlanner(model=model, base_url=base_url)
        bundle = await planner.generate_plan(
            repo_path=repo_path.resolve(),
            profile=profile,
            intent=intent,
        )
        async with MachinaStore() as store:
            await store.setup()
            engine = MachinaEngine(store)
            return await engine.submit_plan(
                repo_path=repo_path.resolve(),
                profile=profile,
                intent=intent,
                stories=bundle.stories,
                contract=bundle.contract,
                tasks=bundle.tasks,
                holdouts=bundle.holdouts,
            )

    res = asyncio.run(_run())
    console.print(f"[green]Plan submitted:[/green] run_id={res['run_id']} status={res['status']}")


@app.command()
def dor(
    run_id: Annotated[str, typer.Argument(help="Run ID to evaluate Definition of Ready for.")],
) -> None:
    """Run Definition of Ready (DoR) checks in Docker on demand."""

    async def _run() -> dict[str, object]:
        async with MachinaStore() as store:
            engine = MachinaEngine(store)
            return await engine.run_dor(run_id)

    res = asyncio.run(_run())
    if res.get("dor_passed"):
        console.print(
            f"[green]DoR PASSED[/green] for {run_id}. Approve with `machina approve {run_id}`."
        )
    else:
        console.print(f"[red]DoR FAILED[/red] for {run_id}:\n{res.get('dor_trace', '')}")
        raise typer.Exit(code=1)


@app.command()
def approve(
    run_id: Annotated[str, typer.Argument(help="Run ID waiting at DoR human approval.")],
    reject: Annotated[
        bool,
        typer.Option("--reject", help="Reject the plan instead of approving."),
    ] = False,
) -> None:
    """Confirm the reviewed plan and unlock root READY tasks."""

    async def _run() -> dict[str, object]:
        async with MachinaStore() as store:
            engine = MachinaEngine(store)
            return await engine.approve_run(run_id, approved=not reject)

    res = asyncio.run(_run())
    console.print(
        f"[green]Run {run_id}[/green] -> status={res['status']} ready_tasks={res['ready_tasks']}"
    )


@app.command()
def resume(
    run_id: Annotated[str, typer.Argument(help="Run ID.")],
    task_id: Annotated[str, typer.Argument(help="Escalated Task ID.")],
    action: Annotated[
        str,
        typer.Option("--action", "-a", help="grant_retries | manual_fix | abort"),
    ] = "manual_fix",
    extra_retries: Annotated[
        int,
        typer.Option("--extra-retries", help="Extra retries when action=grant_retries."),
    ] = 2,
) -> None:
    """Resolve a human-escalation interrupt for a task."""

    async def _run() -> dict[str, object]:
        async with MachinaStore() as store:
            engine = MachinaEngine(store)
            return await engine.resume_escalated_task(
                run_id, task_id, action=action, extra_retries=extra_retries
            )

    res = asyncio.run(_run())
    console.print(
        f"[green]Resumed {run_id}/{task_id}[/green] action={action} status={res['status']}"
    )


@app.command("run")
def run_autonomous(
    run_id: Annotated[str, typer.Argument(help="Approved Run ID to execute.")],
    autonomous: Annotated[
        bool,
        typer.Option("--autonomous", help="Execute unlocked tasks with the autonomous worker."),
    ] = True,
    model: Annotated[
        str,
        typer.Option("--model", "-m", help="Model name (OpenAI-compatible model, or T3 model slug)."),
    ] = "",
    base_url: Annotated[
        str | None,
        typer.Option("--base-url", help="OpenAI-compatible API base URL."),
    ] = None,
    engine: Annotated[
        str,
        typer.Option(
            "--engine",
            help="Execution backend: t3 (deterministic LangGraph-orchestrated T3 threads) or openai (built-in LLM loop).",
        ),
    ] = "t3",
    provider: Annotated[
        str,
        typer.Option("--provider", help="T3 provider instance id (engine=t3; defaults to repo config)."),
    ] = "",
    thought_level: Annotated[
        str | None,
        typer.Option("--thought-level", help="T3 thinking option value (engine=t3)."),
    ] = None,
    max_parallel: Annotated[
        int | None,
        typer.Option("--max-parallel", help="Max parallel T3 worker threads per wave (engine=t3)."),
    ] = None,
    timeout_seconds: Annotated[
        float | None,
        typer.Option("--timeout", help="Optional per-worker T3 thread timeout in seconds (default: unlimited)."),
    ] = None,
    poll_interval: Annotated[
        float,
        typer.Option("--poll-interval", help="T3 thread status poll interval in seconds."),
    ] = 0.5,
) -> None:
    """Execute unlocked tasks unattended via the OpenAI-compatible loop or T3 LangGraph orchestrator."""
    if not autonomous:
        console.print("[yellow]Interactive mode runs via `machina mcp` inside T3 Code.[/yellow]")
        raise typer.Exit(code=0)

    engine_name = engine.strip().lower()
    if engine_name not in ("openai", "t3"):
        console.print(f"[red]Unknown --engine {engine!r}; expected 'openai' or 't3'.[/red]")
        raise typer.Exit(code=2)

    async def _run() -> dict[str, object]:
        async with MachinaStore() as store:
            if engine_name == "t3":
                await store.setup()
            engine_obj = MachinaEngine(store)
            if engine_name == "t3":
                return await run_t3_sprint(
                    engine_obj,
                    run_id,
                    provider=provider,
                    model=model,
                    thought_level=thought_level,
                    auto_approve=True,
                    timeout_seconds=timeout_seconds,
                    poll_interval=poll_interval,
                    max_parallel=max_parallel,
                )
            worker = AutonomousWorker(model=model or "local-model", base_url=base_url)
            return await run_autonomous_sprint(engine_obj, run_id, worker)

    res = asyncio.run(_run())
    if engine_name == "t3":
        console.print(
            f"[green]T3 LangGraph sprint finished[/green] run={run_id} status={res.get('status')} "
            f"workers={len(res.get('orchestrator_workers') or {})} "
            f"tasks={res.get('task_results') or []} pr={res.get('pr_url') or '-'}"
        )
        if res.get("error"):
            console.print(f"[red]{res['error']}[/red]")
        if res.get("status") in ("failed", "aborted"):
            raise typer.Exit(code=1)
        return
    console.print(
        f"[green]Autonomous sprint finished[/green] run={run_id} status={res['status']} "
        f"pass@1={res['pass_at_1']:.2f} pass@k={res['pass_at_k']:.2f}"
    )


@app.command("orchestrate")
def orchestrate(
    run_id: Annotated[
        str | None,
        typer.Argument(help="Run ID to plan/execute (created if omitted with --spec)."),
    ] = None,
    repo_path: Annotated[
        Path,
        typer.Option("--repo", "-r", help="Target Git repository path."),
    ] = Path("."),
    profile: Annotated[
        RunProfile,
        typer.Option("--type", "-t", help="Run profile: feature, bugfix, or optimize."),
    ] = RunProfile.FEATURE,
    spec: Annotated[
        str,
        typer.Option("--spec", "-s", help="Request text or path to a markdown/text spec file."),
    ] = "",
    title: Annotated[
        str,
        typer.Option("--title", help="Optional short run title."),
    ] = "",
    provider: Annotated[
        str,
        typer.Option("--provider", help="T3 provider instance id (defaults to repo config)."),
    ] = "",
    model: Annotated[
        str,
        typer.Option("--model", "-m", help="T3 model slug (defaults to repo config)."),
    ] = "",
    thought_level: Annotated[
        str | None,
        typer.Option("--thought-level", help="T3 thinking option value."),
    ] = None,
    auto_approve: Annotated[
        bool,
        typer.Option("--auto-approve", help="Skip the human plan-approval interrupt."),
    ] = False,
    human_escalation: Annotated[
        bool,
        typer.Option("--human-escalation", help="Pause via interrupt when retries are exhausted."),
    ] = False,
    max_parallel: Annotated[
        int | None,
        typer.Option("--max-parallel", help="Max parallel T3 worker threads per wave."),
    ] = None,
    timeout_seconds: Annotated[
        float | None,
        typer.Option("--timeout", help="Optional per-worker T3 thread timeout in seconds (default: unlimited)."),
    ] = None,
    poll_interval: Annotated[
        float,
        typer.Option("--poll-interval", help="T3 thread status poll interval in seconds."),
    ] = 0.5,
    resume: Annotated[
        str | None,
        typer.Option(
            "--resume",
            help="Resume a paused sprint interrupt: approve | reject | retry | abort.",
        ),
    ] = None,
) -> None:
    """Deterministically orchestrate Plan / Tester / Exec T3 threads via LangGraph."""
    rid = (run_id or "").strip() or f"run-{uuid.uuid4().hex[:8]}"
    intent = spec
    spec_path = Path(spec)
    if spec and spec_path.is_file():
        intent = spec_path.read_text(encoding="utf-8")

    def _print_event(event_type: str, payload: dict[str, object], task_id: str | None) -> None:
        label = f" {task_id}" if task_id else ""
        detail = ""
        if event_type in (
            "orchestrator_plan_dispatched",
            "orchestrator_plan_completed",
            "orchestrator_plan_failed",
            "orchestrator_tester_dispatched",
            "orchestrator_tester_completed",
            "orchestrator_tester_failed",
            "orchestrator_tester_timeout",
            "orchestrator_worker_dispatched",
            "orchestrator_worker_finished",
            "orchestrator_task_merged",
            "orchestrator_verification_failed",
            "orchestrator_task_escalated",
            "orchestrator_task_failed",
            "orchestrator_merge_failed",
            "orchestrator_slop_checked",
            "orchestrator_slop_reviewer_dispatched",
            "orchestrator_slop_cleaned",
            "orchestrator_slop_reverted",
            "orchestrator_failed",
            "orchestrator_completed",
        ):
            keys = (
                "thread_id",
                "attempt",
                "worker_attempt",
                "dod_attempt",
                "status",
                "triggered",
                "score",
                "before_score",
                "after_score",
                "merged_sha",
                "unlocked_tasks",
                "pr_url",
                "error",
                "reason",
            )
            detail = " ".join(
                f"{key}={payload[key]}" for key in keys if payload.get(key) not in (None, "")
            )
        if detail:
            console.print(
                f"  - [{event_type}]{label} {detail}"[:240],
                markup=False,
                highlight=False,
            )
        elif event_type.startswith("orchestrator_"):
            console.print(
                f"  - [{event_type}]{label}"[:240],
                markup=False,
                highlight=False,
            )

    async def _run() -> dict[str, object]:
        async with MachinaStore() as store:
            await store.setup()
            engine_obj = MachinaEngine(store)
            if resume is not None:
                key = resume.strip().lower()
                decisions: dict[str, dict[str, object]] = {
                    "approve": {"approved": True},
                    "confirm": {"approved": True},
                    "reject": {"approved": False, "action": "abort"},
                    "retry": {"action": "retry"},
                    "abort": {"action": "abort"},
                }
                if key not in decisions:
                    raise ValueError(
                        f"Unknown --resume {resume!r}; expected approve, reject, retry, or abort."
                    )
                return await resume_t3_sprint(
                    engine_obj,
                    rid,
                    decisions[key],
                    event_callback=_print_event,
                )
            if not intent and run_id is None:
                raise ValueError("Provide --spec text (or a file) when no run id is given.")
            return await run_t3_sprint(
                engine_obj,
                rid,
                repo_path=repo_path.resolve(),
                profile=profile.value,
                intent=intent,
                title=title,
                provider=provider,
                model=model,
                thought_level=thought_level,
                auto_approve=auto_approve,
                human_escalation=human_escalation,
                timeout_seconds=timeout_seconds,
                poll_interval=poll_interval,
                max_parallel=max_parallel,
                event_callback=_print_event,
            )

    try:
        res = asyncio.run(_run())
    except (ValueError, OSError, RuntimeError, psycopg.Error) as exc:
        console.print(f"[red]Orchestration failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    console.print(
        f"[green]Orchestrator {res.get('status')}[/green] run={res.get('run_id')} "
        f"wave={res.get('wave_index')} merged={res.get('merged_tasks')} "
        f"escalated={res.get('escalated_tasks')} failed={res.get('failed_tasks')}"
    )
    threads = {
        "plan": res.get("plan_thread_id"),
        "tester": res.get("tester_thread_id"),
        "workers": {
            key: (value or {}).get("thread_id")
            for key, value in (res.get("orchestrator_workers") or {}).items()
            if isinstance(value, dict) and key not in ("planner", "tester")
        },
    }
    console.print(f"  T3 threads: {threads}")
    if res.get("pr_url"):
        console.print(f"  PR: {res['pr_url']}")
    if res.get("report_path"):
        console.print(f"  Report: {res['report_path']}")
    if res.get("interrupted"):
        console.print(f"  [yellow]Paused at interrupt:[/yellow] {res.get('interrupt_payloads')}")
        console.print(
            f"  Resume with `machina orchestrate {res.get('run_id')} --resume approve|retry|abort`"
        )
    if res.get("error"):
        console.print(f"  [red]{res['error']}[/red]")
    if res.get("status") in ("failed", "aborted"):
        raise typer.Exit(code=1)


@app.command()
def report(
    run_id: Annotated[str, typer.Argument(help="Run ID to generate report for.")],
    write: Annotated[
        bool,
        typer.Option("--write", "-w", help="Write report to `.machina/runs/<id>/report.md`."),
    ] = False,
) -> None:
    """Print or write the AC Traceability & Telemetry Report (`report.md`)."""

    async def _fetch() -> tuple[str, Path | None]:
        async with MachinaStore() as store:
            run = await store.get_run(run_id)
            if run is None:
                raise ValueError(f"Run not found: {run_id}")
            stories = await store.list_stories(run_id)
            tasks = await store.list_tasks(run_id)
            gates = await store.list_gate_runs(run_id)
            md = render_report(run=run, stories=stories, tasks=tasks, gate_runs=gates)
            out_path = (
                write_report(
                    repo_path=Path(run.repo_path),
                    run=run,
                    stories=stories,
                    tasks=tasks,
                    gate_runs=gates,
                )
                if write
                else None
            )
            return md, out_path

    md, out_path = asyncio.run(_fetch())
    console.print(md)
    if out_path:
        console.print(f"[green]Report written to[/green] {out_path}")


@app.command()
def status(
    run_id: Annotated[
        str | None,
        typer.Argument(help="Optional Run ID to inspect."),
    ] = None,
) -> None:
    """Show Machina runs or inspect a specific run's Task DAG."""

    async def _fetch() -> None:
        async with MachinaStore() as store:
            if run_id is None:
                runs = await store.list_runs()
                table = Table(title="Machina Runs")
                table.add_column("Run ID", style="bold")
                table.add_column("Profile")
                table.add_column("Status")
                table.add_column("Branch")
                table.add_column("PR")
                for run in runs:
                    table.add_row(
                        run.id,
                        run.profile.value,
                        run.status.value,
                        run.integration_branch,
                        run.pr_url or "-",
                    )
                console.print(table)
                return

            run = await store.get_run(run_id)
            if run is None:
                console.print(f"[red]Run not found:[/red] {run_id}")
                raise typer.Exit(code=1)

            tasks = await store.list_tasks(run_id)
            table = Table(title=f"Run {run.id} ({run.profile.value}) — {run.status.value}")
            table.add_column("Task ID", style="bold")
            table.add_column("Title")
            table.add_column("Depends On")
            table.add_column("Status")
            table.add_column("Attempts")
            for task in tasks:
                table.add_row(
                    task.id,
                    task.title,
                    ", ".join(task.depends_on) or "-",
                    task.status.value,
                    f"{task.attempts}/{task.max_retries}",
                )
            console.print(table)

    try:
        asyncio.run(_fetch())
    except typer.Exit:
        raise
    except (psycopg.Error, OSError, RuntimeError) as exc:
        console.print(f"[red]Could not read Machina status from PostgreSQL:[/red] {exc}")
        raise typer.Exit(code=1) from exc


@app.command("complete-fast")
def complete_fast(
    run_id: Annotated[str, typer.Argument(help="Fast Mode run ID to complete.")],
    summary: Annotated[
        str,
        typer.Option("--summary", "-s", help="Concise result summary to display in Machina."),
    ] = "",
    run_status: Annotated[
        str,
        typer.Option("--status", help="Final status: completed, failed, or aborted."),
    ] = "completed",
    files_changed: Annotated[
        list[str] | None,
        typer.Option("--file", "-f", help="Changed file path (repeatable)."),
    ] = None,
    pr_url: Annotated[
        str | None,
        typer.Option("--pr-url", help="Auto-created GitHub Pull Request URL for this fast burst."),
    ] = None,
) -> None:
    """Mark a Fast Mode burst completed and send its summary to the Machina TUI."""
    resolved_summary = sys.stdin.read().strip() if summary.strip() == "-" else summary

    async def _run() -> dict[str, object]:
        async with MachinaStore() as store:
            await store.setup()
            engine = MachinaEngine(store)
            return await engine.complete_fast_run(
                run_id,
                resolved_summary,
                status=run_status,
                files_changed=files_changed,
                pr_url=pr_url,
            )

    try:
        res = asyncio.run(_run())
    except (ValueError, psycopg.Error, OSError, RuntimeError) as exc:
        console.print(f"[red]Could not complete fast run {run_id}:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    console.print(f"[green]Fast run {res['run_id']}[/green] -> status={res['status']}")


@app.command("fast-status")
def fast_status(
    run_id: Annotated[str, typer.Argument(help="Run ID to update.")],
    message: Annotated[str, typer.Argument(help="Concise live status message.")],
    worker: Annotated[
        str,
        typer.Option(
            "--worker",
            "-w",
            help="Optional worker/subagent label (e.g. 'holdouts T1', 'task T1', 'tester', 'exec').",
        ),
    ] = "",
) -> None:
    """Update the live status line for an active planning run or Fast Mode burst."""

    async def _run() -> dict[str, object]:
        async with MachinaStore() as store:
            await store.setup()
            engine = MachinaEngine(store)
            return await engine.update_fast_status(run_id, message, worker=worker)

    try:
        res = asyncio.run(_run())
    except (ValueError, psycopg.Error, OSError, RuntimeError) as exc:
        console.print(f"[red]Could not update fast status for {run_id}:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    label = f"[{worker}] " if worker.strip() else ""
    console.print(f"[green]{res['run_id']}[/green] -> {label}{res['status_message']}")


@app.command("log-output")
def log_output(
    run_id: Annotated[str, typer.Argument(help="Run ID to append model output to.")],
    summary: Annotated[
        str,
        typer.Option("--summary", "-s", help="Model output summary (or '-' to read stdin)."),
    ] = "",
    task_id: Annotated[
        str | None,
        typer.Option("--task", "-t", help="Optional task ID associated with this output."),
    ] = None,
    files_changed: Annotated[
        list[str] | None,
        typer.Option("--file", "-f", help="Changed file path (repeatable)."),
    ] = None,
) -> None:
    """Append a model response turn to any Machina run's Conversation log."""
    resolved_summary = sys.stdin.read().strip() if summary.strip() == "-" else summary

    async def _run() -> dict[str, object]:
        async with MachinaStore() as store:
            await store.setup()
            engine = MachinaEngine(store)
            return await engine.record_run_output(
                run_id,
                resolved_summary,
                role="assistant",
                task_id=task_id,
                files_changed=files_changed,
            )

    try:
        res = asyncio.run(_run())
    except (ValueError, psycopg.Error, OSError, RuntimeError) as exc:
        console.print(f"[red]Could not log output for {run_id}:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    console.print(f"[green]{res['run_id']}[/green] -> logged turn #{res['turns_count']}")


@app.command("set-title", hidden=True)
def set_title_cli(
    run_id: Annotated[str, typer.Argument(help="Run ID to update.")],
    title: Annotated[str, typer.Argument(help="Short 2-6 word run title.")],
) -> None:
    """Set a run's display title (CLI fallback when MCP is unavailable)."""

    async def _run() -> dict[str, object]:
        async with MachinaStore() as store:
            await store.setup()
            engine = MachinaEngine(store)
            return await engine.set_run_title(run_id, title)

    try:
        res = asyncio.run(_run())
    except (ValueError, psycopg.Error, OSError, RuntimeError) as exc:
        console.print(f"[red]Could not set title:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    console.print(f"[green]Updated title for {res.get('run_id', run_id)}:[/green] {res.get('title', title)}")


@app.command("_submit-plan", hidden=True)
def submit_plan_cli(
    file: Annotated[
        Path,
        typer.Option("--file", "-f", help="Path to JSON payload for machina_submit_plan."),
    ],
) -> None:
    """Internal CLI fallback when a worker thread does not have Machina MCP registered."""
    import json

    payload = json.loads(file.read_text(encoding="utf-8"))

    async def _run() -> dict[str, object]:
        async with MachinaStore() as store:
            await store.setup()
            engine = MachinaEngine(store)
            return await engine.submit_external_plan(
                run_id=str(payload["run_id"]),
                repo_path=str(payload["repo_path"]),
                profile=str(payload.get("profile") or "feature"),
                intent=str(payload.get("intent") or ""),
                stories=list(payload.get("stories") or []),
                contract=str(payload.get("contract") or ""),
                tasks=list(payload.get("tasks") or []),
                definition_of_ready=list(payload.get("definition_of_ready") or []),
                definition_of_done=list(payload.get("definition_of_done") or []),
                holdouts=payload.get("holdouts"),
            )

    try:
        res = asyncio.run(_run())
    except (KeyError, ValueError, psycopg.Error, OSError, RuntimeError) as exc:
        console.print(f"[red]Could not submit plan:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    console.print(f"[green]Plan submitted for {res.get('run_id', '')}[/green]")


@app.command()
def mcp() -> None:
    """Start the stdio FastMCP server for T3 Code."""
    run_mcp_server()


if __name__ == "__main__":
    app()
