# Machina

**A local-first software factory control plane for AI coding agents.**

Machina brings real software engineering discipline to LLM-driven development. Instead of letting a coding agent edit files unguided and grade its own work, Machina orchestrates the full delivery lifecycle—turning a plain-English request into a reviewed engineering plan, isolated Git workspaces, independent hidden acceptance tests, deterministic Docker verification, automated code-quality cleanup, and a merge-ready pull request.

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python">
  <img src="https://img.shields.io/badge/PostgreSQL-4169E1?logo=postgresql&logoColor=white" alt="PostgreSQL">
  <img src="https://img.shields.io/badge/LangGraph-1C3C3C?logo=langchain&logoColor=white" alt="LangGraph">
  <img src="https://img.shields.io/badge/FastMCP-8B5CF6" alt="FastMCP">
  <img src="https://img.shields.io/badge/Docker-2496ED?logo=docker&logoColor=white" alt="Docker">
</p>

## Why Machina

AI coding agents write code fast, but left unguided they routinely miss edge cases, grade their own weak tests, duplicate logic across files, and leave behind bloated, hard-to-maintain functions. Machina solves this by separating **orchestration** (deterministic state machines in LangGraph and PostgreSQL) from **execution** (focused single-role AI agents running through your existing coding tools):

- **Structured upfront planning** — every request is decomposed into user stories, Given/When/Then acceptance criteria, an explicit interface contract, and a dependency-ordered task graph before a single line of code is written.
- **Human-in-the-loop review** — you inspect the plan in the terminal UI, approve it to start parallel execution, or reject it with feedback to iterate with the planner.
- **No self-grading** — an independent Tester agent authors hidden acceptance tests stored outside each coding workspace and mounted read-only inside Docker. Coding agents can never see or game the grading suite.
- **Parallel isolated execution** — independent tasks run concurrently in dedicated Git worktrees with bounded retries, clean failure diagnostics, and a read-only Neutral Arbiter when a task stalls on hidden tests.
- **Automated anti-slop cleanup** — after a task passes all tests, a deterministic static quality gate checks for code clones, high complexity, deep nesting, dead helpers, and linter issues. When thresholds trip, a read-only reviewer guides one cleanup pass with automatic rollback if tests fail or quality does not improve.
- **Zero-command setup & Fast Mode** — launching the TUI automatically configures the repository, starts PostgreSQL, initializes schemas, and selects a model. Fast Mode supports rapid bursts when you want to skip full planning and gates.

## Demo — End-to-End Run

Real terminal UI footage from an end-to-end feature sprint—from plain-English request and plan review to parallel worktree execution, Docker verification, and final delivery summary.

### 1. Request to live planning

![Entering a feature request in the Machina TUI and watching live planning](docs/assets/machina-run-request-planning.gif)

*Create a new run, enter a feature request, and watch live planning begin.*

### 2. Plan review and confirmation

![Reviewing Stories & ACs, DoR & DoD, and Events before clicking Confirm](docs/assets/machina-run-plan-review.gif)

*Inspect user stories, acceptance criteria, readiness checks, and event timeline before approving execution.*

### 3. Parallel execution and Docker verification

![Executor implementing T1, live AC proofs ticking, Docker verification, and merge](docs/assets/machina-run-executor-verification.gif)

*Isolated worktree implementation, live acceptance-criteria verification, read-only Docker holdouts, and merge.*

### 4. Completed delivery summary

![Completed run, tab tour, and scrollable final Markdown summary](docs/assets/machina-run-complete-summary.gif)

*Completed sprint overview, tab walkthrough, and traceable delivery summary.*

### 5. Fast Mode burst

![Toggling Fast Mode and running a rapid burst that skips planning and gates](docs/assets/machina-fast-mode.gif)

*Toggle Fast Mode for rapid bursts when you want to skip full planning, approval, and Docker gates.*

## Benchmarks: Without Machina vs. With Machina

