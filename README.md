# Machina

```bash
# macOS / Linux
curl -fsSL https://raw.githubusercontent.com/Pragadeesh-13/Machina/main/install.sh | bash
```

```powershell
# Windows (PowerShell or Command Prompt)
powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/Pragadeesh-13/Machina/main/install.ps1 | iex"
```

**A local-first software factory control plane for AI coding agents.**

Machina brings real software engineering discipline to LLM-driven development. Instead of letting a coding agent edit files unguided and grade its own work, Machina orchestrates the full delivery lifecycle—turning a plain-English request into a reviewed engineering plan, isolated Git worktrees, independent hidden acceptance tests, deterministic `network=none` Docker verification, assertion-backed cinematic Playwright visual QA, automated **Beyonder** code-quality cleanup, and a merge-ready GitHub pull request.

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python">
  <img src="https://img.shields.io/badge/LangGraph-1C3C3C?logo=langchain&logoColor=white" alt="LangGraph">
  <img src="https://img.shields.io/badge/PostgreSQL-4169E1?logo=postgresql&logoColor=white" alt="PostgreSQL">
  <img src="https://img.shields.io/badge/Docker-2496ED?logo=docker&logoColor=white" alt="Docker">
  <img src="https://img.shields.io/badge/Playwright-2EAD33?logo=playwright&logoColor=white" alt="Playwright">
  <img src="https://img.shields.io/badge/FastMCP-8B5CF6" alt="FastMCP">
  <img src="https://img.shields.io/badge/Textual-TUI-a78bfa" alt="Textual TUI">
</p>

## Why Machina

AI coding agents write code fast, but left unguided they routinely miss edge cases, grade their own weak tests, duplicate logic across files, and ship broken UI changes. Machina separates **deterministic orchestration** (LangGraph + PostgreSQL) from **focused single-role AI execution** (running through your existing coding tools):

- **Structured planning & live mid-planning steering** — requests decompose into user stories, Given/When/Then acceptance criteria, an interface contract, and a dependency DAG. You can steer the planner live mid-plan or send warm surgical delta revisions without starting over.
- **Zero self-grading** — an independent Tester agent authors hidden acceptance holdout tests stored outside every coding worktree and mounted read-only inside `network=none` Docker containers. Coding agents can never read or game the grading suite.
- **Continuous parallel DAG execution** — independent tasks run concurrently in isolated Git worktrees via a `FIRST_COMPLETED` worker pool (no wave barriers): the millisecond a dependency merges, newly unlocked downstream tasks dispatch immediately.
- **Beyonder (Supreme Orchestrator, Triage & Anti-Slop Reviewer)** — understands every agent's exact permission boundaries. When a task stalls on hidden tests or a base-branch failure outside `allowed_files`, Beyonder diagnoses root cause, guides Exec or Tester—or steps in with elevated authority to fix it directly. After visual verification, Beyonder runs **2-pass** anti-slop cleanup in Normal Mode (**1-pass** in Fast Mode) with automatic rollback if tests fail or code quality does not improve.
- **Assertion-backed cinematic Playwright PR demos** — before opening the PR, Exec launches the real app/TUI at `1280×720` with [`demo_effects.py`](src/machina/demo_effects.py) (visible cursor, click ripples, smooth cursor glides), asserts real before→after UI & persisted state transitions, inspects extracted PNG frames, fixes any visual bugs directly on the integration branch, and passes deterministic `ffprobe`/`ffmpeg` quality & worktree hygiene gates.
- **Fast Mode & Read-Only Ask Mode** — **Fast Mode** skips Stories/ACs/DoR/DoD approval ceremony while keeping Beyonder task splitting, isolated top-level Tester ∥ parallel Exec threads, Docker holdouts, Playwright visual QA, and 1-pass anti-slop. **Ask Mode** (`Ask` chip or `/ask`) spawns a fresh read-only T3 Code thread for instant codebase Q&A with zero file edits or run ceremony.

## Demo — Interactive TUI Walkthrough

Real `1280×720` Playwright captures of the live Machina TUI using [`CinematicPointer`](src/machina/demo_effects.py) (smooth cursor glides and click ripples, with no zoom).

### 1. New Run, Modes & Read-Only Ask Mode

![Machina New Run screen showing read-only Ask mode and Feature request entry](docs/assets/machina-run-request-planning.gif)

*Toggle read-only `Ask` mode for zero-edit codebase Q&A, or pick `Feature` / `Bugfix` / `Optimize` and describe what to build.*

