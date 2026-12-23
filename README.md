# Machina

**Local-first, deterministic Software Factory Control Plane for LLM coding agents.**

Machina wraps AI coding agents in enforceable software-engineering infrastructure: it turns a feature request, bug report, or optimization goal into a reviewed plan, isolated Git worktrees, Docker-only verification gates, and merge-ready pull requests with traceable acceptance-criteria proofs.

It is built for two workflows that share the same engine:

1. **Daily driver with T3 Code** — interactive planning and execution sessions run through Machina's TUI and MCP server, backed by real Git, PostgreSQL, LangGraph checkpoints, Docker verification, hidden holdout tests, and reports.
2. **Headless/autonomous runs** — an OpenAI-compatible planner/worker loop can execute tasks unattended while keeping the same gates, retries, and escalation rules.

## Machina in action

All clips below are real Machina runs captured from screen recordings and converted to sped-up GIFs (resized and palette-optimized; no mocked UI). Raw recordings live in the gitignored `.machina/recordings/` directory; exact clips and speeds are listed in [`docs/assets/README.md`](docs/assets/README.md).

### Planning → plan review → confirm

![Machina TUI planning, DoR/DoD review, task DAG, and plan confirmation](docs/assets/machina-planning-review.gif)

*Normal feature run (`farewell()` helper): 2-minute clip at 8× speed, 15 seconds.*

### Zero-command setup: plan review → executor dispatch

![Machina TUI zero-command plan review, DoR document, and executor dispatch](docs/assets/machina-zero-command-plan.gif)

*`run-06c3f9fb` (zero-command TUI setup): 3-minute clip at 10× speed, 18 seconds.*

### Zero-command setup: final task verification → completed run

![Machina TUI task verification, merge queue, and completed zero-command run](docs/assets/machina-zero-command-complete.gif)

*Same run: final task verification and completion at 12× speed, 18.2 seconds.*

## What Machina does

```text
Request
  └─ Planner drafts:
       User Stories + Given/When/Then Acceptance Criteria
       Interface Contract
       Task DAG (dependencies + allowed_files)
       Hidden Holdout Tests (stored outside worktrees)
  └─ Human reviews and Confirms the plan (DoR checkpoint)
  └─ Executor/worker implements tasks in isolated Git worktrees
  └─ Docker-only DoD gate runs lint, typecheck, unit tests, hidden holdouts (:ro), and optional benchmark delta
       └─ fail → sanitized trace → bounded retry / human escalation
  └─ Topological merge queue → integration verification → PR + AC traceability report
```

Key capabilities:

- **Plan review in the TUI** — inspect Stories & ACs, Definition of Ready, Definition of Done, tasks, events, diffs, report, and PR details before execution starts.
- **No self-grading** — hidden holdout tests live outside worktrees and are mounted read-only into Docker during verification.
- **Isolated execution** — every task gets its own Git worktree and branch; failed checks return a sanitized trace for bounded retries.
- **Zero-command startup** — launching the TUI auto-creates `.machina/config.yaml`, auto-selects a T3 provider/model when available, starts PostgreSQL via repo Compose or a built-in Docker container, and initializes the Machina + LangGraph schema.
- **Fast Mode** — skip planning/DoR/DoD for quick bursts, while keeping live status, diffs, and a completed run record.
- **Traceable delivery** — every run writes stories, AC proofs, gate records, an AC Traceability & Telemetry Report, and optional PR demo videos.

## Real-world benchmarks: without Machina vs with Machina

Each graph isolates one measured software-engineering dimension (**Without Machina → With Machina**):

| | |
| :---: | :---: |
| ![Edge-case reliability (budget/mid models)](docs/evidence/graph-edge-budget.svg) | ![Edge-case reliability (frontier model)](docs/evidence/graph-edge-frontier.svg) |
| ![Full-feature correctness](docs/evidence/graph-correctness.svg) | ![Code modularity](docs/evidence/graph-modularity.svg) |
| ![Simple/clean functions (low complexity)](docs/evidence/graph-simplicity.svg) | ![Test coverage depth](docs/evidence/graph-test-depth.svg) |

![Per-request token and cost savings](docs/evidence/graph-token-savings.svg)

### 1. Edge-case reliability across model tiers (No Self-Grading)

Measured on **2026-12-23** at base commit `5d2c2c9` on a 12-edge-case DAG concurrency & file-lock scheduler (`select_runnable_tasks` in `src/machina/gates/dag.py`), run across 3 model tiers in 6 isolated Git worktrees:

| Model Tier | Without Machina (Self-Graded) | With Machina (Contract + Holdout Gate) | Gain |
| :--- | :---: | :---: | :---: |
| **Flash-Lite** (budget) | **25%** (`3/12`, self-graded pass) | **100%** (`12/12`) | **+75 pts** |
| **Flash** (mid-tier) | **25%** (`3/12`, self-graded pass) | **100%** (`12/12`) | **+75 pts** |
| **Neon** (frontier) | **75%** (`9/12`, self-graded pass) | **100%** (`12/12`) | **+25 pts** |

