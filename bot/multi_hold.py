"""Time extensions for a single filled spot BUY. Time always runs from the original entry."""

import os
from dataclasses import dataclass
from decimal import Decimal

from .adaptive_model import _trend_gap
from .horizon_rules import enabled as opportunities_enabled, recovery_ok
from .live_worker import FEE_RESERVE, _size
from .scalping_paper import _expected_close
from .strategy import analyze


STAGES = (15, 30, 60, 120)
MINUTE = 60_000
REVIEW_GRACE_MS = 30_000
HOLD_SCHEMA = """
CREATE TABLE IF NOT EXISTS multi_hold_events (
    signal_ms INTEGER NOT NULL REFERENCES multi_orders(signal_ms),
    minutes INTEGER NOT NULL CHECK(minutes IN (15,30,60,120)),
    pilot_end_ms INTEGER NOT NULL, decided_ms INTEGER NOT NULL,
    bid TEXT, net TEXT, note TEXT NOT NULL,
    PRIMARY KEY(signal_ms,minutes)
)
"""
RECOVERY_SCHEMA = """
CREATE TABLE IF NOT EXISTS multi_recovery_entries (
    signal_ms INTEGER PRIMARY KEY REFERENCES multi_orders(signal_ms)
)
"""


def adaptive_enabled() -> bool:
    mode = os.getenv("LIVE_MULTI_HOLD", "fixed").strip().lower()
    if mode not in ("fixed", "adaptive"):
        raise ValueError("LIVE_MULTI_HOLD must be fixed or adaptive")
    return mode == "adaptive"


@dataclass(frozen=True, slots=True)
class Hold:
    minutes: int = 15
    pilot_end_ms: int | None = None
    note: str | None = None
    recovery_enabled: bool = False
    recovery_active: bool = False

    def can_recover(self, net: Decimal | None, basis: Decimal) -> bool:
        """Allow a new recovery only at the original 15-minute review."""
        return self.recovery_enabled and self.minutes == 15 and recovery_ok(net, basis)

    def deadline(self, opened_ms: int) -> int:
        end = opened_ms + self.minutes * MINUTE
        return min(end, self.pilot_end_ms) if self.pilot_end_ms else end

    def maximum(self, opened_ms: int) -> int:
        if not self.pilot_end_ms:
            return 15
        return max((m for m in STAGES if opened_ms + m * MINUTE <= self.pilot_end_ms), default=15)

    def next_minutes(self, opened_ms: int) -> int | None:
        return next((m for m in STAGES if self.minutes < m <= self.maximum(opened_ms)), None)

    def public(self, opened_ms: int | None) -> dict:
        enabled = self.pilot_end_ms is not None if opened_ms else adaptive_enabled()
        maximum = self.maximum(opened_ms) if opened_ms else (120 if enabled else 15)
        return dict(adaptive_hold=enabled, hold_minutes=self.minutes, max_hold_minutes=maximum,
                    hold_deadline_ms=self.deadline(opened_ms) if opened_ms else None, hold_note=self.note,
                    recovery_enabled=self.recovery_enabled if opened_ms else enabled and opportunities_enabled(),
                    recovery_active=self.recovery_active)


def read_hold(db, state) -> Hold:
    if state.market and adaptive_enabled():
        row = db.execute("""SELECT minutes,pilot_end_ms,note,net FROM multi_hold_events
                            WHERE signal_ms=? ORDER BY minutes DESC LIMIT 1""", (state.last_signal_ms,)).fetchone()
        if row:
            # Never grant recovery retroactively, even when the API is upgraded before the worker.
            eligible = bool(opportunities_enabled() and db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='multi_recovery_entries'"
            ).fetchone() and db.execute(
                "SELECT 1 FROM multi_recovery_entries WHERE signal_ms=?", (state.last_signal_ms,)
            ).fetchone())
            minutes, end, note, net = row
            active = (eligible and minutes == 30 and net is not None and Decimal(net) <= 0
                      and not state.exit_reason)
            return Hold(minutes, end, note, eligible, active)
    # Legacy positions never acquire an extension on upgrade.
    return Hold()


def estimated_exit(lot, book, settings) -> tuple[Decimal | None, Decimal]:
    """BUY fees already reduce the lot or increase cost. Charge only projected SELL costs."""
    qty = _size(lot.quantity / (1 + FEE_RESERVE), book.bid, book)
    if not qty or not book.bid_quantity or book.bid_quantity < qty:
        return None, Decimal(0)
    unit_cost = lot.cost / lot.quantity
    net = qty * (book.bid * (1 - settings.live_fee_rate) * (1 - settings.slippage) - unit_cost)
    return net, qty * unit_cost


def estimated_net(lot, book, settings) -> Decimal | None:
    return estimated_exit(lot, book, settings)[0]


def current_history(history, now: int) -> bool:
    close = _expected_close(now, "5m")
    return len(history) >= 65 and all(
        bar.close_time == close - i * 300_000 and bar.close > 0
        for i, bar in enumerate(reversed(history))
    )


def rising(history, now: int) -> bool:
    if not current_history(history, now):
        return False
    close = history[-1].close_time
    prices = [bar.close for bar in history]
    signal = analyze(prices, 9, 21)
    return (signal.fast_ma_value > signal.slow_ma_value
            and _trend_gap(prices, close + 1) > 0 and prices[-1] > prices[-13])
