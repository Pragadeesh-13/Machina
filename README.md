# Machina

**Local-first, deterministic Software Factory Control Plane for LLM coding agents.**

Machina turns a feature request, bug report, or optimization goal into a reviewed plan, isolated Git worktrees, Docker-only verification gates, and merge-ready pull requests with traceable acceptance-criteria proofs.

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python">
  <img src="https://img.shields.io/badge/PostgreSQL-4169E1?logo=postgresql&logoColor=white" alt="PostgreSQL">
  <img src="https://img.shields.io/badge/LangGraph-1C3C3C?logo=langchain&logoColor=white" alt="LangGraph">
  <img src="https://img.shields.io/badge/FastMCP-8B5CF6" alt="FastMCP">
  <img src="https://img.shields.io/badge/Docker-2496ED?logo=docker&logoColor=white" alt="Docker">
</p>

## What Machina Does

- **Plans like an Agile team** — stories, Given/When/Then acceptance criteria, interface contract, task DAG, and hidden holdout tests.
- **Keeps humans in control** — plan review and confirmation in the TUI before any implementation begins.
- **No self-grading** — hidden holdouts live outside worktrees and are mounted read-only (`:ro`) into Docker.
- **Executes safely** — every task runs in its own Git worktree; failures return a sanitized trace for bounded retries or human escalation.
- **Verifies deterministically** — lint, typecheck, unit tests, holdouts, and benchmark deltas run inside Docker, not just in the agent's head.
- **Delivers proof** — topological merge queue, integration checks, AC traceability report, PR details, and demo video capture.
- **Works zero-command** — first TUI launch auto-creates `.machina/config.yaml`, starts PostgreSQL, initializes schema, and selects a T3 provider/model.
- **Fast Mode** — skip planning/gates for quick bursts while keeping live status, diffs, and a run record.

## Demo — Latest Full Run

Real Machina TUI footage from `run-b5173651` (`slugify_title` feature, 2026-12-24): **1 story, 9/9 ACs, 2/2 tasks merged, 14 tests green, all Docker gates passed**. Raw recording is in the gitignored `.machina/recordings/machina-full-run-demo-2026-12-24.mp4` (16m 43s, 2560×1440). GIFs are resized/palette-optimized clips; exact ranges are in [`docs/assets/README.md`](docs/assets/README.md).

### 1. Request → live planning

![Entering a feature request in the Machina TUI and watching live planning](docs/assets/machina-run-request-planning.gif)

*New Run → paste request → Feature selected → planning starts · 4× speed, 14s.*

### 2. Plan review → confirm

![Reviewing Stories & ACs, DoR & DoD, and Events before clicking Confirm](docs/assets/machina-run-plan-review.gif)

*Overview, Stories & ACs, DoR & DoD, Events, then Confirm dispatch · 10× speed, 19.5s.*

### 3. Executor → Docker DoD verification

![Executor implementing T1, live AC proofs ticking, Docker verification, and merge](docs/assets/machina-run-executor-verification.gif)

*T1 implementation, live AC proof updates, Docker DoD + `:ro` holdouts, merge · 10× speed, 16s.*

### 4. Completed run → tabs & summary

![Completed run, tab tour, and scrollable final Markdown summary](docs/assets/machina-run-complete-summary.gif)

*T2 verification/merge, completed overview, tab tour, and final summary · 10× speed, 15s.*

## Benchmarks: Without Machina vs With Machina

<details open>
<summary><strong>Benchmark charts</strong></summary>

![Edge-case reliability (budget/mid models)](docs/evidence/graph-edge-budget.svg)
![Edge-case reliability (frontier model)](docs/evidence/graph-edge-frontier.svg)
![Full-feature correctness](docs/evidence/graph-correctness.svg)
![Code modularity](docs/evidence/graph-modularity.svg)
![Simple/clean functions (low complexity)](docs/evidence/graph-simplicity.svg)
![Test coverage depth](docs/evidence/graph-test-depth.svg)
![Per-request token and cost savings](docs/evidence/graph-token-savings.svg)
![Unit test depth (fresh LangGraph run)](docs/evidence/graph-langgraph-test-depth.svg)
![Orchestration speed (LangGraph vs LLM)](docs/evidence/graph-langgraph-speed.svg)

</details>

### 1. Edge-Case Reliability (Model Tiers)

Hidden 12-case DAG scheduler holdout suite, 3 model tiers, 6 isolated worktrees (2026-12-23):

| Model Tier | Without Machina (self-graded) | With Machina (contract + holdout gate) | Gain |
| :--- | :---: | :---: | :---: |
| Flash-Lite (budget) | **25%** (3/12, self-graded pass) | **100%** (12/12) | **+75 pts** |
| Flash (mid) | **25%** (3/12, self-graded pass) | **100%** (12/12) | **+75 pts** |
| Neon (frontier) | **75%** (9/12, self-graded pass) | **100%** (12/12) | **+25 pts** |