- **Key finding:** Every unguided baseline self-graded its own tests as passing while shipping **3 to 9 broken edge cases** (missing `TaskStatus.READY`, `max_parallel <= 0`, unscoped `allowed_files=[]` race conditions, and cycle validation). With Machina's upfront interface contract + hidden holdouts, **Flash-Lite (`100%`) beat unguided Frontier Neon (`75%`) by +25 pts**.
- **Scope & fairness note:** Single trial per tier (`n = 1`). Without-Machina arms received only the natural-language user prompt (no interface contract), whereas With-Machina arms received the Machina Planner's interface contract (without seeing the 12 hidden holdout tests). This measures the combined effect of upfront contract specification + No Self-Grading holdout verification.

### 2. Architectural & maintainability health (full multi-module feature)

Measured head-to-head on **2026-12-23** on a real, multi-subsystem feature — **zero-command TUI setup** — starting from the exact same base commit (`d3895c3`) and the exact same prompt:

> Make Machina setup zero-command in the TUI: auto-create `.machina/config.yaml` on TUI launch when missing, auto-start PostgreSQL and initialize the schema without requiring a repository `docker-compose.yml`, and auto-select the T3 provider/model from the catalog when unset. No manual `init` or `db-init` should be needed. Add focused regression tests.

- **Without Machina (Baseline):** Fresh coding agent in an isolated detached worktree at `d3895c3` using a normal direct-coding workflow (no Machina MCP, no contract/DAG, no hidden holdouts, no Docker gates).
- **With Machina (`run-06c3f9fb` → `d6fcb29`):** Same prompt executed through Machina's lifecycle (4 stories, 13 ACs, 5-task DAG, isolated worktrees, Docker-only DoD + `:ro` holdout gates).

| Code Quality Dimension | Without Machina (Baseline) | With Machina (`run-06c3f9fb`) | Delta |
| :--- | :---: | :---: | :---: |
| **Black-box behavioral correctness** (10 end-to-end edge cases) | **90%** (`9/10`) | **100%** (`10/10`) | **+10 pts** |
| **Dedicated production modules created** | `0` (inlined into existing files) | **`2`** (`repo_setup.py`, `postgres_bootstrap.py`) | **+2 modules** |
| **Net lines added to monolithic `tui.py`** | `+104` (`+145 / -41`) | **`+38`** (`+96 / -58`) | **−63.5% bloat** |
| **Avg cyclomatic complexity** (new top-level prod functions) | `8.60` (`40%` > CC 10) | **`6.18`** (`9.1%` > CC 10) | **−28.1% complexity** |
| **Avg / max function length** (new top-level prod functions) | `29.8` / `94` lines | **`16.4` / `50` lines** | **−45.0% avg / −46.8% max** |
| **New offline regression tests** | `5` tests (`+247` lines) | **`24` tests** (`+608` lines) | **4.8× more tests** |
| **Test-to-production line ratio** | `0.95×` | **`1.73×`** | **+81.8% ratio** |
| **Existing test files modified** | `3` modified (`0` new modules) | **`0` modified** (`3` new test modules) | **0 existing test churn** |
| **Lint (`ruff check --ignore EXE002 .`)** | Passed (`0` errors) | Passed (`0` errors) | Parity |

> Full methodology, caveats (including `n = 1`, modified-function complexity, and 5 integration-check attempts on `run-06c3f9fb`), and raw metrics are in [`docs/evidence/code-quality-benchmark.md`](docs/evidence/code-quality-benchmark.md) and [`docs/evidence/code-quality-benchmark.json`](docs/evidence/code-quality-benchmark.json).

### 3. Per-request token & API cost efficiency (thread reuse)

Measured on `gemini-4-helium` from `t3 usage tokens` and `transcript.jsonl` comparing **Dec 21, 2026** (10 fresh sessions, 384 requests) vs **Dec 22, 2026** (1 reused thread, 108 requests; acceptance evidence in [`docs/evidence/README.md`](docs/evidence/README.md)):

| Metric | Fresh threads (Dec 21 · 384 req) | Reused thread (Dec 22 · 108 req) | Delta |
| :--- | ---: | ---: | ---: |
| Uncached input tokens / request | 14,937 | 3,131 | **−79.0%** |
| API-equivalent cost / request | $0.0391 | $0.0165 | **−57.8%** |
| Cache hit rate | 91.6% | 96.9% | **+5.3 pts** |
| Cold vs warm turn first-call uncached input | 16,831 | 2,819 | **−83.3%** |

## Quick start

