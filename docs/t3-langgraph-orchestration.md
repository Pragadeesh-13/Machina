# T3-Driven LangGraph Orchestration

Machina can own the orchestration loop itself while continuing to use **T3 Code as the
execution engine** (providers, model auth, streaming, and tool loops).

## Split of responsibilities

| Layer | Owner |
| :--- | :--- |
| Decide *when* to spawn Plan / Tester / Exec workers, enforce DAG wave order, bound parallelism, track retries/escalations, run Docker DoD + integration gates, merge and open the PR | **Machina** (`graphs/sprint_graph.py`) |
| Run each Plan / Tester / Exec worker on the user's selected provider/model/auth, stream its activity, execute its tools | **T3 Code** (one T3 thread per worker) |

Unlike the interactive MCP flow (`run_graph` / `task_graph` pause at
`interrupt("await_implementation")` and wait for an external T3 agent to call MCP
tools), the sprint graph performs all decisions in code:

```text
START
  -> prepare_plan        (dispatch Planner T3 thread; wait for machina_submit_plan)
  -> approve_plan        (optional human interrupt, or --auto-approve)
  -> start_sprint        (dispatch Tester T3 thread when holdouts are pending)
  -> schedule_wave       (READY tasks, bounded by max_parallel)
       |-- Send(run_task) per task
       |     claim_task -> dispatch/reuse Exec T3 thread -> wait ->
       |     Docker verify_task -> retry with sanitized trace (bounded) ->
       |     escalating task -> merge_task (integration gate on final task)
       |-- Send(finish_tester) once
       |     wait Tester thread -> scan holdouts dir -> submit_holdouts
       +-> schedule_wave (next wave / escalation / failure / finalize)
  -> finalize_run | fail_run | escalation_gate (optional human interrupt)
END
```

## What Machina tracks natively

- Every worker is recorded in run metrics under `orchestrator_workers`
  (`role`, `thread_id` / `thread_ids`, `status`, `attempts`, `worktree_path`,
  `merged_sha`, ...). No LLM has to remember to pass `worker="..."` or call
  `machina_fast_status`.
- T3 thread lifecycle is normalized by `t3_runtime.py`: `status`, `activeRunId`,
  `latestRunId`, `waitingForInput`, and `error` are polled via `t3 thread show --json`.
- DoD verification always runs in Machina (`engine.verify_task` -> Docker), never in the
  worker LLM. Retries reuse the same T3 thread with the sanitized failure trace.
- Timeouts and run aborts propagate to active T3 threads via `interrupt_t3_threads`
  (which also interrupts active child subagents). The TUI abort path now includes
  orchestrator worker thread ids.
- The integration Docker gate runs when the final task merges so all parallel-wave
  holdouts are present on the integration branch before the PR opens.

## CLI

```powershell
# Full deterministic run from a request (plan -> approval -> tester + exec -> PR)
machina orchestrate --repo . --type feature --spec "Add a slugify helper"
machina orchestrate <run-id> --resume approve   # if paused at plan approval

# Execute an already-approved run using the T3 LangGraph engine
machina run <run-id> --engine t3

# Execute an approved run using the built-in OpenAI-compatible worker (existing)
machina run <run-id> --engine openai --model local-model
```

Useful options: `--provider`, `--model`, `--thought-level`, `--max-parallel`,
`--timeout`, `--poll-interval`, `--auto-approve`, `--human-escalation`.

## Tests and demo recording

`tests/test_t3_orchestration.py` exercises the runtime polling/timeout/cancel logic and
the full LangGraph graph offline using a scripted `ScriptedT3Runtime` + fake Docker
runner: plan submission, approval interrupt/resume, Tester holdout scan/submit, parallel
waves with `max_parallel`, a failing DoD retry that succeeds on a reused T3 thread,
retry exhaustion escalation, and aborted-run short-circuiting.

A live end-to-end recording (tests + real T3-orchestrated `mask_email` run + worker
registry/events/report) is at
[`docs/assets/t3-langgraph-orchestration-demo.mp4`](../assets/t3-langgraph-orchestration-demo.mp4)
(also `.machina/recordings/t3-langgraph-orchestration-demo-2026-12-25.mp4`). The
reproducible demo driver is `docs/demo_t3_orchestration.py`.
