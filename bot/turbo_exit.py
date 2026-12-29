"""One optional recovery window, limited to newly admitted paired Turbo BUYs."""

import os
import sqlite3
from contextlib import closing
from decimal import Decimal

from . import home_live, live_turbo, native_stops

MINUTE = 60_000
MAX_GAP_MS = 12_000
LIMIT = Decimal(".005")
FAILED = "Adaptive Exit Turbo berakhir. Pemulihan atau proteksi tidak terkonfirmasi."
PROFIT = "Adaptive Exit Turbo kembali untung setelah biaya."
SCHEMA = """CREATE TABLE IF NOT EXISTS multi_turbo_exits(
    signal_ms INTEGER PRIMARY KEY REFERENCES multi_entry_predictions(signal_ms),
    started_ms INTEGER, deadline_ms INTEGER, bid TEXT, net TEXT, basis TEXT
)"""


def enabled():
    return os.getenv("LIVE_TURBO_ADAPTIVE_EXIT", "off") == "on"


def _current(db):
    return db.execute("""SELECT e.signal_ms,s.market,e.deadline_ms FROM multi_state s
            JOIN multi_turbo_exits e ON s.last_signal_ms=e.signal_ms
            WHERE s.id=1 AND s.market IS NOT NULL AND s.exit_reason IS NULL
            AND e.started_ms IS NOT NULL""").fetchone()


def report(store, now):
    result = dict(enabled=enabled(), active=False, market=None, deadline_ms=None,
                  started_today=0, latest_ms=None, note="")
    if not enabled():
        return result
    start = (now + 25_200_000) // 86_400_000 * 86_400_000 - 25_200_000
    try:
        with closing(store._connect(read_only=True)) as db:
            db.execute("BEGIN")
            count, latest = db.execute("""SELECT count(*),max(started_ms) FROM multi_turbo_exits
                                          WHERE started_ms BETWEEN ? AND ?""", (start, now)).fetchone()
            row = _current(db)
        result.update(started_today=count, latest_ms=latest)
        if row and now < row[2]:
            result.update(active=True, market=row[1], deadline_ms=row[2],
                          note="Jual saat laba bersih positif atau syarat pemulihan gagal.")
        elif row:
            result.update(market=row[1], note="Batas waktu tercapai. Menunggu konfirmasi keluar.")
        else:
            result.update(note="Belum ada posisi dalam pemulihan.")
    except sqlite3.Error:
        result.update(enabled=False, note="Catatan Adaptive Exit belum tersedia.")
    return result


def _verify(ledger, state, plan, revision, now, book, net, basis, active):
    """Only the first hold writes. Bind to the same BUY, verified stop and control revision."""
    from .multi_ledger import _day, _deferred, _read, _read_state, read_hold

    with (closing(ledger.store._connect(read_only=True)) if active else ledger.store._write()) as db:
        if active:
            db.execute("BEGIN")
        controls = _read_state(db, multi=True)
        if (not controls.enabled or controls.revision != revision or _read(db, now) != state
                or state.day != _day(now) or not state.marked_ms or not 0 <= now - state.marked_ms <= MAX_GAP_MS
                or read_hold(db, state) != plan or _deferred(db) or not native_stops.parked(db, state)):
            return False
        row = db.execute("""SELECT e.started_ms,e.deadline_ms,n.updated_ms
                FROM multi_turbo_exits e JOIN multi_entry_predictions p USING(signal_ms)
                JOIN multi_native_stops n ON n.client_id=?
                WHERE e.signal_ms=? AND p.horizon_minutes=5 AND p.estimated_net_usdt>0""",
                         (state.pending.client_id, state.last_signal_ms)).fetchone()
        if not row or not 0 <= now - row[2] <= MAX_GAP_MS:
            return False
        if home_live.avoid_wait(db, state.last_signal_ms, now):
            return home_live.SHORT
        deadline = plan.deadline(state.opened_ms)
        if active:
            return row[0] is not None and row[0] <= now and row[1] == deadline
        return db.execute("""UPDATE multi_turbo_exits SET started_ms=?,deadline_ms=?,bid=?,net=?,basis=?
                WHERE signal_ms=? AND started_ms IS NULL""",
                          (now, deadline, str(book.bid), str(net), str(basis), state.last_signal_ms)).rowcount == 1


class Recovery:
    def __init__(self, store):
        self.previous = None
        self.signal = None
        if enabled():
            with closing(store._connect(read_only=True)) as db:
                row = _current(db)
                self.signal = row[0] if row else None

    def active(self, state):
        return self.signal is not None and self.signal == state.last_signal_ms

    def can_wait(self, state, revision, now, book, net, basis):
        """Reject immediately on a broken recovery, before any candle request."""
        previous = self.previous
        return bool(previous and previous[:2] == (state.last_signal_ms, revision)
                    and state.equity is not None and not state.halted and not state.exit_reason
                    and state.pending and state.pending.reason == native_stops.REASON
                    and native_stops.enabled() and book.quote_expires_ms
                    and book.quote_expires_ms > max(now, previous[4]) and book.bid > previous[3]
                    and 0 < now - previous[2] <= MAX_GAP_MS
                    and (self.active(state) or now <= state.opened_ms + 3 * MINUTE + MAX_GAP_MS)
                    and net is not None and basis > 0 and -LIMIT * basis <= net <= 0)

    def review(self, ledger, state, plan, revision, now, book, net, basis, reason):
        """Only the ordinary nonpositive 3m exit may wait. Require a fresh rising bid every poll."""
        if not enabled() or plan.trigger not in live_turbo.TRIGGERS or plan.horizon_minutes != 5:
            return reason
        if reason and reason != live_turbo.REVIEW_EXIT:
            return reason
        active = self.active(state)
        if active and net is not None and net > 0:
            return PROFIT
        failure = FAILED if active else reason
        age = now - state.opened_ms
        sample = (state.last_signal_ms, revision, now, book.bid, book.quote_expires_ms)
        if age < 3 * MINUTE:
            self.previous = (sample if not active and net is not None and book.quote_expires_ms
                             and now < book.quote_expires_ms else None)
            return failure
        if (reason != live_turbo.REVIEW_EXIT or plan.minutes != 5 or now >= plan.deadline(state.opened_ms)
                or not self.can_wait(state, revision, now, book, net, basis)):
            self.previous = None
            return failure
        try:
            result = _verify(ledger, state, plan, revision, now, book, net, basis, active)
            if result == home_live.SHORT:
                return result
            if not result:
                return failure
        except (sqlite3.Error, ValueError, ArithmeticError):
            return failure
        self.signal = state.last_signal_ms
        self.previous = sample
        return None
