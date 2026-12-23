# Code Quality & Reliability Benchmarks: Without Machina vs With Machina

## 1. Edge-Case Reliability Across Model Tiers (No Self-Grading)

![Edge-case reliability across model tiers: with vs without Machina](model-tier-reliability.svg)

Controlled 6-worktree test on **2026-12-23** at base commit `5d2c2c9` implementing `select_runnable_tasks(tasks, *, max_parallel=4, allow_file_overlap=False)` in `src/machina/gates/dag.py` against 12 hidden holdout cases:

| Model Tier | Without Machina (Self-Graded) | With Machina (Contract + Holdout Gate) | Gain |
| :--- | :---: | :---: | :---: |
| **Flash-Lite** | **25%** (`3/12`, self-graded pass) | **100%** (`12/12`) | **+75 pts** |
| **Flash** | **25%** (`3/12`, self-graded pass) | **100%** (`12/12`) | **+75 pts** |
| **Neon (Frontier)** | **75%** (`9/12`, self-graded pass) | **100%** (`12/12`) | **+25 pts** |

> **Methodological disclosure:** In this benchmark, the Without-Machina arms received only the natural-language user prompt (no interface contract), whereas the With-Machina arms received the Machina Planner's interface contract (without seeing the hidden holdout tests). This isolates the combined effect of upfront contract specification + No Self-Grading holdout verification.

## 2. Full-Feature Architectural & Maintainability Benchmark (`run-06c3f9fb`)

![Code quality comparison: without Machina vs with Machina](code-quality-comparison.svg)

Controlled head-to-head comparison of **code quality** on a real, multi-subsystem feature — **zero-command TUI setup** — starting from the exact same base commit (`d3895c3`) and the exact same user prompt:

> Make Machina setup zero-command in the TUI: auto-create `.machina/config.yaml` on TUI launch when missing, auto-start PostgreSQL and initialize the schema without requiring a repository `docker-compose.yml`, and auto-select the T3 provider/model from the catalog when unset. No manual `init` or `db-init` should be needed. Add focused regression tests.

## Experimental setup

- **Base commit:** `d3895c3` (identical starting tree for both arms).
- **Without Machina (Baseline):** A fresh coding agent in an isolated detached Git worktree at `d3895c3`, given only the prompt above with no Machina MCP tools, no planning contract, no hidden holdouts, and no Docker gates.
- **With Machina (`run-06c3f9fb` → `d6fcb29`):** The same prompt executed through Machina's standard lifecycle (4 user stories, 13 acceptance criteria, interface contract, 5-task DAG, isolated per-task worktrees, Docker-only DoD + read-only `:ro` holdout gates).
- **Evaluation:** Both resulting trees were evaluated identically via:
  1. An unbiased **10-case black-box behavioral test suite** exercising `MachinaTUI` end-to-end (no assumptions about internal module or helper names).
  2. **AST structural & complexity analysis** (McCabe cyclomatic complexity, function length, module separation, monolith growth).
  3. **Test suite & static analysis** (`ruff check --ignore EXE002 .`, new test count, test-to-code ratio, existing test churn).

## Head-to-head code quality results

| Code Quality Dimension | Without Machina (Baseline) | With Machina (`run-06c3f9fb`) | Delta |
| :--- | :---: | :---: | :---: |
| **Black-box behavioral pass rate** (10 end-to-end edge cases) | **90%** (`9/10`) | **100%** (`10/10`) | **+10 pts** |
| **Dedicated production modules created** | `0` (added into existing files) | **`2`** (`repo_setup.py`, `postgres_bootstrap.py`) | **+2 modules** |
| **Net lines added to monolithic `tui.py`** | `+104` (`+145 / -41`) | **`+38`** (`+96 / -58`) | **−63.5% bloat** |
| **Avg cyclomatic complexity** (new top-level prod functions) | `8.60` (`40%` > CC 10) | **`6.18`** (`9.1%` > CC 10) | **−28.1% complexity** |
| **Avg / max function length** (new top-level prod functions) | `29.8` / `94` lines | **`16.4` / `50` lines** | **−45.0% avg / −46.8% max** |
| **New offline regression tests** | `5` tests (`+247` lines) | **`24` tests** (`+608` lines) | **4.8× more tests** |
| **Test-to-production line ratio** | `0.95×` | **`1.73×`** | **+81.8% ratio** |
| **Dedicated test modules / existing test files modified** | `0` new / `3` modified | **`3` new / `0` modified** | **0 existing test churn** |
| **Ruff lint (`ruff check --ignore EXE002 .`)** | Passed (`0` errors) | Passed (`0` errors) | Parity |

## Key quality findings

1. **Caught backward-compatibility bug (`9/10` vs `10/10`):** On the black-box behavioral suite, the baseline implementation passed 9 of 10 cases but failed `test_b10_uses_repo_compose_when_present` — it bypassed a repository's existing `docker-compose.yml` and launched a standalone `machina-postgres` container instead of running `docker compose up -d`. Machina's upfront ACs and hidden holdouts explicitly caught and enforced both paths (`10/10`).
2. **Cleaner modular architecture (`−63.5%` monolith growth):** Without an upfront interface contract and task DAG, the baseline agent placed 145 new lines directly into the 7,400-line `src/machina/tui.py` and 102 lines into `docker_runner.py` (including a 94-line `ensure_postgres_container` function). Machina decomposed the work into two focused modules (`repo_setup.py` and `postgres_bootstrap.py`) and kept `tui.py` to thin wiring (`+38` net lines).
3. **Lower complexity & smaller functions (`−28.1%` CC, `−45.0%` length):** New top-level production functions (excluding nested helpers like `_invoke` to avoid double-counting) averaged McCabe complexity `6.18` and `16.4` lines with Machina versus `8.60` and `29.8` lines without Machina. Note that existing `tui.py` wiring method `_resolve_initial_t3_model` grew from CC 6 → 13 during integration, and `run-06c3f9fb` took 5 integration-check attempts before landing green.
4. **4.8× deeper regression coverage (`24` vs `5` tests):** Machina produced 24 focused offline unit/TUI tests across 3 dedicated test modules (`test_repo_setup.py`, `test_postgres_bootstrap.py`, `test_tui_zero_command.py`) without modifying any existing test file, whereas the baseline wrote 5 tests and modified 3 existing test files (`test_config.py`, `test_docker_runner.py`, `test_tui.py`).

> **Scope note:** This is a controlled comparison on one real multi-module feature (`d3895c3`, 2026-12-23). Both arms produced working, lint-clean code; the measurable advantage of Machina showed up in edge-case preservation, architectural modularity, lower function complexity, and regression test depth. Raw machine-readable metrics are in [`docs/evidence/code-quality-benchmark.json`](code-quality-benchmark.json).
