"""Atomic accounting for one live USDT position across all scanner markets.

The BTC ledger remains read-only. The worker must reserve before sending, authorize
exactly once immediately before POST, then reconcile exclusively by that client ID.
"""

import re
import secrets
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from math import isfinite
from pathlib import Path

from . import dahono, home_live, home_model, multi_risk, native_stops, profit_live, settled_risk, turbo_exit
from .horizon_rules import enabled as opportunities_enabled
from .live_exchange import MarketSnapshot, OrderReport, SellCheck, SettledOrder
from .live_store import (
    SCALPING_DUST_FRACTION, SCALPING_DUST_MAX_USDT,
    SCALPING_PILOT_MAX_DAILY_LOSS, SCALPING_PILOT_MAX_ORDER, LiveStore,
    _apply_fill, _daily_buy_orders, _read_state, _with_fill,
)
from .live_worker import FEE_RESERVE, JAKARTA, MISSING_ORDER_GRACE_MS, MISSING_ORDER_RECHECK_MS, TERMINAL, _size
from .multi_hold import (
    COMBINED_SCHEMA, COMBINED_STAGES, FAST_EXIT, HOLD_SCHEMA, LONG_HOLD_SCHEMA, MINUTE, RECOVERY_SCHEMA, REVIEW_GRACE_MS,
    TARGET, Hold, adaptive_enabled, combined_enabled, read_hold,
)


