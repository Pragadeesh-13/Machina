"""Deterministic Python AST + Ruff static slop gate for Machina task worktrees.

Runs in <1s with zero LLM involvement after a task passes Docker DoD + holdouts.
If any structural slop threshold is tripped, `sprint_graph` invokes a read-only
Slop Reviewer T3 thread and applies at most one bounded cleanup pass to Exec,
with deterministic rollback to the pre-cleanup green snapshot if tests fail or
slop does not decrease.
"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from machina.utils import normalize_rel_path

_IGNORED_PARTS = frozenset({".git", ".machina", ".venv", "__pycache__", "tests", "node_modules"})
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_RUFF_SKIP_PREFIXES = ("Found ", "[*]", "No fixes", "All checks passed")


@dataclass(frozen=True)
class SlopThresholds:
    max_cc: int = 15
    max_nesting: int = 4
    max_func_lines: int = 60
    max_duplicate_3line_blocks: int = 1
    max_zombie_helpers: int = 0
    max_ruff_slop: int = 0
    max_comment_noise_pct: float = 25.0


@dataclass(frozen=True)
class SlopReport:
    triggered: bool
    score: int
    findings: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)

    def format_summary(self) -> str:
        if not self.findings:
            return "No structural slop findings detected."
        return "\n".join(f"- {item}" for item in self.findings)


@dataclass
class _AstStats:
    max_cc: int = 0
    max_nesting: int = 0
    max_func_lines: int = 0
    high_cc_hits: int = 0
    deep_nesting_hits: int = 0
    god_func_hits: int = 0


@dataclass
class _ScanContext:
    cfg: SlopThresholds
    stats: _AstStats = field(default_factory=_AstStats)
    findings: list[str] = field(default_factory=list)
    private_defs: list[tuple[str, str]] = field(default_factory=list)
    name_refs: Counter[str] = field(default_factory=Counter)


def _mccabe_cc(node: ast.AST) -> int:
    cc = 1
    for child in ast.walk(node):
        if isinstance(
            child,
            (
                ast.If,
                ast.For,
                ast.AsyncFor,
                ast.While,
                ast.ExceptHandler,
                ast.With,
                ast.AsyncWith,
                ast.IfExp,
            ),
        ):
            cc += 1
        elif isinstance(child, ast.BoolOp):
            cc += len(child.values) - 1
        elif isinstance(child, ast.comprehension):
            cc += 1 + len(child.ifs)
    return cc


def _max_nesting(node: ast.AST, depth: int = 0) -> int:
    best = depth
    for child in ast.iter_child_nodes(node):
        inc = int(
            isinstance(
                child,
                (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With, ast.AsyncWith),
            )
        )
        best = max(best, _max_nesting(child, depth + inc))
    return best


def _is_prod_python_file(path: Path, wt: Path) -> bool:
    if not path.is_file() or path.suffix != ".py" or not path.is_relative_to(wt):
        return False
    rel_path = path.relative_to(wt)
    if any(part in _IGNORED_PARTS for part in rel_path.parts):
        return False
    name = path.name.lower()
    rel = rel_path.as_posix()
    return not (name.startswith("test_") or name.endswith("_test.py") or rel.startswith("tests/"))


def _expand_allowed_entry(wt: Path, clean: str) -> list[Path]:
    if any(ch in clean for ch in ("*", "?", "[")):
        return [
            resolved
            for matched in sorted(wt.glob(clean))
            if _is_prod_python_file(resolved := matched.resolve(), wt)
        ]
    path = (wt / clean).resolve()
    if not path.is_relative_to(wt):
        return []
    if path.is_dir():
        return [
            resolved
            for child in sorted(path.rglob("*.py"))
            if _is_prod_python_file(resolved := child.resolve(), wt)
        ]
    return [path] if _is_prod_python_file(path, wt) else []


def _resolve_target_python_files(
    worktree_path: Path, allowed_files: list[str] | None
) -> list[Path]:
    wt = worktree_path.resolve()
    candidates: list[Path] = []
    if allowed_files:
        for rel in allowed_files:
            clean = normalize_rel_path(rel)
            if clean:
                candidates.extend(_expand_allowed_entry(wt, clean))
        return sorted(set(candidates))

    for path in sorted(wt.rglob("*.py")):
        resolved = path.resolve()
        if _is_prod_python_file(resolved, wt):
            candidates.append(resolved)
    return sorted(set(candidates))


_SUBPROCESS_KWARGS: dict[str, Any] = {
    "stdin": subprocess.DEVNULL,
    "capture_output": True,
    "text": True,
    "encoding": "utf-8",
    "errors": "replace",
}


def _run_subprocess(
    cmd: list[str], *, cwd: Path, timeout: int
) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(cmd, cwd=str(cwd), timeout=timeout, check=False, **_SUBPROCESS_KWARGS)
    except (OSError, subprocess.SubprocessError):
        return None


def _changed_lines_for_file(wt: Path, rel: str, base_ref: str) -> set[int] | None:
    """Return 1-based added/modified line numbers in `rel` vs `base_ref`."""
    untracked = _run_subprocess(
        ["git", "ls-files", "--others", "--exclude-standard", "--", rel],
        cwd=wt,
        timeout=10,
    )
    if untracked is None or (untracked.returncode == 0 and untracked.stdout.strip()):
        return None
    proc = _run_subprocess(
        ["git", "diff", "--unified=0", base_ref, "--", rel],
        cwd=wt,
        timeout=10,
    )
    if proc is None or proc.returncode != 0:
        return None
    changed: set[int] = set()
    for line in (proc.stdout or "").splitlines():
        m = _HUNK_RE.match(line)
        if not m:
            continue
        start = int(m.group(1))
        count = int(m.group(2)) if m.group(2) is not None else 1
        if count > 0:
            changed.update(range(start, start + count))
    return changed


def _filter_changed_files(
    wt: Path, py_files: list[Path], base_ref: str | None
) -> tuple[list[Path], dict[str, set[int] | None]]:
    changed_by_rel: dict[str, set[int] | None] = {}
    effective: list[Path] = []
    for pf in py_files:
        rel = pf.relative_to(wt).as_posix()
        if base_ref:
            cl = _changed_lines_for_file(wt, rel, base_ref)
            if cl is not None and not cl:
                continue
            changed_by_rel[rel] = cl
        else:
            changed_by_rel[rel] = None
        effective.append(pf)
    return effective, changed_by_rel


def _scan_file_lines(
    raw_lines: list[str], changed_lines: set[int] | None
) -> tuple[int, int, list[tuple[str, str, str]]]:
    code_lines = 0
    comment_lines = 0
    file_norm: list[str] = []
    for idx_ln, ln in enumerate(raw_lines, start=1):
        if changed_lines is not None and idx_ln not in changed_lines:
            continue
        s = ln.strip()
        if not s:
            continue
        if s.startswith("#"):
            comment_lines += 1
            continue
        code_lines += 1
        if "#" in s and not ('"#' in s or "'#" in s):
            comment_lines += 1
        norm = re.sub(r"\s+", " ", s)
        if len(norm) >= 16 and not norm.startswith(("import ", "from ", '"""', "'''")):
            file_norm.append(norm)
    trigrams = [
        (file_norm[i], file_norm[i + 1], file_norm[i + 2])
        for i in range(len(file_norm) - 2)
    ]
    return code_lines, comment_lines, trigrams


