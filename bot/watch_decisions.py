"""Closed BTC candles observed independently, with ledger decisions taking precedence."""

import sqlite3
from contextlib import closing
from pathlib import Path

from .config import INTERVAL_MS
from .forward_paper import _MAX_SIGNAL_AGE_MS
from .live_store import LiveStore
from .scalping_paper import _expected_close


_WIDTH = INTERVAL_MS["5m"]
_DAY = 86_400_000
SCHEMA = """
CREATE TABLE IF NOT EXISTS candles(
    signal_ms INTEGER PRIMARY KEY, signal TEXT, trend TEXT, archived INTEGER NOT NULL,
    guard TEXT
);
"""


def seed(db: sqlite3.Connection, directory: Path, now: int) -> None:
    """Only seed context from actual archived public observations, never a trade or shadow exit."""
    path = directory / "exit-trial.db"
    if not path.is_file():
        return
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as src:
        rows = src.execute(
            """SELECT signal_ms,signal,trend_up,trend_block FROM quotes
               WHERE observed_ms BETWEEN ? AND ? AND signal_ms >= ? AND trend_up IS NOT NULL
                 AND observed_ms - signal_ms BETWEEN 0 AND ? ORDER BY observed_ms""",
            (now - 2 * 3_600_000, now, now - 2 * 3_600_000, _MAX_SIGNAL_AGE_MS),
        ).fetchall()
    for stamp, signal, up, block in rows:
        if (stamp + 1) % _WIDTH or signal not in {"BUY", "SELL", "HOLD"}:
            continue
        db.execute("INSERT OR IGNORE INTO candles VALUES(?,?,?,1,NULL)",
                   (stamp, "BUY" if block else signal, "up" if up else "down"))


def observe(
    db: sqlite3.Connection, started: int, now: int, scalp: tuple[int | None, str],
    trend_up: bool | None, block: str | None, guard: str | None,
) -> None:
    expected = _expected_close(now, "5m")
    if expected < started:
        return
    # Do not silently hide an entire missed candle after a restart or a data outage.
    last = db.execute("SELECT MAX(signal_ms) FROM candles").fetchone()[0]
    earliest = max(started, now - _DAY, (last or 0) + 1)
    for stamp in range(expected - _WIDTH, earliest - 1, -_WIDTH):
        db.execute("INSERT OR IGNORE INTO candles VALUES(?,NULL,NULL,0,NULL)", (stamp,))
    timestamp, signal = scalp
    if timestamp != expected or now - expected > _MAX_SIGNAL_AGE_MS:
        if now - expected > _MAX_SIGNAL_AGE_MS:
            db.execute("INSERT OR IGNORE INTO candles VALUES(?,NULL,NULL,0,NULL)", (expected,))
        return
    trend = None if trend_up is None else "up" if trend_up else "down"
    # A rejected crossover is returned as HOLD plus the trend guard by the shared pilot feed.
    if block:
        signal = "BUY"
    db.execute(
        """INSERT INTO candles VALUES(?,?,?,0,?) ON CONFLICT(signal_ms) DO UPDATE SET
           signal=excluded.signal,trend=excluded.trend,guard=excluded.guard,archived=0
           WHERE candles.signal IS NULL OR (candles.trend IS NULL AND excluded.trend IS NOT NULL)""",
        (expected, signal, trend, guard if signal == "BUY" else None),
    )


def _explain(signal: str | None, trend: str | None, guard: str | None) -> tuple[str, str]:
    if not signal:
        return "UNKNOWN", "Candle 5 menit belum terkonfirmasi saat pemantauan."
    if signal == "BUY":
        if not trend:
            return "UNKNOWN", "Data tren 15 menit belum lengkap."
        if trend == "down":
            return "SKIP", "Tren 15 menit belum naik saat sinyal BUY."
        return "WAIT", guard or "Tren mendukung BUY. Belum ada keputusan tercatat."
    if signal == "SELL":
        return "WAIT", "Sinyal SELL 5 menit. Tidak ada SELL tercatat untuk candle ini."
    return "HOLD", "SMA 9 dan 21 belum bersilangan pada candle 5 menit."


def report(db: sqlite3.Connection, live: LiveStore, now: int) -> dict:
    rows = {}
    for stamp, signal, trend, archived, guard in db.execute(
        "SELECT * FROM candles WHERE signal_ms BETWEEN ? AND ?", (now - _DAY, now),
    ):
        action, reason = _explain(signal, trend, guard)
        rows[stamp] = dict(signal_ms=stamp, signal=signal, trend=trend, action=action,
                           reason=("Arsip pasar · " if archived else "") + reason,
                           source="observer", order_status=None)
    # Read again on each refresh. A pending order may settle after the candle was stored.
    with closing(live._connect(read_only=True)) as src:
        logged = src.execute(
            """SELECT d.candle_close, d.signal, d.action, d.reason, o.status
               FROM live_decisions d LEFT JOIN live_orders o USING(candle_close)
               WHERE d.candle_close BETWEEN ? AND ?""", (now - _DAY, now),
        ).fetchall()
    for stamp, signal, action, reason, status in logged:
        trend = rows.get(stamp, {}).get("trend")
        rows[stamp] = dict(signal_ms=stamp, signal=signal, trend=trend, action=action,
                           reason=reason, source="worker", order_status=status)
    ordered = [rows[stamp] for stamp in sorted(rows, reverse=True)]
    candles = [r for r in ordered if (r["signal_ms"] + 1) % _WIDTH == 0]
    buys = [r for r in candles if r["signal"] == "BUY"]
    return {
        "rows": ordered[:12], "last_buy": buys[0] if buys else None,
        "counts": {
            "candles": len(candles), "buy_signals": len(buys),
            "trend_down": sum(r["trend"] == "down" and r["source"] == "observer" for r in buys),
            "missing": sum(r["action"] == "UNKNOWN" for r in candles),
        },
    }
