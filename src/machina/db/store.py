"""PostgreSQL relational store and LangGraph AsyncPostgresSaver bootstrap."""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import TracebackType
from typing import Any, Self

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from machina.models import (
    AcceptanceCriterion,
    CheckResult,
    EventRecord,
    GateRunRecord,
    GateType,
    RunProfile,
    RunRecord,
    RunStatus,
    Story,
    TaskRecord,
    TaskSpec,
    TaskStatus,
)

DEFAULT_POSTGRES_PORT = 5439
DEFAULT_POSTGRES_CONTAINER = "machina-postgres"
DEFAULT_DATABASE_URL = f"postgresql://machina:machina@localhost:{DEFAULT_POSTGRES_PORT}/machina"
SCHEMA_PATH = Path(__file__).with_name("schema.sql")

_DISCOVERED_PORT_CACHE: tuple[float, int | None] | None = None
_DISCOVERED_PORT_TTL_SECONDS = 15.0


def _parse_docker_port_output(stdout: str) -> int | None:
    """Extract the host TCP port from `docker port <container> 5432/tcp` output."""
    for raw_line in (stdout or "").splitlines():
        line = raw_line.strip()
        if not line or ":" not in line:
            continue
        candidate = line.rsplit(":", 1)[-1].strip()
        if candidate.isdigit():
            port = int(candidate)
            if 1 <= port <= 65535:
                return port
    return None


def set_runtime_postgres_port(port: int) -> None:
    """Record the dynamically selected/discovered PostgreSQL host port for this process."""
    global _DISCOVERED_PORT_CACHE
    clean = int(port)
    if 1 <= clean <= 65535:
        os.environ["MACHINA_PG_PORT"] = str(clean)
        _DISCOVERED_PORT_CACHE = (time.monotonic(), clean)


def invalidate_postgres_port_cache() -> None:
    """Clear the cached dynamically discovered PostgreSQL port."""
    global _DISCOVERED_PORT_CACHE
    _DISCOVERED_PORT_CACHE = None