Requirements: Python **3.11+**, Git, and Docker (Docker is used for sandboxed verification and can also bootstrap PostgreSQL). An existing PostgreSQL instance can be supplied via `MACHINA_DATABASE_URL`.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
machina tui
```

On macOS/Linux use `source .venv/bin/activate`.

On first launch inside a repository, Machina:

1. Creates `.machina/config.yaml` from detected repository conventions if missing.
2. Auto-selects the first usable T3 Code provider/model when none is configured.
3. Starts PostgreSQL via `docker compose up -d` if a repo compose file exists, or via the built-in `machina-postgres` Docker container otherwise.
4. Applies the Machina relational schema and LangGraph checkpoint tables.
5. Opens the TUI ready for a Feature, Bugfix, or Optimize run.

## Using Machina

### TUI

```bash
machina tui [REPO_PATH]
```

Common TUI controls: `Tab` cycles tabs/profiles, `F1`–`F6` switch tabs (Overview, Stories & ACs, DoR & DoD, Events, Report, PR), `Ctrl+B` toggles the sidebar, `Ctrl+N` cycles runs, `Ctrl+L` clears output, and `/` opens slash commands (see `/help` inside the TUI).

### MCP server (for T3 Code and other MCP hosts)

```bash
machina mcp
```

This starts the stdio FastMCP server exposing Machina tools such as `machina_submit_plan`, `machina_status`, `machina_claim_task`, `machina_report_status`, `machina_verify_task`, `machina_merge_task`, `machina_fast_status`, and `machina_plan_task`. T3 Code connects to this server, and the playbook in [`skills/SKILL.md`](skills/SKILL.md) defines the planner/coder session workflow.

### CLI essentials

```bash
machina doctor                 # check git, gh, Docker, PostgreSQL, and repo config
machina status [RUN_ID]        # list runs or inspect a run's task DAG
machina approve RUN_ID         # confirm a reviewed plan (or --reject)
machina dor RUN_ID             # run Definition of Ready checks
machina report RUN_ID --write  # render/write the AC traceability & telemetry report
machina plan --type feature --spec "..." --repo .   # optional LLM-generated plan
machina run RUN_ID --autonomous --model ...         # unattended worker loop
```

## Architecture

| Path | Responsibility |
| :--- | :--- |
| [`src/machina/tui.py`](src/machina/tui.py) | Textual TUI: live pipeline, plan review, DoR/DoD, tasks, conversation, diff, PR, reports, and zero-command setup |
| [`src/machina/engine.py`](src/machina/engine.py) | Control-plane facade coordinating artifacts, DB state, worktrees, gates, and LangGraph graphs |
| [`src/machina/mcp_server.py`](src/machina/mcp_server.py) | FastMCP stdio server exposing Machina tools |
| [`src/machina/planning_docs.py`](src/machina/planning_docs.py) | Interactive planning session and review-document state |
| [`src/machina/gates/`](src/machina/gates/) | DAG validation, DoR entry checks, Docker-only DoD exit gates, scope guard |
| [`src/machina/graphs/`](src/machina/graphs/) | LangGraph parent run graph and per-task child graph |
| [`src/machina/sandbox/`](src/machina/sandbox/) | Docker runner with `:ro` holdouts and Git worktree/branch manager |
| [`src/machina/db/`](src/machina/db/) | PostgreSQL store + schema for runs, stories, tasks, gates, and events |
| [`src/machina/repo_setup.py`](src/machina/repo_setup.py) / [`postgres_bootstrap.py`](src/machina/postgres_bootstrap.py) | Zero-command config/T3 selection and PostgreSQL bootstrap |
| [`src/machina/t3_catalog.py`](src/machina/t3_catalog.py) | Dynamic T3 provider/model/thinking-capability discovery |
| [`src/machina/demos.py`](src/machina/demos.py) / [`reports.py`](src/machina/reports.py) | Demo video capture/upload and PR traceability reports |
| [`src/machina/workers/`](src/machina/workers/) | OpenAI-compatible LLM planner and autonomous implementation worker |
| [`tests/`](tests/) | Offline unit/regression suite plus optional live Docker/PostgreSQL integration test |

## Engineering invariants

1. **No self-grading** — hidden holdout tests are stored outside task worktrees and mounted read-only into Docker.
2. **Strict isolation** — tasks run in separate Git worktrees; verification runs in Docker with resource and timeout caps.
3. **Crash-resumable state** — run/task progress is checkpointed in PostgreSQL via LangGraph `AsyncPostgresSaver`.
4. **Bounded retries & human escalation** — retry caps and timeouts prevent loops; exhausted retries or merge conflicts pause via LangGraph interrupts for human decisions.
5. **Deterministic gates only** — tasks reach `VERIFIED`/`MERGED` only when real commands exit `0` inside the configured gates.

## Documentation & evidence

- [Vision, identity & Agile lifecycle](system_artifacts/01-vision-and-lifecycle.md)
- [Architecture & state](system_artifacts/02-architecture-and-state.md)
- [Interfaces & workflows](system_artifacts/03-interfaces-and-workflows.md)
- [Roadmap & decisions](system_artifacts/04-roadmap-and-decisions.md)
- [Code quality benchmark: without vs with Machina](docs/evidence/code-quality-benchmark.md)
- [Thread-reuse token & cost evidence](docs/evidence/README.md)
- [T3 Code / MCP playbook](skills/SKILL.md)
- [Demo GIF provenance & capture details](docs/assets/README.md)