_ZERO = Decimal(0)
_MARK_MS = 15_000
_COOLDOWN_MS = 30 * MINUTE
_FILL = ("executed_qty", "executed_quote", "commission_base", "commission_quote")
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS multi_state (
        id INTEGER PRIMARY KEY CHECK(id=1),
        market TEXT, opened_ms INTEGER, peak_bid TEXT, exit_reason TEXT,
        realized TEXT NOT NULL DEFAULT '0', day TEXT, daily_ref TEXT,
        halted INTEGER NOT NULL DEFAULT 0, last_signal_ms INTEGER, marked_ms INTEGER,
        equity TEXT, loss_limit TEXT, initial_qty TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS multi_lots (
        market TEXT PRIMARY KEY, kind INTEGER NOT NULL CHECK(kind IN (1,3)),
        quantity TEXT NOT NULL, cost TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS multi_orders (
        client_id TEXT PRIMARY KEY, market TEXT NOT NULL, kind INTEGER NOT NULL CHECK(kind IN (1,3)),
        side TEXT NOT NULL CHECK(side IN ('BUY','SELL')), quantity TEXT NOT NULL, price TEXT NOT NULL,
        created_ms INTEGER NOT NULL, revision INTEGER NOT NULL, signal_ms INTEGER UNIQUE, reason TEXT NOT NULL,
        submitted_ms INTEGER, order_id TEXT, status TEXT NOT NULL DEFAULT 'pending'
            CHECK(status IN ('pending','filled','expired','canceled','rejected')),
        executed_qty TEXT NOT NULL DEFAULT '0', executed_quote TEXT NOT NULL DEFAULT '0',
        commission_base TEXT NOT NULL DEFAULT '0', commission_quote TEXT NOT NULL DEFAULT '0',
        filled_day TEXT, realized_usdt TEXT, UNIQUE(market,order_id)
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS multi_pending ON multi_orders(status) WHERE status='pending'",
    native_stops.SCHEMA, multi_risk.SCHEMA,
    "CREATE INDEX IF NOT EXISTS multi_fills ON multi_orders(filled_day,side)",
    """CREATE TABLE IF NOT EXISTS multi_sell_confirmations (
        client_id TEXT PRIMARY KEY REFERENCES multi_orders(client_id),
        confirmed_ms INTEGER NOT NULL CHECK(confirmed_ms > 0)
    )""",
    """CREATE TABLE IF NOT EXISTS multi_sell_recovery (
        client_id TEXT PRIMARY KEY REFERENCES multi_orders(client_id),
        first_missing_ms INTEGER, closed_ms INTEGER, manual INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS multi_buy_recovery (
        client_id TEXT PRIMARY KEY REFERENCES multi_orders(client_id),
        first_missing_ms INTEGER, closed_ms INTEGER, manual INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS multi_entry_predictions (
        signal_ms INTEGER PRIMARY KEY REFERENCES multi_orders(signal_ms),
        horizon_minutes INTEGER NOT NULL, wins INTEGER NOT NULL,
        median_net_usdt REAL NOT NULL, estimated_net_usdt REAL NOT NULL, observed_ms INTEGER NOT NULL
    )""",
    turbo_exit.SCHEMA,
    home_live.SCHEMA, home_live.EVIDENCE_SCHEMA,
    """CREATE TABLE IF NOT EXISTS multi_deferred (
        client_id TEXT PRIMARY KEY REFERENCES multi_orders(client_id),
        quantity TEXT NOT NULL, cost TEXT NOT NULL, realized TEXT NOT NULL,
        active INTEGER NOT NULL DEFAULT 1, reference_bid TEXT
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS multi_one_deferral ON multi_deferred(active) WHERE active=1",
)


@dataclass(frozen=True, slots=True)
class Lot:
    quantity: Decimal
    cost: Decimal
    kind: int


@dataclass(frozen=True, slots=True)
class Order:
    client_id: str
    market: str
    kind: int
    side: str
    quantity: Decimal
    price: Decimal
    created_ms: int
    order_id: str | None
    reason: str
    submitted_ms: int | None = None


@dataclass(frozen=True, slots=True)
class State:
    holdings: dict[str, Lot]
    realized: Decimal
    market: str | None
    opened_ms: int | None
    peak_bid: Decimal | None
    pending: Order | None
    day: str | None
    daily_ref: Decimal | None
    halted: bool
    last_signal_ms: int | None
    daily_buys: int
    exit_reason: str | None
    marked_ms: int | None
    equity: Decimal | None


def _day(now: int) -> str:
    if type(now) is not int or now <= 0:
        raise ValueError("Invalid live timestamp")
    return datetime.fromtimestamp(now / 1000, JAKARTA).date().isoformat()


def _positive(value) -> bool:
    return isinstance(value, Decimal) and value.is_finite() and value > 0


def _hold_sequence(db):
    # Preserve monitor.db's existing cursor across both duration tables.
    # All allocations and inserts happen in the same serialized write.
    return db.execute("""SELECT max(coalesce((SELECT max(rowid) FROM multi_hold_events),0),
                                    coalesce((SELECT max(rowid) FROM multi_long_hold_events),0))+1""").fetchone()[0]


def _validate_deferred(report: OrderReport, *, final: bool):
    if (report.details_confirmed is not True or report.fees_complete is not final
            or report.status not in ("filled", "expired", "canceled")
            or not _positive(report.executed_qty) or not _positive(report.executed_quote)
            or not isinstance(report.order_id, str) or not re.fullmatch("[0-9]{1,30}", report.order_id)
            or any(not isinstance(f, Decimal) or not f.is_finite() or f < 0
                   for f in (report.commission_base, report.commission_quote))):
        raise ValueError("Invalid deferred BUY receipt")


def _order(row: sqlite3.Row) -> Order:
    return Order(row["client_id"], row["market"], row["kind"], row["side"], Decimal(row["quantity"]),
                 Decimal(row["price"]), row["created_ms"], row["order_id"], row["reason"], row["submitted_ms"])


def _find(db, client_id):
    row = db.execute("SELECT * FROM multi_orders WHERE client_id=?", (client_id,)).fetchone()
    if not row:
        raise ValueError("Order has no reservation")
    return row


def _deferred(db):
    return db.execute("""SELECT multi_orders.* FROM multi_orders JOIN multi_deferred USING(client_id)
                       WHERE active=1""").fetchone()


def _recoverable_buy(db, order: Order) -> bool:
    row = _find(db, order.client_id)
    if (row["status"] != "pending" or _order(row) != order or order.side != "BUY"
            or not re.fullmatch(r"706[0-9]{15}", order.client_id)
            or order.order_id is not None or order.submitted_ms is None
            or not 0 < order.created_ms <= order.submitted_ms < order.created_ms + 10_000
            or any(Decimal(row[key]) for key in _FILL) or row["filled_day"] is not None
            or row["realized_usdt"] is not None or row["signal_ms"] is None):
        return False
    return bool(db.execute("""SELECT 1 FROM multi_state WHERE id=1 AND market IS NULL AND last_signal_ms=?
                             AND NOT EXISTS(SELECT 1 FROM multi_deferred WHERE active=1)
                             AND NOT EXISTS(SELECT 1 FROM multi_buy_recovery WHERE client_id=?
                                            AND (manual!=0 OR closed_ms IS NOT NULL))""",
                           (row["signal_ms"], order.client_id)).fetchone())


def _sell_check(db, order: Order) -> SellCheck | None:
    row = _find(db, order.client_id)
    if (row["status"] != "pending" or _order(row) != order or order.side != "SELL"
            or order.order_id is not None or order.submitted_ms is None
            or not 0 <= order.submitted_ms - order.created_ms < 10_000
            or any(Decimal(row[key]) for key in _FILL) or row["filled_day"] or row["realized_usdt"] is not None):
        return None
    if db.execute("""SELECT 1 FROM multi_sell_recovery WHERE client_id=? AND manual=1
                      UNION ALL SELECT 1 FROM multi_sell_confirmations WHERE client_id=?""",
                  (order.client_id, order.client_id)).fetchone():
        return None
    stop = db.execute("SELECT * FROM multi_native_stops WHERE client_id=?", (order.client_id,)).fetchone()
    if (order.reason == native_stops.REASON) != bool(stop) or (stop and (
            stop["mode"] != "submitting" or stop["cancel_ms"] is not None or Decimal(stop["executed"]))):
        return None
    state = _read(db)
    lot = state.holdings.get(order.market)
    if (state.market != order.market or not lot or lot.kind != order.kind
            or order.quantity * (1 + FEE_RESERVE) > lot.quantity):
        return None
    rows = db.execute("""SELECT * FROM multi_orders WHERE market=? AND kind=? AND order_id IS NOT NULL
                         AND status!='pending' AND created_ms BETWEEN ? AND ?""",
                      (order.market, order.kind, state.opened_ms, order.created_ms))
    return SellCheck(lot.quantity, {
        r["order_id"]: SettledOrder(r["client_id"], r["side"], r["status"], Decimal(r["executed_qty"]),
                                    Decimal(r["executed_quote"])) for r in rows
    })


def _dust(db, quantity, price):
    initial = Decimal(db.execute("SELECT initial_qty FROM multi_state WHERE id=1").fetchone()[0])
    pending = _deferred(db)
    # A provisional BUY may release its entire base reserve on confirmation.
    reserve = Decimal(pending["commission_base"]) if pending else _ZERO
    return ((quantity + reserve) <= (initial + reserve) * SCALPING_DUST_FRACTION
            and (quantity + reserve) * price <= SCALPING_DUST_MAX_USDT)


def _read(db, now: int | None = None) -> State:
    state = dict(db.execute("SELECT * FROM multi_state WHERE id=1").fetchone())
    lots = {name: Lot(Decimal(qty), Decimal(cost), kind) for name, kind, qty, cost in
            db.execute("SELECT market,kind,quantity,cost FROM multi_lots") if Decimal(qty) > 0}
    pending = db.execute("SELECT * FROM multi_orders WHERE status='pending'").fetchone()
    stamp = now if now is not None else max(state["marked_ms"] or 0, state["opened_ms"] or 0)
    day = _day(stamp) if stamp else state["day"]
    buys = db.execute("SELECT count(*) FROM multi_orders WHERE side='BUY' AND filled_day=?", (day,)).fetchone()[0]
    if stamp:
        buys += _daily_buy_orders(db, stamp)
    for key in ("equity", "peak_bid", "realized", "daily_ref"):
        if state[key] is not None:
            state[key] = Decimal(state[key])
    return State(lots, state["realized"], state["market"], state["opened_ms"], state["peak_bid"],
                 _order(pending) if pending else None, state["day"], state["daily_ref"], bool(state["halted"]),
                 state["last_signal_ms"], buys, state["exit_reason"], state["marked_ms"], state["equity"])


def _controls(db, now, revision, side):
    live = _read_state(db, multi=True)
    if not live.enabled or live.revision != revision or live.enabled_since_ms >= now:
        raise ValueError("Pengaturan live berubah atau dinonaktifkan.")
    if db.execute("""SELECT EXISTS(SELECT 1 FROM live_orders WHERE status='pending')
                  OR EXISTS(SELECT 1 FROM live_buy_fee_deferrals WHERE finalized=0)""").fetchone()[0]:
        raise ValueError("Menunggu rekonsiliasi order BTC.")
    if side == "BUY":
        if live.buy_paused or (live.daily_halted and live.day == _day(now)):
            raise ValueError("BUY dihentikan.")
        if live.entry_cost > SCALPING_DUST_MAX_USDT:
            raise ValueError("Posisi lama BTC belum selesai.")
    return live


def _has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _cooldowns(db, now: int) -> dict[str, int]:
    if not combined_enabled():
        return {}
    _day(now)
    # A partial SELL can be terminal as "expired" or "canceled". Read the
    # current realized result so a BUY fee correction also corrects this gate.
    # Pre-upgrade receipts have submission time but no confirmation time.
    if _has_table(db, "multi_sell_confirmations"):
        sales = db.execute("""SELECT market, max(created_ms, coalesce(submitted_ms,0),
                            coalesce(confirmed_ms,0)) AS stamp, realized_usdt FROM multi_orders
                            LEFT JOIN multi_sell_confirmations USING(client_id)
                            WHERE side='SELL' AND realized_usdt IS NOT NULL AND stamp>?""", (now - _COOLDOWN_MS,))
    else:
        sales = db.execute("""SELECT market, coalesce(submitted_ms,created_ms) AS stamp, realized_usdt
                            FROM multi_orders WHERE side='SELL' AND realized_usdt IS NOT NULL
                            AND stamp>?""", (now - _COOLDOWN_MS,))
    until = {}
    for market, stamp, net in sales:
        try:
            realized = Decimal(net)
        except InvalidOperation as error:
            raise ValueError("Nilai hasil SELL tidak valid.") from error
        if not realized.is_finite() or type(stamp) is not int or stamp <= 0:
            raise ValueError("Catatan SELL tidak valid.")
        if realized < 0:
            until[market] = max(until.get(market, 0), stamp + _COOLDOWN_MS)
    return until


def _paired_turbo(trigger):
    from . import turbo_pair
    from .live_turbo import TRIGGERS
    return trigger in TRIGGERS and turbo_pair.enabled()


def _check_paired_prediction(prediction, signal_ms, market, cost):
    """Check both exit points against the actual order before reserving any funds."""
    pair = prediction.get("paired")
    if (not isinstance(pair, dict) or pair.get("passed") is not True or pair.get("market") != market
            or type(pair.get("signal")) is not int or pair["signal"] != signal_ms
            or type(pair.get("cutoff")) is not int or not 0 <= signal_ms - pair["cutoff"] <= 12 * MINUTE
            or type(pair.get("n")) is not int or pair["n"] != 15
            or type(prediction.get("neighbors")) is not int or prediction["neighbors"] != pair["n"]
            or any(type(pair.get(k)) is not int or not 3 <= pair[k] <= 15 for k in ("wins3", "wins5"))
            or pair["wins5"] != prediction.get("wins")):
        raise ValueError("Bukti Turbo 3 dan 5 menit belum lengkap atau tidak cocok dengan sinyal.")
    metrics = ("net3", "net5", "median3", "median5", "path_net", "edge", "downside")
    if (any(type(pair.get(k)) not in (float, int) or not isfinite(pair[k]) for k in metrics)
            or min(pair["net3"], pair["net5"], pair["edge"], pair["path_net"]) <= 0
            or pair["net5"] != prediction.get("estimated_net_usdt")
            or pair["median5"] != prediction.get("median_net_usdt")
            or not 0 <= pair["downside"] <= .03):
        raise ValueError("Prediksi laba atau risiko Turbo 3 dan 5 menit tidak memenuhi syarat.")
    low_risk = min(pair["wins3"], pair["wins5"]) >= 8 and pair["downside"] <= .015
    if (type(pair.get("budget")) is not int or pair["budget"] not in (6, 8)
            or (pair["budget"] == 8 and not low_risk) or not 0 < cost <= pair["budget"]):
        raise ValueError("Nominal BUY melebihi batas bukti Turbo.")


def _record_prediction(db, signal_ms, now, pilot_end_ms, prediction, *, burst, trigger, market, cost):
    from .adaptive_model import _NEIGHBORS
    from .combined_strategy import MIN_WINS

    if not isinstance(prediction, dict):
        raise ValueError("Prediksi BUY tidak valid.")
    horizon, wins = prediction.get("horizon_minutes"), prediction.get("wins")
    median, expected = prediction.get("median_net_usdt"), prediction.get("estimated_net_usdt")
    observed = prediction.get("observed_ms")
    if _paired_turbo(trigger):
        _check_paired_prediction(prediction, signal_ms, market, cost)
        home_live.validate(prediction["paired"], prediction, signal_ms, market, now)
        horizons = (5,)
    else:
        horizons = (15, 30, 60, 120) if burst else COMBINED_STAGES
    if (type(horizon) is not int or horizon not in horizons
            or now + horizon * MINUTE > pilot_end_ms
            or type(wins) is not int or not (3 <= wins <= 15 if burst else MIN_WINS <= wins <= _NEIGHBORS)
            or burst and prediction.get("neighbors") != 15
            or type(observed) is not int or observed <= signal_ms or not 0 <= now - observed <= 25_000
            or any(type(n) not in (float, int) or not isfinite(n) for n in (median, expected))
            or expected <= 0 or (not burst and median <= 0)):
        raise ValueError("Prediksi BUY kedaluwarsa atau belum memenuhi syarat.")
    db.execute("""INSERT INTO multi_entry_predictions
                (signal_ms,horizon_minutes,wins,median_net_usdt,estimated_net_usdt,observed_ms)
                VALUES(?,?,?,?,?,?)""", (signal_ms, horizon, wins, median, expected, observed))


def _check_buy(db, state, live, now, signal_ms, market, *, trigger=None):
    from . import live_turbo
    turbo = trigger in live_turbo.TRIGGERS
    width = MINUTE if turbo else 300_000
    if (state.market or state.halted or _deferred(db) or state.day != _day(now) or state.equity is None
            or not state.marked_ms or not 0 <= now - state.marked_ms <= _MARK_MS):
        raise ValueError("Posisi masih terbuka atau acuan risiko belum valid.")
    if (type(signal_ms) is not int or signal_ms != now // width * width - 1
            or not 0 < now - signal_ms <= 60_000
            or signal_ms <= max(live.enabled_since_ms, live.buy_resumed_since_ms)):
        raise ValueError("Menunggu sinyal baru dari candle 5 menit yang sudah ditutup.")
    if live.max_daily_buy_orders is not None and state.daily_buys >= live.max_daily_buy_orders:
        raise ValueError("Batas BUY harian tercapai.")
    if market in _cooldowns(db, now):
        raise ValueError(f"BUY {market} dijeda selama 30 menit setelah SELL rugi.")
    dahono.check(db, signal_ms, market, live.revision, trigger, now)
    if turbo:
        allowed = live_turbo.entry_type(db, market, signal_ms, now)
        if (not live_turbo.enabled() or not combined_enabled() or not native_stops.enabled()
                or settled_risk.mode() != "tiered" or not allowed
                or (trigger == live_turbo.REENTRY) != (allowed == live_turbo.REENTRY)):
            raise ValueError("Syarat BUY Turbo atau Re-entry berubah.")
    return Decimal(db.execute("SELECT loss_limit FROM multi_state WHERE id=1").fetchone()[0])


class Ledger:
    def __init__(self, path: Path):
        self.store = LiveStore(path)

    def initialize(self) -> None:
        from . import buy_selection
        with self.store._write() as db:
            _read_state(db)
            for statement in _SCHEMA:
                db.execute(statement)
            db.execute(HOLD_SCHEMA)
            db.execute(RECOVERY_SCHEMA)
            db.execute(COMBINED_SCHEMA)
            db.execute(LONG_HOLD_SCHEMA)
            if dahono.enabled():
                dahono.initialize(db)
            if profit_live.enabled():
                db.execute(profit_live.SCHEMA)
            if buy_selection.enabled():
                db.execute(buy_selection.SCHEMA)
            db.execute("INSERT OR IGNORE INTO multi_state(id) VALUES(1)")

    def snapshot(self, now: int | None = None) -> State:
        with closing(self.store._connect(read_only=True)) as db:
            db.execute("BEGIN")
            return _read(db, now)

    def cooldowns(self, now: int) -> dict[str, int]:
        """Exclusive expiry of each market's loss cooldown, independent of the WIB day."""
        with closing(self.store._connect(read_only=True)) as db:
            db.execute("BEGIN")
            return _cooldowns(db, now)

    def turbo_entry(self, market, signal, now):
        from .live_turbo import entry_type
        with closing(self.store._connect(read_only=True)) as db:
            db.execute("BEGIN")
            return entry_type(db, market, signal, now)

    def deferred(self) -> Order | None:
        with closing(self.store._connect(read_only=True)) as db:
            row = _deferred(db)
            return _order(row) if row else None

    def hold(self, state: State) -> Hold:
        with closing(self.store._connect(read_only=True)) as db:
            db.execute("BEGIN")
            return read_hold(db, state)

    def adaptive_review(self, state: State, plan: Hold, now: int, revision: int,
                        bid: Decimal, net: Decimal, basis: Decimal, expires_ms: int) -> bool:
        """Persist an executable profit peak or one bounded pre-deadline SMA deferral."""
        if (plan.exit_policy != "adaptive" or plan.defer_until_ms is not None
                or not _positive(bid) or not _positive(basis) or not net.is_finite()):
            return False
        with self.store._write() as db:
            current = _read(db, now)
            controls = _read_state(db, multi=True)
            if (not current.market or current != state or not controls.enabled or controls.revision != revision
                    or (current.pending and not native_stops.parked(db, current))
                    or current.exit_reason or current.halted or _deferred(db)
                    or current.equity is None or current.day != _day(now) or not current.marked_ms
                    or not 0 <= now - current.marked_ms <= _MARK_MS or now >= expires_ms
                    or basis > current.holdings[current.market].cost or read_hold(db, current) != plan):
                return False
            if net >= TARGET and bid > (current.peak_bid or _ZERO):
                db.execute("UPDATE multi_state SET peak_bid=? WHERE id=1", (str(bid),))
                return True
            until = min(plan.deadline(current.opened_ms), now + 15 * MINUTE)
            if now < until and net < 0 and plan.can_recover(net, basis):
                return db.execute("""UPDATE multi_combined_entries SET defer_until_ms=?
                                    WHERE signal_ms=? AND defer_until_ms IS NULL""",
                                  (until, current.last_signal_ms)).rowcount == 1
        return False

    def extend_hold(self, state: State, plan: Hold, now: int, revision: int,
                    bid: Decimal, net: Decimal, expires_ms: int, *, basis: Decimal = _ZERO) -> Hold | None:
        """Commit one eligible review, never catch up on a missed deadline."""
        with self.store._write() as db:
            current = _read(db, now)
            controls = _read_state(db, multi=True)
            if (not current.market or current != state or not controls.enabled or controls.revision != revision
                    or (current.pending and not native_stops.parked(db, current))
                    or current.exit_reason or current.halted or _deferred(db)
                    or current.equity is None or current.day != _day(now)
                    or not _positive(bid) or not current.marked_ms
                    or not 0 <= now - current.marked_ms <= _MARK_MS or now >= expires_ms
                    or read_hold(db, current) != plan):
                return None
            minutes = plan.next_minutes(current.opened_ms)
            if not minutes or not 0 <= now - plan.deadline(current.opened_ms) <= REVIEW_GRACE_MS:
                return None
            recovery = not _positive(net)
            if recovery:
                if (not _positive(basis) or basis > current.holdings[current.market].cost
                        or not plan.can_recover(net, basis)):
                    return None
                note = (f"Adaptive Recovery · Tren naik, estimasi bersih {net:+.5f} USDT. "
                        "Tunggu hingga menit 30 selama rugi bersih belum melebihi 0,5% "
                        "dan syarat SELL belum terpenuhi.")
            else:
                note = (f"Evaluasi menit {plan.minutes}. Tren naik, estimasi hasil bersih {net:+.5f} USDT. "
                        f"Lanjut hingga menit {minutes} selama syarat SELL belum terpenuhi.")
            table = "multi_long_hold_events" if minutes > 120 else "multi_hold_events"
            db.execute(f"""INSERT INTO {table}(rowid,signal_ms,minutes,pilot_end_ms,decided_ms,bid,net,note)
                           VALUES(?,?,?,?,?,?,?,?)""",
                       (_hold_sequence(db), current.last_signal_ms, minutes, plan.pilot_end_ms, now,
                        str(bid), str(net), note))
            return replace(plan, minutes=minutes, note=note, recovery_active=recovery)

    def mark(self, now: int, bids: dict[str, Decimal], loss_limit: Decimal) -> State:
        return self._mark(now, bids, loss_limit, partial=False)

    def mark_partial(self, now: int, bids: dict[str, Decimal], loss_limit: Decimal) -> State:
        """Keep protective exits running if dust quotes disappear. Never authorize entry on this mark."""
        return self._mark(now, bids, loss_limit, partial=True)

    def _mark(self, now, bids, loss_limit, *, partial):
        day = _day(now)
        with self.store._write() as db:
            state, live = _read(db, now), _read_state(db)
            if ((state.pending and not native_stops.parked(db, state))
                    or now < (state.marked_ms or 0) or (state.day and day < state.day)
                    or partial and not state.market
                    or any(not _positive(bids.get(n)) for n in state.holdings
                           if not partial or n == state.market or n in bids)):
                raise ValueError("Menunggu harga semua aset dan konfirmasi order.")
            if not _positive(loss_limit):
                raise ValueError("Invalid daily loss limit")
            limit = min(SCALPING_PILOT_MAX_DAILY_LOSS, loss_limit, live.daily_loss_limit(loss_limit))
            pnl, peak = state.realized, state.peak_bid
            for name, lot in state.holdings.items():
                net = lot.quantity * bids.get(name, _ZERO) * (1 - FEE_RESERVE) - lot.cost
                pnl += net
                if name == state.market and net > 0:
                    peak = max(peak or _ZERO, bids[name])
            ref, halted = state.daily_ref, state.halted
            if state.day != day and not partial:
                ref, halted = pnl, False
                pending = _deferred(db)
                if pending:
                    db.execute("UPDATE multi_deferred SET reference_bid=? WHERE active=1",
                               (str(bids.get(pending["market"], _ZERO)),))
                # Carry same-day legacy losses conservatively. Unmanaged BTC dust is not spendable.
                if live.day == day and live.day_start_equity is not None:
                    ref += max(_ZERO, live.day_start_equity - live.realized_pnl + live.entry_cost)
            halted = halted or (ref is not None and pnl <= ref - limit) or (live.day == day and live.daily_halted)
            db.execute("""UPDATE multi_state SET marked_ms=?,equity=?,day=?,daily_ref=?,halted=?,
                       peak_bid=?,loss_limit=? WHERE id=1""",
                       (now, None if partial else str(pnl), state.day if partial else day,
                        str(ref) if ref is not None else None, halted, str(peak) if peak else None, str(limit)))
            return _read(db, now)

    def reserve(
        self, now: int, market: str, kind: int, side: str, quantity: Decimal, price: Decimal,
        reason: str, revision: int, *, signal_ms: int | None = None, bid: Decimal | None = None,
        pilot_end_ms: int | None = None, trigger: str | None = None,
        prediction: dict | None = None, stop_price: Decimal | None = None,
    ) -> Order:
        if (not isinstance(market, str) or not market.endswith("/USDT") or not market[:-5].isalnum()
                or market != market.upper() or market == "USDT/USDT" or len(market) > 51
                or type(kind) is not int or kind not in (1, 3) or side not in ("BUY", "SELL")
                or not _positive(quantity) or not _positive(price) or not reason):
            raise ValueError("Invalid order reservation")
        if (reason == native_stops.REASON) != (stop_price is not None) or (
                stop_price is not None and (side != "SELL" or not _positive(stop_price)
                                            or stop_price <= price or not native_stops.enabled())):
            raise ValueError("Invalid stop-limit reservation")
        with self.store._write() as db:
            live = _controls(db, now, revision, side)
            state = _read(db, now)
            lot = state.holdings.get(market)
            if state.pending or (lot and lot.kind != kind):
                raise ValueError("Menunggu konfirmasi order atau kecocokan pasar.")
            if side == "BUY":
                limit = _check_buy(db, state, live, now, signal_ms, market, trigger=trigger)
                if signal_ms <= (state.last_signal_ms or 0) or not _positive(bid) or bid > price:
                    raise ValueError("Sinyal sudah dipakai atau harga tidak valid.")
                cost = quantity * price * (1 + FEE_RESERVE)
                multi_risk.check_cap(db, signal_ms, market, revision, now, cost)
                proceeds = quantity * bid * (1 - FEE_RESERVE)
                if (cost > min(live.order_limit, SCALPING_PILOT_MAX_ORDER)
                        or state.equity + proceeds - cost <= state.daily_ref - limit
                        or proceeds <= cost * Decimal("0.97")):
                    raise ValueError("Batas order, risiko harian atau stop-loss terlampaui.")
                db.execute("UPDATE multi_state SET last_signal_ms=? WHERE id=1", (signal_ms,))
            else:
                if (signal_ms is not None or state.market != market or not lot
                        or quantity * (1 + FEE_RESERVE) > lot.quantity):
                    raise ValueError("SELL melebihi aset posisi yang dikelola.")
                if stop_price is not None:
                    if state.exit_reason or state.halted:
                        raise ValueError("Prioritaskan instruksi SELL yang sudah aktif.")
                elif reason == FAST_EXIT:
                    if (state.exit_reason or state.halted or _deferred(db)
                            or not read_hold(db, state).profit_lock):
                        raise ValueError("Target laba tidak berlaku untuk posisi ini.")
                else:
                    db.execute("UPDATE multi_state SET exit_reason=coalesce(exit_reason,?) WHERE id=1", (reason,))
            # The BTC worker uses prefix 705. The venue accepts 18 numeric digits but does not deduplicate them.
            client_id = f"706{secrets.randbelow(10**15):015d}"
            db.execute("""INSERT INTO multi_orders(client_id,market,kind,side,quantity,price,created_ms,
                       revision,signal_ms,reason) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                       (client_id, market, kind, side, str(quantity), str(price), now, revision, signal_ms, reason))
            if stop_price is not None:
                db.execute("""INSERT INTO multi_native_stops(client_id,stop_price,mode,updated_ms)
                           VALUES(?,?,'submitting',?)""", (client_id, str(stop_price), now))
            from . import live_aggressive, live_turbo
            turbo = trigger in live_turbo.TRIGGERS
            burst = trigger == live_aggressive.TRIGGER or turbo
            if burst and (side != "BUY" or not live_aggressive.enabled() or not adaptive_enabled()
                          or not opportunities_enabled() or not combined_enabled() or not native_stops.enabled()
                          or settled_risk.mode() != "tiered" or prediction is None):
                raise ValueError("Adaptive Aggressive memerlukan seluruh proteksi live.")
            if side == "BUY" and adaptive_enabled():
                if type(pilot_end_ms) is not int or now + 15 * MINUTE > pilot_end_ms:
                    raise ValueError("Sisa periode pilot tidak cukup untuk posisi baru.")
                db.execute("""INSERT INTO multi_hold_events(rowid,signal_ms,minutes,pilot_end_ms,decided_ms,note)
                              VALUES(?,?,15,?,?,?)""",
                           (_hold_sequence(db), signal_ms, pilot_end_ms, now, "Evaluasi awal pada menit ke-15."))
                if opportunities_enabled() and not turbo:
                    db.execute("INSERT INTO multi_recovery_entries(signal_ms) VALUES(?)", (signal_ms,))
                if combined_enabled():
                    from .combined_strategy import BREAKOUT, FAST_TRIGGERS, TRIGGERS, radar_enabled
                    if (not burst and trigger not in TRIGGERS) or (trigger == BREAKOUT and not radar_enabled()):
                        raise ValueError("Sumber sinyal gabungan tidak valid.")
                    policy = "fast" if turbo or trigger in FAST_TRIGGERS else "adaptive"
                    db.execute("INSERT INTO multi_combined_entries(signal_ms,trigger,exit_policy) VALUES(?,?,?)",
                               (signal_ms, trigger, policy))
            if prediction is not None:
                if side != "BUY" or not combined_enabled():
                    raise ValueError("Prediksi hanya berlaku untuk BUY gabungan.")
                _record_prediction(db, signal_ms, now, pilot_end_ms, prediction, burst=burst,
                                   trigger=trigger, market=market, cost=cost)
                if _paired_turbo(trigger):
                    home_live.register(db, signal_ms, prediction, now)
                    if turbo_exit.enabled():
                        db.execute("INSERT INTO multi_turbo_exits(signal_ms) VALUES(?)", (signal_ms,))
            return _order(_find(db, client_id))

    def authorize(self, client_id: str, now: int) -> str:
        """The only transition to sent. A crash after this commit must never cause another POST."""
        from . import live_turbo

        with self.store._write() as db:
            row = _find(db, client_id)
            if row["status"] != "pending" or row["order_id"] is not None or row["submitted_ms"] is not None:
                return "in_flight"
            if not 0 <= now - row["created_ms"] < 10_000:
                return "blocked"
            try:
                live = _controls(db, now, row["revision"], row["side"])
                if row["side"] == "BUY":
                    origin = db.execute("SELECT trigger FROM multi_combined_entries WHERE signal_ms=?",
                                        (row["signal_ms"],)).fetchone()
                    _check_buy(db, _read(db, now), live, now, row["signal_ms"], row["market"],
                               trigger=origin[0] if origin else None)
                    if origin and origin[0] in live_turbo.TRIGGERS:
                        # Never send a pre-upgrade reservation or a stale paired BUY.
                        prediction = db.execute("""SELECT horizon_minutes,observed_ms,latest_ms FROM multi_entry_predictions
                                                LEFT JOIN multi_turbo_evidence USING(signal_ms)
                                                WHERE signal_ms=?""", (row["signal_ms"],)).fetchone()
                        if not prediction or (prediction[0] == 5) != _paired_turbo(origin[0]):
                            return "blocked"
                        if prediction[0] == 5 and (not 0 <= now - prediction[1] <= 25_000
                                                  or not home_model.fresh(prediction[2], row["signal_ms"], now)):
                            return "blocked"
                    if db.execute("SELECT 1 FROM multi_home_entries WHERE signal_ms=? AND extra=1",
                                  (row["signal_ms"],)).fetchone() and not home_live.configured():
                        return "blocked"
                    multi_risk.check_cap(db, row["signal_ms"], row["market"], row["revision"], now,
                                         Decimal(row["price"]) * Decimal(row["quantity"]) * (1 + FEE_RESERVE))
            except ValueError:
                return "blocked"
            db.execute("UPDATE multi_orders SET submitted_ms=? WHERE client_id=?", (now, client_id))
            return "allowed"

    def remember(self, client_id: str, order_id: str) -> None:
        if not re.fullmatch("[0-9]{1,30}", order_id):
            raise ValueError("Invalid order ID")
        with self.store._write() as db:
            row = _find(db, client_id)
            if row["order_id"] == order_id:
                return
            if row["order_id"] is not None or row["status"] != "pending":
                raise ValueError("Conflicting order ID")
            db.execute("UPDATE multi_orders SET order_id=? WHERE client_id=?", (order_id, client_id))

    def block_sell_recovery(self, client_id: str) -> None:
        """A known POST attempt or an exchange match requires an actual receipt."""
        with self.store._write() as db:
            db.execute("""INSERT INTO multi_sell_recovery(client_id,manual)
                          SELECT client_id,1 FROM multi_orders WHERE client_id=? AND status='pending'
                          AND side='SELL' AND order_id IS NULL AND submitted_ms IS NOT NULL
                          ON CONFLICT(client_id) DO UPDATE SET manual=1, first_missing_ms=NULL""", (client_id,))

    def sell_check(self, order: Order) -> SellCheck | None:
        with closing(self.store._connect(read_only=True)) as db:
            db.execute("BEGIN")
            return _sell_check(db, order)

    def clear_sell_check(self, client_id: str) -> None:
        with self.store._write() as db:
            db.execute("""UPDATE multi_sell_recovery SET first_missing_ms=NULL
                          WHERE client_id=? AND closed_ms IS NULL""", (client_id,))

    def confirm_missing_sell(self, order: Order, check: SellCheck, started: int, now: int) -> bool:
        """Close only the local reservation. Never synthesize a fill or touch the exit latch."""
        with self.store._write() as db:
            if (check is None or _sell_check(db, order) != check or started > now
                    or started - order.submitted_ms < MISSING_ORDER_GRACE_MS):
                return False
            row = db.execute("SELECT first_missing_ms FROM multi_sell_recovery WHERE client_id=?",
                             (order.client_id,)).fetchone()
            if not row or row[0] is None:
                db.execute("""INSERT INTO multi_sell_recovery(client_id,first_missing_ms) VALUES(?,?)
                              ON CONFLICT(client_id) DO UPDATE SET first_missing_ms=excluded.first_missing_ms""",
                           (order.client_id, now))
                return False
            if started - row[0] < MISSING_ORDER_RECHECK_MS:
                return False
            db.execute("UPDATE multi_sell_recovery SET closed_ms=? WHERE client_id=?", (now, order.client_id))
            db.execute("UPDATE multi_orders SET status='canceled' WHERE client_id=?", (order.client_id,))
            db.execute("UPDATE multi_native_stops SET mode='ended',updated_ms=? WHERE client_id=?",
                       (now, order.client_id))
            return True

    def block_buy_recovery(self, client_id: str) -> None:
        """A known POST attempt or exchange activity requires a receipt even if history later goes empty."""
        with self.store._write() as db:
            db.execute("""INSERT INTO multi_buy_recovery(client_id,manual)
                          SELECT client_id,1 FROM multi_orders WHERE client_id=? AND status='pending'
                          AND side='BUY' AND order_id IS NULL AND submitted_ms IS NOT NULL
                          ON CONFLICT(client_id) DO UPDATE SET manual=1, first_missing_ms=NULL""", (client_id,))

    def clear_buy_check(self, client_id: str) -> None:
        with self.store._write() as db:
            db.execute("""UPDATE multi_buy_recovery SET first_missing_ms=NULL
                          WHERE client_id=? AND closed_ms IS NULL""", (client_id,))

    def can_recover_buy(self, order: Order) -> bool:
        with closing(self.store._connect(read_only=True)) as db:
            db.execute("BEGIN")
            return _recoverable_buy(db, order)

    def confirm_missing_buy(self, order: Order, started: int, now: int) -> bool:
        """Recheck the exact reservation under the write lock after the signed reads."""
        with self.store._write() as db:
            if (not _recoverable_buy(db, order) or started > now
                    or started - order.submitted_ms < MISSING_ORDER_GRACE_MS):
                return False
            row = db.execute("SELECT first_missing_ms FROM multi_buy_recovery WHERE client_id=?",
                             (order.client_id,)).fetchone()
            if not row or row[0] is None:
                db.execute("""INSERT INTO multi_buy_recovery(client_id,first_missing_ms) VALUES(?,?)
                              ON CONFLICT(client_id) DO UPDATE SET first_missing_ms=excluded.first_missing_ms""",
                           (order.client_id, now))
                return False
            if not order.submitted_ms + MISSING_ORDER_GRACE_MS <= row[0] <= started - MISSING_ORDER_RECHECK_MS:
                return False
            if db.execute("""UPDATE multi_orders SET status='canceled' WHERE client_id=? AND side='BUY'
                             AND status='pending' AND order_id IS NULL AND submitted_ms=?""",
                          (order.client_id, order.submitted_ms)).rowcount != 1:
                return False
            db.execute("UPDATE multi_buy_recovery SET closed_ms=? WHERE client_id=?", (now, order.client_id))
            return True

    def cancel_unsent(self, client_id: str, now: int) -> bool:
        with self.store._write() as db:
            return db.execute("""UPDATE multi_orders SET status='rejected', reason='Reservasi kedaluwarsa sebelum kirim'
                              WHERE client_id=? AND submitted_ms IS NULL AND order_id IS NULL
                              AND status='pending' AND created_ms<=?""", (client_id, now - 10_000)).rowcount == 1

    def reject_unsent_buy(self, client_id: str, reason: str, authorized_ms: int | None) -> bool:
        """Only the sender that won authorization can clear its timestamp before POST."""
        with self.store._write() as db:
            return db.execute("""UPDATE multi_orders SET status='rejected', submitted_ms=NULL, reason=?
                              WHERE client_id=? AND side='BUY' AND status='pending'
                              AND order_id IS NULL AND submitted_ms IS ?""",
                              (reason, client_id, authorized_ms)).rowcount == 1

    def rejected(self, client_id: str, reason: str) -> None:
        """Only for a certain rejection or a failure strictly before sending."""
        with self.store._write() as db:
            row = _find(db, client_id)
            if row["order_id"] is not None or row["status"] not in ("pending", "rejected"):
                raise ValueError("Order already acknowledged")
            db.execute("UPDATE multi_orders SET status='rejected', reason=? WHERE client_id=?", (reason, client_id))

    def latch_exit(self, market: str, reason: str) -> None:
        with self.store._write() as db:
            if not reason or _read(db).market != market:
                raise ValueError("Unknown active position")
            db.execute("UPDATE multi_state SET exit_reason=coalesce(exit_reason,?) WHERE id=1", (reason,))
            if reason == home_live.SHORT:
                db.execute("""UPDATE multi_home_entries SET shortened_ms=coalesce(shortened_ms,
                        (SELECT marked_ms FROM multi_state WHERE id=1))
                        WHERE signal_ms=(SELECT last_signal_ms FROM multi_state WHERE id=1 AND exit_reason=?)""",
                           (reason,))

    def close_dust(self, market: str, book: MarketSnapshot) -> None:
        with self.store._write() as db:
            state = _read(db)
            lot = state.holdings.get(market)
            if state.market != market or state.pending or not lot or not _positive(book.bid):
                raise ValueError("Unknown or unsettled position")
            previous = db.execute("""SELECT executed_qty FROM multi_orders WHERE market=? AND side='SELL'
                                   AND created_ms>=?""", (market, state.opened_ms))
            if (not _dust(db, lot.quantity, book.bid)
                    or not any(Decimal(row[0]) > 0 for row in previous)
                    or _size(lot.quantity / (1 + FEE_RESERVE), book.bid, book)
                    or (lot.quantity >= book.quantity_min and lot.quantity * book.bid >= book.min_notional)):
                raise ValueError("Unconfirmed or tradable residual")
            _close(db)

    def settle(self, client_id: str, report: OrderReport, now: int) -> None:
        """Apply a terminal receipt exactly once. Caller has verified symbol, side and quantity."""
        self._settle(client_id, report, now, defer=False)

    def defer_buy(self, client_id: str, report: OrderReport, now: int) -> None:
        """Protect a verified fill before commissions arrive. Never expose the reserve to SELL."""
        _validate_deferred(report, final=False)
        base = report.executed_qty * FEE_RESERVE
        if report.commission_base > base or report.commission_quote > report.executed_quote * FEE_RESERVE:
            raise ValueError("Known fees exceed the reserve")
        # Reserve the BUY fee once. An additional estimated quote fee here would
        # nearly consume the stop-loss allowance after reserving the SELL fee.
        provisional = replace(report, commission_base=base, fees_complete=True)
        self._settle(client_id, provisional, now, defer=True)

    def _settle(self, client_id, report, now, *, defer):
        values = tuple(getattr(report, field) for field in _FILL)
        qty, quote, base_fee, quote_fee = values
        if (report.status not in TERMINAL or report.fees_complete is not True
                or not isinstance(report.order_id, str) or not re.fullmatch("[0-9]{1,30}", report.order_id)
                or any(not isinstance(v, Decimal) or not v.is_finite() or v < 0 for v in values)
                or (not qty and (any(values[1:]) or report.status == "filled"))
                or (qty and (not quote or report.status == "rejected" or report.details_confirmed is not True))):
            raise ValueError("Order receipt incomplete")
        with self.store._write() as db:
            row = _find(db, client_id)
            order = _order(row)
            if defer and order.side != "BUY":
                raise ValueError("Only BUY fees may be deferred")
            if order.order_id is not None and order.order_id != report.order_id:
                raise ValueError("Order ID changed")
            if row["status"] != "pending":
                if (row["status"] != report.status or order.order_id != report.order_id
                        or tuple(Decimal(row[k]) for k in _FILL) != values):
                    raise ValueError("Conflicting settlement")
                return
            buy = order.side == "BUY"
            if (now < order.created_ms or qty > order.quantity or report.status == "filled" and qty != order.quantity
                    or (quote > qty * order.price if buy else quote < qty * order.price)):
                raise ValueError("Fill conflicts with order")
            filled_day = realized = None
            if qty:
                state = _read(db, now)
                lot = state.holdings.get(order.market, Lot(_ZERO, _ZERO, order.kind))
                if (state.market != (None if buy else order.market) or lot.kind != order.kind):
                    raise ValueError("Order market conflicts with the active position")
                filled_ms = report.last_fill_ms or order.submitted_ms or order.created_ms
                filled_day = _day(filled_ms)
                if defer:
                    db.execute("""INSERT INTO multi_deferred(client_id,quantity,cost,realized)
                               VALUES(?,?,?,?)""", (client_id, str(lot.quantity), str(lot.cost), str(state.realized)))
                prior = replace(_read_state(db), quantity=lot.quantity, entry_cost=lot.cost, realized_pnl=state.realized)
                remaining, cost, pnl = _apply_fill(prior, order.side, qty, quote, base_fee, quote_fee)
                db.execute("""INSERT INTO multi_lots VALUES(?,?,?,?) ON CONFLICT(market) DO UPDATE SET
                            quantity=excluded.quantity,cost=excluded.cost,kind=excluded.kind""",
                           (order.market, order.kind, str(remaining), str(cost)))
                db.execute("UPDATE multi_state SET realized=?, equity=NULL WHERE id=1", (str(pnl),))
                if buy:
                    db.execute("""UPDATE multi_state SET market=?, opened_ms=?, initial_qty=?,
                               peak_bid=NULL,exit_reason=NULL WHERE id=1""",
                               (order.market, min(order.created_ms, filled_ms), str(remaining)))
                else:
                    realized = str(pnl - state.realized)
                    db.execute("INSERT INTO multi_sell_confirmations(client_id,confirmed_ms) VALUES(?,?)",
                               (client_id, max(now, filled_ms)))
                    if not remaining or (qty == order.quantity and _dust(db, remaining, order.price)):
                        _close(db)
                    elif order.reason in (FAST_EXIT, native_stops.REASON):
                        # A zero-fill target expires with its quote. A partial
                        # fill still needs the usual protective residual exit.
                        db.execute("""UPDATE multi_state SET exit_reason=coalesce(exit_reason,?) WHERE id=1""",
                                   ("Selesaikan sisa posisi setelah Fast Profit terisi sebagian." if order.reason == FAST_EXIT
                                    else "Selesaikan sisa stop-limit yang terisi sebagian.",))
            if order.reason == native_stops.REASON:
                db.execute("UPDATE multi_native_stops SET mode=?,executed=?,updated_ms=? WHERE client_id=?",
                           ("filled" if qty == order.quantity else "ended", str(qty), now, client_id))
            db.execute("""UPDATE multi_orders SET order_id=?,status=?,executed_qty=?,executed_quote=?,
                        commission_base=?,commission_quote=?,filled_day=?,realized_usdt=? WHERE client_id=?""",
                       (report.order_id, report.status, *map(str, values), filled_day, realized, client_id))

    def finalize_buy(self, client_id: str, report: OrderReport) -> None:
        """Replay the single position with actual fees, including every intervening protective SELL."""
        _validate_deferred(report, final=True)
        with self.store._write() as db:
            row = _find(db, client_id)
            prior = db.execute("SELECT * FROM multi_deferred WHERE client_id=?", (client_id,)).fetchone()
            if (not prior or row["side"] != "BUY" or row["order_id"] != report.order_id
                    or row["status"] != report.status or Decimal(row["executed_qty"]) != report.executed_qty
                    or Decimal(row["executed_quote"]) != report.executed_quote):
                raise ValueError("Receipt does not match deferred BUY")
            if not prior["active"]:
                if (Decimal(row["commission_base"]) != report.commission_base
                        or Decimal(row["commission_quote"]) != report.commission_quote):
                    raise ValueError("Final fees changed")
                return
            state = _read(db)
            if ((state.pending and not native_stops.parked(db, state))
                    or state.market not in (None, row["market"])):
                raise ValueError("Protective SELL must be reconciled first")
            account = replace(_read_state(db), quantity=Decimal(prior["quantity"]), entry_cost=Decimal(prior["cost"]),
                              realized_pnl=Decimal(prior["realized"]))
            account = _with_fill(account, "BUY", report.executed_qty, report.executed_quote,
                                 report.commission_base, report.commission_quote)
            initial = account.quantity
            # No later BUY is permitted until this transaction commits.
            sales = db.execute("""SELECT * FROM multi_orders WHERE rowid >
                               (SELECT rowid FROM multi_orders WHERE client_id=?) ORDER BY rowid""", (client_id,)).fetchall()
            for sale in sales:
                if sale["side"] != "SELL" or sale["market"] != row["market"] or sale["kind"] != row["kind"]:
                    raise ValueError("Unexpected order following deferred BUY")
                if not Decimal(sale["executed_qty"]):
                    continue
                before = account.realized_pnl
                account = _with_fill(account, "SELL", *(Decimal(sale[k]) for k in _FILL))
                db.execute("UPDATE multi_orders SET realized_usdt=? WHERE client_id=?",
                           (str(account.realized_pnl - before), sale["client_id"]))
            if state.pending and state.pending.quantity * (1 + FEE_RESERVE) > account.quantity:
                raise ValueError("Stop quantity exceeds confirmed position")
            ref = state.daily_ref
            if prior["reference_bid"] is not None:
                # Fees known after midnight change the opening mark as well as today's equity.
                ref += (Decimal(row["commission_base"]) - report.commission_base) * (
                    Decimal(prior["reference_bid"]) * (1 - FEE_RESERVE)
                ) + Decimal(row["commission_quote"]) - report.commission_quote
            db.execute("UPDATE multi_orders SET commission_base=?,commission_quote=? WHERE client_id=?",
                       (str(report.commission_base), str(report.commission_quote), client_id))
            db.execute("UPDATE multi_lots SET quantity=?,cost=? WHERE market=?",
                       (str(account.quantity), str(account.entry_cost), row["market"]))
            db.execute("""UPDATE multi_state SET realized=?,equity=NULL,daily_ref=?,initial_qty=? WHERE id=1""",
                       (str(account.realized_pnl), str(ref), str(initial) if state.market else None))
            if state.market and not account.quantity:
                _close(db)
            db.execute("UPDATE multi_deferred SET active=0 WHERE client_id=?", (client_id,))

    def report(self, now: int) -> dict:
        with closing(self.store._connect(read_only=True)) as db:
            db.execute("BEGIN")
            state = _read(db, now)
            fee_pending = _deferred(db) is not None
            pending = bool(state.pending and not native_stops.parked(db, state))
            cooldowns = _cooldowns(db, now)
            hold_status = read_hold(db, state).public(state.opened_ms)
            rows = db.execute("""SELECT signal_ms,market,side,price,quantity,executed_quote,executed_qty,
                               commission_base,commission_quote,order_id,created_ms,reason,status,realized_usdt,
                               EXISTS(SELECT 1 FROM multi_deferred d WHERE d.active=1 AND
                                      d.client_id=multi_orders.client_id) AS fee_accounting_pending
                               FROM multi_orders ORDER BY rowid DESC LIMIT 40""").fetchall()
            predictions = {}
            if _has_table(db, "multi_entry_predictions"):
                for row in db.execute("""SELECT * FROM multi_entry_predictions WHERE signal_ms IN
                                       (SELECT signal_ms FROM multi_orders ORDER BY rowid DESC LIMIT 40)"""):
                    item = dict(row)
                    from . import live_aggressive, live_turbo
                    origin = _has_table(db, "multi_combined_entries") and db.execute(
                        "SELECT trigger FROM multi_combined_entries WHERE signal_ms=?", (item["signal_ms"],)
                    ).fetchone()
                    if origin and origin[0] in (live_aggressive.TRIGGER, *live_turbo.TRIGGERS):
                        item["neighbors"] = 15
                        item["turbo"] = origin[0] in live_turbo.TRIGGERS
                    predictions[item.pop("signal_ms")] = item
            orders = [dict(row) for row in rows]
            for item in orders:
                item["prediction"] = predictions.get(item.pop("signal_ms"))
        today = state.day == _day(now)
        pnl = None
        if (today and not pending and not fee_pending and state.equity is not None and state.marked_ms
                and 0 <= now - state.marked_ms <= 45_000):
            pnl = str(state.equity - state.daily_ref)
        return {
            "mode": "multi", "market": state.market, "fee_pending": fee_pending,
            **hold_status,
            "quantity": str(state.holdings[state.market].quantity) if state.market else "0",
            "opened_ms": state.opened_ms, "realized_usdt": str(state.realized), "daily_buys": state.daily_buys,
            "daily_pnl_usdt": pnl, "halted": today and state.halted, "pending": pending,
            "marked_ms": state.marked_ms, "last_signal_ms": state.last_signal_ms, "exit_reason": state.exit_reason,
            "orders": orders, "cooldowns": cooldowns,
            "holdings": [dict(market=name, kind=lot.kind, quantity=str(lot.quantity), cost_usdt=str(lot.cost))
                         for name, lot in state.holdings.items()],
        }


def _close(db):
    db.execute("""UPDATE multi_state SET market=NULL, opened_ms=NULL, peak_bid=NULL,
               exit_reason=NULL, initial_qty=NULL WHERE id=1""")