**Key finding:** every unguided run self-graded its own tests as passing while shipping 3–9 broken edge cases. **Flash-Lite + Machina (100%) beat unguided Frontier Neon (75%) by +25 pts.**

### 2. Code Quality (`run-06c3f9fb` zero-command feature)

Same base commit (`d3895c3`), same prompt, isolated direct baseline vs Machina lifecycle:

| Metric | Without Machina | With Machina | Delta |
| :--- | :---: | :---: | :---: |
| Black-box behavioral pass rate (10 edge cases) | **90%** (9/10) | **100%** (10/10) | **+10 pts** |
| Dedicated production modules created | 0 | **2** (`repo_setup.py`, `postgres_bootstrap.py`) | **+2 modules** |
| Net lines added to monolithic `tui.py` | `+104` | **`+38`** | **−63.5% bloat** |
| Avg cyclomatic complexity (new top-level prod functions) | `8.60` | **`6.18`** | **−28.1%** |
| Avg / max function length | `29.8` / `94` lines | **`16.4` / `50` lines** | **−45.0% avg** |
| New offline regression tests | 5 | **24** | **4.8× more** |
| Test-to-production line ratio | `0.95×` | **`1.73×`** | **+81.8%** |
| Existing test files modified | 3 | **0** | **0 churn** |
| Lint (`ruff check --ignore EXE002 .`) | Passed | Passed | Parity |

> **Caveats:** `n = 1` per arm; without-Machina arms used the raw prompt while Machina arms used the Planner's interface contract (without seeing hidden holdouts). Full methodology and raw data: [`docs/evidence/code-quality-benchmark.md`](docs/evidence/code-quality-benchmark.md) · [`code-quality-benchmark.json`](docs/evidence/code-quality-benchmark.json).

### 3. Token & Cost Efficiency: Without Machina (Fresh Threads) vs With Machina (Reused Threads)

Exact usage on `gemini-4-helium` (`t3 usage tokens` + `transcript.jsonl`, 2026-12-22): **fresh threads** (10 sessions / 384 requests) vs **reused planning/execution threads** (1 session / 108 requests):

| Per-request metric | Without Machina (fresh threads) | With Machina (reused threads) | Delta |
| :--- | ---: | ---: | ---: |
| Uncached input tokens / request | 14,937 | **3,131** | **−79.0%** |
| API-equivalent cost / request | $0.0391 | **$0.0165** | **−57.8%** |
| Cache hit rate | 91.6% | **96.9%** | **+5.3 pts** |
| First-call context load (cold → warm) | 16,831 uncached | **2,819 uncached** | **−83.3%** |

### 4. Fresh LangGraph Run: Without Machina vs With Machina (2026-12-25)

Head-to-head on `Test_Projects/greeting-kit` (`main` @ `cf36d0e`) using **Hydrogen Only** (`antigravity_2`) · **Gemini Helium** (`gemini-helium`, `thought_level=medium`) on a 2-module feature (`extract_initials` + `build_handle`), both graded in Docker against the same 34-case independent hidden holdout suite:

| Metric | Without Machina (raw T3 thread) | With Machina (LangGraph `run-bench-with-machina`) | Delta |
| :--- | :---: | :---: | :---: |
| Independent hidden holdouts (34 cases, Docker `:ro`) | **34/34** (graded post-hoc) | **34/34** (enforced gate, `pass@1 = 100%`) | Enforced in Docker |
| Unit tests written & passing | **8** (8 test functions) | **29** (18 test functions) | **3.6× more test cases** |
| Lint (`ruff check --ignore EXE002 .`) | Passed | Passed | Parity |
| Isolated worktrees + clean integration commits | None (untracked working-tree edits) | **2 isolated worktrees → clean merged branch** | Full isolation |
| AC traceability report (`report.md`) | None | **Generated** | Audit proof |
| End-to-end wall time | 40.2s *(raw edit only, no plan/gates)* | **124.4s** *(full Plan → Tester ∥ 2 Exec → Docker DoD → merge)* | +84s for full factory gates |

On the same provider/model (`run-cmp2-langgraph` vs `run-cmp2-llm`, 2-module `format_salutation` + `format_badge` task), **deterministic LangGraph orchestration was 2.49× faster** than LLM-orchestrated MCP execution (**129.3s vs 322.2s**) with identical 92-line diff quality, 100% `pass@1`, native `orchestrator_workers` telemetry, and zero zombie-run risk. Full data: [`docs/t3-langgraph-benchmark.md`](docs/t3-langgraph-benchmark.md).

## Quick Start

