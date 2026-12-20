# Machina — Vision, Identity & Agile Lifecycle

## 1. What Machina Is
**Machina** is a local-first, deterministic **Software Factory Control Plane** written in Python. It wraps LLM coding agents in enforceable software-engineering infrastructure—turning a feature spec, bug report, or optimization goal into verified, merge-ready pull requests on any existing Git repository.

Machina is built for two equal goals:
1. **Daily driver inside T3 Code:** Connects to T3 Code via CLI + MCP so interactive coding sessions (using existing consumer subscriptions, 100% ToS-safe) run on top of real factory guarantees—isolated `git worktree`s, contract-first task DAGs, tamper-proof Docker holdout verification, and a topological merge queue.
2. **Benchmarkable autonomous software factory:** Supports an autonomous worker mode (using local LM Studio or free OpenAI-compatible developer APIs) to measure Pass@1 / Pass@K lifts from deterministic Agile gates and bounded retry loops.

## 2. Explicit Anti-Goals (What Machina Is NOT)
- **Not a prompt/skill pack:** Rules are enforced in code (LangGraph state transitions, Postgres checkpoints, `git worktree` isolation, Docker exit codes), not merely suggested in markdown.
- **Not a ToS-violating CLI wrapper:** Never automates or scrapes consumer subscription CLIs. Subscriptions stay strictly interactive in T3 Code; autonomous runs use standard developer APIs or local models.
- **Not a multi-tenant cloud SaaS:** Local-first single-developer + CI-ready engine.
- **Not language-specific:** 100% language-agnostic; any repo runs via its `.machina/config.yaml` Docker image and gate commands (just like GitHub Actions).

---

## 3. The 8-Stage Agile Software Factory Lifecycle

Machina maps classic Agile SDLC stages directly onto deterministic stations, artifacts, and hard entry/exit gates:

```text
1. User Request (Epic / Bug Report / Perf Goal)
        │
        ▼
2. User Stories  ("As a <role>, I want <X>, so that <Y>")
        │
        ▼
3. Acceptance Criteria  ("Given / When / Then" — testable conditions)
        │
        ▼
4. Tech Design, Task DAG & Hidden Holdout Tests
   • Repo scan (structure, conventions, existing tests)
   • Interface Contract (types, function signatures, API schemas)
   • Task DAG (tasks, dependencies, file ownership)
   • Holdout Tests (compiled 1-to-1 from ACs, stored OUTSIDE worktrees)
        │
        ▼
5. ═══ DEFINITION OF READY (DoR) GATE ═══  ◄── Entry Gate
   • Automated checks: no DAG cycles, grounded paths, clean Docker baseline
     (+ bugfix red-test check / optimize baseline metric capture)
   • Human approval via LangGraph interrupt() (`machina approve`)
        │
        ▼
6. Sprint Execution (Isolated Git Worktrees)
   • Interactive Mode: T3 Code claims tasks via MCP in fresh sessions
   • Autonomous Mode: built-in worker loop via LM Studio / free APIs
        │
        ▼
7. ═══ DEFINITION OF DONE (DoD) GATE ═══   ◄── Exit Gate (Docker-only)
   • Lint / Typecheck / Existing Unit Tests / Hidden Holdouts / Metric Delta
   • Scope Guard (warns on out-of-scope edits without blocking green builds)
   • Fail? Bounce back to Step 6 with sanitized failure trace (bounded retries)
   • Retries exhausted? Pause via LangGraph interrupt() for human escalation
        │
        ▼
8. Topological Merge Queue & Auto-PR Delivery
   • Rebase onto `machina/<run-id>` integration branch in DAG order
   • Re-run integration verification in Docker
   • Open GitHub PR via `gh` with AC Traceability & Telemetry Report
```

---

## 4. Run Profiles (Existing Repos)

All three daily engineering workflows run on the exact same engine, parameterized by **Run Profile**:

| Profile | Typical DAG Shape | DoR Gate Requirement | DoD Gate Requirement |
| :--- | :--- | :--- | :--- |
| **`feature`** | Multi-task DAG (parallel where independent) | Clean baseline tests on `base` + grounded DAG + holdouts compiled | Lint + typecheck + unit tests + **hidden holdout tests** exit `0` |
| **`bugfix`** | 1–2 task DAG | **Red-first gate:** repro holdout test MUST **fail** on `base` commit | Repro test now **passes** + existing test suite stays green |
| **`optimize`** | 1–2 task DAG | **Baseline capture:** benchmark runs on `base` inside Docker and records baseline metric | All correctness/equivalence tests pass **AND** benchmark beats target threshold |

---

## 5. The 5 Non-Negotiable Engineering Invariants
1. **No Self-Grading:** Holdout acceptance tests live outside worktrees (`.machina/runs/<id>/holdouts/`) and mount read-only (`:ro`) into Docker.
2. **Strict Isolation:** Every task runs in its own `git worktree` + branch; verification runs exclusively in Docker containers with CPU, RAM, and timeout caps.
3. **Crash-Resumable State:** Every run and task checkpoint is persisted in PostgreSQL via LangGraph `AsyncPostgresSaver`.
4. **Hard Budgets & Clean Escalation:** Per-task retry caps and container timeouts prevent runaway loops; exhausted retries or merge conflicts pause cleanly via `interrupt()` for human escalation.
5. **Deterministic Gates Only:** A task cannot reach `VERIFIED` or `MERGED` unless real commands exit `0` inside Docker.
