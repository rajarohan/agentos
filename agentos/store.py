"""Durable workflow state and task leases for SQLite and PostgreSQL."""

from __future__ import annotations

import json
import math
import sqlite3
from contextlib import contextmanager
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from threading import RLock
from time import monotonic, sleep, time
from uuid import uuid4


_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS engine_runs (
        id TEXT PRIMARY KEY,
        project_id TEXT NOT NULL,
        workflow_json TEXT NOT NULL,
        input_json TEXT NOT NULL,
        policy TEXT NOT NULL,
        status TEXT NOT NULL,
        budget_micros BIGINT NOT NULL,
        spent_micros BIGINT NOT NULL DEFAULT 0,
        reserved_micros BIGINT NOT NULL DEFAULT 0,
        deadline_seconds DOUBLE PRECISION NOT NULL,
        deadline_at DOUBLE PRECISION NOT NULL,
        created_at DOUBLE PRECISION NOT NULL,
        updated_at DOUBLE PRECISION NOT NULL,
        result_json TEXT,
        error TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS engine_tasks (
        run_id TEXT NOT NULL REFERENCES engine_runs(id) ON DELETE CASCADE,
        id TEXT NOT NULL,
        position INTEGER NOT NULL,
        definition_json TEXT NOT NULL,
        status TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        lease_token TEXT,
        lease_until DOUBLE PRECISION,
        available_at DOUBLE PRECISION NOT NULL,
        output_json TEXT,
        error TEXT,
        PRIMARY KEY (run_id, id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS engine_task_dependencies (
        run_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        dependency_id TEXT NOT NULL,
        position INTEGER NOT NULL,
        PRIMARY KEY (run_id, task_id, dependency_id),
        FOREIGN KEY (run_id, task_id) REFERENCES engine_tasks(run_id, id) ON DELETE CASCADE,
        FOREIGN KEY (run_id, dependency_id) REFERENCES engine_tasks(run_id, id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS engine_attempts (
        run_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        attempt INTEGER NOT NULL,
        worker_id TEXT NOT NULL,
        status TEXT NOT NULL,
        started_at DOUBLE PRECISION NOT NULL,
        finished_at DOUBLE PRECISION,
        error TEXT,
        PRIMARY KEY (run_id, task_id, attempt),
        FOREIGN KEY (run_id, task_id) REFERENCES engine_tasks(run_id, id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS engine_model_calls (
        run_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        attempt INTEGER NOT NULL,
        model_id TEXT NOT NULL,
        status TEXT NOT NULL,
        reserved_micros BIGINT NOT NULL,
        billed_micros BIGINT,
        actual_micros BIGINT,
        input_tokens INTEGER,
        output_tokens INTEGER,
        features_json TEXT,
        reward DOUBLE PRECISION,
        PRIMARY KEY (run_id, task_id, attempt),
        FOREIGN KEY (run_id, task_id, attempt)
            REFERENCES engine_attempts(run_id, task_id, attempt) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS engine_events (
        run_id TEXT NOT NULL REFERENCES engine_runs(id) ON DELETE CASCADE,
        seq BIGINT NOT NULL,
        type TEXT NOT NULL,
        task_id TEXT,
        at DOUBLE PRECISION NOT NULL,
        data_json TEXT NOT NULL,
        PRIMARY KEY (run_id, seq)
    )
    """,
    "CREATE INDEX IF NOT EXISTS engine_runs_project ON engine_runs(project_id, created_at)",
    "CREATE INDEX IF NOT EXISTS engine_run_deadlines ON engine_runs(status, deadline_at)",
    "CREATE INDEX IF NOT EXISTS engine_ready_tasks ON engine_tasks(status, available_at)",
    "CREATE INDEX IF NOT EXISTS engine_task_leases ON engine_tasks(status, lease_until)",
)

_TERMINAL_RUNS = {"completed", "failed", "cancelled"}


class RunLimitExceeded(RuntimeError):
    """The project has reached its limit for active workflow runs."""


def _encode(value):
    return json.dumps(value, allow_nan=False, separators=(",", ":"))


def _decode(value):
    return None if value is None else json.loads(value)


def _positive_seconds(value, name):
    if not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be positive and finite")
    return float(value)


def _nonnegative_integer(value, name):
    if type(value) is not int or not 0 <= value <= 9_000_000_000_000_000:
        raise ValueError(f"{name} must be a non-negative integer")


def validate_steps(steps):
    """Check IDs and dependencies before accepting an immutable workflow snapshot."""
    if not isinstance(steps, list) or not steps:
        raise ValueError("A workflow must define at least one step")
    dependencies = {}
    for step in steps:
        if not isinstance(step, dict):
            raise ValueError("Each workflow step must be an object")
        task_id = step.get("id")
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("Each task needs a non-empty string ID")
        if task_id in dependencies:
            raise ValueError(f"Duplicate task ID: {task_id}")
        parents = step.get("depends_on", [])
        if not isinstance(parents, list) or any(not isinstance(parent, str) for parent in parents):
            raise ValueError(f"Dependencies of {task_id} must be a list of task IDs")
        if len(set(parents)) != len(parents):
            raise ValueError(f"Duplicate dependency for task {task_id}")
        retries = step.get("retries", 0)
        if type(retries) is not int or retries < 0:
            raise ValueError(f"Retries for {task_id} must be a non-negative integer")
        dependencies[task_id] = parents
    for task_id, parents in dependencies.items():
        if any(parent not in dependencies for parent in parents):
            raise ValueError(f"Unknown dependency for task {task_id}")
    try:
        tuple(TopologicalSorter(dependencies).static_order())
    except CycleError as error:
        raise ValueError("Workflow dependencies contain a cycle") from error


class _Transaction:
    def __init__(self, connection, postgres):
        self.connection = connection
        self.postgres = postgres

    def execute(self, sql, params=()):
        if self.postgres:
            if params:
                sql = sql.replace("?", "%s")
                return self.connection.execute(sql, params)
            return self.connection.execute(sql)
        return self.connection.execute(sql, params)


class Store:
    """Use a database file locally or a PostgreSQL URL for shared workers."""

    def __init__(self, database: str | Path):
        location = str(database)
        self.postgres = location.startswith(("postgresql://", "postgres://"))
        self.database = location if self.postgres else location.removeprefix("sqlite:///")
        self._memory_lock = None
        self._memory_anchor = None
        if self.database == ":memory:":
            self.database = f"file:agentos-{uuid4()}?mode=memory&cache=shared"
            self._memory_lock = RLock()
            self._memory_anchor = self._connect()

    def _connect(self):
        if self.postgres:
            try:
                import psycopg
                from psycopg.rows import dict_row
            except ImportError as error:
                raise RuntimeError("PostgreSQL requires the optional psycopg dependency") from error
            return psycopg.connect(self.database, row_factory=dict_row, connect_timeout=10)
        connection = sqlite3.connect(
            self.database,
            timeout=10,
            uri=self._memory_lock is not None,
            check_same_thread=False,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @contextmanager
    def transaction(self, *, write=False):
        """Yield a connection adapter using ? parameters and named row columns."""
        if self._memory_lock is not None:
            with self._memory_lock, self._open_transaction(write) as db:
                yield db
        else:
            with self._open_transaction(write) as db:
                yield db

    @contextmanager
    def _open_transaction(self, write):
        connection = self._connect()
        db = _Transaction(connection, self.postgres)
        try:
            if self.postgres:
                if write:
                    # Serialize short state updates while leaving task work concurrent.
                    db.execute("SELECT pg_advisory_xact_lock(14224599160593)")
                else:
                    db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            else:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def close(self):
        if self._memory_anchor is not None:
            with self._memory_lock:
                self._memory_anchor.close()
                self._memory_anchor = None

    def init(self):
        if not self.postgres and self._memory_lock is None:
            Path(self.database).parent.mkdir(parents=True, exist_ok=True)
            connection = self._connect()
            try:
                self._enable_wal(connection)
            finally:
                connection.close()
        with self.transaction(write=True) as db:
            for statement in _SCHEMA:
                db.execute(statement)

    @staticmethod
    def _enable_wal(connection):
        deadline = monotonic() + 10
        while True:
            try:
                mode = connection.execute("PRAGMA journal_mode").fetchone()["journal_mode"]
                if mode != "wal":
                    connection.execute("PRAGMA journal_mode = WAL").fetchone()
                return
            except sqlite3.OperationalError as error:
                code = getattr(error, "sqlite_errorcode", 0) & 0xFF
                if code not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED} or monotonic() >= deadline:
                    raise
                sleep(0.02)

    def create_run(
        self,
        workflow,
        input_data,
        budget_micros,
        deadline_seconds,
        project_id="default",
        *,
        policy=None,
        max_active_runs=None,
    ):
        steps = workflow.get("steps")
        validate_steps(steps)
        _nonnegative_integer(budget_micros, "budget_micros")
        if max_active_runs is not None:
            _nonnegative_integer(max_active_runs, "max_active_runs")
        deadline_seconds = _positive_seconds(deadline_seconds, "deadline_seconds")
        policy = policy or workflow.get("policy") or "rules"
        run_id = str(uuid4())
        with self.transaction(write=True) as db:
            now = time()
            if max_active_runs is not None:
                active = db.execute(
                    """
                    SELECT COUNT(*) AS total FROM engine_runs
                    WHERE project_id = ? AND status IN ('queued', 'running') AND deadline_at > ?
                    """,
                    (project_id, now),
                ).fetchone()["total"]
                if active >= max_active_runs:
                    raise RunLimitExceeded("Project active run limit reached")
            db.execute(
                """
                INSERT INTO engine_runs (
                    id, project_id, workflow_json, input_json, policy, status,
                    budget_micros, deadline_seconds, deadline_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?)
                """,
                (run_id, project_id, _encode(workflow), _encode(input_data), policy,
                 budget_micros, deadline_seconds, now + deadline_seconds, now, now),
            )
            for position, step in enumerate(steps):
                db.execute(
                    """
                    INSERT INTO engine_tasks (run_id, id, position, definition_json, status, available_at)
                    VALUES (?, ?, ?, ?, 'pending', ?)
                    """,
                    (run_id, step["id"], position, _encode(step), now),
                )
            for step in steps:
                for position, parent in enumerate(step.get("depends_on", [])):
                    db.execute(
                        """
                        INSERT INTO engine_task_dependencies (run_id, task_id, dependency_id, position)
                        VALUES (?, ?, ?, ?)
                        """,
                        (run_id, step["id"], parent, position),
                    )
            self._event(db, run_id, "run.queued", now, data={"task_count": len(steps)})
            return self._run_view(db, self._run_row(db, run_id))

    def _run_row(self, db, run_id, project_id=None):
        if project_id is None:
            return db.execute("SELECT * FROM engine_runs WHERE id = ?", (run_id,)).fetchone()
        return db.execute(
            "SELECT * FROM engine_runs WHERE id = ? AND project_id = ?", (run_id, project_id),
        ).fetchone()

    @staticmethod
    def _run_summary(row):
        result = dict(row)
        for column in ("input", "workflow", "result"):
            result[column] = _decode(result.pop(f"{column}_json"))
        result["run_id"] = result.pop("id")
        result["remaining_micros"] = max(
            0, result["budget_micros"] - result["spent_micros"] - result["reserved_micros"],
        )
        return result

    def _run_view(self, db, row):
        run = self._run_summary(row)
        run_id = run["run_id"]
        attempts_by_task = {}
        for attempt in db.execute(
            """
            SELECT task_id, attempt, worker_id, status, started_at, finished_at, error
            FROM engine_attempts WHERE run_id = ? ORDER BY attempt
            """,
            (run_id,),
        ).fetchall():
            attempts_by_task.setdefault(attempt["task_id"], []).append(dict(attempt))
        calls_by_task = {}
        for call in db.execute(
            """
            SELECT task_id, attempt, model_id, status, reserved_micros, billed_micros,
                   actual_micros, input_tokens, output_tokens, reward
            FROM engine_model_calls WHERE run_id = ? ORDER BY attempt
            """,
            (run_id,),
        ).fetchall():
            calls_by_task.setdefault(call["task_id"], []).append(dict(call))
        run["steps"] = [
            {
                "id": task["id"],
                "definition": _decode(task["definition_json"]),
                "status": task["status"],
                "attempts": task["attempts"],
                "output": _decode(task["output_json"]),
                "error": task["error"],
                "attempt_history": attempts_by_task.get(task["id"], []),
                "model_calls": calls_by_task.get(task["id"], []),
            }
            for task in self._tasks(db, run_id)
        ]
        return run

    @staticmethod
    def _tasks(db, run_id):
        return db.execute(
            "SELECT * FROM engine_tasks WHERE run_id = ? ORDER BY position", (run_id,),
        ).fetchall()

    def get_run(self, run_id, project_id=None):
        with self.transaction() as db:
            row = self._run_row(db, run_id, project_id)
            return None if row is None else self._run_view(db, row)

    def list_runs(self, project_id="default", limit=50):
        with self.transaction() as db:
            if project_id is None:
                rows = db.execute(
                    "SELECT * FROM engine_runs ORDER BY created_at DESC, id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = db.execute(
                    """
                    SELECT * FROM engine_runs WHERE project_id = ?
                    ORDER BY created_at DESC, id DESC LIMIT ?
                    """,
                    (project_id, limit),
                ).fetchall()
            return [self._run_summary(row) for row in rows]

    @staticmethod
    def _event(db, run_id, kind, now, task_id=None, data=None):
        seq = db.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM engine_events WHERE run_id = ?",
            (run_id,),
        ).fetchone()["next_seq"]
        db.execute(
            """
            INSERT INTO engine_events (run_id, seq, type, task_id, at, data_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (run_id, seq, kind, task_id, now, _encode({} if data is None else data)),
        )

    def get_events(self, run_id, project_id=None, *, after=0, limit=500):
        with self.transaction() as db:
            if self._run_row(db, run_id, project_id) is None:
                return None
            rows = db.execute(
                """
                SELECT run_id, seq, type, task_id, at, data_json FROM engine_events
                WHERE run_id = ? AND seq > ? ORDER BY seq LIMIT ?
                """,
                (run_id, after, limit),
            ).fetchall()
            events = [dict(row) for row in rows]
            for event in events:
                event["data"] = _decode(event.pop("data_json"))
            return events

    def cancel_run(self, run_id, project_id=None):
        with self.transaction(write=True) as db:
            row = self._run_row(db, run_id, project_id)
            if row is None:
                return None
            if row["status"] not in _TERMINAL_RUNS:
                now = time()
                if row["deadline_at"] <= now:
                    self._end_run(db, run_id, "failed", "Run deadline exceeded", now)
                else:
                    self._end_run(db, run_id, "cancelled", "Run cancelled", now)
            return self._run_view(db, self._run_row(db, run_id))

    def claim_task(self, worker_id, lease_seconds=30):
        lease_seconds = _positive_seconds(lease_seconds, "lease_seconds")
        with self.transaction(write=True) as db:
            now = time()
            self._reconcile(db, now)
            task = db.execute(
                """
                SELECT t.*, r.status AS run_status, r.project_id, r.input_json, r.policy,
                       r.deadline_at, r.budget_micros, r.spent_micros, r.reserved_micros
                FROM engine_tasks t JOIN engine_runs r ON r.id = t.run_id
                WHERE t.status IN ('pending', 'retry_wait') AND t.available_at <= ?
                  AND r.status IN ('queued', 'running') AND r.deadline_at > ?
                  AND NOT EXISTS (
                      SELECT 1 FROM engine_task_dependencies d
                      JOIN engine_tasks p ON p.run_id = d.run_id AND p.id = d.dependency_id
                      WHERE d.run_id = t.run_id AND d.task_id = t.id AND p.status <> 'completed'
                  )
                ORDER BY r.created_at, r.id, t.position
                LIMIT 1
                """,
                (now, now),
            ).fetchone()
            if task is None:
                return None
            return self._claim(db, task, worker_id, lease_seconds, now)

    def _claim(self, db, task, worker_id, lease_seconds, now):
        run_id, task_id = task["run_id"], task["id"]
        token = str(uuid4())
        attempt = task["attempts"] + 1
        db.execute(
            """
            UPDATE engine_tasks
            SET status = 'running', attempts = ?, lease_token = ?, lease_until = ?, error = NULL
            WHERE run_id = ? AND id = ?
            """,
            (attempt, token, min(now + lease_seconds, task["deadline_at"]), run_id, task_id),
        )
        db.execute(
            """
            INSERT INTO engine_attempts (run_id, task_id, attempt, worker_id, status, started_at)
            VALUES (?, ?, ?, ?, 'running', ?)
            """,
            (run_id, task_id, attempt, worker_id, now),
        )
        db.execute("UPDATE engine_runs SET status = 'running', updated_at = ? WHERE id = ?", (now, run_id))
        if task["run_status"] == "queued":
            self._event(db, run_id, "run.running", now)
        self._event(db, run_id, "task.running", now, task_id, {"attempt": attempt, "worker_id": worker_id})
        parents = db.execute(
            """
            SELECT p.id, p.output_json FROM engine_task_dependencies d
            JOIN engine_tasks p ON p.run_id = d.run_id AND p.id = d.dependency_id
            WHERE d.run_id = ? AND d.task_id = ? ORDER BY d.position
            """,
            (run_id, task_id),
        ).fetchall()
        previous_calls = db.execute(
            """
            SELECT model_id FROM engine_model_calls
            WHERE run_id = ? AND task_id = ? AND status IN ('failed', 'uncertain')
            ORDER BY attempt
            """,
            (run_id, task_id),
        ).fetchall()
        return {
            "run_id": run_id,
            "project_id": task["project_id"],
            "task_id": task_id,
            "step": _decode(task["definition_json"]),
            "input": _decode(task["input_json"]),
            "dependency_outputs": {row["id"]: _decode(row["output_json"]) for row in parents},
            "lease_token": token,
            "attempt": attempt,
            "tried_models": list(dict.fromkeys(call["model_id"] for call in previous_calls)),
            "policy": task["policy"],
            "budget_micros": task["budget_micros"],
            "spent_micros": task["spent_micros"],
            "reserved_micros": task["reserved_micros"],
            "remaining_micros": self._remaining(task),
            "deadline_at": task["deadline_at"],
        }

    @staticmethod
    def _remaining(row):
        return max(0, row["budget_micros"] - row["spent_micros"] - row["reserved_micros"])

    def _owned_task(self, db, claim, now):
        return db.execute(
            """
            SELECT t.*, r.deadline_at, r.budget_micros, r.spent_micros, r.reserved_micros
            FROM engine_tasks t JOIN engine_runs r ON r.id = t.run_id
            WHERE t.run_id = ? AND t.id = ? AND t.lease_token = ? AND t.attempts = ?
              AND t.status = 'running' AND t.lease_until > ?
              AND r.status = 'running' AND r.deadline_at > ?
            """,
            (claim["run_id"], claim["task_id"], claim["lease_token"], claim["attempt"], now, now),
        ).fetchone()

    def heartbeat(self, claim, lease_seconds=30):
        lease_seconds = _positive_seconds(lease_seconds, "lease_seconds")
        with self.transaction(write=True) as db:
            now = time()
            task = self._owned_task(db, claim, now)
            if task is None:
                return False
            lease_until = max(task["lease_until"], min(now + lease_seconds, task["deadline_at"]))
            db.execute(
                "UPDATE engine_tasks SET lease_until = ? WHERE run_id = ? AND id = ?",
                (lease_until, task["run_id"], task["id"]),
            )
            return True

    def reserve_model_cost(self, claim, amount_micros, model_id, *, features=None):
        _nonnegative_integer(amount_micros, "amount_micros")
        with self.transaction(write=True) as db:
            now = time()
            task = self._owned_task(db, claim, now)
            if task is None:
                return False
            run_id, task_id, attempt = task["run_id"], task["id"], task["attempts"]
            if self._model_call(db, task) is not None:
                return False
            if amount_micros > self._remaining(task):
                self._event(db, run_id, "model.budget_rejected", now, task_id, {
                    "attempt": attempt,
                    "model_id": model_id,
                    "estimate_micros": amount_micros,
                    "remaining_micros": self._remaining(task),
                })
                return False
            db.execute(
                """
                INSERT INTO engine_model_calls
                    (run_id, task_id, attempt, model_id, status, reserved_micros, features_json)
                VALUES (?, ?, ?, ?, 'reserved', ?, ?)
                """,
                (run_id, task_id, attempt, model_id, amount_micros, _encode(features)),
            )
            db.execute(
                "UPDATE engine_runs SET reserved_micros = reserved_micros + ?, updated_at = ? WHERE id = ?",
                (amount_micros, now, run_id),
            )
            self._event(db, run_id, "model.reserved", now, task_id, {
                "attempt": attempt, "model_id": model_id, "amount_micros": amount_micros,
            })
            return True

    @staticmethod
    def _model_call(db, task):
        return db.execute(
            "SELECT * FROM engine_model_calls WHERE run_id = ? AND task_id = ? AND attempt = ?",
            (task["run_id"], task["id"], task["attempts"]),
        ).fetchone()

    def _settle_model(
        self, db, task, status, now, *, cost_micros=None, input_tokens=None,
        output_tokens=None, reward=None,
    ):
        call = self._model_call(db, task)
        if call is None:
            if cost_micros:
                raise ValueError("A provider call must reserve its budget before it starts")
            return
        if call["status"] != "reserved":
            return
        reserved = call["reserved_micros"]
        if cost_micros is None or status == "uncertain":
            status = "uncertain"
            billed = max(reserved, cost_micros or 0)
        else:
            billed = cost_micros
        run_id, task_id, attempt = task["run_id"], task["id"], task["attempts"]
        db.execute(
            """
            UPDATE engine_model_calls SET status = ?, billed_micros = ?, actual_micros = ?,
                input_tokens = ?, output_tokens = ?, reward = ?
            WHERE run_id = ? AND task_id = ? AND attempt = ?
            """,
            (status, billed, cost_micros, input_tokens, output_tokens,
             None if status == "uncertain" else reward, run_id, task_id, attempt),
        )
        db.execute(
            """
            UPDATE engine_runs SET spent_micros = spent_micros + ?,
                reserved_micros = reserved_micros - ?, updated_at = ?
            WHERE id = ?
            """,
            (billed, reserved, now, run_id),
        )
        data = {"attempt": attempt, "model_id": call["model_id"], "billed_micros": billed}
        self._event(db, run_id, f"model.{status}", now, task_id, data)
        if billed > reserved:
            self._event(db, run_id, "model.reservation_exceeded", now, task_id, {
                **data, "reserved_micros": reserved,
            })

    def finish_task(
        self, claim, output, *, cost_micros=None, input_tokens=None, output_tokens=None, reward=None,
    ):
        if cost_micros is not None:
            _nonnegative_integer(cost_micros, "cost_micros")
        with self.transaction(write=True) as db:
            now = time()
            task = self._owned_task(db, claim, now)
            if task is None:
                return False
            self._settle_model(
                db, task, "completed", now, cost_micros=cost_micros,
                input_tokens=input_tokens, output_tokens=output_tokens, reward=reward,
            )
            self._update_attempt(db, task, "completed", now)
            self._update_task(db, task, "completed", now, output_json=_encode(output))
            self._finish_run_if_complete(db, task["run_id"], now)
            return True

    def fail_task(
        self, claim, error, *, retryable=False, retry_delay=0, uncertain=False, cost_micros=None,
        reward=None, input_tokens=None, output_tokens=None,
    ):
        if cost_micros is not None:
            _nonnegative_integer(cost_micros, "cost_micros")
        if not isinstance(retry_delay, (int, float)) or not math.isfinite(retry_delay) or retry_delay < 0:
            raise ValueError("retry_delay must be non-negative and finite")
        with self.transaction(write=True) as db:
            now = time()
            task = self._owned_task(db, claim, now)
            if task is None:
                return False
            self._settle_model(
                db, task, "uncertain" if uncertain else "failed", now, cost_micros=cost_micros,
                reward=reward, input_tokens=input_tokens, output_tokens=output_tokens,
            )
            self._failed_attempt(
                db, task, str(error), now, "failed", retryable=retryable, retry_delay=retry_delay,
            )
            return True

    def _update_attempt(self, db, task, status, now, error=None):
        db.execute(
            """
            UPDATE engine_attempts SET status = ?, finished_at = ?, error = ?
            WHERE run_id = ? AND task_id = ? AND attempt = ?
            """,
            (status, now, error, task["run_id"], task["id"], task["attempts"]),
        )

    def _update_task(self, db, task, status, now, *, output_json=None, error=None, available_at=None):
        db.execute(
            """
            UPDATE engine_tasks SET status = ?, lease_token = NULL, lease_until = NULL,
                output_json = ?, error = ?, available_at = ?
            WHERE run_id = ? AND id = ?
            """,
            (status, output_json, error, now if available_at is None else available_at,
             task["run_id"], task["id"]),
        )
        db.execute("UPDATE engine_runs SET updated_at = ? WHERE id = ?", (now, task["run_id"]))
        data = {"attempt": task["attempts"]}
        if error:
            data["error"] = error
        if status == "retry_wait":
            data["available_at"] = available_at
        self._event(db, task["run_id"], f"task.{status}", now, task["id"], data)

    def _failed_attempt(self, db, task, error, now, attempt_status, *, retryable, retry_delay=0):
        self._update_attempt(db, task, attempt_status, now, error)
        retries = _decode(task["definition_json"]).get("retries", 0)
        available_at = now + retry_delay
        if retryable and task["attempts"] <= retries and available_at < task["deadline_at"]:
            self._update_task(db, task, "retry_wait", now, error=error, available_at=available_at)
        else:
            self._update_task(db, task, "failed", now, error=error)
            self._end_run(db, task["run_id"], "failed", error, now)

    def _finish_run_if_complete(self, db, run_id, now):
        tasks = self._tasks(db, run_id)
        if any(task["status"] != "completed" for task in tasks):
            return
        dependencies = db.execute(
            "SELECT DISTINCT dependency_id FROM engine_task_dependencies WHERE run_id = ?",
            (run_id,),
        ).fetchall()
        consumed = {parent["dependency_id"] for parent in dependencies}
        outputs = {task["id"]: _decode(task["output_json"]) for task in tasks if task["id"] not in consumed}
        result = next(iter(outputs.values())) if len(outputs) == 1 else outputs
        db.execute(
            "UPDATE engine_runs SET status = 'completed', result_json = ?, updated_at = ? WHERE id = ?",
            (_encode(result), now, run_id),
        )
        self._event(db, run_id, "run.completed", now)

    def _end_run(self, db, run_id, status, error, now):
        for task in self._tasks(db, run_id):
            if task["status"] == "running":
                self._settle_model(db, task, "uncertain", now)
                self._update_attempt(db, task, "cancelled", now, error)
            if task["status"] in {"pending", "retry_wait", "running"}:
                self._update_task(db, task, "cancelled", now, error=error)
        db.execute(
            "UPDATE engine_runs SET status = ?, error = ?, updated_at = ? WHERE id = ?",
            (status, error, now, run_id),
        )
        self._event(db, run_id, f"run.{status}", now, data={"error": error})

    def _reconcile(self, db, now):
        overdue = db.execute(
            "SELECT id FROM engine_runs WHERE status IN ('queued', 'running') AND deadline_at <= ?",
            (now,),
        ).fetchall()
        for run in overdue:
            self._end_run(db, run["id"], "failed", "Run deadline exceeded", now)

        expired = db.execute(
            """
            SELECT t.run_id, t.id FROM engine_tasks t JOIN engine_runs r ON r.id = t.run_id
            WHERE t.status = 'running' AND t.lease_until <= ? AND r.status = 'running'
            """,
            (now,),
        ).fetchall()
        for item in expired:
            task = db.execute(
                """
                SELECT t.*, r.deadline_at FROM engine_tasks t JOIN engine_runs r ON r.id = t.run_id
                WHERE t.run_id = ? AND t.id = ? AND t.status = 'running' AND r.status = 'running'
                """,
                (item["run_id"], item["id"]),
            ).fetchone()
            if task is not None:
                self._settle_model(db, task, "uncertain", now)
                self._event(db, task["run_id"], "task.lease_expired", now, task["id"], {
                    "attempt": task["attempts"],
                })
                self._failed_attempt(db, task, "Worker lease expired", now, "expired", retryable=True)

    def observations(self, project_id="default", limit=1000):
        with self.transaction() as db:
            rows = db.execute(
                """
                SELECT m.model_id, m.features_json, m.reward FROM engine_model_calls m
                JOIN engine_runs r ON r.id = m.run_id
                JOIN engine_attempts a ON a.run_id = m.run_id AND a.task_id = m.task_id
                     AND a.attempt = m.attempt
                WHERE r.project_id = ? AND m.reward IS NOT NULL AND m.features_json <> 'null'
                ORDER BY a.finished_at DESC, m.run_id DESC, m.task_id DESC, m.attempt DESC
                LIMIT ?
                """,
                (project_id, limit),
            ).fetchall()
            return [
                {"model_id": row["model_id"], "features": _decode(row["features_json"]), "reward": row["reward"]}
                for row in reversed(rows)
            ]