def _is_function_touched(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    end_ln: int,
    changed_lines: set[int] | None,
) -> bool:
    if changed_lines is None:
        return True
    touched = [ln for ln in changed_lines if node.lineno <= ln <= end_ln]
    return bool(touched) and (node.lineno in changed_lines or len(touched) >= 5)


def _is_private_helper_def(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    changed_lines: set[int] | None,
) -> bool:
    is_dunder = node.name.startswith("__") and node.name.endswith("__")
    if not node.name.startswith("_") or is_dunder or node.decorator_list:
        return False
    return changed_lines is None or node.lineno in changed_lines


def _inspect_function_node(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    rel: str,
    changed_lines: set[int] | None,
    ctx: _ScanContext,
) -> None:
    end_ln = node.end_lineno or node.lineno
    if not _is_function_touched(node, end_ln, changed_lines):
        return

    cc = _mccabe_cc(node)
    nest = _max_nesting(node)
    length = end_ln - node.lineno + 1
    ctx.stats.max_cc = max(ctx.stats.max_cc, cc)
    ctx.stats.max_nesting = max(ctx.stats.max_nesting, nest)
    ctx.stats.max_func_lines = max(ctx.stats.max_func_lines, length)

    if cc > ctx.cfg.max_cc:
        ctx.stats.high_cc_hits += 1
        ctx.findings.append(
            f"{rel}:{node.lineno} `{node.name}` has high cyclomatic complexity "
            f"(CC={cc} > {ctx.cfg.max_cc}); extract focused helpers."
        )
    if nest > ctx.cfg.max_nesting:
        ctx.stats.deep_nesting_hits += 1
        ctx.findings.append(
            f"{rel}:{node.lineno} `{node.name}` has deep nesting "
            f"({nest} levels > {ctx.cfg.max_nesting}); flatten with guard clauses/early returns."
        )
    if length > ctx.cfg.max_func_lines:
        ctx.stats.god_func_hits += 1
        ctx.findings.append(
            f"{rel}:{node.lineno} `{node.name}` is overly long "
            f"({length} lines > {ctx.cfg.max_func_lines}); decompose into smaller functions."
        )
    if _is_private_helper_def(node, changed_lines):
        ctx.private_defs.append((node.name, f"{rel}:{node.lineno}"))


