# Machina — Interfaces, Dual-Mode Workflows & Holdout Isolation

## 1. Dual-Mode Execution Model

Machina uses the **exact same LangGraph + Postgres control plane** for both interactive and autonomous workflows:

### Mode A: Interactive T3 Code Mode *(Daily Driver — 100% ToS-Safe with Subscriptions)*
1. **Planning Session (Planner Context):**
   - You describe a feature, bug, or optimization in T3 Code.
   - A dedicated planning session/subagent inspects the repo and submits **User Stories**, **Acceptance Criteria**, **Interface Contract**, **Task DAG**, and **Hidden Holdout Tests** to Machina via MCP (or `machina plan`).
   - Holdout tests are written strictly into `.machina/runs/<run-id>/holdouts/`, outside all git worktrees.
2. **Definition of Ready (`machina dor` + `machina approve`):**
   - Machina validates DAG acyclicity, checks repo baseline health in Docker (plus red-first check for `bugfix` or baseline metric capture for `optimize`), and pauses at `dor_human_approval` (`interrupt()`).
   - You review and run `machina approve <run-id>`, unlocking root DAG tasks.
3. **Coding Sessions (Fresh Coder Context — No Self-Grading):**
   - In a **fresh T3 Code session/subagent** (which has never seen `.machina/runs/<id>/holdouts/`), the agent calls `machina_claim_task`.
   - Machina creates an isolated `git worktree` and returns only the task brief, interface contract, AC summary, and worktree path.
   - The agent implements the task and calls `machina_verify_task`.
   - Machina runs the **DoD Gate** in Docker (mounting holdouts `:ro`) and returns pass/fail + a sanitized failure trace (never leaking holdout test source).
   - Once `VERIFIED`, the agent (or you) calls `machina_merge_task` to land it into the topological merge queue and unlock downstream tasks.
4. **Delivery:**
   - When the final task merges and integration checks pass, Machina generates `report.md` (AC Traceability + Telemetry) and automatically opens a GitHub PR via `gh pr create`.

### Mode B: Autonomous Worker Mode *(Unattended Runs & Resume Benchmarks)*
- Triggered via `machina run <run-id> --autonomous --model <endpoint>`.
- Uses a provider-agnostic OpenAI-compatible HTTP client (local **LM Studio**, **Google AI Studio Gemini free tier**, **OpenRouter**, or **Groq**) to drive both the planner and the `implement` node in `task_graph`.
- Enables reproducible **Pass@1 vs. Pass@K** and **retry-recovery** benchmarks across real repository tasks at $0 API cost.

### Mode C: T3-Driven LangGraph Orchestration *(Deterministic Control Plane)*
- Triggered via `machina orchestrate --spec "..." --repo .` (fresh plan) or `machina run <run-id> --engine t3` (approved run).
- Machina's `graphs/sprint_graph.py` owns orchestration in code: it dispatches T3 Code threads for Planner, Tester, and each Exec task; waits/polls thread state; tracks per-worker thread ids/attempts in `orchestrator_workers`; bounds parallel waves; runs Docker DoD + integration gates; retries with sanitized traces; escalates exhausted tasks; and propagates aborts/timeouts via `interrupt_t3_threads`.
- T3 Code remains the execution engine on the selected provider/model/auth; workers do not need to call `machina_claim_task`/`machina_verify_task`/`machina_merge_task` themselves.
- See [`docs/t3-langgraph-orchestration.md`](../docs/t3-langgraph-orchestration.md).

---

## 2. CLI Surface (`machina`)

| Command | Description |
| :--- | :--- |
| `machina init` | Inspects the target repo and generates `.machina/config.yaml` (Docker image + lint/typecheck/test/holdout commands) |
| `machina plan --type <feature\|bugfix\|optimize> --spec <file\|text>` | Creates a run and populates Stories, ACs, Contract, Task DAG, and Holdouts (via MCP submission or configured LLM) |
| `machina dor <run-id>` | Runs automated **Definition of Ready** checks in Docker |
| `machina approve <run-id>` | Resumes the `dor_human_approval` LangGraph `interrupt()` and unlocks root tasks |
| `machina status [run-id]` | Rich terminal view of the Task DAG, active worktrees, attempts, gate results, and interrupts |
| `machina resume <run-id> <task-id>` | Resolves a human-escalation `interrupt()` (grant retries, re-verify after manual fix, or abort) |
| `machina run <run-id> --autonomous` | Executes unlocked tasks unattended via the built-in OpenAI-compatible worker loop |
| `machina run <run-id> --engine t3` | Executes an approved run with Machina's LangGraph orchestrating T3 Code worker threads |
| `machina orchestrate --spec "..."` | Plans/approves/tests/executes/merges/opens PR with deterministic T3-thread orchestration (`--resume approve\|retry\|abort`) |
| `machina report <run-id>` | Prints/writes the AC Traceability & Telemetry Report (`report.md`) |
| `machina mcp` | Starts the stdio **FastMCP** server for T3 Code |

---

## 3. MCP Server Tool Surface (FastMCP — 8 Focused Tools)

### Planning Tools *(Used by the Planner Session)*
1. `machina_submit_plan(repo_path, profile, intent, stories, contract, tasks, holdouts)` — Creates a run, persists artifacts & holdouts outside worktrees, and kicks off automated DoR checks.
2. `machina_get_dor_status(run_id)` — Returns automated DoR check results and whether human approval is pending.

### Execution Tools *(Used by Fresh Coder Sessions)*
3. `machina_status(run_id)` — Returns DAG state, unlocked `READY` tasks, and overall progress.
4. `machina_claim_task(run_id, task_id?)` — Spawns the task's `git worktree` and returns the task brief, interface contract, AC summary, and worktree path *(never holdout test source)*.
5. `machina_verify_task(run_id, task_id)` — Resumes the task's `task_graph` to run the **Docker DoD Gate**; returns structured pass/fail, scope warnings, and sanitized failure trace.
6. `machina_merge_task(run_id, task_id)` — Merges a `VERIFIED` task through the topological merge queue, cleans up its worktree, and returns newly unlocked downstream tasks.
7. `machina_get_trace(run_id, task_id)` — Fetches the latest gate output, failure trace, or benchmark delta.
8. `machina_release_task(run_id, task_id, reason)` — Cleanly releases/aborts a claimed task.

---

## 4. Thin T3 Code Playbook (`skills/SKILL.md`)
A minimal 1-file skill instructing T3 Code to:
- Separate planning (drafting Stories/ACs/Contract/DAG/Holdouts) from coding (fresh session/subagent per task).
- Never read `.machina/runs/<id>/holdouts/`.
- Always work inside the claimed worktree path and pass `machina_verify_task` before claiming completion.
