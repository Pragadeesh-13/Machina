# Benchmark: Deterministic LangGraph vs. LLM-Orchestrated T3 Execution

**Date:** 2026-12-25  
**Branch:** `feat/langgraph-t3-orchestration`  
**Target Repo:** `Test_Projects/greeting-kit` (`main` @ `cf36d0e`)  
**Provider / Model:** Hydrogen Only (`antigravity_2`) · Gemini Helium (`gemini-helium`, `thought_level=medium`)  
**Docker Gates:** `ruff check --ignore EXE002 .`, `pytest -q`, `pytest /holdouts` (`machina-dev:latest`, `--network none`)

---

## Benchmark Task

Both modes executed the exact same 2-module feature specification designed to split into two independent Wave 0 tasks (`T1` and `T2`) with non-overlapping `allowed_files` and concrete edge cases:

1. **`greeting_kit.text.format_salutation(name: str, formal: bool = False) -> str`** (`src/greeting_kit/text.py`, `tests/test_text.py`)
   - Collapse whitespace via `normalize_whitespace`.
   - Default empty/whitespace-only names to `'there'` (`formal=False`) or `'Guest'` (`formal=True`).
   - Return `'Hello, <name>!'` when `formal=False` and `'Dear <name>,'` when `formal=True`.
2. **`greeting_kit.badges.format_badge(label: str, count: int) -> str`** (`src/greeting_kit/badges.py`, `tests/test_badges.py`)
   - Strip `label` and raise `ValueError` if empty.
   - Raise `ValueError` if `count < 0`.
   - Return `'<label> (0)'` when `count == 0`, `'<label> (99+)'` when `count > 99`, and `'<label> (<count>)'` otherwise.

### Modes Compared

- **Mode A — Deterministic LangGraph (`machina orchestrate`):** `sprint_graph.py` owns planning, approval, Tester + Exec fan-out (`max_parallel=2`), Docker DoD verification, bounded retries, escalation, merge gating, and worker state tracking (`orchestrator_workers`). Each T3 thread receives a single-role prompt (`t3_prompts.py`) and never orchestrates.
- **Mode B — LLM-Orchestrated (TUI/MCP flow):** Mirrors `tui.py` — a Plan thread runs a streaming multi-subagent planning pipeline, resumes on the warm Plan thread as Tester after approval, and an Exec thread orchestrates child subagents via MCP tools (`machina_claim_task`, `machina_report_status`, `machina_verify_task`, `machina_merge_task`, `machina_log_output`).

---

## Round 1: Failure-Path Discovery (Before Per-Task Holdout Scoping)

Both runs (`run-cmp-langgraph` and `run-cmp-llm`) cleanly planned `T1` and `T2` and implemented both helpers inside isolated worktrees with `scope_warnings: []`. However, **both runs hit a pre-existing Machina platform bug**:

- `evaluate_dod` mounted the entire `/holdouts` directory (`test_t1_acceptance.py` + `test_t2_acceptance.py`) against each isolated task worktree.
- `T1` failed pytest collection (`exit 2`) on `test_t2_acceptance.py` (`ModuleNotFoundError: No module named 'greeting_kit.badges'`).
- `T2` failed pytest collection (`exit 2`) on `test_t1_acceptance.py` (`ImportError: cannot import name 'format_salutation'`).

### Round 1 Comparison

| Metric | Mode A: LangGraph (`run-cmp-langgraph`) | Mode B: LLM-Orchestrated (`run-cmp-llm`) |
| :--- | :--- | :--- |
| **Total wall time** | **164.6s** (2m 45s) — *incl. 6 Docker runs* | **314.6s** (5m 15s) — *only 2 Docker runs* |
| **Plan phase** | ~80s (2 messages) | **149.5s** (10 messages, 14 `fast_status` calls) |
| **Task claim fan-out** | **6 ms apart** (`06:59:27.051` / `06:59:27.057`) | **12.8s apart** (`07:05:07.04` / `07:05:19.87`) |
| **Retries executed** | **3/3** on `T1`, **3/3** on `T2` | **1/3** on `T1`, **1/3** on `T2` |
| **Final Postgres state** | Clean terminal state: run=`failed`, `T1`=`escalated`, `T2`=`escalated` | **Zombie state:** run stuck in `running`, `T1`/`T2` stuck in `in_progress` |
| **Failure diagnosis** | Blindly burned all 3 retries on an unfixable gate error | Recognized the cross-task holdout scoping bug on attempt 1 and posted a clear diagnostic via `machina_log_output` |

### Platform Fix Applied Between Rounds

