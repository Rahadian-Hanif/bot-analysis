"""Persist and summarize observed data availability during the paper comparison."""

import sqlite3
from contextlib import closing
from pathlib import Path

from .monitor_store import observation_transaction


def initialize_outages(path: str) -> None:
    with observation_transaction(path) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS forward_health_segments (
                id INTEGER PRIMARY KEY,
                status TEXT NOT NULL CHECK (status IN ('healthy', 'stale')),
                started_ms INTEGER NOT NULL,
                observed_through_ms INTEGER NOT NULL CHECK (observed_through_ms >= started_ms),
                open INTEGER NOT NULL CHECK (open IN (0, 1))
            )
            """
        )


def record_health_segment(
    connection: sqlite3.Connection, status: str | None, now_ms: int, *, max_gap_ms: int,
) -> None:
    previous = connection.execute(
        """
        SELECT id, status, observed_through_ms, open
        FROM forward_health_segments ORDER BY id DESC LIMIT 1
        """
    ).fetchone()
    if previous is not None and now_ms < previous["observed_through_ms"]:
        return

    valid = status in ("healthy", "stale")
    if previous is not None and previous["open"]:
        last_seen = previous["observed_through_ms"]
        contiguous = valid and now_ms - last_seen <= max_gap_ms
        if contiguous and previous["status"] == status:
            connection.execute(
                "UPDATE forward_health_segments SET observed_through_ms = ? WHERE id = ?",
                (now_ms, previous["id"]),
            )
            return
        # Adjacent observations bound the transition; a monitor gap stays unobserved.
        connection.execute(
            "UPDATE forward_health_segments SET observed_through_ms = ?, open = 0 WHERE id = ?",
            (now_ms if contiguous else last_seen, previous["id"]),
        )
    if valid:
        connection.execute(
            "INSERT INTO forward_health_segments (status, started_ms, observed_through_ms, open) VALUES (?, ?, ?, 1)",
            (status, now_ms, now_ms),
        )


def outage_seconds(path: Path, start_ms: int, end_ms: int, now_ms: int) -> int | None:
    """Return observed outage duration, or None for a window without observations."""
    end_ms = min(end_ms, now_ms)
    if start_ms >= end_ms or not path.is_file():
        return None
    target = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(target, uri=True, timeout=2)) as connection:
        connection.execute("BEGIN")
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'forward_health_segments'"
        ).fetchone() is None:
            return None
        total_ms, count = connection.execute(
            """
            SELECT SUM(CASE WHEN status = 'stale' THEN MIN(observed_through_ms, :end) - MAX(started_ms, :start)
                            ELSE 0 END), COUNT(*)
            FROM forward_health_segments
            WHERE started_ms < :end AND observed_through_ms >= :start
            """,
            {"start": start_ms, "end": end_ms},
        ).fetchone()
    return total_ms // 1_000 if count else None