Requirements: Python **3.11+**, Git, Docker. Existing PostgreSQL can be supplied via `MACHINA_DATABASE_URL`.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
machina tui
```

macOS/Linux: `source .venv/bin/activate`.

On first launch inside a repository, Machina auto-creates `.machina/config.yaml`, selects a usable T3 provider/model, starts PostgreSQL via repo Compose or a built-in Docker container, applies the Machina + LangGraph schema, and opens the TUI ready for **Feature / Bugfix / Optimize**.

## Usage

### TUI

```bash
machina tui [REPO_PATH]
```

`Tab` cycles tabs/profiles; `F1–F6` switch tabs (Overview, Stories & ACs, DoR & DoD, Events, Report, PR); `Ctrl+B` toggles sidebar; `Ctrl+N` cycles runs; `Ctrl+L` clears output; `/` opens slash commands (`/help`).

### MCP server

```bash
machina mcp
```

Exposes stdio FastMCP tools including `machina_submit_plan`, `machina_status`, `machina_claim_task`, `machina_report_status`, `machina_verify_task`, `machina_merge_task`, `machina_fast_status`, and `machina_plan_task`. The T3 Code / MCP playbook is in [`skills/SKILL.md`](skills/SKILL.md).

### CLI essentials

```bash
machina doctor                 # check git, gh, Docker, PostgreSQL, and repo config
machina status [RUN_ID]        # list runs or inspect a task DAG
machina approve RUN_ID         # confirm reviewed plan (or --reject)
machina dor RUN_ID             # run Definition of Ready checks
machina report RUN_ID --write  # write AC traceability report
machina plan --type feature --spec "..." --repo .
machina run RUN_ID --autonomous --model ...
machina run RUN_ID --engine t3 # LangGraph orchestrates T3 Plan/Tester/Exec threads
machina orchestrate --repo . --type feature --spec "..." --auto-approve
```

### T3-driven LangGraph orchestration

`machina orchestrate` moves orchestration into code: Machina's LangGraph sprint graph
spawns T3 Code threads for Plan / Tester / Exec, tracks each worker's thread id and
state natively, bounds parallel waves, retries failed Docker DoD gates with the
sanitized trace, propagates aborts/timeouts to T3 threads, and opens the PR. T3 Code
remains the execution engine using your selected provider/model/auth. See
[`docs/t3-langgraph-orchestration.md`](docs/t3-langgraph-orchestration.md).

## How It Works

```text
Request
  └─ Planner: stories + Given/When/Then ACs + interface contract + task DAG + hidden holdouts
  └─ Human reviews & confirms in TUI (DoR checkpoint)
  └─ Executor/worker: isolated Git worktree per task, live status, bounded retries
  └─ Docker-only DoD gate: lint + typecheck + tests + read-only holdouts (:ro) + optional benchmark
  └─ Topological merge queue + integration verification → PR + AC proof report
```

## Architecture

| Layer | Modules |
| :--- | :--- |
| **Interface** | [`tui.py`](src/machina/tui.py) · [`cli.py`](src/machina/cli.py) · [`mcp_server.py`](src/machina/mcp_server.py) |
| **Orchestration** | [`engine.py`](src/machina/engine.py) · [`graphs/sprint_graph.py`](src/machina/graphs/sprint_graph.py) · [`graphs/`](src/machina/graphs/) · [`gates/`](src/machina/gates/) · [`planning_docs.py`](src/machina/planning_docs.py) |
| **Execution** | [`sandbox/`](src/machina/sandbox/) (Docker runner + worktrees) · [`workers/`](src/machina/workers/) · [`t3_runtime.py`](src/machina/t3_runtime.py) |
| **State** | [`db/`](src/machina/db/) (PostgreSQL + LangGraph checkpointer) · [`models.py`](src/machina/models.py) |
| **Delivery** | [`reports.py`](src/machina/reports.py) · [`demos.py`](src/machina/demos.py) |
| **Setup & routing** | [`repo_setup.py`](src/machina/repo_setup.py) · [`postgres_bootstrap.py`](src/machina/postgres_bootstrap.py) · [`t3_catalog.py`](src/machina/t3_catalog.py) |

## Engineering Invariants

1. **No self-grading** — holdouts stay outside worktrees and mount read-only in Docker.
2. **Strict isolation** — per-task worktrees and Docker sandboxes with CPU/RAM/time caps.
3. **Crash-resumable** — PostgreSQL + LangGraph `AsyncPostgresSaver` checkpoints for runs and tasks.
4. **Bounded loops** — retry caps, timeouts, and `interrupt()` pauses for human escalation.
5. **Deterministic gates** — `VERIFIED` / `MERGED` require real commands exiting `0`.

## Documentation & Evidence

- [Vision & Agile lifecycle](system_artifacts/01-vision-and-lifecycle.md)
- [Architecture & state](system_artifacts/02-architecture-and-state.md)
- [Interfaces & workflows](system_artifacts/03-interfaces-and-workflows.md)
- [Roadmap & decisions](system_artifacts/04-roadmap-and-decisions.md)
- [T3-driven LangGraph orchestration](docs/t3-langgraph-orchestration.md)
- [LangGraph vs LLM-orchestrated benchmark](docs/t3-langgraph-benchmark.md)
- [Code quality benchmark (without vs with Machina)](docs/evidence/code-quality-benchmark.md)
- [Thread-reuse token & cost evidence](docs/evidence/README.md)
- [T3 Code / MCP playbook](skills/SKILL.md)
- [Demo GIF provenance](docs/assets/README.md)
