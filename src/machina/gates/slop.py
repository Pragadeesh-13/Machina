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
        lines = [f"- {item}" for item in self.findings]
        return "\n".join(lines)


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
        inc = (
            1
            if isinstance(
                child,
                (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With, ast.AsyncWith),
            )
            else 0
        )
        best = max(best, _max_nesting(child, depth + inc))
    return best


def _is_prod_python_file(path: Path, wt: Path) -> bool:
    if not path.is_file() or path.suffix != ".py" or not path.is_relative_to(wt):
        return False
    rel_path = path.relative_to(wt)
    rel = rel_path.as_posix()
    if any(
        part in {".git", ".machina", ".venv", "__pycache__", "tests", "node_modules"}
        for part in rel_path.parts
    ):
        return False
    name = path.name.lower()
    return not (name.startswith("test_") or name.endswith("_test.py") or rel.startswith("tests/"))


def _resolve_target_python_files(
    worktree_path: Path, allowed_files: list[str] | None
) -> list[Path]:
    wt = worktree_path.resolve()
    candidates: list[Path] = []
    if allowed_files:
        for rel in allowed_files:
            clean = str(rel or "").strip().replace("\\", "/")
            while clean.startswith("./"):
                clean = clean[2:]
            clean = clean.lstrip("/")
            if not clean:
                continue
            if any(ch in clean for ch in ("*", "?", "[")):
                for matched in sorted(wt.glob(clean)):
                    resolved = matched.resolve()
                    if _is_prod_python_file(resolved, wt):
                        candidates.append(resolved)
                continue
            path = (wt / clean).resolve()
            if not path.is_relative_to(wt):
                continue
            if path.is_dir():
                for child in sorted(path.rglob("*.py")):
                    if _is_prod_python_file(child.resolve(), wt):
                        candidates.append(child.resolve())
            elif _is_prod_python_file(path, wt):
                candidates.append(path)
        return sorted(set(candidates))

    for path in sorted(wt.rglob("*.py")):
        resolved = path.resolve()
        if _is_prod_python_file(resolved, wt):
            candidates.append(resolved)
    return sorted(set(candidates))