Measured on a multi-subsystem feature benchmark using the exact same model and prompt, evaluated with industry-standard code quality and AI-slop metrics (duplication, cognitive and cyclomatic complexity, verbosity, and verification pass rates):

<details open>
<summary><strong>AI Slop &amp; Code Quality Charts</strong></summary>

![Code slop vs. feature size](docs/evidence/bench-slop-vs-scale.png)
![Peak complexity vs. feature size](docs/evidence/bench-complexity-hygiene.png)
![Verified test depth vs. code scale](docs/evidence/bench-test-depth.png)
![Sprint completion time vs. workflow](docs/evidence/bench-orchestration-speed.png)

</details>

- **Automated post-green slop cleanup:** cuts overall structural slop score by **88%** with zero test regressions.
- **Duplication &amp; static hygiene:** **82% fewer** duplicate code clone blocks, **100% fewer** static linter slop findings, and **100% less** comment noise.
- **Complexity &amp; maintainability:** **54% lower** peak cyclomatic complexity, **44% lower** peak cognitive complexity (**26% lower** on average), **83% fewer** oversized functions, and **64% shorter** peak function length.
- **Independent verification &amp; defect elimination:** **100%** hidden Docker acceptance and lint pass rate with zero shipped defects, compared to unverified code and lint failures without Machina.
- **Test depth:** **3.2× more** verified unit tests and a **2.4× higher** test-to-production code ratio.
- **Deterministic orchestration speed:** **2.5× faster** end-to-end than LLM-driven orchestration on identical multi-module workloads, finishing in **40%** of the wall time with zero stalled runs.

Detailed methodology and raw data are available in [`docs/t3-langgraph-benchmark.md`](docs/t3-langgraph-benchmark.md).

## Workflows

### End-to-End Sprint Orchestration

```mermaid
flowchart TD
    Req["User Request (TUI or CLI)"] --> Plan["Planner Agent\nStories, Acceptance Criteria, Contract & Task Graph"]
    Plan --> Approve{"Human Review Gate\n(Confirm / Revise / Reject)"}
    Approve -->|Propose Changes| Plan
    Approve -->|Reject| Abort["Run Aborted"]
    Approve -->|Confirm| FanOut["Schedule Independent Task Wave\n(Bounded Parallelism)"]
    FanOut --> Tester["Independent Tester Agent\nHidden Acceptance Holdouts"]
    FanOut --> Exec1["Task 1 Worker\nIsolated Git Worktree"]
    FanOut --> ExecN["Task N Worker\nIsolated Git Worktree"]
    Tester --> Verify["Per-Task Docker Verification\n& Anti-Slop Quality Gate"]
    Exec1 --> Verify
    ExecN --> Verify
    Verify --> Merge["Topological Merge Queue\n+ Full Integration Verification"]
    Merge -->|Next Wave Unlocked| FanOut
    Merge -->|All Tasks Merged| Deliver["Pull Request, Demo Capture\n& Traceability Report"]
```

### Per-Task Self-Healing &amp; Anti-Slop Pipeline

```mermaid
flowchart LR
    Exec["Coding Agent\n(Isolated Worktree + Stories + Contract)"] --> DoD["Docker Quality Gate\nLint, Unit Tests & Scoped Hidden Holdouts"]
    DoD -->|Fail| HoldoutCheck{"Repeated\nHoldout Failure?"}
    HoldoutCheck -->|Retry Available| Exec
    HoldoutCheck -->|Stuck on Holdouts| Arbiter["Read-Only Neutral Arbiter\n(Contract vs. Code vs. Test)"]
    Arbiter -->|Code Issue| Hint["Contract-Level Guidance\n(No Holdout Leakage)"] --> Exec
    Arbiter -->|Faulty Holdout| Repair["Tester Repairs Holdout\n& Re-Verifies"] --> DoD
    HoldoutCheck -->|Budget Exhausted| Esc["Human Escalation Pause\n(Grant Retries / Fix / Abort)"]
    DoD -->|Pass| SlopGate{"Static Anti-Slop Gate\n(Clones, Complexity, Nesting, Lint)"}
    SlopGate -->|Clean| Merge["Merge into Integration Branch"]
    SlopGate -->|Issues Found| Snap["Snapshot Verified Commit"] --> Reviewer["Read-Only Slop Reviewer\n(Refactoring Checklist)"]
    Reviewer --> Cleanup["Single Bounded Cleanup Pass"] --> Reverify{"Docker Re-Verification\nGreen & Slop Reduced?"}
    Reverify -->|Yes| Merge
    Reverify -->|No| Rollback["Automatic Rollback\nto Verified Snapshot"] --> Merge
```

