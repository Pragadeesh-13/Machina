-- Machina queryable relational tables (coexists with LangGraph AsyncPostgresSaver tables)

CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    repo_path TEXT NOT NULL,
    profile TEXT NOT NULL CHECK (profile IN ('feature', 'bugfix', 'optimize')),
    base_commit TEXT NOT NULL,
    integration_branch TEXT NOT NULL,
    status TEXT NOT NULL,
    baseline_metrics_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    pr_url TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE runs ADD COLUMN IF NOT EXISTS title TEXT NOT NULL DEFAULT '';

CREATE TABLE IF NOT EXISTS stories (
    id TEXT NOT NULL,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    story_text TEXT NOT NULL,
    acceptance_criteria_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    PRIMARY KEY (run_id, id)
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT NOT NULL,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    depends_on_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    allowed_files_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    branch_name TEXT,
    worktree_path TEXT,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 3,
    claimed_by TEXT,
    model_name TEXT,
    platform TEXT,
    status_message TEXT NOT NULL DEFAULT '',
    started_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (run_id, id)
);

ALTER TABLE tasks ADD COLUMN IF NOT EXISTS model_name TEXT;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS platform TEXT;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS status_message TEXT NOT NULL DEFAULT '';
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS started_at TIMESTAMPTZ;

CREATE TABLE IF NOT EXISTS gate_runs (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    task_id TEXT,
    gate_type TEXT NOT NULL CHECK (gate_type IN ('dor', 'dod', 'integration')),
    passed BOOLEAN NOT NULL,
    checks_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    scope_warnings_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    sanitized_trace TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_gate_runs_run_task
    ON gate_runs (run_id, task_id, created_at DESC);

CREATE TABLE IF NOT EXISTS events (
    id BIGSERIAL PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    task_id TEXT,
    event_type TEXT NOT NULL,
    payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_events_run_created
    ON events (run_id, created_at DESC);