def discover_running_postgres_port(
    container: str = DEFAULT_POSTGRES_CONTAINER,
    *,
    force_refresh: bool = False,
) -> int | None:
    """Dynamically query Docker for the actual host port mapped to `machina-postgres`."""
    global _DISCOVERED_PORT_CACHE
    now = time.monotonic()
    if (
        not force_refresh
        and container == DEFAULT_POSTGRES_CONTAINER
        and _DISCOVERED_PORT_CACHE is not None
        and (now - _DISCOVERED_PORT_CACHE[0]) < _DISCOVERED_PORT_TTL_SECONDS
    ):
        return _DISCOVERED_PORT_CACHE[1]

    port: int | None = None
    try:
        proc = subprocess.run(
            ["docker", "port", container, "5432/tcp"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            check=False,
        )
        if proc.returncode == 0:
            port = _parse_docker_port_output(proc.stdout or "")
    except (OSError, subprocess.SubprocessError):
        port = None

    if container == DEFAULT_POSTGRES_CONTAINER:
        _DISCOVERED_PORT_CACHE = (now, port)
    return port


def get_database_url() -> str:
    env_url = os.environ.get("MACHINA_DATABASE_URL", "").strip()
    if env_url:
        return env_url
    env_port = os.environ.get("MACHINA_PG_PORT", "").strip()
    if env_port.isdigit():
        return f"postgresql://machina:machina@localhost:{env_port}/machina"
    discovered = discover_running_postgres_port()
    if discovered is not None:
        return f"postgresql://machina:machina@localhost:{discovered}/machina"
    return DEFAULT_DATABASE_URL


class MachinaStore:
    """Async PostgreSQL store for Machina state + LangGraph checkpointing."""

    def __init__(self, database_url: str | None = None) -> None:
        self.database_url = database_url or get_database_url()
        self._pool: AsyncConnectionPool | None = None

    @property
    def pool(self) -> AsyncConnectionPool:
        if self._pool is None:
            raise RuntimeError("MachinaStore is not open. Use `async with MachinaStore():`.")
        return self._pool

    async def open(self) -> None:
        if self._pool is not None:
            return
        pool = AsyncConnectionPool(
            conninfo=self.database_url,
            max_size=10,
            kwargs={"autocommit": True, "row_factory": dict_row},
            check=AsyncConnectionPool.check_connection,
            open=False,
        )
        try:
            await pool.open()
        except Exception:
            await pool.close()
            raise
        self._pool = pool

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def __aenter__(self) -> Self:
        await self.open()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    def checkpointer(self) -> AsyncPostgresSaver:
        """Return a LangGraph AsyncPostgresSaver backed by the shared pool."""
        return AsyncPostgresSaver(self.pool)

    @asynccontextmanager
    async def run_merge_lock(self, run_id: str):
        """Serialize integration merges for one run across MCP tool calls/processes."""
        lock_key = f"machina-merge:{run_id}"
        async with self.pool.connection() as conn, conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock_key,)
            )
            yield

    async def setup(self) -> None:
        """Apply Machina relational schema and LangGraph checkpointer tables."""
        schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
        async with self.pool.connection() as conn:
            await conn.execute(schema_sql)
        await self.checkpointer().setup()


    async def create_run(self, run: RunRecord) -> RunRecord:
        sql = """
        INSERT INTO runs (
            id, title, repo_path, profile, base_commit, integration_branch,
            status, baseline_metrics_json, pr_url
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
        ON CONFLICT (id) DO UPDATE SET
            title = EXCLUDED.title,
            base_commit = EXCLUDED.base_commit,
            integration_branch = EXCLUDED.integration_branch,
            status = EXCLUDED.status,
            updated_at = NOW()
        RETURNING *
        """
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                sql,
                (
                    run.id,
                    run.title,
                    run.repo_path,
                    run.profile.value,
                    run.base_commit,
                    run.integration_branch,
                    run.status.value,
                    json.dumps(run.baseline_metrics),
                    run.pr_url,
                ),
            )
            row = await cur.fetchone()
        return self._row_to_run(row)

    async def get_run(self, run_id: str) -> RunRecord | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT * FROM runs WHERE id = %s", (run_id,))
            row = await cur.fetchone()
        return self._row_to_run(row) if row else None

    async def list_runs(self, limit: int = 20) -> list[RunRecord]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM runs ORDER BY created_at DESC LIMIT %s",
                (limit,),
            )
            rows = await cur.fetchall()
        return [self._row_to_run(r) for r in rows]

    async def update_run_status(self, run_id: str, status: RunStatus) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE runs SET status = %s, updated_at = NOW() WHERE id = %s",
                (status.value, run_id),
            )

    async def update_run_metrics(self, run_id: str, metrics: dict[str, Any]) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE runs SET baseline_metrics_json = %s::jsonb, updated_at = NOW() WHERE id = %s",
                (json.dumps(metrics), run_id),
            )

    async def mutate_run_metrics(
        self,
        run_id: str,
        mutator: Callable[[dict[str, Any]], dict[str, Any] | None],
    ) -> dict[str, Any]:
        """Atomically read-modify-write `baseline_metrics_json` under a row lock."""
        async with self.pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                "SELECT baseline_metrics_json FROM runs WHERE id = %s FOR UPDATE",
                (run_id,),
            )
            row = await cur.fetchone()
            if row is None:
                raise ValueError(f"Run not found: {run_id}")
            raw = row["baseline_metrics_json"]
            current = dict(raw) if isinstance(raw, dict) else {}
            updated = mutator(current)
            final = current if updated is None else dict(updated)
            await conn.execute(
                "UPDATE runs SET baseline_metrics_json = %s::jsonb, updated_at = NOW() WHERE id = %s",
                (json.dumps(final), run_id),
            )
            return final

    async def prune_stories_and_tasks(
        self,
        run_id: str,
        *,
        keep_story_ids: list[str],
        keep_task_ids: list[str],
    ) -> None:
        """Delete stale stories/tasks dropped during a plan revision."""
        async with self.pool.connection() as conn, conn.transaction():
            if keep_story_ids:
                await conn.execute(
                    "DELETE FROM stories WHERE run_id = %s AND NOT (id = ANY(%s))",
                    (run_id, keep_story_ids),
                )
            else:
                await conn.execute("DELETE FROM stories WHERE run_id = %s", (run_id,))
            if keep_task_ids:
                await conn.execute(
                    "DELETE FROM tasks WHERE run_id = %s AND NOT (id = ANY(%s))",
                    (run_id, keep_task_ids),
                )
            else:
                await conn.execute("DELETE FROM tasks WHERE run_id = %s", (run_id,))

    async def update_run_title(self, run_id: str, title: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE runs SET title = %s, updated_at = NOW() WHERE id = %s",
                (title, run_id),
            )

    async def set_run_pr_url(self, run_id: str, pr_url: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE runs SET pr_url = %s, updated_at = NOW() WHERE id = %s",
                (pr_url, run_id),
            )

    async def delete_run(self, run_id: str) -> None:
        async with self.pool.connection() as conn:
            for table in ("events", "gate_runs", "tasks", "stories"):
                await conn.execute(f"DELETE FROM {table} WHERE run_id = %s", (run_id,))
            await conn.execute("DELETE FROM runs WHERE id = %s", (run_id,))

    async def get_run_state_signature(
        self, run_id: str
    ) -> tuple[int, int, str, int, str, int, int]:
        """Return a compact single-query signature for detecting run detail changes."""
        sql = """
        SELECT
            (SELECT COUNT(*) FROM stories WHERE run_id = %s) AS story_count,
            (SELECT COUNT(*) FROM tasks WHERE run_id = %s) AS task_count,
            COALESCE(
                (SELECT MAX(updated_at)::text FROM tasks WHERE run_id = %s),
                ''
            ) AS max_task_updated,
            (SELECT COUNT(*) FROM gate_runs WHERE run_id = %s) AS gate_count,
            COALESCE(
                (SELECT MAX(created_at)::text FROM gate_runs WHERE run_id = %s),
                ''
            ) AS max_gate_created,
            (SELECT COUNT(*) FROM events WHERE run_id = %s) AS event_count,
            COALESCE(
                (SELECT MAX(id) FROM events WHERE run_id = %s),
                0
            ) AS max_event_id
        """
        async with self.pool.connection() as conn:
            cur = await conn.execute(sql, (run_id,) * 7)
            row = await cur.fetchone()
        if not row:
            return (0, 0, "", 0, "", 0, 0)
        return (
            int(row["story_count"] or 0),
            int(row["task_count"] or 0),
            str(row["max_task_updated"] or ""),
            int(row["gate_count"] or 0),
            str(row["max_gate_created"] or ""),
            int(row["event_count"] or 0),
            int(row["max_event_id"] or 0),
        )


    async def upsert_stories(self, run_id: str, stories: list[Story]) -> None:
        sql = """
        INSERT INTO stories (id, run_id, title, story_text, acceptance_criteria_json)
        VALUES (%s, %s, %s, %s, %s::jsonb)
        ON CONFLICT (run_id, id) DO UPDATE SET
            title = EXCLUDED.title,
            story_text = EXCLUDED.story_text,
            acceptance_criteria_json = EXCLUDED.acceptance_criteria_json
        """
        async with self.pool.connection() as conn:
            for story in stories:
                acs = [ac.model_dump(mode="json") for ac in story.acceptance_criteria]
                await conn.execute(
                    sql,
                    (story.id, run_id, story.title, story.story_text, json.dumps(acs)),
                )

    async def list_stories(self, run_id: str) -> list[Story]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM stories WHERE run_id = %s ORDER BY id",
                (run_id,),
            )
            rows = await cur.fetchall()
        return [
            Story(
                id=r["id"],
                run_id=r["run_id"],
                title=r["title"],
                story_text=r["story_text"],
                acceptance_criteria=[
                    AcceptanceCriterion.model_validate(ac)
                    for ac in (r["acceptance_criteria_json"] or [])
                ],
            )
            for r in rows
        ]


    async def create_tasks(self, run_id: str, tasks: list[TaskSpec]) -> list[TaskRecord]:
        sql = """
        INSERT INTO tasks (
            id, run_id, title, description, depends_on_json,
            allowed_files_json, status, attempts, max_retries
        )
        VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, 0, %s)
        ON CONFLICT (run_id, id) DO UPDATE SET
            title = EXCLUDED.title,
            description = EXCLUDED.description,
            depends_on_json = EXCLUDED.depends_on_json,
            allowed_files_json = EXCLUDED.allowed_files_json,
            status = EXCLUDED.status,
            attempts = 0,
            branch_name = NULL,
            worktree_path = NULL,
            status_message = '',
            started_at = NULL,
            max_retries = EXCLUDED.max_retries,
            updated_at = NOW()
        RETURNING *
        """
        created: list[TaskRecord] = []
        async with self.pool.connection() as conn:
            for task in tasks:
                cur = await conn.execute(
                    sql,
                    (
                        task.id,
                        run_id,
                        task.title,
                        task.description,
                        json.dumps(task.depends_on),
                        json.dumps(task.allowed_files),
                        TaskStatus.PENDING.value,
                        task.max_retries,
                    ),
                )
                row = await cur.fetchone()
                created.append(self._row_to_task(row))
        return created

    async def get_task(self, run_id: str, task_id: str) -> TaskRecord | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM tasks WHERE run_id = %s AND id = %s",
                (run_id, task_id),
            )
            row = await cur.fetchone()
        return self._row_to_task(row) if row else None

    async def list_tasks(self, run_id: str) -> list[TaskRecord]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM tasks WHERE run_id = %s ORDER BY id",
                (run_id,),
            )
            rows = await cur.fetchall()
        return [self._row_to_task(r) for r in rows]

    async def update_task(
        self,
        run_id: str,
        task_id: str,
        *,
        status: TaskStatus | None = None,
        branch_name: str | None = None,
        worktree_path: str | None = None,
        attempts: int | None = None,
        max_retries: int | None = None,
        claimed_by: str | None = None,
        model_name: str | None = None,
        platform: str | None = None,
        status_message: str | None = None,
    ) -> TaskRecord | None:
        sets: list[str] = ["updated_at = NOW()"]
        params: list[Any] = []
        if status is not None:
            sets.append("status = %s")
            params.append(status.value)
            if status == TaskStatus.IN_PROGRESS:
                sets.append("started_at = COALESCE(started_at, NOW())")
        if branch_name is not None:
            sets.append("branch_name = %s")
            params.append(branch_name)
        if worktree_path is not None:
            sets.append("worktree_path = %s")
            params.append(worktree_path)
        if attempts is not None:
            sets.append("attempts = %s")
            params.append(attempts)
        if max_retries is not None:
            sets.append("max_retries = %s")
            params.append(max_retries)
        if claimed_by is not None:
            sets.append("claimed_by = %s")
            params.append(claimed_by)
        if model_name is not None:
            sets.append("model_name = %s")
            params.append(model_name)
        if platform is not None:
            sets.append("platform = %s")
            params.append(platform)
        if status_message is not None:
            sets.append("status_message = %s")
            params.append(status_message)

        params.extend([run_id, task_id])
        sql = f"UPDATE tasks SET {', '.join(sets)} WHERE run_id = %s AND id = %s RETURNING *"
        async with self.pool.connection() as conn:
            cur = await conn.execute(sql, tuple(params))
            row = await cur.fetchone()
        return self._row_to_task(row) if row else None


    async def record_gate_run(self, gate: GateRunRecord) -> GateRunRecord:
        sql = """
        INSERT INTO gate_runs (
            id, run_id, task_id, gate_type, passed,
            checks_json, scope_warnings_json, sanitized_trace, duration_ms
        )
        VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s)
        RETURNING *
        """
        checks_data = [c.model_dump(mode="json") for c in gate.checks]
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                sql,
                (
                    gate.id,
                    gate.run_id,
                    gate.task_id,
                    gate.gate_type.value,
                    gate.passed,
                    json.dumps(checks_data),
                    json.dumps(gate.scope_warnings),
                    gate.sanitized_trace,
                    gate.duration_ms,
                ),
            )
            row = await cur.fetchone()
        return self._row_to_gate_run(row)

    async def list_gate_runs(
        self, run_id: str, task_id: str | None = None
    ) -> list[GateRunRecord]:
        async with self.pool.connection() as conn:
            if task_id is None:
                cur = await conn.execute(
                    "SELECT * FROM gate_runs WHERE run_id = %s ORDER BY created_at DESC",
                    (run_id,),
                )
            else:
                cur = await conn.execute(
                    "SELECT * FROM gate_runs WHERE run_id = %s AND task_id = %s ORDER BY created_at DESC",
                    (run_id, task_id),
                )
            rows = await cur.fetchall()
        return [self._row_to_gate_run(r) for r in rows]

    async def get_latest_gate_run(
        self, run_id: str, task_id: str | None = None
    ) -> GateRunRecord | None:
        runs = await self.list_gate_runs(run_id, task_id=task_id)
        return runs[0] if runs else None


    async def append_event(
        self,
        run_id: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        task_id: str | None = None,
    ) -> EventRecord:
        sql = """
        INSERT INTO events (run_id, task_id, event_type, payload_json)
        VALUES (%s, %s, %s, %s::jsonb)
        RETURNING *
        """
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                sql,
                (run_id, task_id, event_type, json.dumps(payload or {})),
            )
            row = await cur.fetchone()
        return EventRecord(
            id=row["id"],
            run_id=row["run_id"],
            task_id=row["task_id"],
            event_type=row["event_type"],
            payload=row["payload_json"] or {},
            created_at=row["created_at"],
        )

    async def list_events(self, run_id: str, limit: int = 100) -> list[EventRecord]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM events WHERE run_id = %s ORDER BY created_at DESC LIMIT %s",
                (run_id, limit),
            )
            rows = await cur.fetchall()
        return [
            EventRecord(
                id=r["id"],
                run_id=r["run_id"],
                task_id=r["task_id"],
                event_type=r["event_type"],
                payload=r["payload_json"] or {},
                created_at=r["created_at"],
            )
            for r in rows
        ]


    @staticmethod
    def _row_to_run(row: dict[str, Any]) -> RunRecord:
        return RunRecord(
            id=row["id"],
            title=row.get("title") or "",
            repo_path=row["repo_path"],
            profile=RunProfile(row["profile"]),
            base_commit=row["base_commit"],
            integration_branch=row["integration_branch"],
            status=RunStatus(row["status"]),
            baseline_metrics=row["baseline_metrics_json"] or {},
            pr_url=row["pr_url"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_task(row: dict[str, Any]) -> TaskRecord:
        return TaskRecord(
            id=row["id"],
            run_id=row["run_id"],
            title=row["title"],
            description=row["description"],
            depends_on=row["depends_on_json"] or [],
            allowed_files=row["allowed_files_json"] or [],
            branch_name=row["branch_name"],
            worktree_path=row["worktree_path"],
            status=TaskStatus(row["status"]),
            attempts=row["attempts"],
            max_retries=row["max_retries"],
            claimed_by=row["claimed_by"],
            model_name=row.get("model_name"),
            platform=row.get("platform"),
            status_message=row.get("status_message") or "",
            started_at=row.get("started_at"),
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_gate_run(row: dict[str, Any]) -> GateRunRecord:
        return GateRunRecord(
            id=row["id"],
            run_id=row["run_id"],
            task_id=row["task_id"],
            gate_type=GateType(row["gate_type"]),
            passed=row["passed"],
            checks=[CheckResult.model_validate(c) for c in (row["checks_json"] or [])],
            scope_warnings=row["scope_warnings_json"] or [],
            sanitized_trace=row["sanitized_trace"],
            duration_ms=row["duration_ms"],
            created_at=row["created_at"],
        )