- **`src/machina/engine.py` (`submit_holdouts`, `merge_task`):** Persist `holdouts_by_task` mapping in `baseline_metrics` and scope intermediate integration checks to tasks merged so far (running the full `/holdouts` suite once the final task merges).
- **`src/machina/gates/dod.py` (`evaluate_dod`):** During per-task `GateType.DOD`, stage an ephemeral read-only scoped holdouts directory containing only shared support files (e.g. `conftest.py`) plus the task's matched holdout test files, then clean it up in `finally`. During final `GateType.INTEGRATION`, mount the full `/holdouts` directory.
- **Additional orchestration fixes applied on this branch:**
  - Serialized `baseline_metrics` writes in `sprint_graph.py` via `metrics_lock` to prevent concurrent superstep clobbering.
  - Cleared stale `escalated_tasks` and `error` after a `--resume retry` succeeds in `sprint_graph.py` and `t3_orchestrator.py`.
  - Added `await store.setup()` and non-zero exit codes on `failed`/`aborted` in `machina run --engine t3` (`cli.py`).

---

## Round 2: Green End-to-End Comparison (After Holdout Scoping Fix)

With per-task holdout scoping in place, both runs (`run-cmp2-langgraph` and `run-cmp2-llm`) completed **100% green on attempt 1** (`pass@1 = 100%`, both tasks merged, full integration holdout suite passed).

| Metric | Mode A: LangGraph (`run-cmp2-langgraph`) | Mode B: LLM-Orchestrated (`run-cmp2-llm`) | Delta |
| :--- | :--- | :--- | :--- |
| **Total wall time** | **129.3s** (2m 09s) | **322.2s** (5m 22s) | **LangGraph 2.49× faster** |
| **Plan phase** | **~74s** (1 thread, 2 messages) | **184.8s** (streaming subagents, 11 messages, 14 `fast_status` calls) | **LangGraph 2.5× faster** |
| **Exec + Tester + Verify + Merge** | **50.4s** (`T1` merged in 37.2s, `T2` in 50.4s) | **136.7s** (parent startup + subagent fan-out + `report_status` loops) | **LangGraph 2.7× faster** |
| **Task claim fan-out skew** | **6 ms** (`07:18:56.968` / `07:18:56.974`) | **983 ms** (`07:23:50.814` / `07:23:51.797`, after ~45s parent startup) | Instant vs ~45s parent lag |
| **Pass@1 / Attempts** | 100% (`T1`: 1/1, `T2`: 1/1) | 100% (`T1`: 1/1, `T2`: 1/1) | Tie |
| **Output code diff** | `4 files changed, 92 insertions(+), 1 deletion(-)` | `4 files changed, 92 insertions(+), 1 deletion(-)` | Identical size & quality |
| **Top-level T3 threads** | **4** (Plan, Tester, Exec T1, Exec T2) | **2** (Plan reused as Tester + Exec parent with hidden child subagents) | More top-level threads in A, fewer nested turns |
| **Top-level T3 messages** | **8 total** (2 per thread) | **15 total** (11 Plan/Tester + 4 Exec, plus child subagent turns) | ~2× fewer orchestration turns |
| **Structured telemetry** | Native `orchestrator_workers` registry (thread IDs, worktrees, attempts, `merged_sha`) | Empty `orchestrator_workers`; depends on LLM calling `fast_status` / `report_status` | Deterministic vs best-effort |
| **Integration branch** | `feat/add-salutation-and-badge-helpers` | `feat/add-salutation-and-badge-helpers-2` | Both clean |

---

## Key Takeaways

1. **Deterministic orchestration is ~2.5× faster end-to-end** on the exact same model (`gemini-helium`, `medium`), producing identical 92-line code quality in **2m 09s** vs **5m 22s**. Removing prompt-driven multi-subagent choreography cut both planning (~74s vs 184.8s) and execution (50.4s vs 136.7s) by more than half.
2. **State-machine hygiene eliminates zombie runs.** Under failure (Round 1), LangGraph deterministically enforced `max_retries=3`, escalated `T1`/`T2`, and marked the run `failed`. LLM-orchestrated execution exited early with `exec_status=completed`, leaving Postgres stuck in `run=running` and `T1/T2=in_progress`.
3. **Observability and protocol compliance come for free.** LangGraph records every thread ID, worktree, attempt, verification result, and merge SHA in code without relying on LLMs to remember MCP tool names or `worker="..."` labels.
4. **LLM-orchestrated's one edge: adaptive failure detection.** In Round 1, Mode B recognized on attempt 1 that a pytest collection error for a sibling module wasn't fixable by editing `T1`, saving retries 2 and 3.

### Recommended Next Improvements

- **Short-circuit repeated systemic failures in `sprint_graph.py`:** If consecutive Docker verification attempts produce the exact same collection/infrastructure error (e.g. `exit 2` with identical sanitized trace), escalate immediately instead of burning remaining retries.
- **Wire the TUI to launch `run_t3_sprint`:** Currently `tui.py` only interrupts orchestrator threads on abort; invoking `run_t3_sprint` directly from the TUI would bring the 2.5× speedup and deterministic guarantees to interactive users.
