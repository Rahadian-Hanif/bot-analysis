"""Aggregate the forward paper experiment in calendar weeks in WIB."""

import sqlite3
from collections.abc import Iterable
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from .forward_outages import outage_seconds


_WIB = ZoneInfo("Asia/Jakarta")
_WEEK_MS = 7 * 86_400_000
_ARMS = ("baseline", "candidate")
WEEKLY_SCHEMA = """
CREATE TABLE IF NOT EXISTS forward_weekly_tracking (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    tracked_since_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS forward_weekly_equity (
    week_ms INTEGER NOT NULL,
    arm TEXT NOT NULL,
    opening_usdt TEXT NOT NULL,
    latest_usdt TEXT NOT NULL,
    peak_usdt TEXT NOT NULL,
    drawdown_pct TEXT NOT NULL,
    closed_trades INTEGER NOT NULL,
    quote_samples INTEGER NOT NULL,
    PRIMARY KEY (week_ms, arm)
);
"""


def week_start_ms(timestamp_ms: int) -> int:
    local = datetime.fromtimestamp(timestamp_ms / 1_000, _WIB)
    monday = (local - timedelta(days=local.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return int(monday.timestamp()) * 1_000


def begin_weekly_tracking(connection: sqlite3.Connection, started_ms: int) -> None:
    connection.execute("INSERT OR IGNORE INTO forward_weekly_tracking VALUES (1, ?)", (started_ms,))


def record_weekly_mark(
    connection: sqlite3.Connection, *, observed_ms: int, arm: str, prior_equity: Decimal, equity: Decimal, sold: bool,
) -> None:
    week_ms = week_start_ms(observed_ms)
    previous = connection.execute(
        "SELECT peak_usdt, drawdown_pct FROM forward_weekly_equity WHERE week_ms = ? AND arm = ?", (week_ms, arm),
    ).fetchone()
    peak = max(Decimal(previous[0]) if previous else prior_equity, equity)
    drawdown = (peak - equity) / peak * 100 if peak > 0 else Decimal(0)
    if previous:
        drawdown = max(drawdown, Decimal(previous[1]))
    connection.execute(
        """
        INSERT INTO forward_weekly_equity VALUES (?, ?, ?, ?, ?, ?, ?, 1)
        ON CONFLICT(week_ms, arm) DO UPDATE SET
            latest_usdt = excluded.latest_usdt, peak_usdt = excluded.peak_usdt, drawdown_pct = excluded.drawdown_pct,
            closed_trades = forward_weekly_equity.closed_trades + excluded.closed_trades,
            quote_samples = forward_weekly_equity.quote_samples + 1
        """,
        (week_ms, arm, str(prior_equity), str(equity), str(peak), str(drawdown), int(sold)),
    )


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    return connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def outcome_counts(results: Iterable[str | None]) -> dict[str, int]:
    counts = dict(avoided_losses=0, missed_gains=0, breakeven=0, unresolved=0)
    for raw in results:
        if raw is None:
            counts["unresolved"] += 1
            continue
        result = Decimal(raw)
        if result < 0:
            counts["avoided_losses"] += 1
        elif result > 0:
            counts["missed_gains"] += 1
        else:
            counts["breakeven"] += 1
    return counts


def _summarize_buys(connection: sqlite3.Connection, start: int, end: int, tracked_since: int) -> tuple[int, int, dict]:
    if not _table_exists(connection, "forward_buy_decisions"):
        return 0, 0, outcome_counts(())
    decisions = connection.execute(
        """
        SELECT candidate.score, candidate.code, baseline.code, baseline.baseline_outcome_usdt
        FROM forward_buy_decisions AS candidate
        JOIN forward_buy_decisions AS baseline ON baseline.signal_ms = candidate.signal_ms AND baseline.arm = 'baseline'
        WHERE candidate.arm = 'candidate' AND candidate.signal_ms >= ? AND candidate.signal_ms < ?
            AND candidate.observed_ms >= ? AND candidate.code NOT IN ('quote_missing', 'signal_expired')
        """,
        (start - 1, end - 1, tracked_since),
    ).fetchall()
    outcomes = outcome_counts(
        pnl for _, candidate, baseline, pnl in decisions if candidate == "below_cutoff" and baseline == "filled"
    )
    return len(decisions), sum(score is None for score, *_ in decisions), outcomes


def weekly_report(
    connection: sqlite3.Connection, *, experiment_start_ms: int, experiment_end_ms: int, now_ms: int, alert_path: Path,
) -> dict:
    if not _table_exists(connection, "forward_weekly_tracking"):
        return {"tracked_since_ms": None, "weeks": []}
    row = connection.execute("SELECT tracked_since_ms FROM forward_weekly_tracking WHERE id = 1").fetchone()
    if row is None:
        return {"tracked_since_ms": None, "weeks": []}
    tracked_since = row[0]
    weeks = []
    for monday in range(week_start_ms(tracked_since), min(now_ms + 1, experiment_end_ms), _WEEK_MS):
        start, end = max(monday, experiment_start_ms), min(monday + _WEEK_MS, experiment_end_ms)
        arms = {arm: dict(net_usdt=None, drawdown_pct=None, closed_trades=None) for arm in _ARMS}
        samples = 0
        for arm, opening, latest, drawdown, trades, marks in connection.execute(
            """
            SELECT arm, opening_usdt, latest_usdt, drawdown_pct, closed_trades, quote_samples
            FROM forward_weekly_equity WHERE week_ms = ?
            """, (monday,),
        ):
            arms[arm] = dict(net_usdt=str(Decimal(latest) - Decimal(opening)), drawdown_pct=drawdown, closed_trades=trades)
            samples = max(samples, marks)
        if tracked_since > start or start > monday or end < monday + _WEEK_MS or (now_ms >= end and not samples):
            status = "partial"
        else:
            status = "running" if now_ms < end else "complete"
        buys, unscored, outcomes = _summarize_buys(connection, start, end, tracked_since)
        try:
            downtime = outage_seconds(alert_path, max(start, tracked_since), end, now_ms)
        except (sqlite3.Error, OSError):
            downtime = None
        weeks.append(dict(
            starts_ms=start, ends_ms=end, status=status, arms=arms, quote_samples=samples,
            buy_signals=buys, unscored_buys=unscored, outcomes=outcomes, outage_seconds=downtime,
        ))
    return {"tracked_since_ms": tracked_since, "weeks": weeks[::-1]}