## Quick Start

**Requirements:** Git, Docker, and [T3 Code](https://t3.codes) (signed in to any model provider).

**Install (one command — no manual virtualenvs):**

```bash
# macOS / Linux
curl -fsSL https://raw.githubusercontent.com/Pragadeesh-13/Machina/main/install.sh | bash
```

```powershell
# Windows (PowerShell or Command Prompt)
powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/Pragadeesh-13/Machina/main/install.ps1 | iex"
```

**Launch inside any Git repository:**

```bash
machina
```

On first launch, Machina's **First-Time Setup Gate** automatically starts PostgreSQL, initializes database and checkpoint schemas, builds the offline Docker verification image, and walks you through connecting Machina's MCP server in T3 Code with live auto-detection. Once all checks turn green, Machina opens automatically—and skips the gate on every future launch.

### Common Commands

```bash
machina                                                    # launch the interactive terminal UI in the current repo
machina tui [REPO_PATH]                                    # launch the TUI for a specific repository
machina setup                                              # optional pre-warm (Postgres, schema, offline Docker image)
machina orchestrate --repo . --type feature --spec "..."   # run a full deterministic sprint from the CLI
machina orchestrate RUN_ID --resume approve                # resume a paused approval or escalation gate
machina status [RUN_ID]                                    # inspect runs and task progress
machina doctor                                             # verify Git, Docker, PostgreSQL, T3 Code & sandbox health
```

## System Architecture

| Layer | Responsibility |
| :--- | :--- |
| **Interface** | Interactive Textual TUI, Typer CLI, and local FastMCP server for external agent tools. |
| **Orchestration** | Deterministic LangGraph state machines for full sprints, fast bursts, task lifecycles, and human approval/escalation pauses. |
| **Verification Gates** | Docker-isolated linting, typechecking, unit tests, per-task scoped read-only holdouts, and AST-based static slop detection. |
| **Isolation &amp; Execution** | Per-task Git worktrees, resource-capped Docker containers, and single-role T3 Code worker thread lifecycle management. |
| **Persistence &amp; Delivery** | Crash-resumable PostgreSQL state and checkpoints, topological merge queue, demo capture, and acceptance-criteria traceability reports. |

## Core Engineering Principles

1. **No self-grading** — hidden acceptance tests stay outside coding workspaces and mount read-only inside Docker.
2. **Strict isolation** — every task builds in its own Git worktree and verifies inside a network-isolated, resource-capped container.
3. **Crash-resumable execution** — PostgreSQL checkpoints preserve every sprint, wave, and approval state across restarts.
4. **Bounded autonomy** — strict retry caps, timeouts, a one-shot Neutral Arbiter, and human escalation gates prevent infinite loops.
5. **Zero-regression code hygiene** — post-green refactoring is accepted only when tests remain green and static slop measurably drops; otherwise Machina reverts automatically.

## Documentation

- [Vision &amp; Agile Lifecycle](system_artifacts/01-vision-and-lifecycle.md)
- [Architecture &amp; State Model](system_artifacts/02-architecture-and-state.md)
- [Interfaces &amp; Workflows](system_artifacts/03-interfaces-and-workflows.md)
- [Deterministic LangGraph Orchestration Guide](docs/t3-langgraph-orchestration.md)
- [Benchmark Methodology &amp; Raw Data](docs/t3-langgraph-benchmark.md)
- [Demo Asset Provenance](docs/assets/README.md)
