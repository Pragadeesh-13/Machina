"""First-run setup gate, Postgres startup, Docker guard, and managed store helpers."""

from __future__ import annotations

import asyncio
import contextlib
import subprocess
import sys
from typing import Any

import psycopg
from rich.text import Text
from textual.widgets import Static

from machina.db.store import MachinaStore, get_database_url
from machina.postgres_bootstrap import start_postgres_service
from machina.sandbox.docker_runner import probe_postgres_ready
from machina.tui.theme import _BRAND_PURPLE, _render_logo, tui_attr


class SetupGateMixin:
    """Mixin managing the first-run setup gate, Postgres lifecycle, and DB store access."""

    def _init_setup_state(self, setup_prober: Any, countdown_seconds: int) -> None:
        self._setup_prober = setup_prober
        self._setup_gate_countdown_seconds = max(0, int(countdown_seconds))
        self._setup_gate_active: bool = False
        self._setup_checks: list[Any] = []
        self._setup_auto_started: bool = False
        self._setup_auto_busy: set[str] = set()
        self._setup_build_progress: dict[str, Any] = {}
        self._setup_countdown: int | None = None
        self._setup_spinner_idx: int = 0
        self._setup_tick_count: int = 0
        self._setup_timer: Any = None
        self._intervals_started: bool = False

    def _append_setup_check_rows(self, out: Text, spin: str) -> tuple[bool, bool, bool]:
        """Append setup checklist rows and return (any_building, needs_docker, needs_mcp)."""
        from machina.sandbox.demo_sandbox import format_build_progress_bar

        needs_mcp = False
        needs_docker = False
        any_image_building = False
        for item in self._setup_checks:
            build_prog = self._setup_build_progress.get(item.name)
            is_building = item.name in self._setup_auto_busy or (
                build_prog is not None and not getattr(build_prog, "done", False)
            )
            if item.ok:
                out.append("  ✓  ", style="bold #a6e3a1")
                out.append(f"{item.name:<16}", style="bold #f4f4f5")
                out.append(f"  {item.detail}\n", style="#71717a")
            elif is_building:
                any_image_building = True
                out.append(f"  {spin}  ", style=f"bold {_BRAND_PURPLE}")
                out.append(f"{item.name:<16}", style="bold #c4b5fd")
                if build_prog is not None and not getattr(build_prog, "done", False):
                    out.append(f"  {format_build_progress_bar(build_prog)}\n", style="#fbbf24")
                else:
                    out.append(f"  {item.detail}\n", style="#a1a1aa")
            else:
                spin_color = "#f38ba8" if item.status == "failed" else "#fbbf24"
                out.append(f"  {spin}  ", style=f"bold {spin_color}")
                out.append(f"{item.name:<16}", style="bold #f4f4f5")
                out.append(f"  {item.detail}\n", style=spin_color)
                if item.name == "Docker":
                    needs_docker = True
                elif item.name == "T3 Code & MCP":
                    needs_mcp = True
        return any_image_building, needs_docker, needs_mcp

    @staticmethod
    def _append_setup_gate_notices(
        out: Text,
        *,
        any_image_building: bool,
        needs_docker: bool,
        needs_mcp: bool,
    ) -> None:
        """Append contextual instructions for building images, offline Docker, or MCP setup."""
        if any_image_building:
            out.append("⏳ Please wait — Docker image is building.\n", style="bold #fbbf24")
            out.append(
                "  Machina will unlock automatically once the image build completes. "
                "Start your runs after the build finishes.\n\n",
                style="#a1a1aa",
            )
        if needs_docker:
            out.append("Docker is offline — start Docker Desktop\n", style="bold #f38ba8")
            out.append(
                "  Machina requires Docker to be online (no fallbacks). Start Docker Desktop / "
                "Docker Engine, and Machina will automatically start PostgreSQL and build the "
                "sandbox & demo images.\n\n",
                style="#a1a1aa",
            )
        if needs_mcp:
            out.append(
                "Connect Machina MCP in T3 Code (takes 5 seconds)\n",
                style=f"bold {_BRAND_PURPLE}",
            )
            out.append("  1. Fastest — paste this into any T3 Code chat:\n", style="#a1a1aa")
            out.append(
                '     Add an MCP server named "machina" with command "machina" and args ["mcp"]\n',
                style="bold #e4e4e7",
            )
            out.append(
                "  2. Or in T3 Code: Settings -> MCP Servers -> Add Server\n",
                style="#a1a1aa",
            )
            out.append(
                f'     Name: machina   Command: {sys.executable}   Args: ["-m", "machina.mcp_server"]\n\n',
                style="#c4b5fd",
            )

    def _render_setup_gate(self) -> None:
        """Render the blocking first-run setup checklist and MCP instructions."""
        frames = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
        spin = frames[self._setup_spinner_idx % len(frames)]
        out = Text()
        out.append_text(_render_logo(80))
        out.append("\n")
        out.append("First-Time Setup Gate\n", style="bold #f4f4f5")
        out.append(
            "Machina configures Docker, PostgreSQL, and your sandbox automatically. "
            "Complete every item below to unlock the workspace.\n\n",
            style="#a1a1aa",
        )
        any_building, needs_docker, needs_mcp = self._append_setup_check_rows(out, spin)
        out.append("\n")
        self._append_setup_gate_notices(
            out,
            any_image_building=any_building,
            needs_docker=needs_docker,
            needs_mcp=needs_mcp,
        )
        if self._setup_countdown is not None:
            out.append(
                f"✓ All setup checks passed — opening Machina in {self._setup_countdown}s...",
                style="bold #a6e3a1",
            )
        else:
            out.append(
                f"{spin} Watching for setup completion automatically (Ctrl+C to quit)...",
                style="#71717a",
            )
        with contextlib.suppress(Exception):
            self.query_one("#setup-gate-body", Static).update(out)

    def _enter_setup_gate(
        self,
        checks: list[Any],
        *,
        start_auto_tasks: bool = True,
    ) -> None:
        self._setup_gate_active = True
        self._setup_checks = list(checks)
        if checks and all(c.ok for c in checks):
            self._setup_countdown = self._setup_gate_countdown_seconds
        else:
            self._setup_countdown = None
        with contextlib.suppress(Exception):
            self.query_one("#main").display = False
            self.query_one("#sidebar").display = False
            self.query_one("#setup-gate").display = True
        self._render_setup_gate()
        if start_auto_tasks and not self._setup_auto_started and self._setup_prober is None:
            self._setup_auto_started = True
            self.run_worker(self._run_auto_setup_tasks(), exclusive=False)
        if self._setup_timer is None:
            self._setup_timer = self.set_interval(1.0, self._tick_setup_gate)

    async def _exit_setup_gate(self) -> None:
        self._setup_gate_active = False
        self._setup_countdown = None
        if self._setup_timer is not None:
            with contextlib.suppress(Exception):
                self._setup_timer.stop()
            self._setup_timer = None
        with contextlib.suppress(Exception):
            self.query_one("#setup-gate").display = False
            self.query_one("#main").display = True
            self.query_one("#sidebar").display = True
        self._ensure_intervals_started()
        self._focus_prompt()
        await self._refresh_state(force=True)

    def _ensure_intervals_started(self) -> None:
        if self._intervals_started:
            return
        self._intervals_started = True
        self.set_interval(1.0, self._poll_live)
        self.set_interval(0.30, self._tick_shimmer)
        self.set_interval(0.55, self._advance_turn_reveal)
        self.set_interval(60.0, self._schedule_git_sync_refresh)

    async def _auto_setup_postgres(self, ensure_postgres_fn: Any) -> None:
        if not any(c.name == "PostgreSQL" and not c.ok for c in self._setup_checks):
            return
        self._setup_auto_busy.add("PostgreSQL")
        self._render_setup_gate()
        try:
            pg_res = await asyncio.to_thread(ensure_postgres_fn, self.repo_path)
            if pg_res.ok:
                store_cls = tui_attr("MachinaStore", MachinaStore)
                with contextlib.suppress(Exception):
                    async with store_cls():
                        pass
            else:
                self._setup_checks = [
                    pg_res if c.name == "PostgreSQL" else c for c in self._setup_checks
                ]
                self._render_setup_gate()
        finally:
            self._setup_auto_busy.discard("PostgreSQL")

    async def _auto_setup_docker_images(
        self, build_dev_fn: Any, build_demo_fn: Any
    ) -> None:
        if any(c.name == "Sandbox image" and not c.ok for c in self._setup_checks):
            self._setup_auto_busy.add("Sandbox image")
            self._render_setup_gate()
            try:
                await asyncio.to_thread(build_dev_fn, repo_root=self.repo_path)
            finally:
                self._setup_auto_busy.discard("Sandbox image")

        if any(c.name == "Demo image" and not c.ok for c in self._setup_checks):
            self._setup_auto_busy.add("Demo image")
            self._render_setup_gate()

            def _on_demo_progress(prog: Any) -> None:
                self._setup_build_progress["Demo image"] = prog
                with contextlib.suppress(Exception):
                    self.call_from_thread(self._render_setup_gate)

            try:
                await asyncio.to_thread(
                    build_demo_fn,
                    repo_root=self.repo_path,
                    on_progress=_on_demo_progress,
                )
            finally:
                self._setup_auto_busy.discard("Demo image")
                self._setup_build_progress.pop("Demo image", None)

    async def _run_auto_setup_tasks(self) -> None:
        """Automatically start PostgreSQL and build the mandatory sandbox & demo Docker images."""
        from machina.setup import (
            build_demo_sandbox_image,
            build_dev_sandbox_image,
            check_docker_ready,
            ensure_postgres_running,
        )

        docker_ok = await asyncio.to_thread(lambda: check_docker_ready().ok)
        if not docker_ok:
            # Allow re-triggering automatically as soon as Docker Desktop comes online.
            self._setup_auto_started = False
            return

        await self._auto_setup_postgres(ensure_postgres_running)
        await self._auto_setup_docker_images(build_dev_sandbox_image, build_demo_sandbox_image)
        await self._refresh_setup_checks()

    async def _refresh_setup_checks(self) -> None:
        if not self._setup_gate_active:
            return
        if self._setup_prober is not None:
            checks = list(self._setup_prober())
        else:
            from machina.setup import probe_setup_checks

            checks = await asyncio.to_thread(probe_setup_checks)
        self._setup_checks = checks
        docker_now_ok = any(c.name == "Docker" and c.ok for c in checks)
        pending_docker_tasks = any(
            c.name in ("PostgreSQL", "Sandbox image", "Demo image") and not c.ok
            for c in checks
        )
        if (
            docker_now_ok
            and pending_docker_tasks
            and not self._setup_auto_started
            and self._setup_prober is None
        ):
            self._setup_auto_started = True
            self.run_worker(self._run_auto_setup_tasks(), exclusive=False)
        if checks and all(c.ok for c in checks):
            if self._setup_countdown is None:
                self._setup_countdown = self._setup_gate_countdown_seconds
                if self._setup_countdown <= 0:
                    await self._exit_setup_gate()
                    return
        else:
            self._setup_countdown = None
        self._render_setup_gate()

    async def _tick_setup_gate(self) -> None:
        if not self._setup_gate_active:
            return
        self._setup_spinner_idx += 1
        self._setup_tick_count += 1
        if self._setup_countdown is not None:
            if self._setup_countdown <= 1:
                await self._exit_setup_gate()
                return
            self._setup_countdown -= 1
            self._render_setup_gate()
            return
        if self._setup_tick_count % 2 == 0:
            await self._refresh_setup_checks()
        else:
            self._render_setup_gate()

    async def _close_managed_store(self) -> None:
        store = self._managed_store
        self._managed_store = None
        if store is not None:
            with contextlib.suppress(Exception):
                await store.close()

    async def _wait_for_postgres_port(self, db_url: str, probe_fn: Any) -> bool:
        for _ in range(30):
            if await asyncio.to_thread(probe_fn, db_url, force_refresh=True, timeout=0.5):
                return True
            await asyncio.sleep(0.5)
        return False

    async def _start_postgres(self, *, auto: bool = False) -> None:
        if self._starting_postgres:
            return
        if self.pg_online:
            if not auto:
                self._show(Text("Postgres is already online.", style="#a6e3a1"))
            return

        get_db_url_fn = tui_attr("get_database_url", get_database_url)
        probe_fn = tui_attr("probe_postgres_ready", probe_postgres_ready)
        start_pg_fn = tui_attr("start_postgres_service", start_postgres_service)
        store_cls = tui_attr("MachinaStore", MachinaStore)
        subproc_mod = tui_attr("subprocess", subprocess)

        db_url = get_db_url_fn()
        self._starting_postgres = True
        self._update_sidebar()
        try:
            reachable = await asyncio.to_thread(
                probe_fn, db_url, force_refresh=True, timeout=0.5
            )
            if not reachable:
                if not self.docker_version:
                    if not auto:
                        self._show(
                            Text(
                                "Docker is offline. Start Docker Desktop first, then click Start Postgres.",
                                style="#f38ba8",
                            )
                        )
                    return
                self._show(Text("Starting Postgres via Docker…", style="#a1a1aa"))
                try:
                    await asyncio.to_thread(start_pg_fn, self.repo_path, database_url=db_url)
                except (OSError, RuntimeError, subproc_mod.SubprocessError) as exc:
                    self._show(Text(f"Failed to start Postgres: {exc}", style="#f38ba8"))
                    return
                if not await self._wait_for_postgres_port(db_url, probe_fn):
                    self._show(
                        Text(
                            "Postgres container started, but port is not accepting connections yet.",
                            style="#f9e2af",
                        )
                    )
                    return

            async with store_cls() as store:
                await store.setup()
            self._show(
                Text(
                    "Postgres is online and schema/checkpointer initialized.",
                    style="#a6e3a1",
                )
            )
        except (psycopg.Error, OSError, RuntimeError, subproc_mod.SubprocessError) as exc:
            self._show(Text(f"Failed to start Postgres: {exc}", style="#f38ba8"))
        finally:
            self._starting_postgres = False
            await self._refresh_state(force=True)

    async def _ensure_managed_store(self) -> Any:
        async with self._store_lock:
            if self._managed_store is None:
                store_cls = tui_attr("MachinaStore", MachinaStore)
                managed = store_cls()
                try:
                    await managed.open()
                except Exception:
                    with contextlib.suppress(Exception):
                        await managed.close()
                    raise
                self._managed_store = managed
            return self._managed_store

    async def _with_store(self, fn: Any, *, retry: bool = True) -> Any:
        if self._injected_store is not None:
            return await fn(self._injected_store)
        attempts = 2 if retry else 1
        for attempt in range(attempts):
            store = await self._ensure_managed_store()
            try:
                return await fn(store)
            except Exception as exc:
                low_err = str(exc).lower()
                is_pool_err = isinstance(exc, psycopg.Error) or any(
                    tok in low_err for tok in ("is closed", "pool", "connection")
                )
                if not is_pool_err:
                    raise
                async with self._store_lock:
                    if self._managed_store is store:
                        await self._close_managed_store()
                if retry and attempt == 0 and "is closed" in low_err:
                    continue
                raise
        raise RuntimeError("PostgreSQL connection pool unavailable")

    def _warn_postgres_starting(self, intent: str) -> None:
        """Restore draft text and warn when Postgres is still starting."""
        from machina.tui.widgets import _PromptInput

        with contextlib.suppress(Exception):
            inp = self.query_one("#prompt-input", _PromptInput)
            inp.value = intent
            inp.cursor_position = len(intent)
        self._show(
            Text(
                "⏳ PostgreSQL is still starting — wait a few seconds until "
                "'Postgres online' appears in the sidebar, then press Enter.",
                style="#fbbf24",
            ),
            ttl=8.0,
        )

    def _guard_docker_ready_for_run(self) -> bool:
        """Block starting any run until Setup Gate, Docker, PostgreSQL, and images are 100% ready."""
        if self._injected_store is not None:
            return True
        if self._setup_gate_active:
            self._show(
                Text(
                    "⏳ Please wait — First-Time Setup is still completing. "
                    "Start your run once all setup checks turn green.",
                    style="bold #fbbf24",
                )
            )
            return False
        from machina.sandbox.demo_sandbox import format_build_progress_bar

        for name, prog in self._setup_build_progress.items():
            if prog is not None and not getattr(prog, "done", False):
                self._show(
                    Text(
                        f"⏳ Please wait — {name} is building ({format_build_progress_bar(prog)}). "
                        "Try starting your run after the image build completes.",
                        style="bold #fbbf24",
                    )
                )
                return False
        if not self.docker_version:
            self._show(
                Text(
                    "✗ Docker is offline — start Docker Desktop and wait for it to come online "
                    "before starting a run (no fallbacks).",
                    style="bold #f38ba8",
                )
            )
            return False
        if not self.pg_online:
            self._show(
                Text(
                    "✗ PostgreSQL is offline — wait for PostgreSQL to come online "
                    "before starting a run (no fallbacks).",
                    style="bold #f38ba8",
                )
            )
            return False
        return True
