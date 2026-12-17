"""Time extensions for a single filled spot BUY. Time always runs from the original entry."""

import os
from dataclasses import dataclass
from decimal import Decimal

from .adaptive_model import _trend_gap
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
                    hold_deadline_ms=self.deadline(opened_ms) if opened_ms else None, hold_note=self.note)


def read_hold(db, state) -> Hold:
    if state.market and adaptive_enabled():
        row = db.execute("""SELECT minutes,pilot_end_ms,note FROM multi_hold_events
                            WHERE signal_ms=? ORDER BY minutes DESC LIMIT 1""", (state.last_signal_ms,)).fetchone()
        if row:
            return Hold(*row)
    # Legacy positions never acquire an extension on upgrade.
    return Hold()


def estimated_net(lot, book, settings) -> Decimal | None:
    """BUY fees already reduce the lot or increase cost. Charge only projected SELL costs."""
    qty = _size(lot.quantity / (1 + FEE_RESERVE), book.bid, book)
    if not qty or not book.bid_quantity or book.bid_quantity < qty:
        return None
    return qty * (book.bid * (1 - settings.live_fee_rate) * (1 - settings.slippage)
                  - lot.cost / lot.quantity)


def rising(history, now: int) -> bool:
    close = _expected_close(now, "5m")
    if len(history) < 65 or history[-1].close_time != close:
        return False
    if any(bar.close_time != close - i * 300_000 or bar.close <= 0
           for i, bar in enumerate(reversed(history))):
        return False
    prices = [bar.close for bar in history]
    signal = analyze(prices, 9, 21)
    return (signal.fast_ma_value > signal.slow_ma_value
            and _trend_gap(prices, close + 1) > 0 and prices[-1] > prices[-13])
