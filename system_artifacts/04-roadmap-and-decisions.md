# Machina — Decision Log, Repo Blueprint & Build Roadmap

## 1. Locked Architecture Decision Record (ADR Summary)

| # | Decision Area | Locked Choice | Rationale |
| :- | :--- | :--- | :--- |
| 1 | **Project Name & Path** | `Machina` (`/Users/pragadeesh/Projects/Machina`), CLI `machina` | Memorable Greek-rooted name fitting alongside Atlas & Troy |
| 2 | **Core Form** | Real Python software (CLI + FastMCP + LangGraph/Postgres engine) + thin `SKILL.md` | Enforces hard rules in code rather than soft markdown prompts |
| 3 | **Orchestration** | **LangGraph + PostgreSQL** (`AsyncPostgresSaver` + relational query tables) | Native `interrupt()`/resume for DoR & escalation, built-in time-travel checkpoints, fast build velocity |
| 4 | **Concurrency Model** | Two-level graph scoping (`run:<id>` + `task:<run_id>:<task_id>`) | Enables arbitrary per-feature DAGs and parallel T3 Code MCP sessions without checkpoint collisions |
| 5 | **Lifecycle Model** | 8-stage Agile SDLC with **DoR** (entry gate) and **DoD** (exit gate) | Prevents coding on vague/broken baselines and compiles ACs directly into executable holdout tests |
| 6 | **Run Profiles** | `feature`, `bugfix` (red-first), `optimize` (baseline-delta) | Covers daily work on existing repos cleanly with one unified engine |
| 7 | **Planning Authoring** | **Hybrid:** T3 Code via MCP (using subs) + optional LM Studio / free API planner | 100% usable daily with existing subscriptions and 100% ToS-safe |
| 8 | **Holdout Secrecy** | Separate Planner vs. Coder sessions + `:ro` Docker mount outside worktrees | Preserves no-self-grading while still letting T3 Code draft holdouts during planning |
| 9 | **Sandbox Backend** | **Docker-only** (language-agnostic via `.machina/config.yaml`) | Hard CPU/RAM/timeout/network isolation; fails fast if Docker daemon is stopped |
| 10 | **Scope Guard** | **Warn-only** on out-of-scope file edits | Flags unexpected edits in DoD & PR reports without causing brittle false-positive blocks |
| 11 | **Failure Escalation** | **LangGraph `interrupt()`** on exhausted retries or merge conflicts | Lets human inspect worktree, fix manually, grant extra retries, or abort cleanly |
| 12 | **Final Delivery** | Always auto-open GitHub PR via `gh` with AC Traceability Report as PR body | End-to-end factory output ready for review (gracefully writes `report.md` if no remote) |

---

## 2. Planned Repository Structure

```text
Machina/
├── docker-compose.yml           # Local PostgreSQL service
├── pyproject.toml               # Dependencies & `machina` CLI entrypoint
├── system_artifacts/            # Locked design & planning documents
│   ├── 01-vision-and-lifecycle.md
│   ├── 02-architecture-and-state.md
│   ├── 03-interfaces-and-workflows.md
│   └── 04-roadmap-and-decisions.md
├── src/machina/
│   ├── cli.py                   # Typer + Rich CLI
│   ├── mcp_server.py            # FastMCP server for T3 Code
│   ├── config.py                # `.machina/config.yaml` loader & repo detector
│   ├── db/
│   │   ├── schema.sql           # Relational tables (runs, stories, tasks, gate_runs, events)
│   │   └── store.py             # Postgres store + AsyncPostgresSaver bootstrap
│   ├── graphs/
│   │   ├── state.py             # Pydantic / TypedDict states for Run & Task graphs
│   │   ├── run_graph.py         # Parent Agile Sprint graph
│   │   └── task_graph.py        # Per-task Worktree + DoD retry + escalation graph
│   ├── gates/
│   │   ├── dag.py               # Cycle detection (Kahn's algo) & ready-wave scheduler
│   │   ├── dor.py               # Automated Definition of Ready checks
│   │   └── dod.py               # Definition of Done runner + warn-only scope guard
│   ├── sandbox/
│   │   ├── worktree.py          # Git worktree manager + topological merge queue + `gh` PR
│   │   └── docker_runner.py     # Docker-only sandbox with :ro holdouts & resource caps
│   └── workers/
│       ├── planner.py           # Optional LLM planner (LM Studio / free APIs)
│       └── autonomous.py        # Autonomous coding worker loop (Milestone 4)
├── skills/
│   └── SKILL.md                 # Thin T3 Code playbook
└── tests/
```

---

## 3. Incremental Build Roadmap

### Milestone 1: Core Infrastructure (Postgres + DAG + Worktrees + Docker Sandbox)
- Initialize Python package (`pyproject.toml`, `machina` CLI skeleton) and `docker-compose.yml` for PostgreSQL.
- Implement `db/schema.sql`, `db/store.py`, and `.machina/config.yaml` (`machina init`).
- Implement `gates/dag.py` (cycle detection, topological wave scheduler).
- Implement `sandbox/worktree.py` (isolated worktree creation/cleanup, warn-only scope diff) and `sandbox/docker_runner.py` (Docker-only execution, `:ro` holdout mount, CPU/RAM/timeout caps).
- **Exit Check:** Spin up a worktree on a fixture repo, mount a hidden holdout test read-only in Docker, and record the gate result in Postgres.

### Milestone 2: Agile LangGraph Control Plane (DoR, DoD, Escalation & Merge Queue)
- Implement `graphs/run_graph.py` and `graphs/task_graph.py` backed by `AsyncPostgresSaver`.
- Implement `gates/dor.py` (`feature` baseline health, `bugfix` red-first check, `optimize` baseline capture) + `interrupt()` human approval (`machina approve`).
- Implement `gates/dod.py` + bounded retry loop + human escalation `interrupt()` (`machina resume`).
- Implement topological merge queue, AC Traceability `report.md` generator, and automatic `gh pr create`.
- **Exit Check:** Run pauses at DoR in Postgres, resumes on `machina approve`, bounces back on failing DoD, escalates cleanly on retry exhaustion, and opens a PR with AC proof when green.

### Milestone 3: T3 Code MCP Server & Playbook (Daily Driver Ready)
- Implement `mcp_server.py` (8 FastMCP tools wired to Postgres-backed `run_graph` & `task_graph`).
- Add `skills/SKILL.md` enforcing separate Planner vs. Coder sessions.
- **Exit Check:** Run a real feature or bugfix end-to-end on an existing repository directly from T3 Code.

### Milestone 4: Autonomous Worker Mode & Benchmarks *(+ Phase 2 Web Dashboard)*
- Implement `workers/planner.py` and `workers/autonomous.py` (provider-agnostic OpenAI-compatible loop for LM Studio / free APIs).
- Run and publish Pass@1 vs. Pass@K benchmark results across fixture repo tasks.
- **Phase 2:** Add `machina ui` (FastAPI + live DAG, worktree, gate logs, and telemetry dashboard).
