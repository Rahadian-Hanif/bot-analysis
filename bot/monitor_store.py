import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator


_SCHEMA = """
CREATE TABLE IF NOT EXISTS monitor_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    first_observed_at INTEGER NOT NULL,
    source_unavailable_since INTEGER,
    worker_instance_id TEXT,
    outage_id TEXT,
    cursor_initialized INTEGER NOT NULL,
    last_candle_open INTEGER
);

CREATE TABLE IF NOT EXISTS notification_outbox (
    id INTEGER PRIMARY KEY,
    event_key TEXT NOT NULL UNIQUE,
    message TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at INTEGER NOT NULL DEFAULT 0,
    delivered_at INTEGER
);

CREATE INDEX IF NOT EXISTS pending_notifications
ON notification_outbox (id) WHERE delivered_at IS NULL;

CREATE TABLE IF NOT EXISTS live_order_cursor (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    initial_created_since INTEGER NOT NULL,
    last_candle_close INTEGER
);

CREATE TABLE IF NOT EXISTS live_stop_cursor (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_event_id INTEGER NOT NULL CHECK (last_event_id > 0)
);

CREATE TABLE IF NOT EXISTS multi_alert_cursor (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_order INTEGER NOT NULL,
    last_hold INTEGER NOT NULL,
    recap_day TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS radar_alert_cursor (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    observed_ms INTEGER NOT NULL,
    last_batch_ms INTEGER NOT NULL,
    announced TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS telegram_pause (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    until_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS live_health_watch (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    enabled_since_ms INTEGER NOT NULL,
    condition TEXT,
    condition_since_ms INTEGER NOT NULL,
    outage_id TEXT
);
"""


@dataclass(frozen=True)
class MonitorState:
    first_observed_at: int
    source_unavailable_since: int | None = None
    worker_instance_id: str | None = None
    outage_id: str | None = None
    cursor_initialized: bool = False
    last_candle_open: int | None = None


@dataclass(frozen=True)
class LiveOrderCursor:
    initial_created_since: int
    last_candle_close: int | None = None


@dataclass(frozen=True)
class LiveHealthWatch:
    enabled_since_ms: int
    condition_since_ms: int
    condition: str | None = None
    outage_id: str | None = None


@dataclass(frozen=True)
class Alert:
    event_key: str
    message: str


@dataclass(frozen=True)
class PendingNotification:
    id: int
    message: str
    attempts: int


def monitor_database_path(paper_path: str) -> str:
    path = Path(paper_path)
    name = "monitor.db" if path.name == "bot.db" else f"{path.name}.monitor.db"
    return str(path.with_name(name))


def _connect(path: str) -> sqlite3.Connection:
    connection = sqlite3.connect(path, timeout=5)
    connection.row_factory = sqlite3.Row
    return connection


