"""Independent WIB marks of the bot's risk equity, never its spot wallet balance."""

import sqlite3
from contextlib import closing
from datetime import datetime
from decimal import Decimal

from .aggressive_paper_market import _MAX_BOOK_AGE_MS
from .live_exchange import MarketSnapshot
from .live_store import LiveStore
from .live_worker import FEE_RESERVE, JAKARTA
from .scalping_store import QUOTE_INTERVAL_SECONDS


_MAX_AGE_MS = 3 * QUOTE_INTERVAL_SECONDS * 1000
SCHEMA = """
CREATE TABLE IF NOT EXISTS daily_equity (
    day TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    snapshot_ms INTEGER NOT NULL,
    opening_usdt TEXT NOT NULL,
    observed_ms INTEGER NOT NULL,
    current_usdt TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS equity_poll (
    id INTEGER PRIMARY KEY CHECK(id=1),
    last_ms INTEGER NOT NULL,
    reason TEXT
);
"""


def _mark(live: LiveStore, now: int, book: MarketSnapshot) -> tuple[Decimal | None, str | None]:
    if (book.quote_expires_ms is None or not 0 < book.quote_expires_ms - now <= _MAX_BOOK_AGE_MS
            or not book.bid.is_finite() or not book.ask.is_finite() or not 0 < book.bid <= book.ask):
        return None, "Menunggu harga BTC yang valid dan terkini."
    # One SQLite statement gives an atomic view of balances and outstanding settlements.
    with closing(live._connect(read_only=True)) as src:
        row = src.execute(
            """SELECT realized_pnl, quantity, entry_cost, heartbeat_ms, activity_state,
                      EXISTS(SELECT 1 FROM live_orders WHERE status='pending'),
                      EXISTS(SELECT 1 FROM live_buy_fee_deferrals WHERE finalized=0)
               FROM live_state WHERE id=1"""
        ).fetchone()
    if row is None:
        return None, "Menunggu data bot."
    realized, quantity, cost, heartbeat, activity, pending, deferred = row
    if pending or deferred or activity == "pending":
        return None, "Menunggu konfirmasi order dan biaya."
    if (heartbeat is None or not 0 <= now - heartbeat <= _MAX_AGE_MS
            or activity in {"offline", "error"}):
        return None, "Menunggu pembaruan bot yang valid."
    # Paused or halted strategies can still have BTC exposure, including dust.
    mark = Decimal(realized) + Decimal(quantity) * book.bid * (1 - FEE_RESERVE) - Decimal(cost)
    if not mark.is_finite():
        return None, "Nilai ekuitas belum tersedia."
    return mark, None


def observe(db: sqlite3.Connection, live: LiveStore, now: int, book: MarketSnapshot) -> None:
    """Record the first trustworthy observation of each day in the observer's transaction."""
    last = db.execute("SELECT last_ms FROM equity_poll WHERE id=1").fetchone()
    if last and now <= last[0]:
        return
    value, reason = _mark(live, now, book)
    db.execute(
        """INSERT INTO equity_poll VALUES (1,?,?)
           ON CONFLICT(id) DO UPDATE SET last_ms=excluded.last_ms, reason=excluded.reason""", (now, reason),
    )
    if value is None:
        return
    local = datetime.fromtimestamp(now / 1000, JAKARTA)
    status = "midnight" if local.hour == local.minute == 0 else "partial"
    db.execute(
        """INSERT INTO daily_equity VALUES (?,?,?,?,?,?)
           ON CONFLICT(day) DO UPDATE SET observed_ms=excluded.observed_ms,current_usdt=excluded.current_usdt
           WHERE excluded.observed_ms > daily_equity.observed_ms""",
        (local.date().isoformat(), status, now, str(value), now, str(value)),
    )


def report(db: sqlite3.Connection, now: int) -> dict:
    day = datetime.fromtimestamp(now / 1000, JAKARTA).date().isoformat()
    poll = db.execute("SELECT last_ms,reason FROM equity_poll WHERE id=1").fetchone()
    today = dict(day=day, status="waiting", snapshot_ms=None, opening_usdt=None,
                 observed_ms=None, current_usdt=None, change_usdt=None)
    fresh = False
    reason = "Menunggu catatan ekuitas pertama hari ini."
    if poll and 0 <= now - poll[0] <= _MAX_AGE_MS and poll[1]:
        reason = poll[1]
    history = []
    for row in db.execute("SELECT * FROM daily_equity WHERE snapshot_ms<=? ORDER BY day DESC LIMIT 7", (now,)):
        entry = dict(row)
        if entry["observed_ms"] > now:
            entry.update(observed_ms=None, current_usdt=None)
        if entry["day"] == day:
            today = entry
            stamp = entry["observed_ms"]
            fresh = bool(stamp and now - stamp <= _MAX_AGE_MS and poll and stamp == poll[0] and not poll[1])
            if fresh:
                reason = ("Acuan diambil pada menit pertama hari ini (WIB)." if entry["status"] == "midnight"
                          else "Hari parsial. Perubahan dihitung sejak pengamatan pertama yang valid.")
            else:
                if not poll or not 0 <= now - poll[0] <= _MAX_AGE_MS or not poll[1]:
                    reason = "Pembaruan ekuitas terlambat."
                entry["current_usdt"] = None
        current = entry["current_usdt"]
        entry["change_usdt"] = str(Decimal(current) - Decimal(entry["opening_usdt"])) if current is not None else None
        history.append(entry)
    return {**today, "fresh": fresh, "reason": reason, "history": history}
