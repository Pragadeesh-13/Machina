# Machina — System Architecture, LangGraph Design & Data Model

## 1. High-Level Architecture (4 Layers)

```text
┌──────────────────────────────────────────────────────────────────────┐
│ 1. INTERFACES                                                        │
│    CLI (Typer + Rich)  │  MCP Server (FastMCP)  │  Phase 2: Web UI   │
└────────────────────────┴───────────┬────────────┴────────────────────┘
                                     ▼
┌──────────────────────────────────────────────────────────────────────┐
│ 2. ORCHESTRATION & CONTROL PLANE (LangGraph + PostgreSQL)            │
│    • Parent `run_graph` (thread_id: run:<run_id>)                    │
│    • Child `task_graph` (thread_id: task:<run_id>:<task_id>)         │
│    • AsyncPostgresSaver (checkpoints, time-travel, interrupt/resume) │
│    • Relational SQL Store (runs, stories, tasks, gate_runs, events)  │
│    • Gates: DoR, DoD, DAG Validator, Topological Merge Queue         │
└────────────────────────┬────────────────────────┬────────────────────┘
                         ▼                        ▼
┌───────────────────────────────────┐  ┌───────────────────────────────┐
│ 3. ISOLATION & EXECUTION          │  │ 4. WORKERS (Dual Mode)        │
│    • Git Worktree Manager         │  │    • Interactive: T3 Code MCP │
│    • Scope Guard (warn-only)      │  │    • Autonomous: OpenAI-compat│
│    • Docker-Only Sandbox (:ro)    │  │      loop (LM Studio / APIs)  │
└───────────────────────────────────┘  └───────────────────────────────┘
```

---

## 2. Two-Level LangGraph Design

Scoping LangGraph into a **Parent Run Graph** and **Per-Task Child Graphs** with independent Postgres `thread_id`s enables arbitrary per-feature DAG shapes and **concurrent T3 Code sessions** without checkpoint write collisions.

### 2.1 Parent Graph: `run_graph` (`thread_id = "run:<run_id>"`)
Owns the Agile Sprint lifecycle from Intent through DoR approval, DAG wave dispatch, topological integration, and final PR creation:

```text
[repo_scan]
     │
     ▼
[spec_and_stories]       ──► User Stories + Given/When/Then ACs
     │
     ▼
[design_and_holdouts]    ──► Interface Contract + Task DAG + Holdout Tests
     │
     ▼
[dor_gate]               ──(auto DoR fail)──► loop back / escalate
     │ (auto DoR pass)
     ▼
[dor_human_approval]     ◄── LangGraph interrupt() persisted in Postgres
     │                       Resumed by `machina approve <run-id>`
     ▼
[dispatch_ready_wave]    ──► Unlocks PENDING tasks whose depends_on are MERGED
     │                       • Autonomous: LangGraph Send() fans out task_graphs
     │                       • Interactive MCP: unlocks per-task threads
     ▼
[integration_merge]      ──► Topological rebase + Docker integration check
     │
     ├──(more PENDING tasks)──► loop back to [dispatch_ready_wave]
     └──(all MERGED)──────────► [open_pr_and_report] ──► END
```

### 2.2 Child Graph: `task_graph` (`thread_id = "task:<run_id>:<task_id>"`)
Owns a single task's worktree, coding iterations, DoD verification loop, and human escalation:

```text
[create_worktree]        ──► Creates git worktree + branch `machina/<run>/<task>`
        │
        ▼
   [implement] ◄────────────────────────────────────────┐
        │ • Autonomous: LLM coding loop                 │ (DoD fail &
        │ • Interactive MCP: LangGraph interrupt()!     │  attempts < max_retries;
        │   T3 Code edits files, then calls             │  sanitized trace passed)
        │   `machina_verify_task` → Command(resume=...) │
        ▼                                               │
    [dod_gate]           ──(fail, retries left)─────────┘
        │
        ├──(fail, retries exhausted)──► [human_escalation] (interrupt())
        │                                 ├─ grant retries → [implement]
        │                                 ├─ manual fix    → [dod_gate]
        │                                 └─ abort         → [mark_failed] → END
        │
        └──(pass)─────────────────────► [mark_verified] ──► END
```

---

## 3. PostgreSQL Data Model

PostgreSQL runs locally via `docker-compose.yml` and stores two complementary layers:
1. **LangGraph Checkpointer (`AsyncPostgresSaver`):** Managed tables (`checkpoints`, `checkpoint_blobs`, `checkpoint_writes`) providing durable pause/resume (`interrupt()`) and full time-travel debugging.
2. **Queryable Relational Tables (`schema.sql`):** Updated atomically by deterministic nodes so CLI `machina status`, MCP tools, and Phase 2's Web Dashboard can query progress and telemetry directly via SQL:
   - `runs`: `id`, `repo_path`, `profile` (`feature|bugfix|optimize`), `base_commit`, `integration_branch`, `status`, `baseline_metrics_json`, `pr_url`, `created_at`, `updated_at`
   - `stories`: `id`, `run_id`, `title`, `story_text`, `acceptance_criteria_json`
   - `tasks`: `id`, `run_id`, `title`, `description`, `depends_on_json`, `allowed_files_json`, `branch_name`, `worktree_path`, `status`, `attempts`, `max_retries`, `claimed_by`, `updated_at`
   - `gate_runs`: `id`, `run_id`, `task_id`, `gate_type` (`dor|dod|integration`), `passed`, `checks_json`, `scope_warnings_json`, `sanitized_trace`, `duration_ms`, `created_at`
   - `events`: `id`, `run_id`, `task_id`, `event_type`, `payload_json`, `created_at` *(append-only audit log)*

---

## 4. On-Disk Artifacts Layout (`.machina/`)

Stored per target repository (gitignored) so it never pollutes the target repo's commits:

```text
.machina/
├── config.yaml                  # Docker image / Dockerfile + gate commands (language-agnostic)
└── runs/<run-id>/
    ├── intent.md                # Original feature / bug / optimization request
    ├── stories.yaml             # User Stories + Given/When/Then ACs
    ├── contract.md              # Interface Contract (types, APIs, error shapes)
    ├── tasks.yaml               # Task DAG (id, title, depends_on, allowed_files)
    ├── holdouts/                # NEVER inside worktrees; mounted :ro into Docker
    │   ├── ac_01_test.*
    │   └── bench.*              # (optimize profile)
    ├── worktrees/               # Active isolated git worktrees
    │   └── T1/
    └── report.md                # Final AC Traceability + Telemetry Report (also PR body)
```

---

## 5. Sandbox, Scope Guard & Merge Rules
- **Docker-Only Sandbox:** Every DoR, DoD, and integration check executes inside a fresh Docker container with explicit CPU, memory, and timeout caps, optional `--network none`, and `.machina/runs/<id>/holdouts/` mounted **read-only (`:ro`)**. If the Docker daemon is not running, Machina fails fast with a clear error.
- **Warn-Only Scope Guard:** Before running DoD tests, `git diff --name-only` is compared against `task.allowed_files`. Out-of-scope edits are recorded as warnings in `gate_runs.scope_warnings_json` and surfaced in the DoD & PR reports, without blocking a green build.
- **Topological Merge Queue & Escalation:** Verified task branches rebase onto `machina/<run-id>` in DAG order and re-run integration checks in Docker. If a Git merge conflict occurs, the graph pauses via `interrupt()` for human escalation. Once all tasks merge cleanly, Machina pushes the integration branch and opens a GitHub PR via `gh pr create` with `report.md` as the PR body.