### 2. Stories, Acceptance Criteria & DoR/DoD Gates

![Inspecting verified Stories & ACs and Docker DoR & DoD gates in the Machina TUI](docs/assets/machina-run-plan-review.gif)

*Review Given/When/Then acceptance criteria with verified proofs alongside Definition of Ready and Docker Definition of Done checks.*

### 3. Parallel Execution, Beyonder & PostgreSQL Audit Trail

![Tester and Exec parallel orchestrators, Beyonder conversation, and Events timeline](docs/assets/machina-run-executor-verification.gif)

*Watch isolated Tester and Exec worktrees run in parallel, follow live Beyonder + Exec status updates, and audit every event in PostgreSQL.*

### 4. Integration Diff, Traceability Report & GitHub PR

![Reviewing integration Diff, Markdown traceability Report, and shipped GitHub PR](docs/assets/machina-run-complete-summary.gif)

*Inspect the full integration diff, acceptance-criteria traceability report, and merged GitHub pull request directly inside the TUI.*

### 5. Fast Mode (Beyonder Supreme Orchestrator)

![Toggling Fast Mode ON for Beyonder fast task split with isolated Tester and Exec](docs/assets/machina-fast-mode.gif)

*Toggle `⚡ Fast` to skip upfront Agile ceremony while keeping Beyonder task splitting, isolated Tester ∥ Exec threads, Docker holdouts, and 1-pass anti-slop.*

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

### End-to-End Sprint Orchestration (Normal &amp; Fast Mode)

```mermaid
flowchart TD
    Req["User Request (TUI or CLI)"] --> Mode{"RunModePolicy"}
    Mode -->|Normal Mode| Plan["Planner Agent\nStories, ACs, Contract & Task DAG\n(+ Live Mid-Planning Steering)"]
    Plan --> Approve{"Human Review Gate\n(Confirm / Delta Revise / Stop)"}
    Approve -->|Delta Revision| Plan
    Approve -->|Confirm| Pool["Continuous Parallel DAG Pool\n(FIRST_COMPLETED, Zero Wave Barriers)"]
    Mode -->|Fast Mode| BeyonderSplit["Beyonder Supreme Orchestrator\nFast Task Split (No Approval Wait)"]
    BeyonderSplit --> Pool
    Pool --> Tester["Independent Tester Thread\nHidden Acceptance Holdouts"]
    Pool --> Exec1["Task 1 Worker\nIsolated Git Worktree"]
    Pool --> ExecN["Task N Worker\nIsolated Git Worktree"]
    Tester --> Verify["Per-Task Docker DoD\nLint, Unit Tests & Read-Only Holdouts"]
    Exec1 --> Verify
    ExecN --> Verify
    Verify --> Merge["Topological Merge Queue\n(Immediately Unlocks Dependent Tasks)"]
    Merge -->|Dependent Task Ready| Pool
    Merge -->|All Tasks Merged| Demo["Playwright 1280x720 Visual QA\nAssertion-Backed Demo + Quality Gates"]
    Demo --> Slop["Beyonder Anti-Slop Review\n(2-Pass Normal / 1-Pass Fast + Docker DoD)"]
    Slop --> PR["GitHub Pull Request,\nDemo Video & Traceability Report"]
```

### Self-Healing Triage, Visual QA &amp; Anti-Slop Pipeline

```mermaid
flowchart LR
    Exec["Exec Agent\n(Isolated Worktree)"] --> DoD["Docker Quality Gate\n(network=none + Read-Only Holdouts)"]
    DoD -->|Fail| Beyonder["Beyonder Failure Triage\n(Permission-Aware Root Cause)"]
    Beyonder -->|Code Bug| Hint["Contract-Level Guidance\n(No Holdout Leakage)"] --> Exec
    Beyonder -->|Faulty Holdout| Repair["Tester Repairs Holdout"] --> DoD
    Beyonder -->|Outside Worker Scope| Elevated["Beyonder Elevated Fix\n& Re-Verify"] --> DoD
    DoD -->|Pass| Merge["Merge to Integration Branch"]
    Merge --> VisualQA["Playwright Visual Verification\n(Cursor, Ripples, Zoom + Assertions)"]
    VisualQA -->|Visual Bug Found| FixLoop["Exec Fixes Root Cause\n& Re-Records on Branch"] --> VisualQA
    VisualQA -->|ffprobe/ffmpeg Gates Pass| SlopGate{"Static Anti-Slop Gate\n& Beyonder Review"}
    SlopGate -->|Clean| Deliver["Open / Update GitHub PR"]
    SlopGate -->|Refactor Needed| Snap["Snapshot Verified Commit"] --> Cleanup["Bounded Cleanup Pass\n(Docker Re-Verification)"]
    Cleanup -->|Green & Improved| Deliver
    Cleanup -->|Regression| Rollback["Automatic Rollback\nto Verified Snapshot"] --> Deliver
```

