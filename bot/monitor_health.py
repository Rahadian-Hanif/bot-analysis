import sqlite3
from contextlib import closing
from dataclasses import astuple, dataclass

from .store import _connect


_SCHEMA = """
CREATE TABLE IF NOT EXISTS worker_health (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    instance_id TEXT NOT NULL,
    started_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    last_success_at INTEGER,
    consecutive_failures INTEGER NOT NULL,
    last_error TEXT,
    retry_at INTEGER
)
"""


@dataclass(frozen=True)
class WorkerHealth:
    instance_id: str
    started_at: int
    updated_at: int
    last_success_at: int | None
    consecutive_failures: int
    last_error: str | None
    retry_at: int | None


def start_worker_health(path: str, health: WorkerHealth) -> None:
    with closing(_connect(path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(_SCHEMA)
        connection.execute(
            """
            INSERT INTO worker_health (id, instance_id, started_at, updated_at,
                                       last_success_at, consecutive_failures, last_error, retry_at)
            VALUES (1, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (id) DO UPDATE SET
                instance_id = excluded.instance_id,
                started_at = excluded.started_at,
                updated_at = excluded.updated_at,
                last_success_at = excluded.last_success_at,
                consecutive_failures = excluded.consecutive_failures,
                last_error = excluded.last_error,
                retry_at = excluded.retry_at
            WHERE excluded.started_at >= worker_health.started_at
            """,
            astuple(health),
        )


def write_worker_health(path: str, health: WorkerHealth) -> None:
    with closing(_connect(path)) as connection, connection:
        connection.execute(
            """
            UPDATE worker_health
            SET updated_at = ?, last_success_at = ?, consecutive_failures = ?,
                last_error = ?, retry_at = ?
            WHERE id = 1 AND instance_id = ?
            """,
            (
                health.updated_at,
                health.last_success_at,
                health.consecutive_failures,
                health.last_error,
                health.retry_at,
                health.instance_id,
            ),
        )


def read_worker_health(path: str) -> WorkerHealth | None:
    with closing(_connect(path, read_only=True)) as connection:
        try:
            row = connection.execute(
                """
                SELECT instance_id, started_at, updated_at, last_success_at,
                       consecutive_failures, last_error, retry_at
                FROM worker_health WHERE id = 1
                """
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if str(exc) == "no such table: worker_health":
                return None
            raise
    return WorkerHealth(**dict(row)) if row is not None else None