def initialize_monitor(path: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with closing(_connect(path)) as connection:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.executescript(_SCHEMA)


@contextmanager
def observation_transaction(path: str) -> Iterator[sqlite3.Connection]:
    with closing(_connect(path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        yield connection


def read_monitor_state(connection: sqlite3.Connection, now: int) -> MonitorState:
    row = connection.execute(
        """
        SELECT first_observed_at, source_unavailable_since, worker_instance_id,
               outage_id, cursor_initialized, last_candle_open
        FROM monitor_state WHERE id = 1
        """
    ).fetchone()
    if row is None:
        return MonitorState(first_observed_at=now)
    return MonitorState(
        first_observed_at=row["first_observed_at"],
        source_unavailable_since=row["source_unavailable_since"],
        worker_instance_id=row["worker_instance_id"],
        outage_id=row["outage_id"],
        cursor_initialized=bool(row["cursor_initialized"]),
        last_candle_open=row["last_candle_open"],
    )


def write_monitor_state(connection: sqlite3.Connection, state: MonitorState) -> None:
    connection.execute(
        """
        INSERT INTO monitor_state (
            id, first_observed_at, source_unavailable_since, worker_instance_id,
            outage_id, cursor_initialized, last_candle_open
        ) VALUES (1, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (id) DO UPDATE SET
            source_unavailable_since = excluded.source_unavailable_since,
            worker_instance_id = excluded.worker_instance_id,
            outage_id = excluded.outage_id,
            cursor_initialized = excluded.cursor_initialized,
            last_candle_open = excluded.last_candle_open
        """,
        (
            state.first_observed_at, state.source_unavailable_since, state.worker_instance_id,
            state.outage_id, state.cursor_initialized, state.last_candle_open,
        ),
    )


def read_live_order_cursor(connection: sqlite3.Connection) -> LiveOrderCursor | None:
    row = connection.execute(
        "SELECT initial_created_since, last_candle_close FROM live_order_cursor WHERE id = 1"
    ).fetchone()
    return LiveOrderCursor(**dict(row)) if row is not None else None


def write_live_order_cursor(connection: sqlite3.Connection, cursor: LiveOrderCursor) -> None:
    connection.execute(
        """
        INSERT INTO live_order_cursor (id, initial_created_since, last_candle_close) VALUES (1, ?, ?)
        ON CONFLICT (id) DO UPDATE SET
            initial_created_since = excluded.initial_created_since,
            last_candle_close = excluded.last_candle_close
        """,
        (cursor.initial_created_since, cursor.last_candle_close),
    )


def read_live_stop_cursor(connection: sqlite3.Connection) -> int:
    row = connection.execute("SELECT last_event_id FROM live_stop_cursor WHERE id = 1").fetchone()
    return row["last_event_id"] if row is not None else 0


def write_live_stop_cursor(connection: sqlite3.Connection, event_id: int) -> None:
    connection.execute(
        """
        INSERT INTO live_stop_cursor (id, last_event_id) VALUES (1, ?)
        ON CONFLICT (id) DO UPDATE SET last_event_id = excluded.last_event_id
        """,
        (event_id,),
    )


def read_live_health_watch(connection: sqlite3.Connection) -> LiveHealthWatch | None:
    row = connection.execute(
        "SELECT enabled_since_ms, condition_since_ms, condition, outage_id FROM live_health_watch WHERE id = 1"
    ).fetchone()
    return LiveHealthWatch(**dict(row)) if row is not None else None


def write_live_health_watch(connection: sqlite3.Connection, watch: LiveHealthWatch | None) -> None:
    if watch is None:
        connection.execute("DELETE FROM live_health_watch WHERE id = 1")
        return
    connection.execute(
        """
        INSERT INTO live_health_watch (id, enabled_since_ms, condition_since_ms, condition, outage_id)
        VALUES (1, ?, ?, ?, ?)
        ON CONFLICT (id) DO UPDATE SET
            enabled_since_ms = excluded.enabled_since_ms,
            condition_since_ms = excluded.condition_since_ms,
            condition = excluded.condition,
            outage_id = excluded.outage_id
        """,
        (watch.enabled_since_ms, watch.condition_since_ms, watch.condition, watch.outage_id),
    )


def notification_exists(connection: sqlite3.Connection, event_key: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM notification_outbox WHERE event_key = ?", (event_key,)
    ).fetchone() is not None


def enqueue_notification(connection: sqlite3.Connection, alert: Alert) -> bool:
    result = connection.execute(
        """
        INSERT INTO notification_outbox (event_key, message) VALUES (?, ?)
        ON CONFLICT (event_key) DO NOTHING
        """,
        (alert.event_key, alert.message),
    )
    return result.rowcount == 1


def next_notification(path: str, now: int) -> PendingNotification | None:
    with closing(_connect(path)) as connection, connection:
        # Discard only obsolete, unsent market digests. Never replay a missed
        # price signal after downtime or mark it as successfully delivered.
        stale = connection.execute(
            """SELECT id,event_key FROM notification_outbox
               WHERE delivered_at IS NULL AND event_key GLOB 'radar:*'
               AND CAST(substr(event_key, 7) AS INTEGER) < ?""", (now - 90_000,)
        ).fetchall()
        if stale:
            connection.executemany(
                "DELETE FROM notification_outbox WHERE id=? AND event_key=? AND delivered_at IS NULL",
                stale,
            )
        row = connection.execute(
            """
            SELECT id, message, attempts, next_attempt_at FROM notification_outbox
            WHERE delivered_at IS NULL
              AND (event_key NOT GLOB 'radar:*' OR CAST(substr(event_key, 7) AS INTEGER) <= ?)
              AND NOT EXISTS(SELECT 1 FROM telegram_pause WHERE until_ms > ?)
            ORDER BY (event_key GLOB 'radar:*'), id LIMIT 1
            """, (now, now),
        ).fetchone()
    # Orders, stops and operational alerts retain FIFO priority over radar.
    if row is None or row["next_attempt_at"] > now:
        return None
    return PendingNotification(row["id"], row["message"], row["attempts"])


def postpone_notification(path: str, notification_id: int, retry_at: int, pause_until: int = 0) -> None:
    with closing(_connect(path)) as connection, connection:
        if pause_until > 0:
            # A Telegram retry-after applies to the whole chat even if the
            # failed digest expires before its retry deadline.
            connection.execute(
                """INSERT INTO telegram_pause VALUES (1, ?)
                   ON CONFLICT(id) DO UPDATE SET until_ms=MAX(until_ms,excluded.until_ms)""",
                (pause_until,),
            )
        connection.execute(
            """
            UPDATE notification_outbox
            SET attempts = attempts + 1, next_attempt_at = MAX(next_attempt_at, ?)
            WHERE id = ? AND delivered_at IS NULL
            """,
            (retry_at, notification_id),
        )


def mark_delivered(path: str, notification_id: int, now: int) -> None:
    with closing(_connect(path)) as connection, connection:
        connection.execute(
            "UPDATE notification_outbox SET delivered_at = ? WHERE id = ? AND delivered_at IS NULL",
            (now, notification_id),
        )