## Quick Start

**Requirements:** Git, Docker, and [T3 Code](https://t3.codes) (signed in to any model provider). The installer automatically bundles Playwright + Chromium and `textual-serve`.

**Launch inside any Git repository:**

```bash
machina
```

On first launch, Machina's **First-Time Setup Gate** automatically starts PostgreSQL, initializes database and checkpoint schemas, builds the offline Docker verification image, and connects Machina's MCP server in T3 Code with live auto-detection. Once all checks turn green, Machina opens automatically—and skips the gate on every future launch.

### Common Commands

```bash
machina                                                    # launch the interactive terminal UI in the current repo
machina tui [REPO_PATH]                                    # launch the TUI for a specific repository
machina setup                                              # optional pre-warm (Postgres, schema, offline Docker image)
machina orchestrate --repo . --type feature --spec "..."   # run a full deterministic sprint from the CLI
machina orchestrate RUN_ID --resume approve                # resume a paused approval gate
machina status [RUN_ID]                                    # inspect runs and task progress
machina doctor                                             # verify Git, Docker, PostgreSQL, T3 Code & sandbox health
```

## System Architecture

| Layer | Responsibility |
| :--- | :--- |
| **Interface** | Interactive Textual TUI (with Git Sync, Ask mode, Fast Mode, multi-line composer & image paste), Typer CLI, and local FastMCP server. |
| **Orchestration** | Deterministic LangGraph state machines (`sprint_graph.py`), centralized `RunModePolicy`, continuous `FIRST_COMPLETED` DAG pool, and live mid-planning steering. |
| **Verification Gates** | Docker-isolated (`network=none`) linting, unit tests, per-task scoped read-only holdouts, AST-based static slop detection, and `ffprobe`/`ffmpeg` video & worktree hygiene gates. |
| **Visual QA &amp; Demos** | Assertion-backed `1280×720` Playwright walkthroughs via `textual-serve` with [`demo_effects.py`](src/machina/demo_effects.py) (eased cursor and click ripples, with no zoom) and automatic bugfix re-recording. |
| **Isolation &amp; Execution** | Per-task Git worktrees (with transient cache exclusion), resource-capped Docker containers, and single-role T3 Code threads (`Plan`, `Tester`, `Exec`, `Beyonder`). |
| **Persistence &amp; Delivery** | Crash-resumable PostgreSQL state and checkpoints, topological merge queue with conflict rollback, GitHub PR creation, and acceptance-criteria traceability reports. |

## Core Engineering Principles

1. **No self-grading** — hidden acceptance tests stay outside coding workspaces and mount read-only inside `network=none` Docker containers.
2. **Strict isolation** — every task builds in its own Git worktree and verifies inside a resource-capped container; transient caches (`__pycache__`, `.pytest_cache`, `.machina`) are never committed.
3. **Single source of truth** — Normal vs. Fast Mode orchestration and UI behavior live in one canonical `RunModePolicy` (`src/machina/models.py`).
4. **Visual proof, not rubber stamps** — PR demos run real Playwright assertions on before→after UI and persisted state, verified by programmatic container, resolution, motion, and clean-worktree gates.
5. **Zero-regression code hygiene** — post-green Beyonder refactoring is accepted only when Docker tests stay green and static slop measurably drops; otherwise Machina rolls back automatically.

## Documentation

- [Vision &amp; Agile Lifecycle](system_artifacts/01-vision-and-lifecycle.md)
- [Architecture &amp; State Model](system_artifacts/02-architecture-and-state.md)
- [Interfaces &amp; Workflows](system_artifacts/03-interfaces-and-workflows.md)
- [Design Findings &amp; Engineering Invariants](DESIGN_FINDINGS.md)
- [Deterministic LangGraph Orchestration Guide](docs/t3-langgraph-orchestration.md)
- [Benchmark Methodology &amp; Raw Data](docs/t3-langgraph-benchmark.md)
- [Demo Asset Provenance](docs/assets/README.md)
