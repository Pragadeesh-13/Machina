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

- **Deterministic LangGraph orchestration** — Machina owns the entire workflow in code (`sprint_graph.py` & `fast_graph.py`) while T3 Code stays the execution engine for your chosen provider/model.
- **Plans like an Agile team** — user stories, Given/When/Then acceptance criteria, tight interface contracts (exact signatures, edge-case tables, error types), and parallel task DAGs.
- **Keeps humans in control** — plan review, confirmation, rejection, and escalation recovery directly from TUI terminal buttons or CLI `interrupt()` gates.
- **No self-grading** — an independent Tester writes hidden holdouts outside worktrees; Machina mounts per-task scoped holdouts read-only (`:ro`) in Docker, and runs the full suite on final integration.
- **Self-healing retries & Neutral Arbiter** — bounded retries with sanitized traces; after 2 consecutive holdout-only failures, a read-only Arbiter decides whether to hint Exec (without leaking holdouts) or route back to Tester to repair a faulty holdout.
- **Post-green Anti-Slop Gate** — deterministic Python AST + Ruff static scan after DoD passes; when slop thresholds trip, a read-only Slop Reviewer sends a surgical refactor checklist to Exec (max 1 pass) with automatic rollback if tests fail or slop does not drop.
- **Works zero-command & Fast Mode** — first TUI launch auto-configures `.machina/config.yaml`, PostgreSQL, and T3 model routing; Fast Mode runs quick LangGraph bursts without planning/DoD gates.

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

## Benchmarks: AI Slop Analytics — Without Machina vs With Machina

Fresh **2026-12-25** large-feature benchmark: **3-subsystem Greeting Campaign Engine** (`template_engine.py` + `audience.py` + `campaign.py`, **1,000+ LOC**, 2-wave DAG `T1 ∥ T2 → T3`) on `Test_Projects/greeting-kit` (`main` @ `cf36d0e`) · **Hydrogen Only** (`antigravity_2`) · **Gemini Helium** (`medium`), measured with **GitClear**, **SlopCodeBench**, **SonarQube**, and **`timefli.es` SLOP** metrics:

<details open>
<summary><strong>AI Slop &amp; Quality Charts (1,000+ LOC feature · actual run percentages)</strong></summary>

![AI slop reduction](docs/evidence/graph-slop-reduction.svg)
![Peak complexity and nesting reduction](docs/evidence/graph-complexity-hygiene.svg)
![Verified correctness and SLOP defect rate](docs/evidence/graph-slop-prompt-efficiency.svg)
![Test coverage depth](docs/evidence/graph-test-coverage-depth.svg)

</details>

- **Post-green Slop Gate &amp; Reviewer:** triggered on all 3 tasks (`T1: 30→2`, `T2: 11→2`, `T3: 9→2`), cutting internal slop score by **−88%** with zero test regressions.
- **Clone &amp; static slop (GitClear / Ruff):** `17` (`4.4%`) → **`3` (`0.8%`) duplicate 3-line blocks** (**−82%**), `9` → **`0` Ruff slop findings** (**−100%**), `10` (`0.9%`) → **`0` comment noise lines** (**−100%**).
- **Complexity &amp; god functions (SonarQube):** peak McCabe CC `26` → **`12`** (**−54%**), peak Cognitive CC `36` → **`20`** (avg `5.95` → **`4.39`**, **−26%**), god functions (&gt; 50 LOC) `6` (max `165`) → **`1` (max `60`, −64%)**, max nesting `5` → **`4`**.
- **SLOP efficiency (`timefli.es`, 4 logical prompt lines):** **`0` → `320` verified LOC/SLOP** and **`15,000` → `0` defects/KSLOP** (**−100% defect elimination**).
- **Independent verification &amp; lint gates:** `0%` (`0/59` holdouts, Ruff lint **failed**) → **`100%`** (`59/59` Docker `:ro` holdouts, Ruff lint **passed**, AC `report.md` generated).
- **Test coverage depth:** `41` → **`131` unit tests** (**3.2×**) and `0.30×` → **`0.72×` test-to-prod ratio** (**2.4×**, `920` vs `416` test lines).

*(LangGraph vs LLM-orchestrated sprint speed benchmark: **`129.3s` vs `322.2s`**, **2.49× faster** — [`docs/t3-langgraph-benchmark.md`](docs/t3-langgraph-benchmark.md).)*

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
machina doctor                                        # check git, gh, Docker, PostgreSQL, and repo config
machina status [RUN_ID]                               # list runs or inspect a task DAG
machina orchestrate --repo . --type feature --spec "..." --auto-approve
machina orchestrate RUN_ID --resume approve           # resume approval or escalation (approve|reject|retry|abort)
machina run RUN_ID                                    # execute an approved run via LangGraph (--engine t3 default)
machina report RUN_ID --write                         # write AC traceability report
```

### T3-driven LangGraph orchestration

Both the **TUI** (`machina tui`) and **CLI** (`machina orchestrate` / `machina run`) drive the same deterministic LangGraph state machines:
- **Sprint Mode** (`graphs/sprint_graph.py`): spawns single-role T3 threads for Planner, Tester, parallel Exec workers, Neutral Arbiter, and Slop Reviewer; tracks every worker natively under `orchestrator_workers`; enforces Docker DoD + scoped holdouts; and propagates aborts/timeouts via `interrupt_t3_threads`.
- **Fast Mode** (`graphs/fast_graph.py`): runs quick T3 bursts through LangGraph with Postgres state tracking and clean abort/timeout cancellation, skipping planning and DoD gates.

See [`docs/t3-langgraph-orchestration.md`](docs/t3-langgraph-orchestration.md) and [`docs/t3-langgraph-benchmark.md`](docs/t3-langgraph-benchmark.md).

## Workflows

### 1. Deterministic LangGraph Sprint Orchestration

```mermaid
flowchart TD
    Req["User Request (TUI or CLI)"] --> Plan["Planner T3 Thread\nStories + ACs + Tight Contract + Task DAG"]
    Plan --> Approve{"Human Approval Gate\n(LangGraph interrupt / Confirm)"}
    Approve -->|Propose Changes| Plan
    Approve -->|Reject| Abort["Run Aborted"]
    Approve -->|Confirm| FanOut["Schedule DAG Wave\n(bounded by max_parallel)"]
    FanOut --> Tester["Tester T3 Thread\nWrite Hidden Holdouts (:ro)"]
    FanOut --> Exec1["Exec T1 Worktree\n(Isolated Git Branch)"]
    FanOut --> ExecN["Exec Tn Worktree\n(Isolated Git Branch)"]
    Tester --> Verify["Per-Task Docker DoD + Scoped Holdouts\n& Post-Green Slop Gate"]
    Exec1 --> Verify
    ExecN --> Verify
    Verify --> Merge["Topological Merge Queue\n+ Final Full-Holdout Integration Gate"]
    Merge -->|More Waves| FanOut
    Merge -->|All Merged| Deliver["PR Sync + Demo Video\n+ AC Traceability report.md"]