_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def _changed_lines_for_file(wt: Path, rel: str, base_ref: str) -> set[int] | None:
    """Return 1-based added/modified line numbers in `rel` vs `base_ref`.

    Returns `None` if `base_ref` cannot be diffed (falls back to full-file scan).
    Returns an empty set if the file only had deletions or no changes.
    """
    try:
        untracked = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard", "--", rel],
            cwd=str(wt),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=10,
        )
        if untracked.returncode == 0 and untracked.stdout.strip():
            # Brand-new file: every line is added by this task.
            return None
        proc = subprocess.run(
            ["git", "diff", "--unified=0", base_ref, "--", rel],
            cwd=str(wt),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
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


def analyze_worktree_slop(
    worktree_path: Path,
    allowed_files: list[str] | None = None,
    *,
    thresholds: SlopThresholds | None = None,
    run_ruff: bool = True,
    base_ref: str | None = None,
) -> SlopReport:
    """Deterministically scan Python production files in `worktree_path` for AI code slop.

    When `base_ref` is supplied, restricts slop checks to lines/functions added or
    substantively modified relative to `base_ref`, avoiding false positives on
    untouched pre-existing code in large files.
    """
    cfg = thresholds or SlopThresholds()
    wt = worktree_path.resolve()
    py_files = _resolve_target_python_files(wt, allowed_files)
    if not py_files:
        return SlopReport(triggered=False, score=0, findings=[], metrics={"files_scanned": 0})

    changed_by_rel: dict[str, set[int] | None] = {}
    effective_py_files: list[Path] = []
    for pf in py_files:
        rel = pf.relative_to(wt).as_posix()
        if base_ref:
            cl = _changed_lines_for_file(wt, rel, base_ref)
            if cl is not None and not cl:
                # Pure deletion or unchanged file: cannot introduce new slop.
                continue
            changed_by_rel[rel] = cl
        else:
            changed_by_rel[rel] = None
        effective_py_files.append(pf)

    py_files = effective_py_files
    if not py_files:
        return SlopReport(triggered=False, score=0, findings=[], metrics={"files_scanned": 0})

    findings: list[str] = []
    code_lines = 0
    comment_lines = 0
    trigrams: list[tuple[str, str, str]] = []
    private_defs: list[tuple[str, str]] = []
    name_refs: Counter[str] = Counter()

    max_cc_seen = 0
    max_nesting_seen = 0
    max_func_lines_seen = 0
    high_cc_hits = 0
    deep_nesting_hits = 0
    god_func_hits = 0

    for pf in py_files:
        rel = pf.relative_to(wt).as_posix()
        changed_lines = changed_by_rel.get(rel)
        raw_text = pf.read_text(encoding="utf-8", errors="replace")
        raw_lines = raw_text.splitlines()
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
        for i in range(len(file_norm) - 2):
            trigrams.append((file_norm[i], file_norm[i + 1], file_norm[i + 2]))

        try:
            tree = ast.parse(raw_text)
        except SyntaxError:
            continue

        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                end_ln = node.end_lineno or node.lineno
                if changed_lines is not None:
                    touched_in_func = [
                        ln for ln in changed_lines if node.lineno <= ln <= end_ln
                    ]
                    if not touched_in_func:
                        continue
                    # Only flag a pre-existing function if its header was added or >=5 lines changed.
                    if node.lineno not in changed_lines and len(touched_in_func) < 5:
                        continue
                cc = _mccabe_cc(node)
                nest = _max_nesting(node)
                length = end_ln - node.lineno + 1
                max_cc_seen = max(max_cc_seen, cc)
                max_nesting_seen = max(max_nesting_seen, nest)
                max_func_lines_seen = max(max_func_lines_seen, length)
                if cc > cfg.max_cc:
                    high_cc_hits += 1
                    findings.append(
                        f"{rel}:{node.lineno} `{node.name}` has high cyclomatic complexity "
                        f"(CC={cc} > {cfg.max_cc}); extract focused helpers."
                    )
                if nest > cfg.max_nesting:
                    deep_nesting_hits += 1
                    findings.append(
                        f"{rel}:{node.lineno} `{node.name}` has deep nesting "
                        f"({nest} levels > {cfg.max_nesting}); flatten with guard clauses/early returns."
                    )
                if length > cfg.max_func_lines:
                    god_func_hits += 1
                    findings.append(
                        f"{rel}:{node.lineno} `{node.name}` is overly long "
                        f"({length} lines > {cfg.max_func_lines}); decompose into smaller functions."
                    )
                if (
                    node.name.startswith("_")
                    and not (node.name.startswith("__") and node.name.endswith("__"))
                    and not node.decorator_list
                    and (changed_lines is None or node.lineno in changed_lines)
                ):
                    private_defs.append((node.name, f"{rel}:{node.lineno}"))
            elif isinstance(node, ast.Name):
                name_refs[node.id] += 1
            elif isinstance(node, ast.Attribute):
                name_refs[node.attr] += 1

    # Check references across all non-hidden .py files in worktree so cross-file callers count
    for other in wt.rglob("*.py"):
        if other in py_files or any(
            part in {".git", ".machina", ".venv", "__pycache__", "node_modules"}
            for part in other.relative_to(wt).parts
        ):
            continue
        try:
            other_tree = ast.parse(other.read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(other_tree):
            if isinstance(node, ast.Name):
                name_refs[node.id] += 1
            elif isinstance(node, ast.Attribute):
                name_refs[node.attr] += 1

    zombies = sorted(
        f"{loc} `{name}`" for name, loc in private_defs if name_refs[name] == 0
    )
    if len(zombies) > cfg.max_zombie_helpers:
        for z in zombies:
            findings.append(f"Dead/unreferenced private helper: {z}; remove or wire it in.")

    tri_counts = Counter(trigrams)
    dup_blocks = sum(c - 1 for c in tri_counts.values() if c > 1)
    if dup_blocks > cfg.max_duplicate_3line_blocks:
        findings.append(
            f"Detected {dup_blocks} duplicated 3-line code clone block(s) "
            f"(limit {cfg.max_duplicate_3line_blocks}); extract shared helper logic."
        )

    comment_pct = round(100.0 * comment_lines / max(code_lines, 1), 1)
    comment_excess = comment_pct > cfg.max_comment_noise_pct
    if comment_excess:
        findings.append(
            f"High inline/block comment noise ({comment_pct}% > {cfg.max_comment_noise_pct}%); "
            "remove redundant comments that merely restate the code."
        )

    ruff_findings: list[str] = []
    if run_ruff:
        rel_args = [str(p.relative_to(wt)) for p in py_files]
        try:
            proc = subprocess.run(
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
                cwd=str(wt),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=15,
            )
            if proc.returncode != 0:
                for ln in (proc.stdout or "").splitlines():
                    clean_ln = ln.strip()
                    if not clean_ln or clean_ln.startswith(
                        ("Found ", "[*]", "No fixes", "All checks passed")
                    ):
                        continue
                    if base_ref:
                        m_rf = re.match(r"^(.+?):(\d+):\d+:", clean_ln)
                        if m_rf:
                            rf_rel = m_rf.group(1).replace("\\", "/")
                            rf_line = int(m_rf.group(2))
                            cl = changed_by_rel.get(rf_rel)
                            if cl is not None and rf_line not in cl:
                                continue
                    ruff_findings.append(clean_ln)
        except (OSError, subprocess.SubprocessError):
            pass

    if len(ruff_findings) > cfg.max_ruff_slop:
        for rf in ruff_findings[:8]:
            findings.append(f"Ruff slop finding: {rf}")

    score = (
        high_cc_hits * 3
        + deep_nesting_hits * 3
        + god_func_hits * 3
        + max(0, dup_blocks - cfg.max_duplicate_3line_blocks) * 2
        + len(zombies) * 2
        + len(ruff_findings) * 2
        + (2 if comment_excess else 0)
    )

    return SlopReport(
        triggered=bool(findings),
        score=score,
        findings=findings,
        metrics={
            "files_scanned": len(py_files),
            "code_lines": code_lines,
            "comment_noise_pct": comment_pct,
            "max_cc": max_cc_seen,
            "max_nesting": max_nesting_seen,
            "max_func_lines": max_func_lines_seen,
            "duplicate_3line_blocks": dup_blocks,
            "zombie_count": len(zombies),
            "ruff_slop_count": len(ruff_findings),
        },
    )
