"""Time extensions for a single filled spot BUY. Time always runs from the original entry."""

import os
from dataclasses import dataclass
from decimal import Decimal

from .adaptive_model import _trend_gap
from .combined_exit import TARGET
from .horizon_rules import enabled as opportunities_enabled, recovery_ok
from .live_worker import FEE_RESERVE, _size
from .scalping_paper import _expected_close
from .strategy import analyze


STAGES = (15, 30, 60, 120)
COMBINED_STAGES = (*STAGES, 180, 240)
FAST_EXIT = "Fast Profit · Target bersih 0,002 USDT tercapai."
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
COMBINED_SCHEMA = """
CREATE TABLE IF NOT EXISTS multi_combined_entries (
    signal_ms INTEGER PRIMARY KEY REFERENCES multi_orders(signal_ms),
    trigger TEXT NOT NULL, exit_policy TEXT NOT NULL CHECK(exit_policy IN ('fast', 'adaptive')),
    defer_until_ms INTEGER
)
"""
# The legacy table has a CHECK constraint through 120 minutes. Never rebuild
# that ledger or grant an existing position a longer time limit on upgrade.
LONG_HOLD_SCHEMA = """
CREATE TABLE IF NOT EXISTS multi_long_hold_events (
    signal_ms INTEGER NOT NULL REFERENCES multi_combined_entries(signal_ms),
    minutes INTEGER NOT NULL CHECK(minutes IN (180,240)),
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


def combined_enabled() -> bool:
    from .combined_strategy import enabled

    return adaptive_enabled() and opportunities_enabled() and enabled()


@dataclass(frozen=True, slots=True)
class Hold:
    minutes: int = 15
    pilot_end_ms: int | None = None
    note: str | None = None
    recovery_enabled: bool = False
    recovery_active: bool = False
    trigger: str | None = None
    exit_policy: str | None = None
    defer_until_ms: int | None = None
    horizon_minutes: int | None = None

    @property
    def profit_lock(self) -> bool:
        return self.exit_policy == "fast" or (self.exit_policy == "adaptive" and self.horizon_minutes is not None)

    def can_recover(self, net: Decimal | None, basis: Decimal) -> bool:
        """Allow a new recovery only at the original 15-minute review."""
        return self.recovery_enabled and self.minutes == 15 and recovery_ok(net, basis)

    def deadline(self, opened_ms: int) -> int:
        end = opened_ms + self.minutes * MINUTE
        return min(end, self.pilot_end_ms) if self.pilot_end_ms else end

    def maximum(self, opened_ms: int) -> int:
        if self.minutes == 5:
            return 5
        if not self.pilot_end_ms:
            return 15
        stages = COMBINED_STAGES if self.exit_policy else STAGES
        return max((m for m in stages if opened_ms + m * MINUTE <= self.pilot_end_ms), default=15)

    def next_minutes(self, opened_ms: int) -> int | None:
        if self.defer_until_ms is not None:
            return None
        maximum = self.maximum(opened_ms)
        return next((m for m in COMBINED_STAGES if self.minutes < m <= maximum), None)

    def public(self, opened_ms: int | None) -> dict:
        enabled = self.pilot_end_ms is not None if opened_ms else adaptive_enabled()
        combined = bool(self.exit_policy) if opened_ms else combined_enabled()
        maximum = self.maximum(opened_ms) if opened_ms else (240 if combined else 120 if enabled else 15)
        return dict(adaptive_hold=enabled, hold_minutes=self.minutes, max_hold_minutes=maximum,
                    combined=combined, trigger=self.trigger, exit_policy=self.exit_policy,
                    entry_horizon_minutes=self.horizon_minutes, profit_lock=self.profit_lock,
                    sell_defer_until_ms=self.defer_until_ms,
                    hold_deadline_ms=self.deadline(opened_ms) if opened_ms else None, hold_note=self.note,
                    recovery_enabled=self.recovery_enabled if opened_ms else enabled and opportunities_enabled(),
                    recovery_active=self.recovery_active)


def read_hold(db, state) -> Hold:
    if state.market:
        from .live_turbo import TRIGGERS

        policy = None
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='multi_combined_entries'").fetchone():
            policy = db.execute("""SELECT trigger,exit_policy,defer_until_ms FROM multi_combined_entries
                                   WHERE signal_ms=?""", (state.last_signal_ms,)).fetchone()
        turbo = bool(policy and policy[0] in TRIGGERS)
        if not turbo and not adaptive_enabled():
            return Hold()
        row = db.execute("""SELECT minutes,pilot_end_ms,note,net FROM multi_hold_events
                            WHERE signal_ms=? ORDER BY minutes DESC LIMIT 1""", (state.last_signal_ms,)).fetchone()
        if row:
            # Never grant recovery retroactively, even when the API is upgraded before the worker.
            eligible = bool(opportunities_enabled() and db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='multi_recovery_entries'"
            ).fetchone() and db.execute(
                "SELECT 1 FROM multi_recovery_entries WHERE signal_ms=?", (state.last_signal_ms,)
            ).fetchone())
            horizon = None
            if policy:
                row = db.execute("""SELECT minutes,pilot_end_ms,note,net FROM multi_long_hold_events
                                    WHERE signal_ms=? ORDER BY minutes DESC LIMIT 1""",
                                 (state.last_signal_ms,)).fetchone() or row
                # Older positions have no prediction record and keep their original SELL rules.
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='multi_entry_predictions'").fetchone():
                    prediction = db.execute("SELECT horizon_minutes FROM multi_entry_predictions WHERE signal_ms=?",
                                            (state.last_signal_ms,)).fetchone()
                    if prediction and (prediction[0] in COMBINED_STAGES or (turbo and prediction[0] == 5)):
                        horizon = prediction[0]
            minutes, end, note, net = row
            # Keep the original schema and recover a short deadline even after restart.
            if turbo:
                return Hold(5, end, "Evaluasi menit ke-3, keluar maksimal menit ke-5.",
                            trigger=policy[0], exit_policy="fast", horizon_minutes=horizon)
            active = (eligible and minutes == 30 and net is not None and Decimal(net) <= 0
                      and not state.exit_reason)
            return Hold(minutes, end, note, eligible, active, *(policy or (None, None, None)), horizon_minutes=horizon)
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


def supports_deferral(history, now: int) -> bool:
    """An SMA cross alone may wait. Never hide a simultaneous momentum exit."""
    if not current_history(history, now):
        return False
    prices = [bar.close for bar in history]
    return (_trend_gap(prices, history[-1].close_time + 1) > 0
            and prices[-1] > prices[-13] and prices[-1] > prices[-2] * Decimal("0.998"))


def rising(history, now: int) -> bool:
    if not current_history(history, now):
        return False
    close = history[-1].close_time
    prices = [bar.close for bar in history]
    signal = analyze(prices, 9, 21)
    return (signal.fast_ma_value > signal.slow_ma_value
            and _trend_gap(prices, close + 1) > 0 and prices[-1] > prices[-13])
