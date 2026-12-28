"""Run lifecycle, handoff dispatch, abort/stop, PR actions, and LangGraph orchestration."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import subprocess
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
from rich.text import Text
from textual.containers import Horizontal, Vertical
from textual.widgets import Input, Static

from machina.attachments import format_intent_with_attachments
from machina.config import load_config
from machina.db.store import MachinaStore
from machina.engine import MachinaEngine
from machina.models import (
    RunProfile,
    RunRecord,
    RunStatus,
    reset_round_metrics,
)
from machina.t3_runtime import T3ThreadRuntime, T3ThreadSnapshot
from machina.t3_threads import interrupt_t3_threads
from machina.tui.theme import _BRAND_PURPLE, tui_attr
from machina.tui.widgets import _PromptInput
from machina.workers.planner import LLMPlanner, dispatch_t3_prompt
from machina.workers.t3_orchestrator import (
    resume_t3_sprint,
    run_t3_sprint,
    sprint_thread_id,
)
from machina.workers.t3_prompts import (
    build_abort_helper_prompt,
    build_fast_burst_prompt,
)


class OrchestrationMixin:
    """Mixin coordinating run creation, handoff, abort/stop, PR creation/merge, and LangGraph."""

    # --- Run state predicates ---

    def _active_run(self) -> RunRecord | None:
        if self._new_run_page or not self.runs:
            return None
        if self.active_run_id is not None:
            for r in self.runs:
                if r.id == self.active_run_id:
                    return r
        self.active_run_id = self.runs[0].id
        return self.runs[0]

    @staticmethod
    def _is_aborted_run(run: RunRecord) -> bool:
        return run.is_aborted

    @staticmethod
    def _is_completed_run(run: RunRecord) -> bool:
        return run.is_terminal

    @staticmethod
    def _is_fast_run(run: RunRecord) -> bool:
        return run.mode_policy.is_fast

    @classmethod
    def _is_recording_video(cls, run: RunRecord) -> bool:
        """Return True while the run's PR demo video is being recorded."""
        ind = cls._activity_indicator(run)
        return ind is not None and ind[1] == "#fbbf24"

    @staticmethod
    def _demo_activity_indicator(metrics: dict[str, Any], status_msg: str) -> tuple[str, str] | None:
        workers = metrics.get("planning_workers")
        pr_vid_worker = (
            str(workers.get("pr-video") or "").strip() if isinstance(workers, dict) else ""
        )
        pr_vid_active = bool(pr_vid_worker and not pr_vid_worker.startswith("✓"))
        demo_msg = str(
            (pr_vid_worker if pr_vid_active else "")
            or metrics.get("demo_status")
            or (status_msg if "recording" in status_msg.lower() else "")
        ).strip()
        low = demo_msg.lower()
        if metrics.get("demo_recording") or pr_vid_active or ("recording" in low and "video" in low):
            return (demo_msg or "Verifying feature & recording demo…", "#fbbf24")
        return None

    @staticmethod
    def _pr_activity_indicator(metrics: dict[str, Any], status_msg: str) -> tuple[str, str] | None:
        status_low = status_msg.lower()
        from_status = status_msg if ("creating pr" in status_low or "preparing pr" in status_low) else ""
        pr_msg = str(metrics.get("pr_status") or from_status).strip()
        pr_low = pr_msg.lower()
        if metrics.get("pr_creating") or "creating pr" in pr_low or "preparing pr" in pr_low:
            return (pr_msg or "Preparing PR…", "#c4b5fd")
        return None

    @classmethod
    def _activity_indicator(cls, run: RunRecord) -> tuple[str, str] | None:
        """Return ``(label, color)`` for an in-progress PR recording / PR creation phase."""
        if cls._is_completed_run(run):
            return None
        metrics = run.baseline_metrics or {}
        status_msg = str(metrics.get("status_message") or "").strip()
        return cls._demo_activity_indicator(metrics, status_msg) or cls._pr_activity_indicator(
            metrics, status_msg
        )

    def _partition_runs(self) -> tuple[list[RunRecord], list[RunRecord]]:
        ongoing = [r for r in self.runs if not self._is_completed_run(r)]
        completed = [r for r in self.runs if self._is_completed_run(r)]
        return ongoing, completed

    # --- Delegated prompt builders & unified handoff prompt suffix ---

    def _build_fast_prompt(self, profile: RunProfile, intent: str) -> str:
        formatted_intent = format_intent_with_attachments(intent, self._attached_images)
        return build_fast_burst_prompt(
            repo_path=str(self.repo_path),
            profile=profile.value,
            intent=formatted_intent,
            demo_video_enabled=self._demo_video_enabled,
        )

    @staticmethod
    def _abort_helper_prompt(thread_ids: list[str]) -> str:
        """Build the message for a fresh T3 Code thread that stops aborted threads."""
        return build_abort_helper_prompt(thread_ids=thread_ids)

    @staticmethod
    def _append_handoff_prompt_suffix(
        prompt_text: str,
        run_id: str,
        *,
        is_fast: bool,
        reused: bool,
    ) -> str:
        """Append the unified Machina MCP reporting suffix for handoff prompts."""
        if is_fast:
            via_mcp = "" if reused else " via the `machina` MCP server"
            return (
                f"{prompt_text}\n\n"
                f'Stream live status updates via `machina_fast_status(run_id="{run_id}", message="...")`.\n'
                f"When finished, report your result back to Machina by calling "
                f'`machina_complete_fast_run(run_id="{run_id}", summary="<concise result>", '
                f'files_changed=[...], pr_url="<url>")`{via_mcp}.'
            )
        label = "existing" if reused else "pre-created"
        return (
            f"{prompt_text}\n"
            f'Reuse this {label} run_id when calling machina_submit_plan: run_id="{run_id}"\n'
            f'Also report your final model summary via `machina_log_output(run_id="{run_id}", summary="...")`.'
        )

    # --- Decomposed handoff actions ---

    def _hide_handoff(self) -> None:
        self._pending_handoff = None
        self._pending_handoff_fast = False
        self._pending_handoff_run_id = None
        self.query_one("#handoff-box", Vertical).display = False
        self._render_live_board(force=True)
        self._focus_prompt()

    async def _copy_handoff_prompt(self, prompt_text: str) -> None:
        shutil_mod = tui_attr("shutil", shutil)
        subproc_mod = tui_attr("subprocess", subprocess)
        copied = False
        with contextlib.suppress(Exception):
            self.copy_to_clipboard(prompt_text)
            copied = True
        clip_cmd: list[str] | None = None
        for tool, extra in (
            ("pbcopy", []),
            ("clip", []),
            ("wl-copy", []),
            ("xclip", ["-selection", "clipboard"]),
        ):
            found = shutil_mod.which(tool)
            if found:
                clip_cmd = [found, *extra]
                break
        if clip_cmd is not None:
            res_clip = await asyncio.to_thread(
                subproc_mod.run,
                clip_cmd,
                input=prompt_text.encode("utf-8"),
                capture_output=True,
                check=False,
            )
            if res_clip.returncode == 0:
                copied = True
        if copied:
            self._show(Text("✓ Copied ready prompt to clipboard.", style="#a6e3a1"))
        else:
            self._show(Text("Clipboard tool not available — copy the prompt above.", style="#f38ba8"))

    def _build_reused_handoff_metrics(
        self, existing_run: RunRecord | None, intent: str, *, is_fast: bool, model: str
    ) -> dict[str, Any]:
        updated = dict(existing_run.baseline_metrics or {}) if existing_run else {}
        if is_fast:
            updated["mode"] = "fast"
            updated["status_message"] = "Running follow-up burst..."
            if chosen_model := (model or self._t3_model):
                updated["model"] = chosen_model
        turns = list(updated.get("turns") or [])
        last_same = bool(turns) and turns[-1].get("role") == "user" and turns[-1].get("text") == intent
        if intent and not last_same:
            turns.append({"role": "user", "text": intent})
            updated["turns"] = turns[-30:]
        return updated

    async def _prepare_reused_handoff_run(
        self,
        reuse_run_id: str,
        intent: str,
        prompt_text: str,
        *,
        is_fast: bool,
        model: str,
    ) -> tuple[str | None, str, bool]:
        """Reopen an existing run for handoff; returns ``(run_id, updated_prompt, blocked)``."""
        existing_run = next((r for r in self.runs if r.id == reuse_run_id), None)
        if existing_run is not None and self._is_aborted_run(existing_run):
            self._show(
                Text(
                    "⏹ Aborted run cannot be resumed — use /new or + New Run for a fresh run.",
                    style="#f38ba8",
                ),
                ttl=6.0,
            )
            return None, prompt_text, True

        updated_metrics = self._build_reused_handoff_metrics(
            existing_run, intent, is_fast=is_fast, model=model
        )
        try:
            async def _reopen(s: MachinaStore) -> None:
                await s.update_run_metrics(reuse_run_id, updated_metrics)
                await s.update_run_status(
                    reuse_run_id, RunStatus.RUNNING if is_fast else RunStatus.PLANNING
                )

            await self._with_store(_reopen)
            prompt_text = self._append_handoff_prompt_suffix(
                prompt_text, reuse_run_id, is_fast=is_fast, reused=True
            )
            self.active_run_id = reuse_run_id
            self.active_tab = "overview"
            self._new_run_page = False
            await self._refresh_state()
            return reuse_run_id, prompt_text, False
        except (psycopg.Error, OSError, RuntimeError):
            return None, prompt_text, False

    async def _prepare_new_handoff_run(
        self,
        repo: str,
        profile: RunProfile,
        intent: str,
        prompt_text: str,
        *,
        is_fast: bool,
        model: str,
    ) -> tuple[str | None, str]:
        rid = f"run-{uuid.uuid4().hex[:8]}"
        first_line = intent.splitlines()[0].strip() if intent else ""
        run_title = first_line[:60] or rid
        base_commit = await asyncio.to_thread(self._resolve_git_head, Path(repo))
        initial_metrics: dict[str, Any] = (
            {
                "mode": "fast",
                "status_message": "Running fast burst...",
                "model": model or self._t3_model or "",
                "turns": [{"role": "user", "text": intent}] if intent else [],
            }
            if is_fast
            else ({"turns": [{"role": "user", "text": intent}]} if intent else {})
        )
        run_rec = RunRecord(
            id=rid,
            title=run_title,
            repo_path=str(self.repo_path),
            profile=profile,
            base_commit=base_commit,
            integration_branch="fast" if is_fast else "pending",
            status=RunStatus.RUNNING if is_fast else RunStatus.PLANNING,
            baseline_metrics=initial_metrics,
        )
        try:
            async def _create_stub(s: MachinaStore) -> RunRecord:
                return await s.create_run(run_rec)

            await self._with_store(_create_stub)
            prompt_text = self._append_handoff_prompt_suffix(
                prompt_text, rid, is_fast=is_fast, reused=False
            )
            self.active_run_id = rid
            self.active_tab = "overview"
            self._new_run_page = False
            await self._refresh_state()
            return rid, prompt_text
        except (psycopg.Error, OSError, RuntimeError):
            return None, prompt_text

    async def _attach_fast_handoff_thread(
        self, created_run_id: str, thread_id: str, model: str
    ) -> None:
        existing_r = next((r for r in self.runs if r.id == created_run_id), None)
        fast_metrics: dict[str, Any] = (
            dict(existing_r.baseline_metrics or {}) if existing_r else {}
        )
        fast_metrics["mode"] = "fast"
        fast_metrics["t3_thread_id"] = str(thread_id)
        if model or self._t3_model:
            fast_metrics["model"] = model or self._t3_model
        fast_metrics.setdefault("status_message", "Running fast burst...")

        async def _attach_thread(
            s: MachinaStore,
            rid_val: str = created_run_id,
            m_val: dict[str, Any] = fast_metrics,
        ) -> None:
            await s.update_run_metrics(rid_val, m_val)

        with contextlib.suppress(psycopg.Error, OSError, RuntimeError):
            await self._with_store(_attach_thread)
            await self._refresh_state()

    async def _dispatch_handoff_to_t3(
        self,
        repo: str,
        title: str,
        prompt_text: str,
        *,
        existing_thread_id: str | None,
        dispatch_prov: str,
        dispatch_model: str,
    ) -> tuple[str, bool, bool]:
        if self._injected_t3_launcher is not None:
            tid = await self._injected_t3_launcher(repo, title, prompt_text)
            return str(tid or ""), False, False
        dispatch_fn = tui_attr("dispatch_t3_prompt", dispatch_t3_prompt)
        shutil_mod = tui_attr("shutil", shutil)
        subproc_mod = tui_attr("subprocess", subprocess)
        think_option_id, think_value = self._thinking_dispatch_option(
            dispatch_prov, dispatch_model
        )
        result = await asyncio.to_thread(
            dispatch_fn,
            repo_path=repo,
            title=title,
            prompt_text=prompt_text,
            existing_thread_id=existing_thread_id,
            provider=dispatch_prov,
            model=dispatch_model,
            thought_option_id=think_option_id,
            thought_level=think_value,
            timeout=30,
            which_fn=shutil_mod.which,
            run_fn=subproc_mod.run,
        )
        return str(result.thread_id or ""), bool(result.reused), bool(result.fell_back)

    def _show_handoff_dispatch_result(
        self, thread_id: str, *, reused_thread: bool, fell_back_thread: bool
    ) -> None:
        ok = Text()
        ok.append("✓ ", style="#a6e3a1")
        ok.append(
            "Reused T3 Code thread" if reused_thread else "Started in T3 Code",
            style="bold #f4f4f5",
        )
        if thread_id:
            ok.append(f" ({thread_id})", style=_BRAND_PURPLE)
        if fell_back_thread:
            ok.append(" (previous thread unavailable — started fresh)", style="#71717a")
        ok.append("\n  Live progress will appear under ONGOING automatically.", style="#71717a")
        self._show(ok, ttl=4.5)

    def _read_handoff_dispatch_fields(self) -> tuple[str, str, str | None, str, str]:
        prov = self.query_one("#ho-provider", Input).value.strip()
        model = self.query_one("#ho-model", Input).value.strip()
        thread_raw = self.query_one("#ho-thread", Input).value.strip()
        existing_thread_id: str | None = (
            None if thread_raw.lower() in ("", "new", "fresh") else thread_raw
        )
        dispatch_prov = "" if (existing_thread_id and self._t3_selection_auto) else prov
        dispatch_model = "" if (existing_thread_id and self._t3_selection_auto) else model
        return prov, model, existing_thread_id, dispatch_prov, dispatch_model

    def _show_handoff_dispatch_error(self, exc: Exception) -> None:
        err = Text()
        err.append("✗ Could not launch T3 Code thread: ", style="bold #f38ba8")
        err.append(f"{exc}\n", style="#f38ba8")
        err.append(
            "  Enter Provider & Model above, or click Copy and pick your model in T3 Code.",
            style="#71717a",
        )
        self._show(err)

    async def _handle_handoff_send_t3(
        self,
        profile: RunProfile,
        intent: str,
        prompt_text: str,
        *,
        repo_override: str | None,
        title_override: str | None,
    ) -> None:
        _, model, existing_thread_id, dispatch_prov, dispatch_model = self._read_handoff_dispatch_fields()
        repo = repo_override or str(self.repo_path)
        is_fast = self._pending_handoff_fast
        title = title_override or (
            f"[fast:{profile.value}] {intent[:44]}" if is_fast else f"[{profile.value}] {intent[:48]}"
        )
        created_run_id: str | None = None
        if title_override is None and self._pending_handoff_run_id is not None:
            created_run_id, prompt_text, blocked = await self._prepare_reused_handoff_run(
                self._pending_handoff_run_id, intent, prompt_text, is_fast=is_fast, model=model
            )
            if blocked:
                return
        elif title_override is None:
            created_run_id, prompt_text = await self._prepare_new_handoff_run(
                repo, profile, intent, prompt_text, is_fast=is_fast, model=model
            )

        self._show(Text.assemble(("✦ ", f"bold {_BRAND_PURPLE}"), ("Sending to T3 Code...", "bold #c4b5fd")))
        try:
            thread_id, reused_thread, fell_back_thread = await self._dispatch_handoff_to_t3(
                repo, title, prompt_text, existing_thread_id=existing_thread_id,
                dispatch_prov=dispatch_prov, dispatch_model=dispatch_model,
            )
            if thread_id:
                self._persist_t3_thread("exec", thread_id)
            if is_fast and created_run_id and thread_id:
                await self._attach_fast_handoff_thread(created_run_id, thread_id, model)
            self._hide_handoff()
            self._show_handoff_dispatch_result(
                thread_id, reused_thread=reused_thread, fell_back_thread=fell_back_thread
            )
        except Exception as exc:  # noqa: BLE001
            self._show_handoff_dispatch_error(exc)

    async def _handle_handoff_action(
        self,
        widget_id: str,
        *,
        repo_override: str | None = None,
        title_override: str | None = None,
    ) -> None:
        if widget_id == "ho-cancel":
            self._hide_handoff()
            return
        if self._pending_handoff is None:
            return
        profile, intent, prompt_text = self._pending_handoff
        if widget_id == "ho-copy":
            await self._copy_handoff_prompt(prompt_text)
            return
        if widget_id == "ho-send-t3":
            await self._handle_handoff_send_t3(
                profile,
                intent,
                prompt_text,
                repo_override=repo_override,
                title_override=title_override,
            )

    # --- Thread interruption, abort, stop, and PR helpers ---

    def _interruptible_thread_ids(self, run: RunRecord) -> list[str]:
        metrics = run.baseline_metrics or {}
        ids: list[str] = []

        def _add(val: Any) -> None:
            clean = str(val or "").strip()
            if clean and clean not in ids:
                ids.append(clean)

        for key in ("plan_thread_id", "exec_thread_id", "t3_thread_id", "tester_thread_id"):
            _add(metrics.get(key))
        workers = metrics.get("orchestrator_workers")
        if isinstance(workers, dict):
            for worker in workers.values():
                if not isinstance(worker, dict):
                    continue
                _add(worker.get("thread_id"))
                for tid in worker.get("thread_ids") or []:
                    _add(tid)
        if not ids:
            _add(self._t3_plan_thread_id)
            _add(self._t3_exec_thread_id)
        return ids

    async def _launch_abort_helper_thread(
        self, run: RunRecord, thread_ids: list[str]
    ) -> tuple[str, str]:
        """Start a fresh T3 Code thread and ask its agent to stop the aborted threads."""
        clean_ids = [str(tid).strip() for tid in thread_ids if str(tid).strip()]
        if not clean_ids:
            return "", ""
        repo = Path(run.repo_path) if run.repo_path else self.repo_path
        title = f"Stop aborted {run.id}"
        prompt_text = self._abort_helper_prompt(clean_ids)
        try:
            if self._injected_t3_launcher is not None:
                helper_id = await self._injected_t3_launcher(repo, title, prompt_text)
            else:
                dispatch_fn = tui_attr("dispatch_t3_prompt", dispatch_t3_prompt)
                shutil_mod = tui_attr("shutil", shutil)
                subproc_mod = tui_attr("subprocess", subprocess)
                prov = (self._t3_provider or "").strip()
                model = (self._t3_model or "").strip()
                think_option_id, think_value = self._thinking_dispatch_option(prov, model)
                result = await asyncio.to_thread(
                    dispatch_fn,
                    repo_path=repo,
                    title=title,
                    prompt_text=prompt_text,
                    existing_thread_id=None,
                    provider=prov,
                    model=model,
                    thought_option_id=think_option_id,
                    thought_level=think_value,
                    timeout=20,
                    which_fn=shutil_mod.which,
                    run_fn=subproc_mod.run,
                )
                helper_id = result.thread_id
            return str(helper_id or ""), ""
        except Exception as exc:  # noqa: BLE001
            return "", str(exc)

    @staticmethod
    def _run_cmd_capture(
        cmd: list[str],
        *,
        cwd: str,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        subproc_mod = tui_attr("subprocess", subprocess)
        kwargs: dict[str, Any] = {
            "cwd": cwd,
            "stdin": subprocess.DEVNULL,
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "check": False,
        }
        if timeout is not None:
            kwargs["timeout"] = timeout
        return subproc_mod.run(cmd, **kwargs)

    def _clear_planning_indicator(self) -> None:
        self._planning_in_progress = False
        self._plan_started_at = None
        self._update_agent_thread_status()

    def _retire_aborted_threads(self, thread_ids: list[str]) -> None:
        """Detach aborted threads from reusable slots so future runs start fresh."""
        aborted_set = {tid.strip() for tid in thread_ids if tid and tid.strip()}
        if self._t3_plan_thread_id and self._t3_plan_thread_id in aborted_set:
            self._persist_t3_thread("plan", None)
        if self._t3_exec_thread_id and self._t3_exec_thread_id in aborted_set:
            self._persist_t3_thread("exec", None)
        self._clear_planning_indicator()

    @staticmethod
    def _cleanup_run_git_artifacts(repo: Path | None, run_id: str) -> None:
        if repo is None or not repo.exists():
            return
        subproc_mod = tui_attr("subprocess", subprocess)
        shutil_mod = tui_attr("shutil", shutil)
        runs_dir = repo / ".machina" / "runs" / run_id
        wt_dir = runs_dir / "worktrees"
        run_kw = {
            "cwd": str(repo),
            "stdin": subprocess.DEVNULL,
            "capture_output": True,
            "check": False,
        }
        if wt_dir.exists():
            for child in wt_dir.iterdir():
                subproc_mod.run(["git", "worktree", "remove", "--force", str(child)], **run_kw)
        subproc_mod.run(["git", "worktree", "prune"], **run_kw)
        if runs_dir.exists():
            shutil_mod.rmtree(runs_dir, ignore_errors=True)
        res = subproc_mod.run(
            ["git", "for-each-ref", "--format=%(refname:short)", f"refs/heads/machina/{run_id}/"],
            text=True,
            **run_kw,
        )
        for branch in res.stdout.splitlines():
            clean_branch = branch.strip()
            if clean_branch:
                subproc_mod.run(["git", "branch", "-D", clean_branch], **run_kw)

    def _show_abort_helper_outcome(
        self, prefix: str, failed_ids: list[str], helper_id: str, helper_error: str, *, ok_style: str
    ) -> None:
        ids_text = ", ".join(failed_ids[:3])
        if helper_id:
            self._show(
                Text(f"{prefix} — new T3 thread {helper_id} asked to stop: {ids_text}", style=ok_style),
                ttl=12.0,
            )
            return
        detail = f" (helper launch failed: {helper_error})" if helper_error else ""
        self._show(
            Text(f"{prefix} — stop T3 thread(s): {ids_text}{detail}", style="#fbbf24"),
            ttl=12.0,
        )

    async def _stop_and_clear_run(self, run: RunRecord) -> None:
        label = run.title or run.id
        repo = Path(run.repo_path) if run.repo_path else None
        interrupt_fn = tui_attr("interrupt_t3_threads", interrupt_t3_threads)
        try:
            self._cancel_orchestrator_task(run.id)
            thread_ids = self._interruptible_thread_ids(run)
            self._retire_aborted_threads(thread_ids)
            interrupt_task = (
                asyncio.to_thread(interrupt_fn, thread_ids, reason="User aborted run")
                if thread_ids
                else None
            )
            await asyncio.to_thread(self._cleanup_run_git_artifacts, repo, run.id)
            await self._with_store(lambda s: s.delete_run(run.id))
            raw_result = await interrupt_task if interrupt_task is not None else {}
            interrupt_result = raw_result if isinstance(raw_result, dict) else {}
            failed_ids = [tid for tid, ok in interrupt_result.items() if not ok]
            helper_id, helper_error = (
                await self._launch_abort_helper_thread(run, failed_ids)
                if failed_ids
                else ("", "")
            )
            self.active_run_id = None
            await self._refresh_state()
            if failed_ids:
                self._show_abort_helper_outcome(
                    f"✓ Stopped & cleared {label}",
                    failed_ids,
                    helper_id,
                    helper_error,
                    ok_style="#a6e3a1",
                )
            else:
                self._show(Text(f"✓ Stopped & cleared {label}", style="#a6e3a1"))
        except Exception as exc:  # noqa: BLE001
            self._show(Text(f"Stop & Clear failed: {exc}", style="#f38ba8"))

    async def _complete_fast_run(self, run: RunRecord) -> None:
        label = run.title or run.id
        try:
            await self._with_store(lambda s: s.update_run_status(run.id, RunStatus.COMPLETED))
            await self._refresh_state()
            self._show(Text(f"✓ Completed run: {label}", style="#a6e3a1"), ttl=4.5)
        except Exception as exc:  # noqa: BLE001
            self._show(Text(f"Mark Run Done failed: {exc}", style="#f38ba8"))

    @staticmethod
    def _build_abort_metrics(run: RunRecord) -> dict[str, Any]:
        metrics = dict(run.baseline_metrics or {})
        metrics["status_message"] = "User aborted run"
        metrics["aborted_by_user"] = True
        metrics["abort_reason"] = "User aborted run"
        metrics["demo_recording"] = False
        metrics.pop("demo_status", None)
        metrics["pr_creating"] = False
        metrics.pop("pr_status", None)
        turns = [dict(t) for t in (metrics.get("turns") or []) if isinstance(t, dict)]
        if not any(str(t.get("role") or "") == "abort" for t in turns):
            turns.append({"role": "abort", "text": "User aborted run"})
        metrics["turns"] = turns[-30:]
        return metrics

    @staticmethod
    def _extract_failed_interrupt_ids(results: list[Any], thread_ids: list[str]) -> list[str]:
        if len(results) <= 1:
            return []
        ir = results[1]
        if isinstance(ir, BaseException):
            return list(thread_ids)
        if isinstance(ir, dict):
            return [tid for tid, ok in ir.items() if not ok]
        return []

    async def _stop_turn_only(self, run: RunRecord) -> None:
        """Stop the active T3 thread immediately and permanently mark the run aborted."""
        label = run.title or run.id
        metrics = self._build_abort_metrics(run)
        interrupt_fn = tui_attr("interrupt_t3_threads", interrupt_t3_threads)

        async def _abort(s: MachinaStore) -> None:
            await s.update_run_metrics(run.id, metrics)
            await s.update_run_status(run.id, RunStatus.ABORTED)
            await s.append_event(run.id, "run_aborted_by_user", {"message": "User aborted run"})

        self._cancel_orchestrator_task(run.id)
        thread_ids = self._interruptible_thread_ids(run)
        self._retire_aborted_threads(thread_ids)
        try:
            coros: list[Any] = [self._with_store(_abort)]
            if thread_ids:
                coros.append(asyncio.to_thread(interrupt_fn, thread_ids, reason="User aborted run"))
            results = await asyncio.gather(*coros, return_exceptions=True)
            if isinstance(results[0], BaseException):
                raise results[0]
            interrupt_failed = self._extract_failed_interrupt_ids(results, thread_ids)
            helper_id, helper_error = "", ""
            if interrupt_failed:
                self._show(
                    Text(
                        f"⏹ Run aborted — launching T3 helper thread to stop: {', '.join(interrupt_failed[:3])}…",
                        style="#fbbf24",
                    ),
                    ttl=30.0,
                )
                helper_id, helper_error = await self._launch_abort_helper_thread(run, interrupt_failed)
            await self._refresh_state()
            self._sync_guided_bar()
            self._focus_prompt()
            if interrupt_failed:
                self._show_abort_helper_outcome(
                    "⏹ Run aborted", interrupt_failed, helper_id, helper_error, ok_style="#fbbf24"
                )
            else:
                self._show(
                    Text(
                        f"⏹ User aborted run: {label} — T3 thread & subagents stopped; run permanently closed.",
                        style="#f38ba8",
                    ),
                    ttl=6.0,
                )
        except Exception as exc:  # noqa: BLE001
            self._show(Text(f"Abort failed: {exc}", style="#f38ba8"))

    def _run_gh_pr_create_sync(
        self, run: RunRecord, repo: str, title: str, body: str
    ) -> subprocess.CompletedProcess[str]:
        load_cfg = tui_attr("load_config", load_config)
        branch = (run.integration_branch or "").strip()
        cmd = ["gh", "pr", "create", "--title", title, "--body", body]
        if branch and branch not in ("pending", "fast"):
            with contextlib.suppress(Exception):
                base_branch = load_cfg(Path(repo)).defaults.base_branch
                self._run_cmd_capture(["git", "push", "-u", "origin", branch], cwd=repo, timeout=45)
                cmd.extend(["--head", branch, "--base", base_branch])
        return self._run_cmd_capture(cmd, cwd=repo, timeout=30)

    async def _create_pr_for_run(self, run: RunRecord) -> None:
        """Create a GitHub Pull Request for the active run via ``gh pr create``."""
        shutil_mod = tui_attr("shutil", shutil)
        repo = run.repo_path or str(self.repo_path)
        if not shutil_mod.which("gh"):
            self._show(Text("✗ `gh` CLI not found on PATH.", style="#f38ba8"))
            return
        title = (run.title or run.id)[:72]
        summary = str((run.baseline_metrics or {}).get("summary") or "").strip()
        body = (
            f"## Machina Run `{run.id}`\n\n"
            f"- **Profile:** `{run.profile.value}`\n"
            f"- **Mode:** `{'fast' if self._is_fast_run(run) else 'full'}`\n\n"
            + (f"### Summary\n{summary}\n" if summary else "")
        )
        self._show(Text("✦ Creating Pull Request via gh…", style="bold #c4b5fd"))
        try:
            res = await asyncio.to_thread(self._run_gh_pr_create_sync, run, repo, title, body)
            if res.returncode != 0:
                detail = (res.stderr or res.stdout).strip() or f"exit {res.returncode}"
                self._show(Text(f"✗ Create PR failed: {detail}", style="#f38ba8"))
                return
            pr_url = next(
                (ln.strip() for ln in reversed(res.stdout.splitlines()) if ln.strip().startswith("http")),
                res.stdout.strip(),
            )

            async def _save_pr(s: MachinaStore) -> None:
                await s.set_run_pr_url(run.id, pr_url)
                await s.append_event(run.id, "pr_created", {"pr_url": pr_url})

            await self._with_store(_save_pr)
            await self._refresh_state()
            self._show(Text(f"✓ Created PR: {pr_url}", style="#a6e3a1"), ttl=6.0)
        except Exception as exc:  # noqa: BLE001
            self._show(Text(f"✗ Create PR failed: {exc}", style="#f38ba8"))

    async def _merge_pr_for_run(self, run: RunRecord) -> None:
        """Squash-merge the active run's GitHub Pull Request via ``gh pr merge``."""
        if not run.pr_url:
            self._show(Text("No PR linked to this run yet.", style="#f38ba8"))
            return
        shutil_mod = tui_attr("shutil", shutil)
        repo = run.repo_path or str(self.repo_path)
        if not shutil_mod.which("gh"):
            self._show(Text("✗ `gh` CLI not found on PATH.", style="#f38ba8"))
            return
        self._show(Text(f"✦ Merging PR {run.pr_url}…", style="bold #c4b5fd"))
        try:
            res = await asyncio.to_thread(
                self._run_cmd_capture,
                ["gh", "pr", "merge", run.pr_url or "", "--squash", "--delete-branch"],
                cwd=repo,
                timeout=45,
            )
            if res.returncode != 0:
                detail = (res.stderr or res.stdout).strip() or f"exit {res.returncode}"
                self._show(Text(f"✗ Merge PR failed: {detail}", style="#f38ba8"))
                return
            self._pr_details_cache.pop(run.pr_url or "", None)
            metrics = dict(run.baseline_metrics or {})
            metrics["pr_merged"] = True
            metrics["status_message"] = "PR merged"

            async def _mark_merged(s: MachinaStore) -> None:
                await s.update_run_metrics(run.id, metrics)
                await s.update_run_status(run.id, RunStatus.COMPLETED)
                await s.append_event(run.id, "pr_merged", {"pr_url": run.pr_url})

            await self._with_store(_mark_merged)
            await self._refresh_state()
            self._show(Text(f"✓ Merged PR: {run.pr_url}", style="#a6e3a1"), ttl=6.0)
        except Exception as exc:  # noqa: BLE001
            self._show(Text(f"✗ Merge PR failed: {exc}", style="#f38ba8"))

    # --- Fast & Guided run launchers + LangGraph sprint orchestration ---

    async def _reopen_existing_fast_run(
        self, rid: str, profile: RunProfile, intent: str
    ) -> bool:
        existing_fast = next((r for r in self.runs if r.id == rid), None)
        m = dict((existing_fast.baseline_metrics or {}) if existing_fast else {})
        next_iter = (existing_fast.iteration if existing_fast else 1) + 1
        m["iteration"] = next_iter
        m["round_started_at"] = datetime.now(UTC).isoformat()
        m["mode"] = "fast"
        m["orchestrator_mode"] = "t3_langgraph_fast"
        reset_round_metrics(m)
        turns = list(m.get("turns") or [])
        turns.append({"role": "divider", "text": f"Round {next_iter}"})
        if intent:
            turns.append({"role": "user", "text": intent})
        m["turns"] = turns[-120:]
        self._display_pct.pop(rid, None)

        async def _reopen_fast(
            s: MachinaStore, rid_val: str = rid, m_val: dict[str, Any] = m
        ) -> None:
            await s.update_run_metrics(rid_val, m_val)
            await s.update_run_status(rid_val, RunStatus.RUNNING)
            await s.append_event(
                rid_val, "fast_burst_continued", {"iteration": next_iter, "profile": profile.value}
            )

        with contextlib.suppress(psycopg.Error, OSError, RuntimeError):
            await self._with_store(_reopen_fast)
            await self._refresh_state(force=True)
        return True

    async def _create_or_reopen_fast_run(
        self,
        rid: str,
        run_title: str,
        profile: RunProfile,
        intent: str,
        *,
        continue_run_id: str | None,
    ) -> bool:
        if continue_run_id is not None:
            return await self._reopen_existing_fast_run(rid, profile, intent)
        fast_rec = RunRecord(
            id=rid,
            title=run_title,
            repo_path=str(self.repo_path),
            profile=profile,
            base_commit="HEAD",
            integration_branch="fast",
            status=RunStatus.RUNNING,
            baseline_metrics={
                "mode": "fast",
                "orchestrator_mode": "t3_langgraph_fast",
                "turns": [{"role": "user", "text": intent}] if intent else [],
            },
        )
        try:
            async def _create_fast(s: MachinaStore) -> RunRecord:
                created = await s.create_run(fast_rec)
                await s.append_event(rid, "fast_burst_created", {"profile": profile.value})
                return created

            created_fast = await self._with_store(_create_fast)
            self._refresh_gen += 1
            self.runs = [created_fast, *(r for r in self.runs if r.id != rid)]
            return True
        except Exception as exc:  # noqa: BLE001
            self._show(Text(f"Could not create Fast Mode run: {exc}", style="#f38ba8"), ttl=6.0)
            return False

    async def _auto_send_fast_run(
        self,
        profile: RunProfile,
        intent: str,
        prompt_text: str,
        *,
        continue_run_id: str | None,
        thread_id_override: str | None,
    ) -> None:
        self._pending_handoff = None
        self._pending_handoff_fast = False
        self._pending_handoff_run_id = None
        self._set_guided_profile(None)
        rid = continue_run_id or f"run-{uuid.uuid4().hex[:8]}"
        first_line = intent.splitlines()[0].strip() if intent else ""
        run_title = first_line[:60] or rid
        resolved_prompt = f"Run ID: `{rid}`\n\n" + prompt_text.replace("<this run_id>", rid)
        if not await self._create_or_reopen_fast_run(
            rid, run_title, profile, intent, continue_run_id=continue_run_id
        ):
            return
        self._select_active_overview_run(rid)
        reuse_tid = (
            (thread_id_override or self._t3_exec_thread_id or None)
            if continue_run_id
            else (thread_id_override or None)
        )
        self._launch_langgraph_fast(
            rid,
            repo_path=str(self.repo_path),
            profile=profile.value,
            intent=intent,
            title=run_title,
            prompt_text=resolved_prompt,
            existing_thread_id=reuse_tid,
        )

    async def _start_fast_run(
        self,
        profile: RunProfile,
        intent: str,
        *,
        continue_run_id: str | None = None,
        auto_send: bool = False,
        thread_id_override: str | None = None,
    ) -> None:
        if not self._guard_docker_ready_for_run():
            return
        prompt_text = self._build_fast_prompt(profile, intent)
        self._pending_handoff = (profile, intent, prompt_text)
        self._pending_handoff_fast = True
        self._pending_handoff_run_id = continue_run_id
        self._attached_images.clear()
        await self._refresh_attachments_bar()
        self.query_one("#ho-thread", Input).value = thread_id_override or self._t3_exec_thread_id
        if auto_send:
            await self._auto_send_fast_run(
                profile, intent, prompt_text,
                continue_run_id=continue_run_id, thread_id_override=thread_id_override,
            )
            return

        title_prefix = (
            f"⚡ Continue {continue_run_id}" if continue_run_id else f"⚡ Fast {profile.value}"
        )
        self.query_one("#handoff-title", Static).update(
            f"{title_prefix} · {self.repo_path.name} (Exec + Tester — skips planning)"
        )
        self.query_one("#handoff-prompt", Static).update(Text(prompt_text))
        self.query_one("#handoff-box", Vertical).display = True
        self._update_agent_thread_status()
        self._render_live_board(force=True)
        self._show(
            Text(
                f"⚡ Fast {profile.value} burst ready — skipping planning, DoR & DoD.",
                style="#fbbf24",
            ),
            ttl=4.5,
        )

    def _select_active_overview_run(self, rid: str) -> None:
        self._new_run_page = False
        self._show("")
        self.active_run_id = rid
        self.active_stories = []
        self.active_tasks = []
        self.active_gates = []
        self.active_events = []
        self._last_detail_key = None
        self.active_tab = "overview"
        for name in self._TAB_ORDER:
            self.query_one(f"#tab-{name}", Static).set_class(name == "overview", "-active")
        self._sync_guided_bar()
        self._update_sidebar(force=True)
        self._render_live_board(force=True)

    def _cancel_orchestrator_task(self, run_id: str) -> None:
        task = self._orchestrator_tasks.pop(run_id, None)
        if task is not None and not task.done():
            task.cancel()

    def _resolve_tui_t3_options(self) -> tuple[str, str, str, str | None]:
        try:
            prov = self.query_one("#ho-provider", Input).value.strip() or self._t3_provider.strip()
            model = self.query_one("#ho-model", Input).value.strip() or self._t3_model.strip()
        except Exception:  # noqa: BLE001
            prov = self._t3_provider.strip()
            model = self._t3_model.strip()
        think_option_id, think_value = self._thinking_dispatch_option(prov, model)
        return prov, model, think_option_id, think_value

    def _schedule_orchestrator_refresh(self) -> None:
        if not self.is_mounted:
            return
        with contextlib.suppress(Exception):
            asyncio.get_running_loop().create_task(self._refresh_state(force=True))

    def _resolve_t3_runtime(self) -> T3ThreadRuntime | Any:
        rt_cls = tui_attr("T3ThreadRuntime", T3ThreadRuntime)
        if self._injected_t3_runtime is not None:
            return self._injected_t3_runtime
        if self._injected_t3_launcher is not None:
            launcher = self._injected_t3_launcher

            async def _dispatch_via_launcher(
                *, repo_path: Any, title: str, prompt_text: str, **_: Any
            ) -> str:
                tid = await launcher(str(repo_path), title, prompt_text)
                return str(tid or "")

            async def _snap_done(thread_id: str) -> T3ThreadSnapshot:
                return T3ThreadSnapshot(thread_id=thread_id, status="completed")

            return rt_cls(dispatch_fn=_dispatch_via_launcher, snapshot_fn=_snap_done)
        return rt_cls()

    def _launch_langgraph_fast(
        self,
        run_id: str,
        *,
        repo_path: str | Path | None = None,
        profile: str | None = None,
        intent: str = "",
        title: str = "",
        prompt_text: str = "",
        existing_thread_id: str | None = None,
    ) -> asyncio.Task[Any]:
        """Run Fast Mode via Beyonder Supreme Orchestrator."""
        _ = prompt_text, existing_thread_id
        self._cancel_orchestrator_task(run_id)
        return self._launch_langgraph_sprint(
            run_id,
            repo_path=repo_path,
            profile=profile,
            intent=intent,
            title=title,
            fast_mode=True,
            auto_approve=True,
        )

    def _handle_orchestrator_event(
        self, event_type: str, payload: dict[str, Any], _task_id: str | None
    ) -> None:
        role_by_event = {
            "orchestrator_plan_dispatched": "plan",
            "orchestrator_tester_dispatched": "tester",
            "orchestrator_worker_dispatched": "exec",
            "orchestrator_code_review_dispatched": "review",
            "orchestrator_slop_reviewer_dispatched": "review",
        }
        if (role := role_by_event.get(event_type)) is not None and (
            tid := str(payload.get("thread_id") or "")
        ):
            self._persist_t3_thread(role, tid)
        self._schedule_orchestrator_refresh()

    def _show_sprint_result_banner(self, res: dict[str, Any], title_or_id: str) -> None:
        status = str(res.get("status") or "")
        if res.get("interrupted"):
            payloads = res.get("interrupt_payloads") or []
            kind = payloads[0].get("type") if payloads and isinstance(payloads[0], dict) else ""
            if kind == "await_plan_approval":
                self._show(Text("✓ Plan ready — click Confirm or Reject.", style="#a6e3a1"), ttl=6.0)
            elif kind == "task_escalation":
                esc = ", ".join(res.get("escalated_tasks") or []) or "task"
                self._show(
                    Text(f"⚠ Escalated ({esc}) — click Grant +2 Retries or Abort.", style="#fbbf24"),
                    ttl=8.0,
                )
        elif status == "completed":
            self._show(Text(f"✓ Sprint completed: {title_or_id}", style="#a6e3a1"), ttl=6.0)
        elif status == "failed":
            err = str(res.get("error") or "orchestration failed")
            self._show(Text(f"✗ Sprint failed: {err}", style="#f38ba8"), ttl=8.0)

    async def _record_sprint_internal_error(self, run_id: str, exc: Exception) -> None:
        engine_cls = tui_attr("MachinaEngine", MachinaEngine)
        user_msg = "✗ Sprint stopped due to an internal error (see Events tab for details)."
        exc_detail = str(exc)[:800]
        with contextlib.suppress(Exception):
            async def _mark_err(s: MachinaStore) -> None:
                await s.update_run_status(run_id, RunStatus.FAILED)
                await s.append_event(run_id, "orchestrator_error", {"error": exc_detail})
                await engine_cls(s).record_run_output(
                    run_id, user_msg, role="status", agent="executor"
                )

            await self._with_store(_mark_err, retry=False)
            await self._refresh_state(force=True)
        self._show(Text(user_msg, style="#f38ba8"), ttl=8.0)

    def _launch_sprint_for_run(
        self,
        active: RunRecord,
        *,
        intent: str = "",
        fast_mode: bool = False,
        auto_approve: bool = False,
        resume_value: Any | None = None,
    ) -> asyncio.Task[Any]:
        return self._launch_langgraph_sprint(
            active.id,
            repo_path=active.repo_path or str(self.repo_path),
            profile=active.profile.value,
            intent=intent,
            title=active.title,
            fast_mode=fast_mode,
            auto_approve=auto_approve,
            resume_value=resume_value,
        )

    async def _execute_sprint_store_call(
        self,
        store: MachinaStore,
        *,
        run_id: str,
        repo: str,
        profile: str | None,
        intent: str,
        title: str,
        prov: str,
        model: str,
        think_option_id: str,
        think_value: str | None,
        fast_mode: bool,
        auto_approve: bool,
        resume_value: Any | None,
        runtime: Any,
    ) -> dict[str, Any]:
        engine_obj = tui_attr("MachinaEngine", MachinaEngine)(store)
        if resume_value is not None:
            resume_sprint_fn = tui_attr("resume_t3_sprint", resume_t3_sprint)
            return await resume_sprint_fn(
                engine_obj,
                run_id,
                resume_value,
                runtime=runtime,
                event_callback=self._handle_orchestrator_event,
            )
        run_sprint_fn = tui_attr("run_t3_sprint", run_t3_sprint)
        return await run_sprint_fn(
            engine_obj,
            run_id,
            runtime=runtime,
            repo_path=repo,
            profile=profile,
            intent=intent,
            title=title,
            provider=prov,
            model=model,
            thought_option_id=think_option_id,
            thought_level=think_value,
            fast_mode=fast_mode,
            auto_approve=auto_approve,
            human_escalation=True,
            event_callback=self._handle_orchestrator_event,
        )

    async def _run_langgraph_sprint_task(
        self,
        run_id: str,
        *,
        repo: str,
        profile: str | None,
        intent: str,
        title: str,
        fast_mode: bool,
        auto_approve: bool,
        resume_value: Any | None,
    ) -> dict[str, Any]:
        prov, model, think_option_id, think_value = self._resolve_tui_t3_options()
        if resume_value is None and not auto_approve:
            self._planning_in_progress = True
            self._plan_started_at = time.monotonic()
            self._update_agent_thread_status()
            self._show(
                Text("✦ LangGraph orchestrator started — planning…", style="bold #c4b5fd"), ttl=4.5
            )
        try:
            rt = self._resolve_t3_runtime()
            res = await self._with_store(
                lambda s: self._execute_sprint_store_call(
                    s,
                    run_id=run_id, repo=repo, profile=profile, intent=intent, title=title,
                    prov=prov, model=model, think_option_id=think_option_id,
                    think_value=think_value, fast_mode=fast_mode, auto_approve=auto_approve,
                    resume_value=resume_value, runtime=rt,
                ),
                retry=False,
            )
            self._clear_planning_indicator()
            with contextlib.suppress(Exception):
                await self._refresh_state(force=True)
            self._show_sprint_result_banner(res, title or run_id)
            return res
        except asyncio.CancelledError:
            self._clear_planning_indicator()
            raise
        except Exception as exc:  # noqa: BLE001
            self._clear_planning_indicator()
            await self._record_sprint_internal_error(run_id, exc)
            return {"run_id": run_id, "status": "failed", "error": str(exc)}
        finally:
            if self._orchestrator_tasks.get(run_id) is asyncio.current_task():
                self._orchestrator_tasks.pop(run_id, None)

    def _launch_langgraph_sprint(
        self,
        run_id: str,
        *,
        repo_path: str | Path | None = None,
        profile: str | None = None,
        intent: str = "",
        title: str = "",
        fast_mode: bool = False,
        auto_approve: bool = False,
        resume_value: Any | None = None,
    ) -> asyncio.Task[Any]:
        """Run or resume the deterministic LangGraph sprint orchestrator in the background."""
        existing = self._orchestrator_tasks.get(run_id)
        if existing is not None and not existing.done():
            if resume_value is None:
                return existing
            existing.cancel()
        repo = str(Path(repo_path or self.repo_path).resolve())
        task = asyncio.create_task(
            self._run_langgraph_sprint_task(
                run_id, repo=repo, profile=profile, intent=intent, title=title,
                fast_mode=fast_mode, auto_approve=auto_approve, resume_value=resume_value,
            )
        )
        self._orchestrator_tasks[run_id] = task
        return task

    async def _has_sprint_interrupt(self, run_id: str) -> bool:
        from machina.graphs.sprint_graph import build_sprint_graph

        engine_cls = tui_attr("MachinaEngine", MachinaEngine)

        async def _check(s: MachinaStore) -> bool:
            run = await s.get_run(run_id)
            iteration = max(
                1, int(((run.baseline_metrics or {}).get("iteration") or 1) if run else 1)
            )
            eng = engine_cls(s)
            graph = build_sprint_graph(s, eng.checkpointer)
            snap = await graph.aget_state(
                {"configurable": {"thread_id": sprint_thread_id(run_id, iteration)}}
            )
            return bool(getattr(snap, "next", None))

        try:
            return bool(await self._with_store(_check))
        except Exception:  # noqa: BLE001
            return False

    async def _confirm_plan_via_langgraph(self, active: RunRecord) -> None:
        """Confirm the plan and run the deterministic LangGraph sprint."""
        self._pending_plan_revision_run_id = None
        run_label = active.title or active.id
        engine_cls = tui_attr("MachinaEngine", MachinaEngine)
        with contextlib.suppress(Exception):
            await self._with_store(
                lambda s: engine_cls(s)._mutate_metrics(
                    active.id, lambda m: m.__setitem__("user_approved", True)
                )
            )

        has_interrupt = await self._has_sprint_interrupt(active.id)
        self._show(
            Text(
                f"✓ Confirmed {run_label} — starting LangGraph sprint (Tester ∥ Exec)…",
                style="#a6e3a1",
            ),
            ttl=4.5,
        )
        if has_interrupt:
            self._launch_sprint_for_run(active, resume_value={"approved": True})
            return

        existing = self._orchestrator_tasks.get(active.id)
        if existing is not None and not existing.done():
            async def _resume_if_interrupted() -> None:
                for _ in range(20):
                    await asyncio.sleep(0.5)
                    if not self.is_mounted:
                        return
                    if await self._has_sprint_interrupt(active.id):
                        self._launch_sprint_for_run(active, resume_value={"approved": True})
                        return
                    task_now = self._orchestrator_tasks.get(active.id)
                    if task_now is None or task_now.done():
                        return

            self.run_worker(_resume_if_interrupted(), exclusive=False)
            return

        self._launch_sprint_for_run(active, auto_approve=True)

    def _append_local_run_turns(
        self, active: RunRecord, divider_label: str, user_text: str
    ) -> dict[str, Any]:
        metrics = dict(active.baseline_metrics or {})
        raw_turns = metrics.get("turns")
        turns = [t for t in raw_turns if isinstance(t, dict)] if isinstance(raw_turns, list) else []
        turns.append({"role": "divider", "text": divider_label})
        turns.append({"role": "user", "text": user_text})
        metrics["turns"] = turns[-120:]
        return metrics

    def _apply_local_run_metrics_update(self, run_id: str, metrics: dict[str, Any]) -> None:
        self.runs = [
            r.model_copy(update={"baseline_metrics": metrics}) if r.id == run_id else r
            for r in self.runs
        ]
        self._last_detail_key = None
        if self.is_mounted:
            self._render_live_board(force=True)
            self._update_sidebar(force=True)

    async def _steer_active_plan(self, active: RunRecord, feedback: str) -> None:
        """Send a live steering update to the active Planner thread without bumping rounds."""
        from machina.workers.t3_prompts import build_plan_steer_prompt

        formatted = format_intent_with_attachments(feedback, self._attached_images)
        self._attached_images.clear()
        await self._refresh_attachments_bar()
        metrics = self._append_local_run_turns(active, "Plan Steer", formatted)
        plan_tid = str(metrics.get("plan_thread_id") or self._t3_plan_thread_id or "").strip()

        async def _save_steer(
            s: MachinaStore,
            rid_val: str = active.id,
            m_val: dict[str, Any] = metrics,
            tid_val: str = plan_tid,
            fb_val: str = formatted,
        ) -> None:
            await s.update_run_metrics(rid_val, m_val)
            await s.append_event(
                rid_val, "orchestrator_plan_steered", {"thread_id": tid_val, "feedback": fb_val[:500]}
            )

        with contextlib.suppress(psycopg.Error, OSError, RuntimeError):
            await self._with_store(_save_steer)
        self._apply_local_run_metrics_update(active.id, metrics)
        if not plan_tid:
            self._show(
                Text("↳ Steering note recorded — Planner thread is still starting…", style="#fbbf24"),
                ttl=4.5,
            )
            return

        rt_cls = tui_attr("T3ThreadRuntime", T3ThreadRuntime)
        rt = self._injected_t3_runtime or rt_cls()
        steer_prompt = build_plan_steer_prompt(run_id=active.id, feedback=formatted)
        try:
            await rt.dispatch(
                repo_path=Path(active.repo_path or str(self.repo_path)).resolve(),
                title=f"[plan:{active.profile.value}] {(active.title or active.id)[:38]}",
                prompt_text=steer_prompt,
                existing_thread_id=plan_tid,
                provider=self._t3_provider or "",
                model=self._t3_model or "",
                thought_option_id=self._t3_thought_option_id or "thought_level",
                thought_level=self._t3_thought_level or None,
            )
            self._show(
                Text(
                    f"↳ Sent live steering update to Planner ({active.title or active.id})…",
                    style="#c4b5fd",
                ),
                ttl=4.5,
            )
        except Exception as exc:  # noqa: BLE001
            self._show(Text(f"✗ Live steer failed: {exc}", style="#f38ba8"), ttl=6.0)

    async def _submit_plan_revision(self, active: RunRecord, feedback: str) -> None:
        """Send proposed plan changes back to the Planner via LangGraph."""
        self._pending_plan_revision_run_id = None
        with contextlib.suppress(Exception):
            self.query_one("#prompt-input", _PromptInput).placeholder = (
                "Describe what you want to build, fix, or optimize…"
            )
        formatted = format_intent_with_attachments(feedback, self._attached_images)
        self._attached_images.clear()
        await self._refresh_attachments_bar()
        self._show(
            Text(
                f"↻ Sending requested changes back to Planner for {active.title or active.id}…",
                style="#c4b5fd",
            ),
            ttl=4.5,
        )
        if await self._has_sprint_interrupt(active.id):
            metrics = self._append_local_run_turns(active, "Plan Revision", formatted)
            with contextlib.suppress(psycopg.Error, OSError, RuntimeError):
                await self._with_store(lambda s: s.update_run_metrics(active.id, metrics))
            self._apply_local_run_metrics_update(active.id, metrics)
            self._launch_sprint_for_run(
                active, resume_value={"action": "revise", "feedback": formatted}
            )
        else:
            await self._continue_active_run(active, formatted)

    async def _reject_plan_via_langgraph(self, active: RunRecord) -> None:
        """Require user feedback on Reject and route proposed changes back to the Planner."""
        try:
            prompt = self.query_one("#prompt-input", _PromptInput)
            raw_val = prompt.value
            expanded = prompt.expand_pasted(raw_val) if isinstance(prompt, _PromptInput) else raw_val
            feedback = expanded.strip()
        except Exception:  # noqa: BLE001
            prompt = None
            feedback = ""

        if not feedback:
            self._pending_plan_revision_run_id = active.id
            if prompt is not None:
                prompt.placeholder = "Describe what to change in the plan, then hit Send…"
            self._focus_prompt()
            self._show(
                Text(
                    "✎ Plan rejected — type the changes you want in the input box and hit Send.",
                    style="#fbbf24",
                ),
                ttl=8.0,
            )
            return

        if prompt is not None:
            if isinstance(prompt, _PromptInput):
                prompt.clear_pasted()
            prompt.value = ""
            self._sync_prompt_preview()
        await self._submit_plan_revision(active, feedback)

    async def _resume_escalation_retry(
        self, active: RunRecord, task_id: str, engine_cls: Any, *, has_interrupt: bool
    ) -> None:
        if has_interrupt:
            self._show(
                Text(f"↻ Granting retries for {task_id} — resuming LangGraph sprint…", style="#a6e3a1"),
                ttl=4.5,
            )
            self._launch_sprint_for_run(active, resume_value={"action": "retry", "extra_retries": 2})
            return
        await self._with_store(
            lambda s: engine_cls(s).resume_escalated_task(
                active.id, task_id, action="grant_retries", extra_retries=2
            )
        )
        self._launch_sprint_for_run(active, auto_approve=True)

    async def _resume_escalation_via_langgraph(
        self, active: RunRecord, task_id: str, *, action: str
    ) -> None:
        """Resolve an escalated task through the deterministic LangGraph sprint."""
        clean_action = action.strip().lower()
        engine_cls = tui_attr("MachinaEngine", MachinaEngine)
        try:
            has_interrupt = await self._has_sprint_interrupt(active.id)
            if clean_action in ("grant_retries", "retry"):
                await self._resume_escalation_retry(active, task_id, engine_cls, has_interrupt=has_interrupt)
                return
            if clean_action == "abort":
                self._cancel_orchestrator_task(active.id)
                if has_interrupt:
                    await self._launch_sprint_for_run(active, resume_value={"action": "abort"})
                else:
                    await self._with_store(
                        lambda s: engine_cls(s).resume_escalated_task(active.id, task_id, action="abort")
                    )
                await self._refresh_state(force=True)
                self._show(Text(f"✗ Aborted escalated task {task_id}", style="#f38ba8"))
                return
            if clean_action == "manual_fix":
                res = await self._with_store(
                    lambda s: engine_cls(s).resume_escalated_task(active.id, task_id, action="manual_fix")
                )
                await self._refresh_state(force=True)
                self._show(Text(f"✓ Resumed {task_id} · {res['status']}", style="#a6e3a1"))
                if res.get("dod_passed"):
                    self._launch_sprint_for_run(active, auto_approve=True)
                return
            self._show(Text(f"Unknown resume action: {action}", style="#f38ba8"))
        except Exception as exc:  # noqa: BLE001
            self._show(Text(f"Resume failed: {exc}", style="#f38ba8"))

    def _reset_run_view_caches(self, active: RunRecord) -> None:
        self._display_pct.pop(active.id, None)
        self._action_context = ("", None)
        self.active_tab = "overview"
        for name in self._TAB_ORDER:
            with contextlib.suppress(Exception):
                self.query_one(f"#tab-{name}", Static).set_class(name == "overview", "-active")
        for dk in [k for k in self._diff_cache if k[0] == active.id]:
            self._diff_cache.pop(dk, None)
        if active.pr_url:
            self._pr_details_cache.pop(active.pr_url, None)

    async def _continue_active_run(self, active: RunRecord, follow_up: str) -> None:
        """Continue iterating inside the active run (fast burst or Plan-thread revision)."""
        if self._is_aborted_run(active):
            self._show(
                Text(
                    "⏹ Aborted run cannot be resumed — use /new or + New Run for a fresh run.",
                    style="#f38ba8",
                ),
                ttl=6.0,
            )
            return
        if self._is_fast_run(active):
            saved_tid = str((active.baseline_metrics or {}).get("t3_thread_id") or "").strip()
            await self._start_fast_run(
                active.profile, follow_up, continue_run_id=active.id,
                auto_send=True, thread_id_override=saved_tid or None,
            )
            return

        next_iteration = active.iteration + 1
        formatted_follow_up = format_intent_with_attachments(follow_up, self._attached_images)
        metrics = dict(active.baseline_metrics or {})
        metrics["iteration"] = next_iteration
        metrics["round_started_at"] = datetime.now(UTC).isoformat()
        reset_round_metrics(metrics)
        turns = list(metrics.get("turns") or [])
        turns.extend([{"role": "divider", "text": f"Round {next_iteration}"}, {"role": "user", "text": formatted_follow_up}])
        metrics["turns"] = turns[-120:]

        self._reset_run_view_caches(active)
        self._cancel_orchestrator_task(active.id)

        async def _reopen_for_plan(s: MachinaStore) -> None:
            await s.update_run_metrics(active.id, metrics)
            await s.update_run_status(active.id, RunStatus.PLANNING)

        with contextlib.suppress(psycopg.Error, OSError, RuntimeError):
            await self._with_store(_reopen_for_plan)
            await self._refresh_state(force=True)

        self._attached_images.clear()
        await self._refresh_attachments_bar()
        self._launch_sprint_for_run(active, intent=formatted_follow_up, auto_approve=False)

    @classmethod
    def _resolve_git_head(cls, repo_path: Path) -> str:
        """Resolve the current git HEAD SHA or fall back to ``'pending'``."""
        subproc_mod = tui_attr("subprocess", subprocess)
        try:
            res = cls._run_cmd_capture(["git", "rev-parse", "HEAD"], cwd=str(repo_path), timeout=5)
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout.strip()
        except (OSError, subproc_mod.SubprocessError):
            pass
        return "pending"

    def _activate_new_run_state(self, created: RunRecord) -> None:
        """Select a newly created run and reset active tabs/lists/board."""
        self._refresh_gen += 1
        self.runs = [created, *(r for r in self.runs if r.id != created.id)]
        self._select_active_overview_run(created.id)

    def _build_guided_run_record(
        self,
        *,
        rid: str,
        profile: RunProfile,
        intent: str,
        base_commit: str,
        formatted_intent: str,
    ) -> RunRecord:
        first_line = intent.splitlines()[0].strip() if intent else ""
        return RunRecord(
            id=rid,
            title=first_line[:60] or rid,
            repo_path=str(self.repo_path),
            profile=profile,
            base_commit=base_commit,
            integration_branch="pending",
            status=RunStatus.PLANNING,
            baseline_metrics=(
                {"turns": [{"role": "user", "text": formatted_intent}]}
                if formatted_intent
                else {}
            ),
        )

    async def _start_guided_run(
        self,
        profile: RunProfile,
        intent: str,
        *,
        continue_run_id: str | None = None,
    ) -> None:
        if self._fast_mode and continue_run_id is None:
            await self._start_fast_run(profile, intent, auto_send=True)
            return
        if continue_run_id is None and (
            self._injected_planner is not None or os.environ.get("MACHINA_LLM_BASE_URL")
        ):
            await self._start_llm_run(profile, intent)
            return
        if self._injected_store is None and not self.pg_online:
            self._warn_postgres_starting(intent)
            return
        if not self._guard_docker_ready_for_run():
            return

        self._show("")
        self._set_guided_profile(None)
        rid = continue_run_id or f"run-{uuid.uuid4().hex[:8]}"
        base_commit = await asyncio.to_thread(self._resolve_git_head, self.repo_path)
        formatted_intent = format_intent_with_attachments(intent, self._attached_images)
        run_rec = self._build_guided_run_record(
            rid=rid,
            profile=profile,
            intent=intent,
            base_commit=base_commit,
            formatted_intent=formatted_intent,
        )
        try:
            created = await self._with_store(lambda s: s.create_run(run_rec))
            self._activate_new_run_state(created)
            await self._refresh_state(force=True)
        except (psycopg.Error, OSError, RuntimeError) as exc:
            self._show(Text(f"✗ Could not create run: {exc}", style="#f38ba8"))
            return

        self._attached_images.clear()
        await self._refresh_attachments_bar()
        self._launch_sprint_for_run(created, intent=formatted_intent, auto_approve=False)

    async def _start_llm_run(self, profile: RunProfile, intent: str) -> None:
        if self._planning_in_progress:
            return
        self._planning_in_progress = True
        self._plan_started_at = time.monotonic()
        self._update_agent_thread_status()
        self._set_guided_profile(None)
        self.query_one("#guided-bar", Horizontal).display = False

        formatted_intent = format_intent_with_attachments(intent, self._attached_images)
        self._attached_images.clear()
        await self._refresh_attachments_bar()

        status = Text()
        status.append("✦ ", style=f"bold {_BRAND_PURPLE}")
        status.append(f"Planning {profile.value}: ", style="bold #c4b5fd")
        status.append(f"{intent}\n", style="#e4e4e7")
        status.append("  Generating stories, ACs, task DAG & holdouts...", style="#71717a")
        self._show(status)

        planner_cls = tui_attr("LLMPlanner", LLMPlanner)
        engine_cls = tui_attr("MachinaEngine", MachinaEngine)
        try:
            model = os.environ.get("MACHINA_LLM_MODEL", "local-model")
            planner = self._injected_planner or planner_cls(model=model)
            bundle = await planner.generate_plan(
                repo_path=self.repo_path, profile=profile, intent=formatted_intent
            )
            res = await self._with_store(
                lambda s: engine_cls(s).submit_plan(
                    repo_path=self.repo_path, profile=profile, intent=formatted_intent,
                    stories=bundle.stories, contract=bundle.contract,
                    tasks=bundle.tasks, holdouts=bundle.holdouts,
                )
            )
            new_run_id = str(res["run_id"])
            self._new_run_page = False
            self.active_run_id = new_run_id
            self.active_tab = "overview"
            await self._refresh_state()
            done_txt = Text()
            done_txt.append("✓ ", style="#a6e3a1")
            done_txt.append(f"Started {new_run_id} ", style="bold #f4f4f5")
            done_txt.append(f"({res.get('status', 'awaiting_approval')})", style=_BRAND_PURPLE)
            self._show(done_txt)
        except Exception as exc:  # noqa: BLE001
            err = Text()
            err.append("✗ Could not start run: ", style="bold #f38ba8")
            err.append(f"{exc}\n", style="#f38ba8")
            err.append(
                "  Set MACHINA_LLM_BASE_URL and MACHINA_LLM_MODEL (or use T3 Code MCP).",
                style="#71717a",
            )
            self._show(err)
        finally:
            self._clear_planning_indicator()
            self._sync_guided_bar()