def _record_name_ref(node: ast.AST, name_refs: Counter[str]) -> None:
    if isinstance(node, ast.Name):
        name_refs[node.id] += 1
    elif isinstance(node, ast.Attribute):
        name_refs[node.attr] += 1


def _scan_file_ast(
    rel: str,
    raw_text: str,
    changed_lines: set[int] | None,
    ctx: _ScanContext,
) -> None:
    try:
        tree = ast.parse(raw_text)
    except SyntaxError:
        return
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _inspect_function_node(node, rel, changed_lines, ctx)
        else:
            _record_name_ref(node, ctx.name_refs)


def _collect_cross_file_refs(
    wt: Path, scanned_files: set[Path], name_refs: Counter[str]
) -> None:
    for other in wt.rglob("*.py"):
        if other in scanned_files:
            continue
        if any(part in _IGNORED_PARTS for part in other.relative_to(wt).parts):
            continue
        try:
            other_tree = ast.parse(other.read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(other_tree):
            _record_name_ref(node, name_refs)


def _run_ruff_slop_check(
    wt: Path,
    py_files: list[Path],
    base_ref: str | None,
    changed_by_rel: dict[str, set[int] | None],
) -> list[str]:
    rel_args = [str(p.relative_to(wt)) for p in py_files]
    proc = _run_subprocess(
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            "--select",
            "F,B,SIM,PIE,PERF,RET,UP,C90",
            "--output-format",
            "concise",
            *rel_args,
        ],
        cwd=wt,
        timeout=15,
    )
    if proc is None or proc.returncode == 0:
        return []

    ruff_findings: list[str] = []
    for ln in (proc.stdout or "").splitlines():
        clean_ln = ln.strip()
        if not clean_ln or clean_ln.startswith(_RUFF_SKIP_PREFIXES):
            continue
        if base_ref:
            m_rf = re.match(r"^(.+?):(\d+):\d+:", clean_ln)
            if m_rf:
                cl = changed_by_rel.get(m_rf.group(1).replace("\\", "/"))
                if cl is not None and int(m_rf.group(2)) not in cl:
                    continue
        ruff_findings.append(clean_ln)
    return ruff_findings


