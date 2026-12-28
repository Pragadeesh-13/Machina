"""Diff, Stories/ACs, DoR/DoD Gates, Events, Report, and Pull Request tab renderers."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any, ClassVar

from rich import box
from rich.console import Group, RenderableType
from rich.markdown import Markdown
from rich.padding import Padding
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

from machina.models import (
    CheckResult,
    GateRunRecord,
    GateType,
    RunProfile,
    RunRecord,
    RunStatus,
    Story,
    TaskStatus,
)
from machina.tui.theme import _BRAND_PURPLE, _strip_ansi, tui_attr


def _make_themed_table(
    *,
    show_lines: bool = True,
    pad_edge: bool = True,
    expand: bool = True,
) -> Table:
    return Table(
        box=box.ROUNDED,
        border_style="#8b5cf6",
        header_style="bold #c4b5fd",
        show_lines=show_lines,
        pad_edge=pad_edge,
        padding=(0, 1),
        expand=expand,
    )


def _run_cmd_capture(
    cmd: list[str],
    *,
    cwd: str | None = None,
    timeout: float = 15,
) -> subprocess.CompletedProcess[str]:
    subproc_mod = tui_attr("subprocess", subprocess)
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "check": False,
    }
    if cwd is not None:
        kwargs["cwd"] = cwd
    return subproc_mod.run(cmd, **kwargs)


def _fetch_github_pr_details(pr_url: str) -> tuple[dict[str, Any] | None, str]:
    """Fetch live Pull Request metadata from GitHub via ``gh pr view --json``."""
    shutil_mod = tui_attr("shutil", shutil)
    subproc_mod = tui_attr("subprocess", subprocess)
    gh = shutil_mod.which("gh")
    if not gh:
        return None, "`gh` CLI not found on PATH."
    fields = (
        "number,title,state,isDraft,url,body,author,baseRefName,headRefName,"
        "additions,deletions,changedFiles,mergeable,mergeStateStatus,mergedAt,"
        "reviewDecision,statusCheckRollup,reviews,labels,createdAt,updatedAt"
    )
    try:
        proc = _run_cmd_capture([gh, "pr", "view", pr_url, "--json", fields], timeout=15)
    except (OSError, subproc_mod.SubprocessError) as exc:
        return None, str(exc)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        return None, detail[-1][:300] if detail else f"gh exited {proc.returncode}"
    raw_json = _strip_ansi(proc.stdout or "").strip()
    if not raw_json:
        return None, "`gh pr view` returned no output."
    try:
        data = json.loads(raw_json)
    except ValueError as exc:
        return None, f"Invalid PR JSON: {exc}"
    return (data if isinstance(data, dict) else None), ""


class TabsRenderMixin:
    """Mixin rendering the Diff, Stories, Gates, Events, Report, and PR tabs."""

    _GATE_STATEMENTS: ClassVar[dict[str, str]] = {
        "dag_validation": "Work is broken into clear, ordered tasks with no conflicts",
        "parallel_file_overlap": "Parallel tasks cover separate areas (no collisions)",
        "holdouts_present": "Acceptance criteria have verification checks ready",
        "baseline_test": "The app is healthy before changes begin",
        "bugfix_red_first": "The issue is confirmed to reproduce before fixing",
        "lint": "Quality & style standards are met",
        "test": "Existing behavior is unbroken",
        "holdout": "Every acceptance criterion is verified",
        "typecheck": "Static checks are clean",
        "build": "The project builds cleanly",
    }

    # --- Diff tab ---

    @staticmethod
    def _compute_run_diff_sync(active: RunRecord, repo: Path) -> tuple[str, str]:
        subproc_mod = tui_attr("subprocess", subprocess)

        def _git(*args: str) -> str:
            try:
                res = _run_cmd_capture(["git", *args], cwd=str(repo), timeout=5)
                return res.stdout if res.returncode == 0 else ""
            except (OSError, subproc_mod.SubprocessError):
                return ""

        branch = (active.integration_branch or "").strip()
        base = (active.base_commit or "").strip()
        if (
            branch
            and branch not in ("fast", "pending")
            and base
            and base != "pending"
            and _git("rev-parse", "--verify", branch).strip()
        ):
            diff_range = f"{base}..{branch}"
            return _git("diff", diff_range), f"range {diff_range[:18]}"
        out = _git("diff", "HEAD")
        lbl = "working tree vs HEAD"
        if not out.strip() and base and base != "pending":
            out = _git("diff", f"{base}..HEAD")
            lbl = f"{base[:7]}..HEAD"
        return out, lbl

    @staticmethod
    def _append_hunk_line(
        current_file: dict[str, Any], current_hunk: dict[str, Any], ln: str
    ) -> None:
        if ln.startswith("+"):
            current_hunk["lines"].append(("+", "", current_hunk["new"], ln[1:]))
            current_hunk["new"] += 1
            current_file["add"] += 1
        elif ln.startswith("-"):
            current_hunk["lines"].append(("-", current_hunk["old"], "", ln[1:]))
            current_hunk["old"] += 1
            current_file["del"] += 1
        elif ln.startswith(" "):
            current_hunk["lines"].append((" ", current_hunk["old"], current_hunk["new"], ln[1:]))
            current_hunk["old"] += 1
            current_hunk["new"] += 1

    @classmethod
    def _parse_unified_diff(cls, patch_out: str) -> list[dict[str, Any]]:
        files: list[dict[str, Any]] = []
        current_file: dict[str, Any] | None = None
        current_hunk: dict[str, Any] | None = None
        hunk_pat = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)$")
        meta_prefixes = (
            "+++ ",
            "--- ",
            "index ",
            "new file",
            "deleted file",
            "similarity ",
            "rename ",
        )
        for ln in patch_out.splitlines():
            if ln.startswith("diff --git "):
                parts = ln.split(" b/", 1)
                path = parts[1].strip() if len(parts) > 1 else ln[len("diff --git ") :].strip()
                current_file = {"path": path, "hunks": [], "add": 0, "del": 0}
                files.append(current_file)
                current_hunk = None
                continue
            if current_file is None:
                continue
            if ln.startswith("@@"):
                m = hunk_pat.match(ln)
                current_hunk = {
                    "header": ln,
                    "old": int(m.group(1)) if m else 1,
                    "new": int(m.group(2)) if m else 1,
                    "lines": [],
                }
                current_file["hunks"].append(current_hunk)
                continue
            if ln.startswith(meta_prefixes):
                if ln.startswith("+++ ") and not ln.startswith("+++ /dev/null"):
                    current_file["path"] = ln[4:].strip().removeprefix("b/")
                continue
            if current_hunk is not None:
                cls._append_hunk_line(current_file, current_hunk, ln)
        return files

    @staticmethod
    def _render_diff_hunk_line(marker: str, old_no: Any, new_no: Any, content: str) -> Text:
        old_str = f"{old_no:>4}" if old_no != "" else "    "
        new_str = f"{new_no:>4}" if new_no != "" else "    "
        line_txt = Text(no_wrap=True, overflow="ellipsis")
        if marker == "+":
            line_txt.append(f"  {old_str} {new_str} ", style="#3f6b55 on #102a1b")
            line_txt.append(f"+{content}", style="#d1fae5 on #102a1b")
        elif marker == "-":
            line_txt.append(f"  {old_str} {new_str} ", style="#7a3b47 on #2b1218")
            line_txt.append(f"-{content}", style="#fecaca on #2b1218")
        else:
            line_txt.append(f"  {old_str} {new_str} ", style="#3f3f46")
            line_txt.append(f" {content}", style="#a1a1aa")
        return line_txt

    def _render_diff_files(self, files: list[dict[str, Any]]) -> list[RenderableType]:
        blocks: list[RenderableType] = []
        total_add = sum(int(f["add"]) for f in files)
        total_del = sum(int(f["del"]) for f in files)
        sum_hdr = Text()
        sum_hdr.append("Changes", style="bold #f4f4f5")
        sum_hdr.append(f"  ·  {len(files)} file(s)  ", style="#71717a")
        sum_hdr.append(f"+{total_add}", style="bold #a6e3a1")
        sum_hdr.append("  ", style="#52525b")
        sum_hdr.append(f"-{total_del}", style="bold #f38ba8")
        blocks.append(sum_hdr)
        for fobj in files:
            row = Text()
            row.append("  ▎ ", style=_BRAND_PURPLE)
            row.append(str(fobj["path"]), style="#e4e4e7")
            row.append(f"   +{fobj['add']}", style="#a6e3a1")
            row.append(f"  -{fobj['del']}", style="#f38ba8")
            blocks.append(row)
        blocks.append(Rule(style="#3f3f46"))

        max_lines = 260
        rendered = 0
        total_lines = sum(len(hunk["lines"]) for fobj in files for hunk in fobj["hunks"])
        for fobj in files:
            blocks.append(Text(""))
            file_hdr = Text()
            file_hdr.append("  ▎ ", style="bold #a78bfa")
            file_hdr.append(str(fobj["path"]), style="bold #f4f4f5")
            file_hdr.append(f"   +{fobj['add']}", style="#a6e3a1")
            file_hdr.append(f"  -{fobj['del']}", style="#f38ba8")
            blocks.append(file_hdr)
            for hunk in fobj["hunks"]:
                if rendered >= max_lines:
                    break
                blocks.append(Text(f"    {hunk['header']}", style="#60a5fa"))
                for marker, old_no, new_no, content in hunk["lines"]:
                    if rendered >= max_lines:
                        break
                    rendered += 1
                    blocks.append(self._render_diff_hunk_line(marker, old_no, new_no, content))
        if total_lines > max_lines:
            blocks.append(
                Text(f"\n  … truncated ({total_lines - max_lines} more lines)", style="#71717a")
            )
        return blocks

    def _resolve_diff_patch(
        self, active: RunRecord, repo: Path
    ) -> tuple[str, str, bool]:
        """Return ``(patch_out, scope_lbl, loading)`` using the TTL cache."""
        if self._injected_store is not None:
            patch_out, scope_lbl = self._compute_run_diff_sync(active, repo)
            return patch_out, scope_lbl, False
        diff_key = f"{active.id}:{active.integration_branch}:{active.base_commit}"
        cached = self._diff_cache.get(diff_key)
        if cached is not None and time.monotonic() - cached[0] <= 5.0:
            return cached[1], cached[2], False
        self._schedule_diff_fetch(diff_key, active, repo)
        if cached is None:
            return "", "", True
        return cached[1], cached[2], False

    def _schedule_diff_fetch(self, diff_key: str, active: RunRecord, repo: Path) -> None:
        if diff_key in self._diff_fetch_inflight:
            return
        self._diff_fetch_inflight.add(diff_key)

        async def _load_diff_async(k: str = diff_key) -> None:
            try:
                p_out, s_lbl = await asyncio.to_thread(self._compute_run_diff_sync, active, repo)
                self._diff_cache[k] = (time.monotonic(), p_out, s_lbl)
            finally:
                self._diff_fetch_inflight.discard(k)
                if self.is_mounted and self.active_tab == "diff":
                    self._render_live_board(force=True)

        self.run_worker(_load_diff_async(), exclusive=False)

    def _build_diff_tab(self, active: RunRecord) -> RenderableType:
        """Render an inline git diff viewer (stat + syntax-colored unified diff)."""
        repo = Path(active.repo_path or self.repo_path)
        hdr = Text()
        hdr.append("Diff  ·  ", style="bold #a78bfa")
        hdr.append(active.title or active.id, style="bold #f4f4f5")
        if active.pr_url:
            hdr.append("  ·  ", style="#52525b")
            hdr.append(active.pr_url, style="#60a5fa")
        if not repo.exists():
            return Group(hdr, Rule(style="#3f3f46"), Text("Repository path not found.", style="#71717a"))

        patch_out, scope_lbl, loading = self._resolve_diff_patch(active, repo)
        if loading:
            return Group(
                hdr,
                Rule(style="#3f3f46"),
                Padding(Text("Loading git diff…", style="#71717a"), (1, 0, 0, 2)),
            )

        blocks: list[RenderableType] = [
            hdr,
            Text(f"  Scope: {scope_lbl}", style="#71717a"),
            Rule(style="#3f3f46"),
        ]
        files = self._parse_unified_diff(patch_out) if patch_out.strip() else []
        if not files:
            blocks.append(Text("  No diff changes detected for this run.", style="#71717a"))
            return Group(*blocks)
        blocks.extend(self._render_diff_files(files))
        return Group(*blocks)

    # --- Shared text/check formatting helpers ---

    @staticmethod
    def _format_worker_label(raw_label: str) -> str:
        """Format planning/exec worker labels (renaming 'lead' -> 'Plan Orchestrator')."""
        label = " ".join(str(raw_label or "").strip().split())
        if not label:
            return ""
        low = label.lower()
        if low in ("lead", "lead agent", "plan lead", "planner lead"):
            return "Plan Orchestrator"
        if low in ("tester", "tester lead"):
            return "Tester Orchestrator"
        if low in ("exec", "executor", "exec lead"):
            return "Exec Orchestrator"
        if low.endswith("agent"):
            return label[0].upper() + label[1:]
        return f"{label[0].upper() + label[1:]} agent"

    @staticmethod
    def _humanize_text(text: str) -> str:
        cleaned = _strip_ansi(text)
        cleaned = re.sub(r"={3,}", " ", cleaned)
        cleaned = cleaned.replace("`", "")
        cleaned = re.sub(r"\s+", " ", cleaned)
        return cleaned.strip()

    @staticmethod
    def _pick_check_summary_line(meaningful: list[str], *, passed: bool) -> str:
        if passed:
            for ln in reversed(meaningful):
                if re.search(r"\b\d+\s+passed\b", ln, re.IGNORECASE):
                    return ln
            return meaningful[-1]
        for ln in reversed(meaningful):
            if any(tok in ln.lower() for tok in ("failed", "error", "fail:", "exception")):
                return ln
        return meaningful[-1]

    @classmethod
    def _humanize_check_result(cls, chk: CheckResult) -> str:
        """Return a plain-English single-line result with no banners or exit-code jargon."""
        passed_messages = {
            "dag_validation": "Task plan is ordered cleanly with no conflicts",
            "parallel_file_overlap": "Parallel tasks work on separate areas without overlap",
            "holdouts_present": "Acceptance checks are ready",
            "bugfix_red_first": "Confirmed the issue reproduces before applying the fix",
            "lint": "Code quality checks passed",
        }
        if chk.passed and chk.name in passed_messages:
            return passed_messages[chk.name]

        stdout_clean = _strip_ansi(chk.stdout).strip()
        stderr_clean = _strip_ansi(chk.stderr).strip()
        raw = (stdout_clean or stderr_clean) if chk.passed else f"{stdout_clean}\n{stderr_clean}".strip()
        meaningful = [
            ln.strip()
            for ln in raw.splitlines()
            if ln.strip() and not set(ln.strip()) <= {"=", "-", "^", "."}
        ]
        if not meaningful:
            return "Passed" if chk.passed else "Check did not pass"

        result = cls._humanize_text(cls._pick_check_summary_line(meaningful, passed=chk.passed))
        if not result:
            return "Passed" if chk.passed else "Check did not pass"
        max_len = 90 if chk.passed else 100
        return result[: max_len - 1] + "…" if len(result) > max_len else result

    def _ordered_active_events(self) -> list[tuple[int, Any]]:
        indexed = list(enumerate(self.active_events))
        if any(ev.id is not None for _, ev in indexed):
            return sorted(indexed, key=lambda p: (p[1].id is None, p[1].id or 0, p[0]))
        if any(ev.created_at is not None for _, ev in indexed):
            return sorted(
                indexed,
                key=lambda p: (
                    p[1].created_at is None,
                    p[1].created_at.timestamp() if p[1].created_at is not None else 0.0,
                    p[0],
                ),
            )
        return indexed

    def _live_check_states(
        self, gate_type: GateType, task_id: str | None = None
    ) -> dict[str, tuple[str, bool | None]]:
        states: dict[str, tuple[str, bool | None]] = {}
        for _, ev in self._ordered_active_events():
            if ev.event_type not in ("gate_check_started", "gate_check_finished"):
                continue
            payload = ev.payload or {}
            if payload.get("gate_type") != gate_type.value:
                continue
            if task_id is not None and ev.task_id != task_id:
                continue
            check_name = payload.get("check") or payload.get("name")
            if not check_name:
                continue
            states[str(check_name)] = (
                ("running", None)
                if ev.event_type == "gate_check_started"
                else ("done", bool(payload.get("passed", True)))
            )
        return states

    @staticmethod
    def _sort_gates_oldest_first(gates: list[GateRunRecord]) -> list[GateRunRecord]:
        if not any(g.created_at is not None for g in gates):
            return list(gates)
        return [
            g
            for _, g in sorted(
                enumerate(gates),
                key=lambda item: (
                    item[1].created_at is not None,
                    item[1].created_at.timestamp() if item[1].created_at is not None else 0.0,
                    item[0],
                ),
            )
        ]

    # --- Decomposed AC proof resolution ---

    @staticmethod
    def _verified_proof_label(clean_text: str) -> str:
        if clean_text.lower().startswith("verified"):
            return clean_text
        return f"Verified — {clean_text}" if clean_text else "Verified"

    def _apply_turn_retry_or_pass_ac(
        self,
        live_ac: dict[str, tuple[str, str]],
        failed_ac_by_task: dict[str, set[str]],
        turn_task: str,
        low: str,
        clean: str,
        *,
        matched_any: bool,
    ) -> None:
        if any(tok in low for tok in ("failed", "failure", "failing", "error")):
            return
        retrying_tokens = ("retrying", "fixing", "reviewing feedback", "checking quality", "re-verify", "attempt")
        if failed_ac_by_task and any(tok in low for tok in retrying_tokens):
            task_keys = [turn_task] if turn_task else list(failed_ac_by_task)
            for task_key in task_keys:
                for failed_id in list(failed_ac_by_task.get(task_key, set())):
                    live_ac[failed_id] = ("verifying", f"Retrying — {clean}")
        pass_tokens = ("verified", "passed", "ready to merge", "complete", "completed")
        if turn_task and not matched_any and any(tok in low for tok in pass_tokens):
            for failed_id in list(failed_ac_by_task.pop(turn_task, set())):
                live_ac[failed_id] = ("passed", self._verified_proof_label(clean))

    @staticmethod
    def _iter_non_planner_status_turns(active: RunRecord) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for turn in (active.baseline_metrics or {}).get("turns") or []:
            if not isinstance(turn, dict):
                continue
            if str(turn.get("role") or "").lower() != "status":
                continue
            if str(turn.get("agent") or "").lower() == "planner":
                continue
            text = str(turn.get("text") or "").strip()
            if text:
                out.append((str(turn.get("task_id") or "").strip(), text))
        return out

    def _extract_live_ac_proofs(self, active: RunRecord | None) -> dict[str, tuple[str, str]]:
        live_ac: dict[str, tuple[str, str]] = {}
        if active is None:
            return live_ac
        ac_ids = [ac.id for story in self.active_stories for ac in story.acceptance_criteria]
        failed_ac_by_task: dict[str, set[str]] = {}
        for turn_task, turn_text in self._iter_non_planner_status_turns(active):
            low = turn_text.lower()
            clean = self._humanize_text(turn_text)
            matched_any = self._update_live_ac_for_turn(
                live_ac, failed_ac_by_task, ac_ids, turn_task, low, clean
            )
            self._apply_turn_retry_or_pass_ac(
                live_ac, failed_ac_by_task, turn_task, low, clean, matched_any=matched_any
            )
        return live_ac

    def _update_live_ac_for_turn(
        self,
        live_ac: dict[str, tuple[str, str]],
        failed_ac_by_task: dict[str, set[str]],
        ac_ids: list[str],
        turn_task: str,
        low: str,
        clean: str,
    ) -> bool:
        matched_any = False
        for ac_id in ac_ids:
            pat = re.compile(rf"(?<![a-z0-9]){re.escape(ac_id.lower())}(?![a-z0-9])")
            if not pat.search(low):
                continue
            matched_any = True
            if any(tok in low for tok in ("failed", "failure", "failing", "error", "not verified")):
                live_ac[ac_id] = ("failed", f"Failed — {clean}")
                if turn_task:
                    failed_ac_by_task.setdefault(turn_task, set()).add(ac_id)
            elif any(
                tok in low
                for tok in ("verified", "passed", "passing", "complete", "completed", "confirmed")
            ):
                live_ac[ac_id] = ("passed", self._verified_proof_label(clean))
                failed_ac_by_task.get(turn_task, set()).discard(ac_id)
            elif any(tok in low for tok in ("verifying", "checking", "validating", "testing")):
                live_ac[ac_id] = ("verifying", clean)
        return matched_any

    def _collect_holdout_checks(self) -> tuple[list[CheckResult], list[CheckResult]]:
        dod_by_task: dict[str, list[GateRunRecord]] = {}
        int_gates: list[GateRunRecord] = []
        for g in self.active_gates:
            if g.gate_type == GateType.DOD:
                dod_by_task.setdefault(g.task_id or "", []).append(g)
            elif g.gate_type == GateType.INTEGRATION:
                int_gates.append(g)
        latest_gates: list[GateRunRecord] = []
        superseded_gates: list[GateRunRecord] = []
        for task_gates in dod_by_task.values():
            ordered = self._sort_gates_oldest_first(task_gates)
            latest_gates.append(ordered[-1])
            superseded_gates.extend(ordered[:-1])
        if int_gates:
            ordered_int = self._sort_gates_oldest_first(int_gates)
            latest_gates.append(ordered_int[-1])
            superseded_gates.extend(ordered_int[:-1])
        latest_gates = list(reversed(self._sort_gates_oldest_first(latest_gates)))
        latest_chk = [chk for g in latest_gates for chk in g.checks if chk.name == "holdout"]
        sup_chk = [chk for g in superseded_gates for chk in g.checks if chk.name == "holdout"]
        return latest_chk, sup_chk

    def _match_ac_in_check(
        self, chk: CheckResult, pattern: re.Pattern[str]
    ) -> tuple[str, str] | None:
        matched_passed: str | None = None
        for raw_ln in (chk.stdout + "\n" + chk.stderr).splitlines():
            ln = raw_ln.strip()
            if not ln or not pattern.search(ln.lower()):
                continue
            upper = ln.upper()
            clean_ln = self._humanize_text(ln)
            if "FAILED" in upper or "ERROR" in upper:
                return ("failed", f"Failed — {clean_ln}" if clean_ln else "Failed acceptance check")
            if "PASSED" in upper and matched_passed is None:
                matched_passed = (
                    f"Verified — {clean_ln}" if clean_ln else "Verified by acceptance check"
                )
        return ("passed", matched_passed) if matched_passed is not None else None

    def _fallback_holdout_proof(self, latest: CheckResult) -> tuple[str, str]:
        if latest.passed:
            summary_lines = [
                ln.strip()
                for ln in latest.stdout.splitlines()
                if ln.strip() and not set(ln.strip()) <= {"=", "-", "^", "."}
            ]
            summary = ""
            for ln in reversed(summary_lines):
                if re.search(r"\b\d+\s+passed\b", ln, re.IGNORECASE):
                    summary = self._humanize_text(ln)
                    break
            if not summary and summary_lines:
                summary = self._humanize_text(summary_lines[-1])
            return ("passed", f"Verified — {summary}" if summary else "Verified by acceptance check")
        reason = self._humanize_check_result(latest)
        return (
            "failed",
            f"Failed — {reason}" if reason != "Check did not pass" else "Failed acceptance check",
        )

    def _resolve_single_ac_proof(
        self,
        ac_id: str,
        *,
        holdout_checks: list[CheckResult],
        superseded_checks: list[CheckResult],
        live: tuple[str, str] | None,
        allow_verifying_fallback: bool,
    ) -> tuple[tuple[str, str], bool]:
        pattern = re.compile(rf"(?<![a-z0-9]){re.escape(ac_id.lower())}(?![a-z0-9])")
        resolved: tuple[str, str] | None = None
        for chk in holdout_checks:
            resolved = self._match_ac_in_check(chk, pattern)
            if resolved is not None:
                break

        used_fallback = False
        if resolved is None:
            if live is not None:
                resolved = live
            elif allow_verifying_fallback:
                resolved = ("verifying", "Checking acceptance criteria…")
                used_fallback = True
            elif holdout_checks:
                resolved = self._fallback_holdout_proof(holdout_checks[0])
            else:
                resolved = ("pending", "Waiting for verification")
        elif resolved[0] == "failed" and live is not None and live[0] == "passed":
            resolved = live

        if resolved[0] == "passed" and superseded_checks:
            previously_failed = any(
                (m := self._match_ac_in_check(chk, pattern)) is not None and m[0] == "failed"
                for chk in superseded_checks
            )
            if previously_failed:
                resolved = ("passed", f"{resolved[1]} (previously failed)")
        return resolved, used_fallback

    def _resolve_ac_proofs(self, active: RunRecord | None = None) -> dict[str, tuple[str, str]]:
        """Map each AC id to ``(status, proof_text)`` from live updates + DoD/holdout checks."""
        if active is not None and active.status in (
            RunStatus.PLANNING,
            RunStatus.DOR_PENDING,
            RunStatus.AWAITING_APPROVAL,
        ):
            return {
                ac.id: ("pending", "Waiting for verification")
                for story in self.active_stories
                for ac in story.acceptance_criteria
            }
        live_ac = self._extract_live_ac_proofs(active)
        holdout_checks, superseded_checks = self._collect_holdout_checks()
        dod_live = self._live_check_states(GateType.DOD)
        has_any_check_started = any(
            ev.event_type == "gate_check_started" for ev in self.active_events
        )
        holdout_live = dod_live.get("holdout")
        verifying_now = not holdout_checks and (
            (holdout_live is not None and holdout_live[0] == "running")
            or (not has_any_check_started and self._is_verifying_now())
        )

        proofs: dict[str, tuple[str, str]] = {}
        fallback_used = False
        for story in self.active_stories:
            for ac in story.acceptance_criteria:
                resolved, used = self._resolve_single_ac_proof(
                    ac.id,
                    holdout_checks=holdout_checks,
                    superseded_checks=superseded_checks,
                    live=live_ac.get(ac.id),
                    allow_verifying_fallback=(verifying_now and not fallback_used),
                )
                fallback_used = fallback_used or used
                proofs[ac.id] = resolved
        return proofs

    # --- Stories tab ---

    def _build_story_header(
        self, story: Story, proofs: dict[str, tuple[str, str]]
    ) -> Text:
        states = [proofs.get(ac.id, ("pending", ""))[0] for ac in story.acceptance_criteria]
        if states and all(st == "passed" for st in states):
            story_status = "passed"
        elif any(st == "failed" for st in states):
            story_status = "failed"
        elif any(st in ("passed", "verifying") for st in states):
            story_status = "verifying"
        else:
            story_status = "pending"
        s_hdr = Text()
        s_hdr.append(f"{story.id}  ", style=f"bold {_BRAND_PURPLE}")
        s_hdr.append(self._humanize_text(story.title), style="bold #f4f4f5")
        if story_status == "passed":
            s_hdr.append("   ✓ Verified", style="bold #a6e3a1")
        elif story_status == "failed":
            s_hdr.append("   ✗ Failed", style="bold #f38ba8")
        elif story_status == "verifying":
            s_hdr.append("   ")
            s_hdr.append_text(
                self._shimmer_text("✦ Verifying…", self._shimmer_frame, dots=False, palette="cyan")
            )
        else:
            s_hdr.append("   ○ Pending", style="#71717a")
        return s_hdr

    def _build_story_ac_table(
        self, story: Story, proofs: dict[str, tuple[str, str]]
    ) -> Table:
        tbl = _make_themed_table(show_lines=True)
        tbl.add_column("AC", no_wrap=True)
        tbl.add_column("Given", ratio=1, style="#d4d4d8")
        tbl.add_column("When", ratio=1, style="#d4d4d8")
        tbl.add_column("Then", ratio=2, style="#f4f4f5")
        tbl.add_column("Proof", ratio=1, style="#a1a1aa")
        for ac in story.acceptance_criteria:
            status, proof = proofs.get(ac.id, ("pending", "Waiting for verification"))
            if status == "passed":
                ac_cell, proof_cell = Text(f"✓ {ac.id}", style="bold #a6e3a1"), Text(proof, style="#a6e3a1")
            elif status == "failed":
                ac_cell, proof_cell = Text(f"✗ {ac.id}", style="bold #f38ba8"), Text(proof, style="#f38ba8")
            elif status == "verifying":
                ac_cell = self._shimmer_text(f"✦ {ac.id}", self._shimmer_frame, dots=False, palette="cyan")
                proof_cell = self._shimmer_text(proof, self._shimmer_frame, dots=False, palette="cyan")
            else:
                ac_cell, proof_cell = Text(f"○ {ac.id}", style="#71717a"), Text(proof, style="#71717a")
            tbl.add_row(
                ac_cell,
                self._humanize_text(ac.given),
                self._humanize_text(ac.when),
                self._humanize_text(ac.then),
                proof_cell,
            )
        return tbl

    def _build_stories_tab(self, active: RunRecord) -> RenderableType:
        if self._is_fast_run(active) and not self.active_stories:
            return Text(
                "⚡ Fast Mode burst — planning and user stories were skipped.",
                style="#fbbf24",
            )
        if not self.active_stories:
            return Text("No user stories recorded for this run.", style="#52525b")
        blocks: list[RenderableType] = []
        proofs = self._resolve_ac_proofs(active)
        for idx, story in enumerate(self.active_stories):
            blocks.append(self._build_story_header(story, proofs))
            blocks.append(
                Padding(Text(self._humanize_text(story.story_text), style="#a1a1aa"), (0, 0, 1, 4))
            )
            if story.acceptance_criteria:
                blocks.append(self._build_story_ac_table(story, proofs))
            if idx < len(self.active_stories) - 1:
                blocks.append(Rule(style="#7c3aed"))
        return Group(*blocks)

    # --- Decomposed Gates tab ---

    @staticmethod
    def _fmt_ms(ms: int) -> str:
        return f"{ms}ms" if ms < 1000 else f"{ms / 1000:.1f}s"

    @staticmethod
    def _extract_failure_lines(trace: str) -> list[str]:
        clean_trace = _strip_ansi(trace)
        useful = [
            ln.strip()
            for ln in clean_trace.splitlines()
            if ln.strip()
            and not set(ln.strip()) <= {"=", "-", "^", "."}
            and not ln.strip().startswith("===")
            and not ln.strip().startswith("Traceback (most recent call last)")
        ]
        summary_lines = [ln for ln in useful if ln.startswith(("FAIL:", "ERROR:", "FAILED "))]
        for ln in useful:
            if (
                "Error:" in ln or ln.startswith(("E ", "AssertionError")) or "Exception:" in ln
            ) and ln not in summary_lines:
                summary_lines.append(ln)
        return (summary_lines or useful[-3:])[:4]

    @staticmethod
    def _check_statement(name: str, command: str) -> str:
        statements = {
            "dag_validation": "Task DAG is acyclic with valid dependencies",
            "parallel_file_overlap": "Parallel tasks have no overlapping allowed_files",
            "holdouts_present": "Hidden holdout tests exist for verification",
            "bugfix_red_first": "Holdout tests reproduce the bug before the fix is applied",
            "baseline_test": "Baseline repo tests pass inside Docker before work starts",
            "test": "Repository test suite passes inside Docker",
            "holdout": "Hidden :ro holdout acceptance tests pass inside Docker",
            "lint": "Linter checks pass with zero errors",
            "typecheck": "Static type checks pass",
            "build": "Project builds cleanly",
        }
        return statements.get(name, command.strip() if command.strip() else name.replace("_", " "))

    @staticmethod
    def _format_check_command(command: str) -> str:
        cmd = command.strip()
        if not cmd or cmd == "validate_dag":
            return ""
        normalized = cmd.replace("\\", "/")
        if cmd.startswith("ls ") and "/holdouts" in normalized:
            return "ls .machina/runs/<id>/holdouts"
        return cmd

    @staticmethod
    def _summarize_check_proof(chk: CheckResult) -> str:
        raw = _strip_ansi(chk.stdout).strip() or _strip_ansi(chk.stderr).strip()
        if not raw:
            return ""
        meaningful = [
            ln.strip()
            for ln in raw.splitlines()
            if ln.strip() and not set(ln.strip()) <= {"=", "-", "^", "."}
        ]
        if not meaningful:
            return ""
        last_line = meaningful[-1]
        if len(last_line) > 90:
            last_line = last_line[:89] + "…"
        return f"{last_line} (exit {chk.exit_code})" if chk.exit_code is not None else last_line

    @staticmethod
    def _expected_dor_checks(profile: RunProfile) -> list[str]:
        checks = ["dag_validation", "parallel_file_overlap", "holdouts_present", "baseline_test"]
        if profile == RunProfile.BUGFIX:
            checks.append("bugfix_red_first")
        return checks

    @staticmethod
    def _expected_dod_checks() -> list[str]:
        return ["lint", "test", "holdout"]

    @classmethod
    def _gate_plain_statement(cls, chk: CheckResult) -> str:
        stmt = cls._GATE_STATEMENTS.get(chk.name)
        if stmt:
            return stmt
        humanized = cls._humanize_text(chk.name.replace("_", " "))
        return humanized[0].upper() + humanized[1:] if humanized else "Verification check"

    @staticmethod
    def _gate_check_styles(passed: bool, *, is_previous: bool) -> tuple[str, str, str, str]:
        glyph = "✓" if passed else "✗"
        if is_previous:
            return (
                glyph,
                "#86efac" if passed else "#f38ba8",
                "#a1a1aa" if passed else "#e4e4e7",
                "#71717a" if passed else "#fca5a5",
            )
        return (
            glyph,
            "#a6e3a1" if passed else "#f38ba8",
            "#e4e4e7" if passed else "bold #f4f4f5",
            "#71717a" if passed else "#f38ba8",
        )

    def _append_gate_checklist_items(
        self, blocks: list[RenderableType], gate: GateRunRecord, *, is_previous: bool = False
    ) -> None:
        for chk in gate.checks:
            c_glyph, c_style, stmt_style, note_style = self._gate_check_styles(
                chk.passed, is_previous=is_previous
            )
            item_line = Text()
            item_line.append(f"{c_glyph} ", style=c_style)
            item_line.append(self._gate_plain_statement(chk), style=stmt_style)
            blocks.append(Padding(item_line, (0, 0, 0, 2)))
            if note := self._humanize_check_result(chk):
                blocks.append(Padding(Text(note, style=note_style), (0, 0, 0, 4)))
        if gate.scope_warnings:
            blocks.append(
                Padding(
                    Text(
                        f"! scope: {', '.join(gate.scope_warnings)}",
                        style="#fbbf24" if is_previous else "#f59e0b",
                    ),
                    (0, 0, 0, 2),
                )
            )
        if not gate.passed and gate.sanitized_trace:
            trace_style = "#fca5a5" if is_previous else "#f38ba8"
            blocks.extend(
                Padding(Text(f"╰ {clean_ln[:100]}", style=trace_style), (0, 0, 0, 4))
                for ln in self._extract_failure_lines(gate.sanitized_trace)
                if (clean_ln := self._humanize_text(ln))
            )

    def _append_gate_attempts(
        self, blocks: list[RenderableType], gates: list[GateRunRecord]
    ) -> GateRunRecord:
        ordered = self._sort_gates_oldest_first(gates)
        total = len(ordered)
        if total == 1:
            self._append_gate_checklist_items(blocks, ordered[0], is_previous=False)
            return ordered[0]
        for idx in range(total - 1, -1, -1):
            attempt_num = idx + 1
            is_latest = idx == total - 1
            gate = ordered[idx]
            if not is_latest:
                blocks.append(Padding(Text("─" * 56, style="#27272a"), (1, 0, 0, 2)))
            hdr = Text()
            title = (
                f"Attempt {attempt_num} — Latest"
                if is_latest
                else f"Attempt {attempt_num} — Previous attempt"
            )
            hdr.append(title, style="bold #f4f4f5" if is_latest else "bold #a1a1aa")
            hdr.append(" · ", style="#52525b")
            if gate.passed:
                hdr.append("✓ Passed", style="bold #a6e3a1" if is_latest else "#86efac")
            else:
                hdr.append("✗ Failed", style="bold #f38ba8" if is_latest else "#f38ba8")
            blocks.append(Padding(hdr, (0, 0, 0, 2)))
            self._append_gate_checklist_items(blocks, gate, is_previous=not is_latest)
        return ordered[-1]

    @staticmethod
    def _dod_ac_ref_state(refs: list[str], ac_status_by_lower: dict[str, str]) -> str:
        states = [ac_status_by_lower.get(ref.lower(), "pending") for ref in refs]
        if any(s == "failed" for s in states):
            return "failed"
        if all(s == "passed" for s in states):
            return "passed"
        return "verifying" if any(s in ("passed", "verifying") for s in states) else "pending"

    @staticmethod
    def _dod_keyword_check_state(
        low: str, check_passed: dict[str, bool], *, retrying_now: bool
    ) -> str | None:
        keyword_map = (
            ("holdout", "holdout"),
            ("lint", "lint"),
            ("ruff", "lint"),
            ("unit test", "test"),
            ("pytest", "test"),
            ("typecheck", "typecheck"),
            ("build", "build"),
        )
        for keyword, check_name in keyword_map:
            if keyword in low and check_name in check_passed:
                return "passed" if check_passed[check_name] else ("retrying" if retrying_now else "failed")
        return None

    @classmethod
    def _dod_item_live_state(
        cls,
        item: str,
        *,
        all_done: bool,
        plan_confirmed: bool,
        ac_status_by_lower: dict[str, str],
        check_passed: dict[str, bool],
        verifying_now: bool,
        retrying_now: bool,
    ) -> str:
        if all_done:
            return "passed"
        if not plan_confirmed:
            return "pending"
        if refs := re.findall(r"AC-\d+", item, flags=re.IGNORECASE):
            return cls._dod_ac_ref_state(refs, ac_status_by_lower)
        if kw_state := cls._dod_keyword_check_state(item.lower(), check_passed, retrying_now=retrying_now):
            return kw_state
        if retrying_now:
            return "retrying"
        return "verifying" if verifying_now else "pending"

    @staticmethod
    def _dor_signoff_text(
        active: RunRecord, *, plan_confirmed: bool, plan_not_approved: bool
    ) -> Text:
        if plan_confirmed:
            return Text(
                "Sign-off: Passed — plan confirmed by user · stories are ready to be worked on",
                style="#a6e3a1",
            )
        if plan_not_approved:
            return Text("Sign-off: Not approved — plan was not confirmed", style="#f38ba8")
        if active.status == RunStatus.AWAITING_APPROVAL:
            return Text(
                "Sign-off: Ready for your review — click Confirm to mark stories ready",
                style="#c4b5fd",
            )
        if active.status == RunStatus.DOR_PENDING:
            return Text("Sign-off: Preparing plan for review…", style="#c4b5fd")
        return Text("Sign-off: Waiting for plan review", style="#71717a")

    def _append_dor_section(
        self,
        blocks: list[RenderableType],
        active: RunRecord,
        dor_items: list[str],
        dor_gates: list[GateRunRecord],
        *,
        plan_confirmed: bool,
        plan_not_approved: bool,
    ) -> None:
        blocks.append(Text("Definition of Ready", style="bold #f4f4f5"))
        blocks.append(
            Text("Request-specific readiness criteria defined by the Planning Agent:", style="#71717a")
        )
        if dor_items:
            dor_tbl = _make_themed_table(show_lines=True)
            dor_tbl.add_column("#", justify="right", style="#71717a", no_wrap=True)
            dor_tbl.add_column("Readiness criterion", ratio=1, style="#e4e4e7")
            dor_tbl.add_column("Status", no_wrap=True)
            for idx, item in enumerate(dor_items, start=1):
                status_cell = (
                    Text("✓ Passed", style="bold #a6e3a1")
                    if plan_confirmed
                    else (
                        Text("✗ Not approved", style="bold #f38ba8")
                        if plan_not_approved
                        else Text("○ Pending", style="#71717a")
                    )
                )
                dor_tbl.add_row(str(idx), item, status_cell)
            blocks.append(dor_tbl)
        elif dor_gates:
            self._append_gate_attempts(blocks, dor_gates)
        else:
            blocks.append(
                Padding(
                    Text("The Planning Agent did not provide Definition of Ready items.", style="#71717a"),
                    (0, 0, 0, 2),
                )
            )
        signoff = self._dor_signoff_text(
            active, plan_confirmed=plan_confirmed, plan_not_approved=plan_not_approved
        )
        blocks.append(Padding(signoff, (1, 0, 1, 2)))

    def _dod_check_passed_map(self) -> dict[str, bool]:
        check_passed: dict[str, bool] = {}
        for gate in self._sort_gates_oldest_first(self.active_gates):
            if gate.gate_type != GateType.DOD:
                continue
            for chk in gate.checks:
                check_passed[chk.name] = chk.passed
        return check_passed

    def _build_dod_criteria_cells(self, item: str, st: str) -> tuple[RenderableType, RenderableType]:
        if st == "passed":
            return Text(item, style="#e4e4e7"), Text("✓ Verified", style="bold #a6e3a1")
        if st == "failed":
            return Text(item, style="bold #f4f4f5"), Text("✗ Failed", style="bold #f38ba8")
        if st in ("verifying", "retrying"):
            item_cell = self._shimmer_text(item, self._shimmer_frame, dots=False, palette="cyan")
            lbl = "✦ Verifying" if st == "verifying" else "↻ Retrying"
            return item_cell, self._shimmer_text(lbl, self._shimmer_frame, dots=False, palette="cyan")
        return Text(item, style="#a1a1aa"), Text("○ Pending", style="#71717a")

    def _dod_live_flags(self) -> tuple[bool, bool]:
        verifying_now = self._is_verifying_now() or any(
            t.status == TaskStatus.IN_PROGRESS for t in self.active_tasks
        )
        retrying_tokens = ("retrying", "fixing", "reviewing feedback")
        retrying_now = any(
            t.status == TaskStatus.IN_PROGRESS
            and (t.attempts > 0 or any(tok in (t.status_message or "").lower() for tok in retrying_tokens))
            for t in self.active_tasks
        )
        return verifying_now, retrying_now

    @staticmethod
    def _dod_criteria_signoff(
        *, all_done: bool, plan_confirmed: bool, retrying_now: bool
    ) -> Text:
        if all_done:
            return Text("Sign-off: Complete & verified", style="#a6e3a1")
        if not plan_confirmed:
            return Text("Sign-off: Waiting for your confirmation", style="#71717a")
        msg = (
            "Sign-off: Retrying after verification failure — fixes in progress"
            if retrying_now
            else "Sign-off: Verification in progress — per-task results appear below"
        )
        return Text(msg, style="#c4b5fd")

    def _append_dod_criteria_section(
        self,
        blocks: list[RenderableType],
        active: RunRecord,
        dod_items: list[str],
        dod_gates: list[GateRunRecord],
        *,
        plan_confirmed: bool,
        all_done: bool,
    ) -> None:
        blocks.append(Text("Definition of Done", style="bold #f4f4f5"))
        blocks.append(
            Text("Request-specific completion criteria defined by the Planning Agent:", style="#71717a")
        )
        if not dod_items:
            if not dod_gates:
                blocks.append(
                    Padding(
                        Text("The Planning Agent did not provide Definition of Done items.", style="#71717a"),
                        (0, 0, 0, 2),
                    )
                )
            return

        ac_status_by_lower = {ac_id.lower(): st for ac_id, (st, _) in self._resolve_ac_proofs(active).items()}
        check_passed = self._dod_check_passed_map()
        verifying_now, retrying_now = self._dod_live_flags()
        dod_tbl = _make_themed_table(show_lines=True)
        dod_tbl.add_column("#", justify="right", style="#71717a", no_wrap=True)
        dod_tbl.add_column("Completion criterion", ratio=1, style="#d4d4d8")
        dod_tbl.add_column("Status", no_wrap=True)
        for idx, item in enumerate(dod_items, start=1):
            st = self._dod_item_live_state(
                item,
                all_done=all_done,
                plan_confirmed=plan_confirmed,
                ac_status_by_lower=ac_status_by_lower,
                check_passed=check_passed,
                verifying_now=verifying_now,
                retrying_now=retrying_now,
            )
            dod_tbl.add_row(str(idx), *self._build_dod_criteria_cells(item, st))
        blocks.append(dod_tbl)
        signoff = self._dod_criteria_signoff(
            all_done=all_done, plan_confirmed=plan_confirmed, retrying_now=retrying_now
        )
        blocks.append(Padding(signoff, (1, 0, 0, 2)))

    def _append_task_dod_and_integration_sections(
        self,
        blocks: list[RenderableType],
        active: RunRecord,
        dod_gates: list[GateRunRecord],
        int_gates: list[GateRunRecord],
    ) -> None:
        task_titles = {t.id: t.title for t in self.active_tasks}
        grouped: dict[str, list[GateRunRecord]] = {}
        for g in dod_gates:
            grouped.setdefault(g.task_id or "Verification", []).append(g)
        for task_id, gates in grouped.items():
            blocks.append(Text(""))
            title = task_titles.get(task_id)
            heading = f"{task_id} — {title}" if title else task_id
            blocks.append(Padding(Text(heading, style="bold #c4b5fd"), (0, 0, 0, 2)))
            latest_dod = self._append_gate_attempts(blocks, gates)
            signoff = (
                Text("Sign-off: Complete & delivered", style="#a6e3a1")
                if latest_dod.passed
                else Text("Sign-off: Not ready — resolve items above", style="#f38ba8")
            )
            blocks.append(Padding(signoff, (1, 0, 0, 2)))

        blocks.extend([Text(""), Text("Integration", style="bold #f4f4f5")])
        if int_gates:
            latest_int = self._append_gate_attempts(blocks, int_gates)
            int_signoff = (
                Text("Sign-off: Integrated cleanly", style="#a6e3a1")
                if latest_int.passed
                else Text("Sign-off: Integration failed", style="#f38ba8")
            )
        elif active.status == RunStatus.COMPLETED:
            int_signoff = Text("Sign-off: Complete & integrated", style="#a6e3a1")
        elif self._is_merging_now(active):
            int_signoff = Text("Sign-off: Merging & verifying…", style="#c4b5fd")
        else:
            int_signoff = Text("Sign-off: Waiting for integration gate", style="#71717a")
        blocks.append(Padding(int_signoff, (1, 0, 0, 2)))

    @staticmethod
    def _clean_string_items(raw: Any) -> list[str]:
        return [str(i).strip() for i in (raw or []) if str(i).strip()]

    def _partition_active_gates(
        self,
    ) -> tuple[list[GateRunRecord], list[GateRunRecord], list[GateRunRecord]]:
        dor: list[GateRunRecord] = []
        dod: list[GateRunRecord] = []
        integ: list[GateRunRecord] = []
        for g in self.active_gates:
            if g.gate_type == GateType.DOR:
                dor.append(g)
            elif g.gate_type == GateType.DOD:
                dod.append(g)
            elif g.gate_type == GateType.INTEGRATION:
                integ.append(g)
        return dor, dod, integ

    def _build_gates_tab(self, active: RunRecord) -> RenderableType:
        if self._is_fast_run(active) and not self.active_gates:
            return Text(
                "⚡ Fast Mode burst — DoR & DoD verification gates were skipped.",
                style="#fbbf24",
            )
        blocks: list[RenderableType] = []
        dor_gates, dod_gates, int_gates = self._partition_active_gates()
        metrics = active.baseline_metrics or {}
        dor_items = self._clean_string_items(metrics.get("definition_of_ready"))
        dod_items = self._clean_string_items(metrics.get("definition_of_done"))
        plan_confirmed = active.status in (RunStatus.RUNNING, RunStatus.INTEGRATING, RunStatus.COMPLETED)
        plan_not_approved = active.status in (RunStatus.ABORTED, RunStatus.FAILED, RunStatus.DOR_FAILED)
        all_done = active.status == RunStatus.COMPLETED or (
            bool(self.active_tasks)
            and all(t.status in (TaskStatus.VERIFIED, TaskStatus.MERGED) for t in self.active_tasks)
        )
        self._append_dor_section(
            blocks, active, dor_items, dor_gates,
            plan_confirmed=plan_confirmed, plan_not_approved=plan_not_approved,
        )
        self._append_dod_criteria_section(
            blocks, active, dod_items, dod_gates,
            plan_confirmed=plan_confirmed, all_done=all_done,
        )
        self._append_task_dod_and_integration_sections(blocks, active, dod_gates, int_gates)
        return Group(*blocks)

    # --- Events tab ---

    @classmethod
    def _summarize_demo_payload(cls, demos: Any) -> str:
        if not isinstance(demos, list) or not demos:
            return "No walkthrough video recorded"
        notes = [
            cls._humanize_text(str(d["notes"]))
            for d in demos
            if isinstance(d, dict) and d.get("notes")
        ]
        return "; ".join(notes)[:70] if notes else "Walkthrough video recorded"

    @classmethod
    def _summarize_known_payload_key(cls, payload: dict[str, Any]) -> str | None:
        if "demos" in payload:
            return cls._summarize_demo_payload(payload["demos"])
        if payload.get("message"):
            return cls._humanize_text(str(payload["message"]))[:70]
        if "merged_sha" in payload:
            sha = str(payload["merged_sha"] or "").strip()
            return f"Merged commit {sha[:7]}" if sha else "Merged into integration branch"
        if isinstance(payload.get("ready_tasks"), list):
            return f"ready: {', '.join(str(t) for t in payload['ready_tasks'])}"
        if "branch_name" in payload:
            return ""
        if "branch" in payload:
            return str(payload["branch"])
        if "profile" in payload and "task_count" in payload:
            cnt = payload["task_count"]
            return f"{payload['profile']} · {cnt} {'task' if cnt == 1 else 'tasks'}"
        return None

    @classmethod
    def _summarize_event_payload(cls, payload: dict[str, Any]) -> str:
        if not payload:
            return ""
        known = cls._summarize_known_payload_key(payload)
        if known is not None:
            return known
        if "report_path" in payload:
            pr = payload.get("pr_url")
            return f"PR {pr}" if pr else "report saved"
        if "attempt" in payload:
            warns = payload.get("scope_warnings") or []
            return f"attempt {payload['attempt']}" + (f" · {len(warns)} scope warn" if warns else "")
        if "passed" in payload:
            return "passed" if payload["passed"] else "failed"
        if "approved" in payload:
            return "approved" if payload["approved"] else "rejected"
        if "reason" in payload:
            return cls._humanize_text(str(payload["reason"]))[:70]
        if "gate_id" in payload:
            return "Verification check recorded"
        return cls._summarize_generic_payload(payload)

    @classmethod
    def _summarize_generic_payload(cls, payload: dict[str, Any]) -> str:
        parts: list[str] = []
        for k, v in payload.items():
            if len(parts) >= 2:
                break
            if v is None or isinstance(v, (dict, list)):
                continue
            if k == "duration_ms" and isinstance(v, (int, float)) and not isinstance(v, bool):
                parts.append(cls._fmt_ms(int(v)))
            else:
                val = cls._humanize_text(str(v))
                if val and not any(ch in val for ch in ("{", "[", "}")):
                    parts.append(f"{k}={val}")
        return " · ".join(parts)[:70]

    @staticmethod
    def _format_event_label(event_type: str) -> str:
        label = event_type.replace("_", " ").capitalize()
        for raw, fixed in (
            ("Dor ", "DoR "),
            ("Dod ", "DoD "),
            (" dor ", " DoR "),
            (" dod ", " DoD "),
            (" ac ", " AC "),
        ):
            label = label.replace(raw, fixed)
        return label

    def _build_events_tab(self, active: RunRecord) -> RenderableType:
        del active
        if not self.active_events:
            return Text("No events recorded yet.", style="#52525b")
        tbl = _make_themed_table(show_lines=False)
        tbl.add_column("Time", width=9, no_wrap=True, style="#71717a")
        tbl.add_column("Task", width=6, no_wrap=True)
        tbl.add_column("Event", width=20, no_wrap=True, style="#e4e4e7")
        tbl.add_column("Details", ratio=1, style="#a1a1aa")

        reversed_events = list(reversed(self.active_events))
        if any(getattr(ev, "created_at", None) is not None for ev in reversed_events):
            ordered_events = sorted(
                reversed_events,
                key=lambda ev: (
                    getattr(ev, "created_at", None) is not None,
                    getattr(ev, "created_at", None).timestamp()
                    if getattr(ev, "created_at", None) is not None
                    else 0.0,
                ),
                reverse=True,
            )
        else:
            ordered_events = reversed_events

        for ev in ordered_events[:20]:
            created_at = getattr(ev, "created_at", None)
            if created_at is not None:
                if created_at.tzinfo is not None:
                    created_at = created_at.astimezone()
                ts = created_at.strftime("%H:%M:%S")
            else:
                ts = "--:--:--"
            task_txt = (
                Text(ev.task_id, style=f"bold {_BRAND_PURPLE}")
                if ev.task_id
                else Text("—", style="#3f3f46")
            )
            tbl.add_row(
                ts,
                task_txt,
                self._format_event_label(ev.event_type),
                self._summarize_event_payload(ev.payload or {}) or "—",
            )
        return tbl

    # --- Report tab ---

    def _build_report_stories_table(self, proofs: dict[str, tuple[str, str]]) -> Table:
        st_tbl = _make_themed_table(show_lines=True)
        st_tbl.add_column("Story", width=8, no_wrap=True, style="bold #e4e4e7")
        st_tbl.add_column("Summary", ratio=2, style="#e4e4e7")
        st_tbl.add_column("Criteria", width=12, no_wrap=True, justify="center", style="#a1a1aa")
        st_tbl.add_column("Status", width=14, no_wrap=True)
        for story in self.active_stories:
            ac_ids = [ac.id for ac in story.acceptance_criteria]
            ac_passed = sum(1 for aid in ac_ids if proofs.get(aid, ("pending", ""))[0] == "passed")
            ac_failed = sum(1 for aid in ac_ids if proofs.get(aid, ("pending", ""))[0] == "failed")
            if ac_ids and ac_passed == len(ac_ids):
                st_txt = Text("✓ Verified", style="#a6e3a1")
            elif ac_failed:
                st_txt = Text("✗ Needs attention", style="#f38ba8")
            else:
                st_txt = Text("○ Pending", style="#a1a1aa")
            st_tbl.add_row(
                story.id,
                self._humanize_text(story.title),
                f"{ac_passed}/{len(ac_ids)}" if ac_ids else "0",
                st_txt,
            )
        return st_tbl

    def _build_report_tasks_table(self) -> Table:
        t_tbl = _make_themed_table(show_lines=False)
        t_tbl.add_column("Task", width=8, no_wrap=True, style="bold #e4e4e7")
        t_tbl.add_column("Title", ratio=2, style="#e4e4e7")
        t_tbl.add_column("Status", width=14, no_wrap=True)
        t_tbl.add_column("Owner", width=18, no_wrap=True, style="#a1a1aa")
        style_map = {
            TaskStatus.MERGED: "#a6e3a1",
            TaskStatus.VERIFIED: "#a6e3a1",
            TaskStatus.FAILED: "#f38ba8",
            TaskStatus.ESCALATED: "#f38ba8",
            TaskStatus.IN_PROGRESS: "#c4b5fd",
        }
        for task in self.active_tasks:
            st_label = task.status.value.replace("_", " ").capitalize()
            owner = task.model_name or task.claimed_by or "Unassigned"
            t_tbl.add_row(
                task.id,
                self._humanize_text(task.title),
                Text(st_label, style=style_map.get(task.status, "#a1a1aa")),
                self._humanize_text(owner),
            )
        return t_tbl

    def _build_report_gates_table(self) -> Table:
        g_tbl = _make_themed_table(show_lines=False)
        g_tbl.add_column("Stage", width=12, no_wrap=True, style="bold #e4e4e7")
        g_tbl.add_column("Target", width=10, no_wrap=True, style="#a1a1aa")
        g_tbl.add_column("Result", width=10, no_wrap=True)
        g_tbl.add_column("Outcome", ratio=1, style="#a1a1aa")
        stage_names = {
            GateType.DOR: "Ready",
            GateType.DOD: "Done",
            GateType.INTEGRATION: "Integration",
        }
        for g in self.active_gates:
            stage = stage_names.get(g.gate_type, g.gate_type.value.capitalize())
            res_txt = Text("✓ Passed", style="#a6e3a1") if g.passed else Text("✗ Failed", style="#f38ba8")
            outcome = (
                self._humanize_check_result(g.checks[-1])
                if g.checks
                else ("Passed" if g.passed else "Check did not pass")
            )
            g_tbl.add_row(stage, g.task_id or "Baseline", res_txt, outcome)
        return g_tbl

    def _build_report_summary_table(self, proofs: dict[str, tuple[str, str]]) -> Table:
        total_acs = len(proofs)
        passed_acs = sum(1 for st, _ in proofs.values() if st == "passed")
        total_tasks = len(self.active_tasks)
        merged_tasks = sum(1 for t in self.active_tasks if t.status == TaskStatus.MERGED)
        total_gates = len(self.active_gates)
        passed_gates = sum(1 for g in self.active_gates if g.passed)
        summary_tbl = _make_themed_table(show_lines=False)
        for col in ("User Stories", "Criteria Verified", "Tasks Delivered", "Quality Checks"):
            summary_tbl.add_column(col, justify="center", style="#e4e4e7")
        summary_tbl.add_row(
            str(len(self.active_stories)),
            f"{passed_acs}/{total_acs}" if total_acs else "0",
            f"{merged_tasks}/{total_tasks}" if total_tasks else "0",
            f"{passed_gates}/{total_gates}" if total_gates else "0",
        )
        return summary_tbl

    def _build_report_tab(self, active: RunRecord) -> RenderableType:
        """Render a plain, human-readable Agile delivery report using Rich tables."""
        hdr = Text()
        hdr.append(self._humanize_text(active.title or active.id), style="bold #f4f4f5")
        hdr.append("  ·  ", style="#52525b")
        hdr.append(active.profile.value.capitalize(), style="bold #c4b5fd")
        hdr.append("  ·  ", style="#52525b")
        hdr.append(
            active.status.value.replace("_", " ").capitalize(),
            style="#a6e3a1" if active.status == RunStatus.COMPLETED else "#a1a1aa",
        )
        proofs = self._resolve_ac_proofs(active)
        blocks: list[RenderableType] = [
            hdr,
            Rule(style="#8b5cf6"),
            Text("Delivery Summary", style="bold #c4b5fd"),
            self._build_report_summary_table(proofs),
        ]
        if self.active_stories:
            blocks.extend(
                [Text(""), Text("User Stories", style="bold #c4b5fd"), self._build_report_stories_table(proofs)]
            )
        if self.active_tasks:
            blocks.extend(
                [Text(""), Text("Tasks Delivered", style="bold #c4b5fd"), self._build_report_tasks_table()]
            )
        if self.active_gates:
            blocks.extend(
                [Text(""), Text("Quality Checks", style="bold #c4b5fd"), self._build_report_gates_table()]
            )
        return Group(*blocks)

    # --- Pull Request tab ---

    def _resolve_pr_details(self, pr_url: str) -> tuple[dict[str, Any] | None, str, bool]:
        """Return ``(data, error, loading)`` for a PR URL using the in-memory TTL cache."""
        now = time.monotonic()
        cached = self._pr_details_cache.get(pr_url)
        if self._injected_store is not None:
            if cached is None or now - cached[0] > 20.0:
                data, err = _fetch_github_pr_details(pr_url)
                self._pr_details_cache[pr_url] = (now, data, err)
            else:
                _, data, err = cached
            return data, err, False
        if cached is not None and now - cached[0] <= 20.0:
            return cached[1], cached[2], False
        if pr_url not in self._pr_fetch_inflight:
            self._pr_fetch_inflight.add(pr_url)

            async def _load_pr_async(u: str = pr_url) -> None:
                try:
                    d_res, e_res = await asyncio.to_thread(_fetch_github_pr_details, u)
                    self._pr_details_cache[u] = (time.monotonic(), d_res, e_res)
                finally:
                    self._pr_fetch_inflight.discard(u)
                    if self.is_mounted and self.active_tab == "pr":
                        self._render_live_board(force=True)

            self.run_worker(_load_pr_async(), exclusive=False)
        if cached is not None:
            return cached[1], cached[2], False
        return None, "", True

    @staticmethod
    def _classify_pr_check(chk: dict[str, Any]) -> tuple[str, Text]:
        name = str(chk.get("name") or chk.get("context") or chk.get("workflowName") or "check")
        conclusion = str(chk.get("conclusion") or chk.get("state") or "").upper()
        if conclusion in ("SUCCESS", "NEUTRAL", "SKIPPED"):
            bucket, glyph, g_style = "passed", "✓", "#a6e3a1"
        elif conclusion in ("FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED"):
            bucket, glyph, g_style = "failed", "✗", "#f38ba8"
        else:
            bucket, glyph, g_style = "pending", "○", "#f9e2af"
        row = Text()
        row.append(f"    {glyph} ", style=g_style)
        row.append(name[:70], style="#e4e4e7")
        row.append(f"  {conclusion.title() or 'Pending'}", style="#71717a")
        return bucket, row

    @classmethod
    def _build_pr_checks_blocks(cls, rollup: Any) -> list[RenderableType]:
        if not isinstance(rollup, list) or not rollup:
            return []
        counts = {"passed": 0, "failed": 0, "pending": 0}
        check_rows: list[RenderableType] = []
        for chk in rollup[:10]:
            if not isinstance(chk, dict):
                continue
            bucket, row = cls._classify_pr_check(chk)
            counts[bucket] += 1
            check_rows.append(row)
        sum_line = Text()
        sum_line.append("  Checks: ", style="#71717a")
        sum_line.append(f"{counts['passed']} passed", style="#a6e3a1")
        sum_line.append(f" · {counts['failed']} failed", style="#f38ba8" if counts["failed"] else "#52525b")
        sum_line.append(f" · {counts['pending']} pending", style="#f9e2af" if counts["pending"] else "#52525b")
        out: list[RenderableType] = [sum_line, *check_rows]
        if len(rollup) > 10:
            out.append(Text(f"    … +{len(rollup) - 10} more checks", style="#52525b"))
        return out

    @staticmethod
    def _build_pr_diff_meta_line(data: dict[str, Any]) -> Text:
        author = data.get("author")
        author_name = str(author.get("login") or "") if isinstance(author, dict) else str(author or "")
        meta = Text()
        meta.append("  ", style="#71717a")
        meta.append(f"{data.get('headRefName') or '?'} → {data.get('baseRefName') or '?'}", style="#a1a1aa")
        if author_name:
            meta.append("  ·  by ", style="#52525b")
            meta.append(author_name, style="#c4b5fd")
        additions, deletions, changed = data.get("additions"), data.get("deletions"), data.get("changedFiles")
        if additions is not None or deletions is not None:
            meta.append("  ·  ", style="#52525b")
            meta.append(f"+{additions or 0}", style="#a6e3a1")
            meta.append(f" -{deletions or 0}", style="#f38ba8")
            if changed is not None:
                meta.append(f"  ·  {changed} file(s)", style="#a1a1aa")
        return meta

    @staticmethod
    def _build_pr_status_line(data: dict[str, Any]) -> Text:
        mergeable = str(data.get("mergeable") or "").upper()
        merge_state = str(data.get("mergeStateStatus") or "").upper()
        review_decision = str(data.get("reviewDecision") or "").upper()
        status_bits = Text()
        status_bits.append("  Mergeability: ", style="#71717a")
        status_bits.append(
            f"{mergeable or 'UNKNOWN'}" + (f" ({merge_state})" if merge_state else ""),
            style="#a6e3a1" if mergeable == "MERGEABLE" else "#f9e2af",
        )
        if review_decision:
            status_bits.append("  ·  Review: ", style="#71717a")
            status_bits.append(review_decision.replace("_", " ").title(), style="#c4b5fd")
        if merged_at := str(data.get("mergedAt") or "").strip():
            status_bits.append("  ·  Merged: ", style="#71717a")
            status_bits.append(merged_at[:10], style="#a6e3a1")
        return status_bits

    @classmethod
    def _build_pr_metadata_blocks(cls, data: dict[str, Any]) -> list[RenderableType]:
        state = str(data.get("state") or "").upper()
        is_draft = bool(data.get("isDraft"))
        state_style = "#c4b5fd" if state == "MERGED" else ("#a6e3a1" if state == "OPEN" else "#f38ba8")
        title_line = Text()
        title_line.append(f"  #{data.get('number', '?')} ", style="bold #c4b5fd")
        title_line.append(str(data.get("title") or ""), style="bold #f4f4f5")
        title_line.append(f"  [{state}{' · DRAFT' if is_draft else ''}]", style=f"bold {state_style}")
        return [
            Padding(title_line, (1, 0, 0, 0)),
            cls._build_pr_diff_meta_line(data),
            cls._build_pr_status_line(data),
        ]

    def _build_pr_tab(self, active: RunRecord) -> RenderableType:
        """Render the linked GitHub Pull Request (live details) with browser/merge actions."""
        hdr = Text()
        hdr.append("Pull Request  ·  ", style="bold #a78bfa")
        hdr.append(active.title or active.id, style="bold #f4f4f5")
        pr_url = (active.pr_url or "").strip()
        blocks: list[RenderableType] = [hdr, Rule(style="#8b5cf6")]
        if not pr_url:
            blocks.append(
                Padding(Text("No pull request is linked to this run yet.", style="#71717a"), (1, 0, 0, 2))
            )
            blocks.append(
                Padding(
                    Text(
                        "Finish verification and merge tasks to open the PR automatically, "
                        "or run /pr to create it.",
                        style="#71717a",
                    ),
                    (0, 0, 0, 2),
                )
            )
            return Group(*blocks)

        url_line = Text()
        url_line.append("  URL  ", style="#71717a")
        url_line.append(pr_url, style="bold #60a5fa")
        blocks.append(url_line)

        data, err, loading = self._resolve_pr_details(pr_url)
        if loading:
            blocks.append(Padding(Text("  Loading PR details…", style="#71717a"), (1, 0, 0, 0)))
            return Group(*blocks)
        if data is None:
            blocks.append(
                Padding(
                    Text(f"  Could not load PR details: {err or 'unavailable'}", style="#f9e2af"),
                    (1, 0, 0, 0),
                )
            )
            blocks.append(
                Padding(Text("  Use Open PR below to view it in your browser.", style="#71717a"), (0, 0, 0, 0))
            )
            return Group(*blocks)

        blocks.extend(self._build_pr_metadata_blocks(data))
        blocks.extend(self._build_pr_checks_blocks(data.get("statusCheckRollup")))
        body = str(data.get("body") or "").strip()
        blocks.append(Rule(style="#3f3f46"))
        if body:
            if len(body) > 6000:
                body = body[:6000].rstrip() + "\n\n… (truncated — use Open PR for the full description)"
            blocks.append(Markdown(body))
        else:
            blocks.append(Text("No pull request description.", style="#71717a"))
        return Group(*blocks)

    async def _open_pr_in_browser(self, active: RunRecord | None = None) -> None:
        run = active or self._active_run()
        url = ((run.pr_url if run is not None else "") or "").strip()
        if not url:
            self._show(Text("No PR linked to this run yet.", style="#f38ba8"))
            return
        wb_mod = tui_attr("webbrowser", webbrowser)

        def _launch() -> bool:
            if sys.platform == "win32":
                opened = False
                with contextlib.suppress(Exception):
                    os.startfile(url)  # type: ignore[attr-defined]
                    opened = True
                if opened:
                    return True
            try:
                return bool(wb_mod.open(url, new=2))
            except Exception:  # noqa: BLE001
                return False

        ok = await asyncio.to_thread(_launch)
        self._show(
            Text(
                f"✓ Opened in browser: {url}" if ok else f"Could not open browser for: {url}",
                style="#a6e3a1" if ok else "#f38ba8",
            ),
            ttl=5.0,
        )