```

### 2. Per-Task Self-Healing, Neutral Arbiter & Anti-Slop Pipeline

```mermaid
flowchart LR
    Exec["Exec T3 Worker\n(Worktree + Stories + Contract)"] --> DoD["Docker DoD Gate\nLint + Tests + Scoped :ro Holdouts"]
    DoD -->|Fail| HoldoutCheck{"2 Consecutive\nHoldout-Only Fails?"}
    HoldoutCheck -->|No & Retries Left| Exec
    HoldoutCheck -->|Yes| Arbiter["Read-Only Neutral Arbiter\n(Contract vs Code vs Holdout)"]
    Arbiter -->|Code Bug| Hint["Contract-Level Hint\n(Zero Holdout Leakage)"] --> Exec
    Arbiter -->|Bad Holdout| Repair["Tester Repair Thread\nFix Holdout & Re-verify"] --> DoD
    HoldoutCheck -->|Retries Exhausted| Esc["Human Escalation Gate\n(Retry / Manual Fix / Abort)"]
    DoD -->|Pass| SlopGate{"Deterministic Slop Gate\n(AST + Ruff Thresholds)"}
    SlopGate -->|Clean| Merge["Merge Task Branch"]
    SlopGate -->|Slop Detected| Snap["Snapshot Green SHA"] --> Reviewer["Read-Only Slop Reviewer\n(Refactoring Checklist)"]
    Reviewer --> Cleanup["Exec Cleanup Pass\n(Max 1 Pass)"] --> Reverify{"Docker Re-verify\nGreen & Slop Dropped?"}
    Reverify -->|Yes| Merge
    Reverify -->|No| Rollback["Auto git reset --hard\n(Restore Green Snapshot)"] --> Merge
```

## Architecture

| Layer | Modules |
| :--- | :--- |
| **Interface** | [`tui.py`](src/machina/tui.py) · [`cli.py`](src/machina/cli.py) · [`mcp_server.py`](src/machina/mcp_server.py) |
| **Orchestration** | [`engine.py`](src/machina/engine.py) · [`graphs/sprint_graph.py`](src/machina/graphs/sprint_graph.py) · [`graphs/fast_graph.py`](src/machina/graphs/fast_graph.py) · [`graphs/run_graph.py`](src/machina/graphs/run_graph.py) · [`graphs/task_graph.py`](src/machina/graphs/task_graph.py) |
| **Deterministic Gates** | [`gates/dor.py`](src/machina/gates/dor.py) · [`gates/dod.py`](src/machina/gates/dod.py) · [`gates/slop.py`](src/machina/gates/slop.py) · [`gates/dag.py`](src/machina/gates/dag.py) |
| **Execution** | [`sandbox/`](src/machina/sandbox/) (Docker runner + worktrees) · [`workers/t3_orchestrator.py`](src/machina/workers/t3_orchestrator.py) · [`workers/t3_prompts.py`](src/machina/workers/t3_prompts.py) · [`t3_runtime.py`](src/machina/t3_runtime.py) |
| **State** | [`db/`](src/machina/db/) (PostgreSQL + LangGraph checkpointer) · [`models.py`](src/machina/models.py) |
| **Delivery** | [`reports.py`](src/machina/reports.py) · [`demos.py`](src/machina/demos.py) · [`planning_docs.py`](src/machina/planning_docs.py) |
| **Setup & routing** | [`repo_setup.py`](src/machina/repo_setup.py) · [`postgres_bootstrap.py`](src/machina/postgres_bootstrap.py) · [`t3_catalog.py`](src/machina/t3_catalog.py) |

## Engineering Invariants

1. **No self-grading** — holdouts stay outside worktrees, mount read-only (`:ro`) in Docker, and are scoped per task until final integration.
2. **Strict isolation** — per-task worktrees and Docker sandboxes with CPU/RAM/network/time caps.
3. **Crash-resumable** — PostgreSQL + LangGraph `AsyncPostgresSaver` checkpoints for sprint, fast, run, and task graphs.
4. **Bounded loops** — retry caps, timeouts, Neutral Arbiter (max 1 per task), and `interrupt()` pauses for human approval/escalation.
5. **Anti-slop with zero regression risk** — deterministic AST + Ruff slop gate triggers at most 1 cleanup pass and automatically rolls back to the green snapshot if tests fail or slop does not decrease.
6. **Deterministic gates** — `VERIFIED` / `MERGED` require real Docker commands exiting `0`.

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