def _finalize_slop_report(
    *,
    ctx: _ScanContext,
    files_scanned: int,
    code_lines: int,
    comment_lines: int,
    trigrams: list[tuple[str, str, str]],
    ruff_findings: list[str],
) -> SlopReport:
    zombies = sorted(
        f"{loc} `{name}`" for name, loc in ctx.private_defs if ctx.name_refs[name] == 0
    )
    if len(zombies) > ctx.cfg.max_zombie_helpers:
        ctx.findings.extend(
            f"Dead/unreferenced private helper: {z}; remove or wire it in." for z in zombies
        )

    dup_blocks = sum(c - 1 for c in Counter(trigrams).values() if c > 1)
    if dup_blocks > ctx.cfg.max_duplicate_3line_blocks:
        ctx.findings.append(
            f"Detected {dup_blocks} duplicated 3-line code clone block(s) "
            f"(limit {ctx.cfg.max_duplicate_3line_blocks}); extract shared helper logic."
        )

    comment_pct = round(100.0 * comment_lines / max(code_lines, 1), 1)
    comment_excess = comment_pct > ctx.cfg.max_comment_noise_pct
    if comment_excess:
        ctx.findings.append(
            f"High inline/block comment noise ({comment_pct}% > {ctx.cfg.max_comment_noise_pct}%); "
            "remove redundant comments that merely restate the code."
        )

    if len(ruff_findings) > ctx.cfg.max_ruff_slop:
        ctx.findings.extend(f"Ruff slop finding: {rf}" for rf in ruff_findings[:8])

    score = (
        (ctx.stats.high_cc_hits + ctx.stats.deep_nesting_hits + ctx.stats.god_func_hits) * 3
        + max(0, dup_blocks - ctx.cfg.max_duplicate_3line_blocks) * 2
        + (len(zombies) + len(ruff_findings)) * 2
        + (2 if comment_excess else 0)
    )
    return SlopReport(
        triggered=bool(ctx.findings),
        score=score,
        findings=ctx.findings,
        metrics={
            "files_scanned": files_scanned,
            "code_lines": code_lines,
            "comment_noise_pct": comment_pct,
            "max_cc": ctx.stats.max_cc,
            "max_nesting": ctx.stats.max_nesting,
            "max_func_lines": ctx.stats.max_func_lines,
            "duplicate_3line_blocks": dup_blocks,
            "zombie_count": len(zombies),
            "ruff_slop_count": len(ruff_findings),
        },
    )


def analyze_worktree_slop(
    worktree_path: Path,
    allowed_files: list[str] | None = None,
    *,
    thresholds: SlopThresholds | None = None,
    run_ruff: bool = True,
    base_ref: str | None = None,
) -> SlopReport:
    """Deterministically scan Python production files in `worktree_path` for AI code slop."""
    ctx = _ScanContext(cfg=thresholds or SlopThresholds())
    wt = worktree_path.resolve()
    py_files, changed_by_rel = _filter_changed_files(
        wt, _resolve_target_python_files(wt, allowed_files), base_ref
    )
    if not py_files:
        return SlopReport(triggered=False, score=0, findings=[], metrics={"files_scanned": 0})

    code_lines = 0
    comment_lines = 0
    trigrams: list[tuple[str, str, str]] = []
    for pf in py_files:
        rel = pf.relative_to(wt).as_posix()
        changed_lines = changed_by_rel.get(rel)
        raw_text = pf.read_text(encoding="utf-8", errors="replace")
        c_ln, cm_ln, file_tris = _scan_file_lines(raw_text.splitlines(), changed_lines)
        code_lines += c_ln
        comment_lines += cm_ln
        trigrams.extend(file_tris)
        _scan_file_ast(rel, raw_text, changed_lines, ctx)

    _collect_cross_file_refs(wt, set(py_files), ctx.name_refs)
    ruff_findings = (
        _run_ruff_slop_check(wt, py_files, base_ref, changed_by_rel) if run_ruff else []
    )
    return _finalize_slop_report(
        ctx=ctx,
        files_scanned=len(py_files),
        code_lines=code_lines,
        comment_lines=comment_lines,
        trigrams=trigrams,
        ruff_findings=ruff_findings,
    )
