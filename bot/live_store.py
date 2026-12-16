from __future__ import annotations

import json
import os
import sqlite3
from time import time_ns
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from .live_entry_cost import LiveEntryCost
from .live_execution import EXECUTION_SCHEMA, record_submission

if TYPE_CHECKING:
    from .scalping_ai_live_data import ScalpingFeatures, ScalpingOpenBuy


SCALPING_PILOT_MAX_ORDER = Decimal("8")
SCALPING_PILOT_MAX_DAILY_BUYS = 2
SCALPING_PILOT_MAX_DAILY_LOSS = Decimal("1")
SCALPING_DUST_FRACTION = Decimal("0.10")
SCALPING_DUST_MAX_USDT = Decimal("0.80")
_SCALPING_PILOT_FEE_RESERVE = Decimal("0.01")
_SCALPING_PILOT_SIGNAL_AGE_MS = 60_000


_STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS live_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    order_limit TEXT NOT NULL DEFAULT '8',
    revision INTEGER NOT NULL DEFAULT 0,
    enabled_since_ms INTEGER NOT NULL DEFAULT 0,
    quantity TEXT NOT NULL DEFAULT '0',
    entry_cost TEXT NOT NULL DEFAULT '0',
    realized_pnl TEXT NOT NULL DEFAULT '0',
    day TEXT,
    day_start_equity TEXT,
    daily_halted INTEGER NOT NULL DEFAULT 0 CHECK (daily_halted IN (0, 1)),
    activity_state TEXT NOT NULL DEFAULT 'waiting',
    activity_message TEXT NOT NULL DEFAULT '',
    heartbeat_ms INTEGER
)
"""

_ORDER_SCHEMA = """
CREATE TABLE IF NOT EXISTS live_orders (
    client_id TEXT PRIMARY KEY,
    candle_close INTEGER NOT NULL UNIQUE,
    created_ms INTEGER NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    price TEXT NOT NULL,
    quantity TEXT NOT NULL,
    order_id TEXT UNIQUE,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'filled', 'canceled', 'rejected', 'expired')),
    executed_qty TEXT NOT NULL DEFAULT '0',
    executed_quote TEXT NOT NULL DEFAULT '0',
    commission_base TEXT NOT NULL DEFAULT '0',
    commission_quote TEXT NOT NULL DEFAULT '0'
)
"""

_RECOVERY_SCHEMA = """
CREATE TABLE IF NOT EXISTS live_order_recovery (
    client_id TEXT PRIMARY KEY REFERENCES live_orders(client_id),
    submission_http_status INTEGER,
    submission_exchange_code INTEGER,
    first_missing_ms INTEGER,
    closed_without_record_ms INTEGER,
    CHECK (closed_without_record_ms IS NULL OR (
        first_missing_ms IS NOT NULL AND closed_without_record_ms > first_missing_ms
    ))
)
"""

_BUY_FEE_CORRECTION_SCHEMA = """
CREATE TABLE IF NOT EXISTS live_buy_fee_corrections (
    client_id TEXT PRIMARY KEY REFERENCES live_orders(client_id),
    reconciled_ms INTEGER NOT NULL,
    previous_commission_base TEXT NOT NULL,
    previous_commission_quote TEXT NOT NULL,
    commission_base TEXT NOT NULL,
    commission_quote TEXT NOT NULL
)
"""

_BUY_FEE_DEFERRAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS live_buy_fee_deferrals (
    client_id TEXT PRIMARY KEY REFERENCES live_orders(client_id),
    finalized INTEGER NOT NULL DEFAULT 0 CHECK (finalized IN (0, 1))
)
"""

_DEFERRED_SELL_SCHEMA = """
CREATE TABLE IF NOT EXISTS live_deferred_sell_orders (
    client_id TEXT PRIMARY KEY REFERENCES live_orders(client_id) DEFERRABLE INITIALLY DEFERRED,
    buy_client_id TEXT NOT NULL REFERENCES live_buy_fee_deferrals(client_id)
)
"""

_DEFERRED_ORDER_FENCE = """
CREATE TRIGGER IF NOT EXISTS protect_orders_during_buy_fee_deferral
BEFORE INSERT ON live_orders
WHEN EXISTS (SELECT 1 FROM live_buy_fee_deferrals WHERE finalized = 0)
    AND (NEW.side != 'SELL' OR NEW.candle_close != NEW.created_ms OR NOT EXISTS (
        SELECT 1 FROM live_deferred_sell_orders AS protective
        JOIN live_buy_fee_deferrals AS deferral ON deferral.client_id = protective.buy_client_id
        WHERE protective.client_id = NEW.client_id AND deferral.finalized = 0
    ))
BEGIN
    SELECT RAISE(ABORT, 'Only linked protective orders are allowed during BUY fee reconciliation');
END
"""

_DEFERRED_STATE_FENCE = """
CREATE TRIGGER IF NOT EXISTS protect_position_during_buy_fee_deferral
BEFORE UPDATE OF quantity, entry_cost, realized_pnl ON live_state
WHEN EXISTS (SELECT 1 FROM live_buy_fee_deferrals WHERE finalized = 0)
BEGIN
    SELECT RAISE(ABORT, 'Position accounting is deferred until BUY fees are reconciled');
END
"""

_STOP_STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS live_stop_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    mode TEXT NOT NULL CHECK (mode IN ('shadow', 'active')),
    status TEXT NOT NULL,
    message TEXT NOT NULL,
    checked_ms INTEGER NOT NULL,
    bid TEXT,
    trigger_price TEXT
)
"""

_STOP_EVENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS live_stop_events (
    event_id INTEGER PRIMARY KEY,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    message TEXT NOT NULL,
    checked_ms INTEGER NOT NULL,
    bid TEXT,
    trigger_price TEXT
)
"""

_STOP_ORDER_SCHEMA = """
CREATE TABLE IF NOT EXISTS live_stop_orders (
    client_id TEXT PRIMARY KEY REFERENCES live_orders(client_id),
    stop_trigger_price TEXT NOT NULL
)
"""

_SELECT_ORDER = """
SELECT orders.*, recovery.submission_http_status, recovery.submission_exchange_code,
       recovery.first_missing_ms, recovery.closed_without_record_ms, stop.stop_trigger_price,
       COALESCE(deferral.finalized = 0, 0) AS fee_accounting_pending
FROM live_orders AS orders LEFT JOIN live_order_recovery AS recovery USING (client_id)
LEFT JOIN live_stop_orders AS stop USING (client_id)
LEFT JOIN live_deferred_sell_orders AS protective USING (client_id)
LEFT JOIN live_buy_fee_deferrals AS deferral ON deferral.client_id = COALESCE(protective.buy_client_id, orders.client_id)
"""

_DECISION_SCHEMA = """
CREATE TABLE IF NOT EXISTS live_decisions (
    candle_close INTEGER PRIMARY KEY CHECK (candle_close > 0),
    signal TEXT NOT NULL CHECK (signal IN ('BUY', 'SELL', 'HOLD')),
    action TEXT NOT NULL CHECK (action IN ('BUY', 'SELL', 'HOLD', 'SKIP')),
    reason TEXT NOT NULL
)
"""

_ENTRY_COST_SCHEMA = """
CREATE TABLE IF NOT EXISTS live_decision_entry_cost (
    candle_close INTEGER PRIMARY KEY REFERENCES live_decisions(candle_close),
    bid TEXT NOT NULL,
    ask TEXT NOT NULL,
    fee_bps TEXT NOT NULL,
    slippage_bps TEXT NOT NULL,
    spread_bps TEXT NOT NULL,
    break_even_bid TEXT NOT NULL,
    required_rise_bps TEXT NOT NULL,
    max_rise_bps TEXT NOT NULL
)
"""

_RISK_SCHEMA = """
CREATE TABLE IF NOT EXISTS live_risk_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    max_daily_loss TEXT,
    max_daily_buy_orders INTEGER CHECK (max_daily_buy_orders >= 0)
)
"""

_MULTI_QUOTA_SCHEMA = """
CREATE TABLE IF NOT EXISTS live_multi_quota (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    max_daily_buy_orders INTEGER CHECK (max_daily_buy_orders >= 0)
)
"""

_BUY_GATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS live_buy_gate (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    buy_paused INTEGER NOT NULL CHECK (buy_paused IN (0, 1)),
    buy_resumed_since_ms INTEGER NOT NULL CHECK (buy_resumed_since_ms >= 0)
)
"""

_BUY_GATE_FENCE = """
CREATE TRIGGER IF NOT EXISTS protect_paused_live_buys
BEFORE INSERT ON live_orders
WHEN NEW.side = 'BUY' AND EXISTS (
    SELECT 1 FROM live_buy_gate
    WHERE id = 1 AND (buy_paused = 1 OR NEW.candle_close <= buy_resumed_since_ms)
)
BEGIN
    SELECT RAISE(ABORT, 'BUY is paused or predates the live BUY resume');
END
"""

_SETTINGS_AUDIT_SCHEMA = """
CREATE TABLE IF NOT EXISTS live_settings_audit (
    revision INTEGER PRIMARY KEY,
    changed_ms INTEGER NOT NULL CHECK (changed_ms >= 0),
    actor TEXT NOT NULL,
    before_snapshot TEXT NOT NULL,
    after_snapshot TEXT NOT NULL
)
"""

_STATE_AMOUNT_FIELDS = ("order_limit", "quantity", "entry_cost", "realized_pnl", "day_start_equity", "max_daily_loss")
_FILL_AMOUNT_FIELDS = ("executed_qty", "executed_quote", "commission_base", "commission_quote")
_ENTRY_COST_FIELDS = (
    "bid", "ask", "fee_bps", "slippage_bps", "spread_bps", "break_even_bid", "required_rise_bps", "max_rise_bps",
)
_TERMINAL = {"filled", "canceled", "rejected", "expired"}
_STOP_ORDER_COOLDOWN_MS = 60_000
_ZERO = Decimal("0")
_JAKARTA = ZoneInfo("Asia/Jakarta")


class _Unchanged:
    pass


_KEEP_BUY_LIMIT = _Unchanged()


class LiveSettingsConflict(ValueError):
    """The persisted settings changed after the caller loaded them."""


@dataclass(frozen=True, slots=True)
class LiveState:
    enabled: bool
    order_limit: Decimal
    revision: int
    enabled_since_ms: int
    quantity: Decimal
    entry_cost: Decimal
    realized_pnl: Decimal
    day: str | None
    day_start_equity: Decimal | None
    daily_halted: bool
    activity_state: str
    activity_message: str
    heartbeat_ms: int | None
    max_daily_loss: Decimal | None = None
    max_daily_buy_orders: int | None = None
    buy_paused: bool = False
    buy_resumed_since_ms: int = 0

    def daily_loss_limit(self, default: Decimal) -> Decimal:
        return self.max_daily_loss if self.max_daily_loss is not None else default


@dataclass(frozen=True, slots=True)
class LiveSettingsSnapshot:
    enabled: bool
    buy_paused: bool
    order_limit_usdt: Decimal
    max_daily_loss_usdt: Decimal | None
    max_daily_buy_orders: int | None


@dataclass(frozen=True, slots=True)
class LiveSettingsAudit:
    revision: int
    changed_ms: int
    actor: str
    before: LiveSettingsSnapshot
    after: LiveSettingsSnapshot


@dataclass(frozen=True, slots=True)
class LiveOrder:
    client_id: str
    candle_close: int
    created_ms: int
    side: str
    price: Decimal
    quantity: Decimal
    order_id: str | None
    status: str
    executed_qty: Decimal
    executed_quote: Decimal
    commission_base: Decimal
    commission_quote: Decimal
    submission_http_status: int | None = None
    submission_exchange_code: int | None = None
    first_missing_ms: int | None = None
    closed_without_record_ms: int | None = None
    stop_trigger_price: Decimal | None = None
    fee_accounting_pending: bool = False


@dataclass(frozen=True, slots=True)
class LiveStopState:
    mode: str
    status: str
    message: str
    checked_ms: int
    bid: Decimal | None
    trigger_price: Decimal | None


@dataclass(frozen=True, slots=True)
class LiveStopEvent(LiveStopState):
    event_id: int


@dataclass(frozen=True, slots=True)
class LiveDecision:
    candle_close: int
    signal: str
    action: str
    reason: str
    entry_cost: LiveEntryCost | None = None


def live_database_path() -> str:
    return os.environ.get("LIVE_DB_PATH", "/app/live/live.db")


def _read_state(connection: sqlite3.Connection, *, multi: bool = False) -> LiveState:
    row = connection.execute(
        """
        SELECT live_state.*, risk.max_daily_loss, risk.max_daily_buy_orders,
               COALESCE(gate.buy_paused, 0) AS buy_paused,
               COALESCE(gate.buy_resumed_since_ms, 0) AS buy_resumed_since_ms
        FROM live_state LEFT JOIN live_risk_settings AS risk ON risk.id = live_state.id
        LEFT JOIN live_buy_gate AS gate ON gate.id = live_state.id
        WHERE live_state.id = 1
        """
    ).fetchone()
    if row is None:
        raise sqlite3.DatabaseError("Live trading state is missing")
    values = dict(row)
    for field in _STATE_AMOUNT_FIELDS:
        if values[field] is not None:
            values[field] = Decimal(values[field])
    for field in ("enabled", "daily_halted", "buy_paused"):
        values[field] = bool(values[field])
    del values["id"]
    if multi:
        # No row means the original two-BUY pilot. Only an explicit NULL lifts its quota.
        quota = connection.execute("SELECT max_daily_buy_orders FROM live_multi_quota WHERE id=1").fetchone()
        general = values["max_daily_buy_orders"]
        values["max_daily_buy_orders"] = quota[0] if quota else min(
            SCALPING_PILOT_MAX_DAILY_BUYS, general if general is not None else SCALPING_PILOT_MAX_DAILY_BUYS,
        )
    return LiveState(**values)


def _settings_snapshot(state: LiveState) -> LiveSettingsSnapshot:
    return LiveSettingsSnapshot(state.enabled, state.buy_paused, state.order_limit, state.max_daily_loss,
                                state.max_daily_buy_orders)


def _write_settings_snapshot(snapshot: LiveSettingsSnapshot) -> str:
    return json.dumps({key: format(value, "f") if isinstance(value, Decimal) else value
                       for key, value in asdict(snapshot).items()})


def _read_settings_snapshot(snapshot: str) -> LiveSettingsSnapshot:
    values = json.loads(snapshot)
    for key in ("order_limit_usdt", "max_daily_loss_usdt"):
        if values[key] is not None:
            values[key] = Decimal(values[key])
    return LiveSettingsSnapshot(**values)


def _daily_buy_orders(connection: sqlite3.Connection, now_ms: int) -> int:
    day = datetime.fromtimestamp(now_ms / 1000, _JAKARTA).date()
    start = int(datetime.combine(day, time.min, _JAKARTA).timestamp()) * 1000
    end = int(datetime.combine(day + timedelta(days=1), time.min, _JAKARTA).timestamp()) * 1000
    rows = connection.execute(
        """
        SELECT executed_qty FROM live_orders
        WHERE side = 'BUY' AND created_ms >= ? AND created_ms < ? AND status IN ('filled', 'canceled', 'expired')
        """,
        (start, end),
    )
    return sum(Decimal(row["executed_qty"]) > _ZERO for row in rows)


def _pilot_buy_allowed(
    connection: sqlite3.Connection, state: LiveState, price: Decimal, quantity: Decimal,
    signal_ms: int, observed_ms: int, fee_reserve: Decimal,
) -> bool:
    from .scalping_ai_live_data import latest_scalping_entry

    # Both reservation and the final send authorization recheck these limits.
    if (
        state.day != datetime.fromtimestamp(observed_ms / 1000, _JAKARTA).date().isoformat()
        or not 0 <= observed_ms - signal_ms <= _SCALPING_PILOT_SIGNAL_AGE_MS
        or price * quantity * (1 + max(fee_reserve, _SCALPING_PILOT_FEE_RESERVE)) > SCALPING_PILOT_MAX_ORDER
        or _daily_buy_orders(connection, observed_ms) >= SCALPING_PILOT_MAX_DAILY_BUYS
    ):
        return False
    if not state.quantity:
        return True
    owner = latest_scalping_entry(connection)
    if owner is None:
        return state.quantity * price <= SCALPING_DUST_MAX_USDT and state.entry_cost <= SCALPING_DUST_MAX_USDT
    return owner.has_sell and owner.remaining_qty <= owner.executed_qty * SCALPING_DUST_FRACTION and (
        owner.remaining_qty * price <= SCALPING_DUST_MAX_USDT
    )


def _read_order(row: sqlite3.Row | dict) -> LiveOrder:
    values = dict(row)
    for field in ("price", "quantity", *_FILL_AMOUNT_FIELDS):
        values[field] = Decimal(values[field])
    if values["stop_trigger_price"] is not None:
        values["stop_trigger_price"] = Decimal(values["stop_trigger_price"])
    if values["closed_without_record_ms"] is not None:
        values["status"] = "closed_without_record"
    values["fee_accounting_pending"] = bool(values["fee_accounting_pending"])
    return LiveOrder(**values)


def _stop_values(row: sqlite3.Row) -> dict:
    values = dict(row)
    for field in ("bid", "trigger_price"):
        if values[field] is not None:
            values[field] = Decimal(values[field])
    return values


def _get_order(connection: sqlite3.Connection, client_id: str) -> LiveOrder:
    row = connection.execute(_SELECT_ORDER + " WHERE orders.client_id = ?", (client_id,)).fetchone()
    if row is None:
        raise ValueError("The client ID does not match a reserved order")
    return _read_order(row)


def _has_submission_intent(connection: sqlite3.Connection, client_id: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM live_order_execution WHERE client_id = ? AND sent_ms IS NOT NULL", (client_id,),
    ).fetchone() is not None


def _deferred_buy(connection: sqlite3.Connection) -> LiveOrder | None:
    row = connection.execute(
        _SELECT_ORDER + " WHERE orders.client_id = (SELECT client_id FROM live_buy_fee_deferrals WHERE finalized = 0)"
    ).fetchone()
    return _read_order(row) if row is not None else None


def _save_decision(connection: sqlite3.Connection, decision: LiveDecision) -> None:
    cost = decision.entry_cost
    if cost is not None and (decision.signal != "BUY" or decision.action not in {"BUY", "SKIP"}):
        raise ValueError("An entry cost estimate requires a BUY signal and a BUY or SKIP decision")
    written = connection.execute(
        """
        INSERT INTO live_decisions (candle_close, signal, action, reason) VALUES (?, ?, ?, ?)
        ON CONFLICT(candle_close) DO UPDATE SET signal = excluded.signal, action = excluded.action,
                                               reason = excluded.reason
        WHERE live_decisions.action IN ('HOLD', 'SKIP')
          AND (? OR (live_decisions.signal, live_decisions.action, live_decisions.reason)
              != (excluded.signal, excluded.action, excluded.reason))
        """,
        (decision.candle_close, decision.signal, decision.action, decision.reason, cost is not None),
    )
    if not written.rowcount:
        return
    if cost is not None:
        connection.execute(
            """
            INSERT INTO live_decision_entry_cost (
                candle_close, bid, ask, fee_bps, slippage_bps, spread_bps, break_even_bid, required_rise_bps, max_rise_bps
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(candle_close) DO UPDATE SET bid = excluded.bid, ask = excluded.ask,
                fee_bps = excluded.fee_bps, slippage_bps = excluded.slippage_bps, spread_bps = excluded.spread_bps,
                break_even_bid = excluded.break_even_bid, required_rise_bps = excluded.required_rise_bps,
                max_rise_bps = excluded.max_rise_bps
            """,
            (decision.candle_close, *(str(getattr(cost, field)) for field in _ENTRY_COST_FIELDS)),
        )
    elif (decision.signal, decision.action) != ("BUY", "SKIP"):
        connection.execute("DELETE FROM live_decision_entry_cost WHERE candle_close = ?", (decision.candle_close,))


def _read_decision(row: sqlite3.Row) -> LiveDecision:
    values = dict(row)
    costs = {field: values.pop(field) for field in _ENTRY_COST_FIELDS}
    if costs["bid"] is not None:
        values["entry_cost"] = LiveEntryCost(**{field: Decimal(value) for field, value in costs.items()})
    return LiveDecision(**values)


def _apply_fill(
    state: LiveState,
    side: str,
    executed_qty: Decimal,
    executed_quote: Decimal,
    commission_base: Decimal,
    commission_quote: Decimal,
) -> tuple[Decimal, Decimal, Decimal]:
    if not executed_qty:
        return state.quantity, state.entry_cost, state.realized_pnl

    if side == "BUY":
        net_received = executed_qty - commission_base
        if net_received <= _ZERO:
            raise ValueError("Base commission must be smaller than the acquired quantity")
        return state.quantity + net_received, state.entry_cost + executed_quote + commission_quote, state.realized_pnl

    debit = executed_qty + commission_base
    if debit > state.quantity or commission_quote > executed_quote:
        raise ValueError("Sell settlement exceeds the position or proceeds attributable to this bot")
    cost = state.entry_cost if debit == state.quantity else state.entry_cost * debit / state.quantity
    return state.quantity - debit, state.entry_cost - cost, state.realized_pnl + executed_quote - commission_quote - cost


def _with_fill(
    state: LiveState, side: str, qty: Decimal, quote: Decimal, base_fee: Decimal, quote_fee: Decimal,
) -> LiveState:
    quantity, entry_cost, pnl = _apply_fill(state, side, qty, quote, base_fee, quote_fee)
    return replace(state, quantity=quantity, entry_cost=entry_cost, realized_pnl=pnl)


def _replay_deferred_sells(connection: sqlite3.Connection, state: LiveState, buy_client_id: str) -> LiveState:
    rows = connection.execute(
        """
        SELECT orders.executed_qty, orders.executed_quote, orders.commission_base, orders.commission_quote
        FROM live_deferred_sell_orders AS protective JOIN live_orders AS orders USING (client_id)
        WHERE protective.buy_client_id = ? AND orders.status != 'pending'
        ORDER BY orders.candle_close
        """,
        (buy_client_id,),
    )
    for row in rows:
        state = _with_fill(state, "SELL", *(Decimal(value) for value in row))
    return state


def _protective_state(
    connection: sqlite3.Connection, state: LiveState, buy: LiveOrder, fee_reserve: Decimal,
) -> LiveState:
    # Hold reserves in both assets for sizing and risk checks. Use exact fees only for final accounting.
    provisional = _with_fill(
        state, "BUY", buy.executed_qty, buy.executed_quote,
        buy.executed_qty * fee_reserve, buy.executed_quote * fee_reserve,
    )
    return _replay_deferred_sells(connection, provisional, buy.client_id)


def _validate_fee_reserve(fee_reserve: Decimal) -> None:
    if not fee_reserve.is_finite() or not _ZERO < fee_reserve < 1:
        raise ValueError("Deferred protection requires a positive fee reserve below one")


class LiveStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def _connect(self, *, read_only: bool = False) -> sqlite3.Connection:
        target = self.path.resolve().as_uri() + "?mode=ro" if read_only else str(self.path)
        connection = sqlite3.connect(target, uri=read_only, timeout=5)
        connection.row_factory = sqlite3.Row
        return connection

    @contextmanager
    def _write(self):
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            yield connection

    def initialize(self) -> None:
        from .scalping_ai_live_data import SCALPING_ORDER_SCHEMA

        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._write() as connection:
            connection.execute(_STATE_SCHEMA)
            connection.execute(_ORDER_SCHEMA)
            connection.execute(_RECOVERY_SCHEMA)
            connection.execute(_BUY_FEE_CORRECTION_SCHEMA)
            connection.execute(_BUY_FEE_DEFERRAL_SCHEMA)
            connection.execute(_DEFERRED_SELL_SCHEMA)
            connection.execute(_DEFERRED_ORDER_FENCE)
            connection.execute(_DEFERRED_STATE_FENCE)
            connection.execute(_STOP_STATE_SCHEMA)
            connection.execute(_STOP_EVENT_SCHEMA)
            connection.execute(_STOP_ORDER_SCHEMA)
            connection.execute(_DECISION_SCHEMA)
            connection.execute(_ENTRY_COST_SCHEMA)
            connection.execute(_RISK_SCHEMA)
            connection.execute(_MULTI_QUOTA_SCHEMA)
            connection.execute(_BUY_GATE_SCHEMA)
            connection.execute(_BUY_GATE_FENCE)
            connection.execute(_SETTINGS_AUDIT_SCHEMA)
            connection.execute(EXECUTION_SCHEMA)
            connection.execute(SCALPING_ORDER_SCHEMA)
            connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS one_pending_order ON live_orders(status) WHERE status = 'pending'"
            )
            connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS one_deferred_buy ON live_buy_fee_deferrals(finalized)
                WHERE finalized = 0
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS live_buy_orders_by_time ON live_orders(created_ms) WHERE side = 'BUY'"
            )
            connection.execute("INSERT INTO live_state (id) VALUES (1) ON CONFLICT (id) DO NOTHING")

    def snapshot(self, *, multi: bool = False) -> LiveState:
        with closing(self._connect(read_only=True)) as connection:
            if multi:
                connection.execute("BEGIN")
            return _read_state(connection, multi=multi)

    def scalping_entry(self) -> ScalpingOpenBuy | None:
        from .scalping_ai_live_data import latest_scalping_entry

        with closing(self._connect(read_only=True)) as connection, connection:
            connection.execute("BEGIN")
            return latest_scalping_entry(connection)

    def reconciliation_snapshot(self, *, fee_reserve: Decimal) -> tuple[LiveState, tuple[LiveOrder, ...], Decimal | None]:
        """Read position and unresolved orders from the same SQLite snapshot."""
        _validate_fee_reserve(fee_reserve)
        with closing(self._connect(read_only=True)) as connection:
            connection.execute("BEGIN")
            state = _read_state(connection)
            outstanding = connection.execute(
                _SELECT_ORDER + " WHERE orders.status = 'pending' OR deferral.finalized = 0"
                " ORDER BY (orders.status = 'pending') DESC, orders.candle_close DESC",
            ).fetchall()
            latest = connection.execute(_SELECT_ORDER + " ORDER BY orders.candle_close DESC LIMIT 5").fetchall()
            orders = {row["client_id"]: _read_order(row) for row in (*outstanding, *latest)}
            deferred = _deferred_buy(connection)
            protective = _protective_state(connection, state, deferred, fee_reserve).quantity if deferred else None
            return state, tuple(orders.values()), protective

    def journal_snapshot(self) -> tuple[LiveState, list[tuple[LiveOrder, str | None, int | None]]]:
        """Read the full fill history and its ledger state without changing either."""
        state, fills, _ = self.fill_history_snapshot()
        return state, fills

    def fill_history_snapshot(self) -> tuple[LiveState, list[tuple[LiveOrder, str | None, int | None]], dict[str, Decimal]]:
        """Read fills, decision spreads and ledger state from one SQLite snapshot."""
        with closing(self._connect(read_only=True)) as connection:
            connection.execute("BEGIN")
            state = _read_state(connection)
            rows = connection.execute(
                f"""
                SELECT tracked.*, decisions.reason AS decision_reason, trace.last_fill_ms, entry.spread_bps
                FROM ({_SELECT_ORDER}) AS tracked
                LEFT JOIN live_decisions AS decisions
                    ON decisions.candle_close = tracked.candle_close AND decisions.action = tracked.side
                LEFT JOIN live_decision_entry_cost AS entry ON entry.candle_close = decisions.candle_close
                LEFT JOIN live_order_execution AS trace ON trace.client_id = tracked.client_id
                WHERE CAST(tracked.executed_qty AS NUMERIC) > 0 OR tracked.status = 'pending'
                ORDER BY tracked.candle_close
                """
            )
            fills = []
            entry_spreads = {}
            for row in rows:
                values = dict(row)
                reason = values.pop("decision_reason")
                filled_ms = values.pop("last_fill_ms")
                spread_bps = values.pop("spread_bps")
                order = _read_order(values)
                if reason is None and order.stop_trigger_price is not None:
                    reason = "Ambang stop-loss intrakandle tercapai."
                fills.append((order, reason, filled_ms))
                if order.side == "BUY" and spread_bps is not None:
                    try:
                        spread = Decimal(spread_bps)
                    except InvalidOperation:
                        continue
                    if spread.is_finite() and spread >= 0:
                        entry_spreads[order.client_id] = spread
            return state, fills, entry_spreads

    def deferred_buy(self) -> LiveOrder | None:
        with closing(self._connect(read_only=True)) as connection:
            return _deferred_buy(connection)

    def protective_state(self, fee_reserve: Decimal) -> LiveState:
        _validate_fee_reserve(fee_reserve)
        with closing(self._connect(read_only=True)) as connection:
            connection.execute("BEGIN")
            state = _read_state(connection)
            buy = _deferred_buy(connection)
            return _protective_state(connection, state, buy, fee_reserve) if buy is not None else state

    def stop_status(self) -> LiveStopState | None:
        with closing(self._connect(read_only=True)) as connection:
            row = connection.execute(
                "SELECT mode, status, message, checked_ms, bid, trigger_price FROM live_stop_state WHERE id = 1"
            ).fetchone()
            return LiveStopState(**_stop_values(row)) if row is not None else None

    def stop_events_after(self, event_id: int, limit: int = 100) -> list[LiveStopEvent]:
        if event_id < 0 or limit < 0:
            raise ValueError("The stop event cursor and limit must be nonnegative")
        with closing(self._connect(read_only=True)) as connection:
            rows = connection.execute(
                "SELECT * FROM live_stop_events WHERE event_id > ? ORDER BY event_id LIMIT ?", (event_id, limit),
            )
            return [LiveStopEvent(**_stop_values(row)) for row in rows]

    def record_stop_status(self, state: LiveStopState) -> None:
        if (
            state.mode not in ("shadow", "active") or not state.status or not state.message
            or type(state.checked_ms) is not int or state.checked_ms <= 0
            or any(value is not None and (not value.is_finite() or value <= _ZERO)
                   for value in (state.bid, state.trigger_price))
        ):
            raise ValueError("The stop observation requires a mode, status, time, and valid prices")
        values = (
            state.mode, state.status, state.message, state.checked_ms,
            None if state.bid is None else str(state.bid),
            None if state.trigger_price is None else str(state.trigger_price),
        )
        with self._write() as connection:
            previous = connection.execute(
                "SELECT mode, status, message, checked_ms FROM live_stop_state WHERE id = 1",
            ).fetchone()
            if previous is not None and state.checked_ms < previous["checked_ms"]:
                return
            connection.execute(
                """
                INSERT INTO live_stop_state (id, mode, status, message, checked_ms, bid, trigger_price)
                VALUES (1, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET mode = excluded.mode, status = excluded.status,
                                              message = excluded.message, checked_ms = excluded.checked_ms,
                                              bid = excluded.bid, trigger_price = excluded.trigger_price
                """,
                values,
            )
            if state.status in ("triggered", "blocked") and (
                previous is None or tuple(previous)[:3] != values[:3]
            ):
                connection.execute(
                    """
                    INSERT INTO live_stop_events (mode, status, message, checked_ms, bid, trigger_price)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    values,
                )

    def set_settings(
        self,
        enabled: bool,
        order_limit: Decimal,
        now_ms: int,
        *,
        expected_revision: int | None = None,
        max_daily_loss: Decimal | None = None,
        max_daily_buy_orders: int | None | _Unchanged = _KEEP_BUY_LIMIT,
        buy_paused: bool | None = None,
        actor: str = "system",
        multi: bool = False,
    ) -> LiveState:
        if not order_limit.is_finite() or order_limit <= _ZERO:
            raise ValueError("The order limit must be positive and finite")
        if type(now_ms) is not int or now_ms < 0:
            raise ValueError("The settings timestamp must not be negative")
        if buy_paused is not None and type(buy_paused) is not bool:
            raise ValueError("The live BUY pause must be true or false")
        if not isinstance(actor, str) or not 0 < len(actor) <= 64 or actor != actor.strip() or not actor.isprintable():
            raise ValueError("An audit actor must be a nonempty account or system name")
        if max_daily_loss is not None and (not max_daily_loss.is_finite() or max_daily_loss <= _ZERO):
            raise ValueError("The daily loss limit must be positive and finite")
        if (
            not isinstance(max_daily_buy_orders, _Unchanged) and max_daily_buy_orders is not None
            and (type(max_daily_buy_orders) is not int or max_daily_buy_orders < 0)
        ):
            raise ValueError("The daily BUY limit must be a nonnegative integer")

        with self._write() as connection:
            state = _read_state(connection, multi=multi)
            if expected_revision is not None and state.revision != expected_revision:
                raise LiveSettingsConflict("Live trading settings changed")
            loss_limit = state.max_daily_loss if max_daily_loss is None else max_daily_loss
            buy_limit = state.max_daily_buy_orders if isinstance(max_daily_buy_orders, _Unchanged) else max_daily_buy_orders
            paused = state.buy_paused if buy_paused is None else buy_paused
            before = _settings_snapshot(state)
            after = LiveSettingsSnapshot(enabled, paused, order_limit, loss_limit, buy_limit)
            if before == after:
                return state
            if multi and buy_limit != state.max_daily_buy_orders:
                connection.execute(
                    """INSERT INTO live_multi_quota (id, max_daily_buy_orders) VALUES (1, ?)
                       ON CONFLICT(id) DO UPDATE SET max_daily_buy_orders=excluded.max_daily_buy_orders""",
                    (buy_limit,),
                )
            if loss_limit != state.max_daily_loss or (not multi and buy_limit != state.max_daily_buy_orders):
                general_limit = _read_state(connection).max_daily_buy_orders if multi else buy_limit
                connection.execute(
                    """
                    INSERT INTO live_risk_settings (id, max_daily_loss, max_daily_buy_orders) VALUES (1, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET max_daily_loss = excluded.max_daily_loss,
                                                  max_daily_buy_orders = excluded.max_daily_buy_orders
                    """,
                    (None if loss_limit is None else str(loss_limit), general_limit),
                )
            if paused != state.buy_paused:
                resumed_at = max(now_ms, state.buy_resumed_since_ms) if not paused else state.buy_resumed_since_ms
                connection.execute(
                    """
                    INSERT INTO live_buy_gate (id, buy_paused, buy_resumed_since_ms) VALUES (1, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET buy_paused = excluded.buy_paused,
                                                  buy_resumed_since_ms = excluded.buy_resumed_since_ms
                    """,
                    (paused, resumed_at),
                )
            start = now_ms if enabled and not state.enabled else state.enabled_since_ms
            connection.execute(
                """
                UPDATE live_state
                SET enabled = ?, order_limit = ?, enabled_since_ms = ?, revision = revision + 1
                WHERE id = 1
                """,
                (enabled, str(order_limit), start),
            )
            connection.execute(
                """
                INSERT INTO live_settings_audit (revision, changed_ms, actor, before_snapshot, after_snapshot)
                VALUES (?, ?, ?, ?, ?)
                """,
                (state.revision + 1, now_ms, actor, _write_settings_snapshot(before), _write_settings_snapshot(after)),
            )
            return _read_state(connection, multi=multi)

    def settings_history(self, limit: int = 30) -> list[LiveSettingsAudit]:
        if type(limit) is not int or limit < 0:
            raise ValueError("The settings audit limit must be nonnegative")
        with closing(self._connect(read_only=True)) as connection:
            rows = connection.execute(
                """
                SELECT revision, changed_ms, actor, before_snapshot, after_snapshot
                FROM live_settings_audit ORDER BY revision DESC LIMIT ?
                """, (limit,),
            )
            return [
                LiveSettingsAudit(row["revision"], row["changed_ms"], row["actor"],
                                  _read_settings_snapshot(row["before_snapshot"]),
                                  _read_settings_snapshot(row["after_snapshot"]))
                for row in rows
            ]

    def daily_buy_orders(self, now_ms: int) -> int:
        with closing(self._connect(read_only=True)) as connection:
            return _daily_buy_orders(connection, now_ms)

    def start_day(self, day: str, equity: Decimal) -> LiveState:
        if date.fromisoformat(day).isoformat() != day or not equity.is_finite():
            raise ValueError("A daily baseline requires an ISO date and finite equity")
        with self._write() as connection:
            connection.execute(
                """
                UPDATE live_state SET day = ?, day_start_equity = ?, daily_halted = 0
                WHERE id = 1 AND (day IS NULL OR day < ?)
                """,
                (day, str(equity), day),
            )
            return _read_state(connection)

    def halt_for_day(self, day: str, *, expected_revision: int | None = None) -> None:
        with self._write() as connection:
            connection.execute(
                """
                UPDATE live_state SET daily_halted = 1
                WHERE id = 1 AND day = ? AND (? IS NULL OR revision = ?)
                """,
                (day, expected_revision, expected_revision),
            )

    def update_activity(self, state: str, message: str, now_ms: int) -> None:
        with self._write() as connection:
            connection.execute(
                """
                UPDATE live_state SET activity_state = ?, activity_message = ?, heartbeat_ms = ?
                WHERE id = 1 AND (heartbeat_ms IS NULL OR heartbeat_ms <= ?)
                """,
                (state, message, now_ms, now_ms),
            )

    def record_decision(self, decision: LiveDecision) -> None:
        if decision.action not in {"HOLD", "SKIP"}:
            raise ValueError("An order decision must be recorded with its reservation")
        with self._write() as connection:
            _save_decision(connection, decision)

    def recent_decisions(self, limit: int = 20) -> list[LiveDecision]:
        with closing(self._connect(read_only=True)) as connection:
            rows = connection.execute(
                """
                SELECT decisions.*, costs.bid, costs.ask, costs.fee_bps, costs.slippage_bps, costs.spread_bps,
                       costs.break_even_bid, costs.required_rise_bps, costs.max_rise_bps
                FROM live_decisions AS decisions LEFT JOIN live_decision_entry_cost AS costs USING(candle_close)
                ORDER BY decisions.candle_close DESC LIMIT ?
                """,
                (limit,),
            )
            return [_read_decision(row) for row in rows]

    def claim_order(
        self,
        *,
        side: str,
        candle_close: int,
        price: Decimal,
        quantity: Decimal,
        expected_revision: int,
        created_ms: int,
        expected_position: tuple[Decimal, Decimal, Decimal] | None = None,
        decision: LiveDecision | None = None,
        stop_trigger_price: Decimal | None = None,
        deferred_buy_id: str | None = None,
        fee_reserve: Decimal | None = None,
        scalping_features: ScalpingFeatures | None = None,
    ) -> LiveOrder | None:
        from .scalping_ai_live_data import latest_scalping_entry, record_scalping_order

        if side not in {"BUY", "SELL"} or not 0 < candle_close <= created_ms:
            raise ValueError("An order requires a supported side and a closed candle")
        if any(not amount.is_finite() or amount <= _ZERO for amount in (price, quantity)):
            raise ValueError("The order price and quantity must be positive and finite")
        if decision is not None and (decision.candle_close, decision.action) != (candle_close, side):
            raise ValueError("The decision must match the reserved order")
        if scalping_features is not None and (
            side != "BUY" or decision is None or decision.signal != "BUY" or expected_position is None
            or scalping_features.signal_ms != candle_close or not candle_close <= scalping_features.observed_ms <= created_ms
        ):
            raise ValueError("Scalping features require a reserved automatic BUY and a valid observation time")
        if stop_trigger_price is not None and (
            side != "SELL" or candle_close != created_ms or expected_position is None or decision is not None
            or not stop_trigger_price.is_finite() or stop_trigger_price <= _ZERO
        ):
            raise ValueError("A protective order requires a SELL, trigger price, its own time, and a confirmed position")
        if deferred_buy_id is not None:
            if not deferred_buy_id or stop_trigger_price is None or fee_reserve is None:
                raise ValueError("A deferred BUY only permits a protective SELL with a fee reserve")
            _validate_fee_reserve(fee_reserve)
        elif fee_reserve is not None:
            raise ValueError("A deferred fee reserve requires a deferred BUY")
        if candle_close >= 10**15:
            raise ValueError("The candle timestamp exceeds 15 digits")
        # Encode the strategy candle close or protective order timestamp as the Tokocrypto client ID.
        client_id = f"705{candle_close:015d}"

        with self._write() as connection:
            state = _read_state(connection)
            if not state.enabled or state.revision != expected_revision or candle_close <= state.enabled_since_ms:
                return None
            deferred = _deferred_buy(connection)
            if deferred is not None:
                if deferred.client_id != deferred_buy_id or fee_reserve is None:
                    return None
                state = _protective_state(connection, state, deferred, fee_reserve)
                if quantity * (1 + fee_reserve) > state.quantity:
                    return None
            elif deferred_buy_id is not None:
                return None
            if expected_position is not None and expected_position != (state.quantity, state.entry_cost, state.realized_pnl):
                return None
            if side == "BUY" and (
                state.buy_paused or candle_close <= state.buy_resumed_since_ms
                or state.daily_halted or price * quantity > state.order_limit
            ):
                return None
            if side == "SELL" and quantity > state.quantity:
                return None
            if connection.execute(
                "SELECT 1 FROM live_orders WHERE status = 'pending' OR candle_close >= ? LIMIT 1",
                (candle_close,),
            ).fetchone():
                return None
            if (
                side == "BUY" and state.max_daily_buy_orders is not None
                and _daily_buy_orders(connection, created_ms) >= state.max_daily_buy_orders
            ):
                return None
            if scalping_features is not None and not _pilot_buy_allowed(
                connection, state, price, quantity, candle_close, created_ms, _SCALPING_PILOT_FEE_RESERVE,
            ):
                return None
            if stop_trigger_price is not None and connection.execute(
                """
                SELECT 1 FROM live_stop_orders AS stop JOIN live_orders AS orders USING (client_id)
                WHERE orders.candle_close > ? LIMIT 1
                """,
                (created_ms - _STOP_ORDER_COOLDOWN_MS,),
            ).fetchone():
                return None
            if deferred_buy_id is not None:
                # The deferred foreign key lets the database verify this link before inserting the order.
                connection.execute(
                    "INSERT INTO live_deferred_sell_orders (client_id, buy_client_id) VALUES (?, ?)",
                    (client_id, deferred_buy_id),
                )
            connection.execute(
                """
                INSERT INTO live_orders (client_id, candle_close, created_ms, side, price, quantity)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (client_id, candle_close, created_ms, side, str(price), str(quantity)),
            )
            if decision is not None:
                _save_decision(connection, decision)
            if stop_trigger_price is not None:
                connection.execute(
                    "INSERT INTO live_stop_orders (client_id, stop_trigger_price) VALUES (?, ?)",
                    (client_id, str(stop_trigger_price)),
                )
            if scalping_features is not None:
                record_scalping_order(connection, client_id=client_id, buy_client_id=None, features=scalping_features)
            elif side == "SELL":
                scalp = latest_scalping_entry(connection)
                if scalp is not None and scalp.remaining_qty > _ZERO:
                    record_scalping_order(connection, client_id=client_id, buy_client_id=scalp.client_id, features=None)
            return _get_order(connection, client_id)

    def authorize_submission(
        self,
        order: LiveOrder,
        now_ms: int,
        *,
        expected_revision: int | None,
        fee_rate: Decimal,
        fee_reserve: Decimal,
        signal_ms: int | None,
    ) -> str:
        """Record a single submission intent if the reservation still passes the live gates."""
        _validate_fee_reserve(fee_reserve)
        if type(now_ms) is not int or now_ms < 0:
            raise ValueError("Submission time must be nonnegative")
        with self._write() as connection:
            row = connection.execute(_SELECT_ORDER + " WHERE orders.client_id = ?", (order.client_id,)).fetchone()
            if row is None:
                return "in_flight"
            saved = _read_order(row)
            if (
                saved.status != "pending" or saved.order_id is not None
                or (saved.side, saved.price, saved.quantity, saved.candle_close, saved.created_ms)
                != (order.side, order.price, order.quantity, order.candle_close, order.created_ms)
            ):
                return "in_flight"
            if _has_submission_intent(connection, saved.client_id):
                return "in_flight"

            state = _read_state(connection)
            blocked = not state.enabled or saved.candle_close <= state.enabled_since_ms or now_ms < saved.created_ms
            if saved.side == "BUY" and not blocked:
                blocked = (
                    state.buy_paused or saved.candle_close <= state.buy_resumed_since_ms or state.daily_halted
                    or (expected_revision is not None and state.revision != expected_revision)
                    or saved.price * saved.quantity * (1 + fee_reserve) > state.order_limit
                    or (state.max_daily_buy_orders is not None
                        and _daily_buy_orders(connection, now_ms) >= state.max_daily_buy_orders)
                )
                if not blocked and connection.execute(
                    "SELECT 1 FROM live_scalping_orders WHERE client_id = ?", (saved.client_id,),
                ).fetchone():
                    blocked = not _pilot_buy_allowed(
                        connection, state, saved.price, saved.quantity, saved.candle_close, now_ms, fee_reserve,
                    )
            if blocked:
                connection.execute("UPDATE live_orders SET status = 'rejected' WHERE client_id = ?", (saved.client_id,))
                return "blocked"

            armed = record_submission(
                connection, client_id=saved.client_id, sent_ms=now_ms, signal_ms=signal_ms, estimated_fee_rate=fee_rate,
            )
            return "allowed" if armed else "in_flight"

    def reject_unsent_order(self, client_id: str) -> bool:
        """Release a reservation without overwriting a possible venue submission."""
        with self._write() as connection:
            row = connection.execute(
                "SELECT status, order_id FROM live_orders WHERE client_id = ?", (client_id,),
            ).fetchone()
            if row is None or row["order_id"] is not None or row["status"] not in ("pending", "rejected"):
                return False
            if _has_submission_intent(connection, client_id):
                return False
            if row["status"] == "pending":
                connection.execute("UPDATE live_orders SET status = 'rejected' WHERE client_id = ?", (client_id,))
            return True

    def pending_order(self) -> LiveOrder | None:
        with closing(self._connect(read_only=True)) as connection:
            row = connection.execute(_SELECT_ORDER + " WHERE orders.status = 'pending'").fetchone()
            return _read_order(row) if row is not None else None

    def recent_orders(self, limit: int = 10) -> list[LiveOrder]:
        if limit < 0:
            raise ValueError("Order limit must not be negative")
        with closing(self._connect(read_only=True)) as connection:
            rows = connection.execute(_SELECT_ORDER + " ORDER BY orders.candle_close DESC LIMIT ?", (limit,))
            return [_read_order(row) for row in rows]

    def note_uncertain_submission(
        self, client_id: str, *, http_status: int | None, exchange_code: int | None
    ) -> None:
        if type(http_status) is not int or not 100 <= http_status <= 599:
            http_status = None
        if type(exchange_code) is not int or not -(2**31) <= exchange_code < 2**31:
            exchange_code = None
        with self._write() as connection:
            order = _get_order(connection, client_id)
            if order.status != "pending" or order.order_id is not None:
                return
            connection.execute(
                """
                INSERT INTO live_order_recovery (client_id, submission_http_status, submission_exchange_code)
                VALUES (?, ?, ?) ON CONFLICT(client_id) DO UPDATE SET
                    submission_http_status = COALESCE(live_order_recovery.submission_http_status,
                                                      excluded.submission_http_status),
                    submission_exchange_code = COALESCE(live_order_recovery.submission_exchange_code,
                                                        excluded.submission_exchange_code)
                """,
                (client_id, http_status, exchange_code),
            )

    def confirm_missing_order(
        self, client_id: str, checked_at_ms: int, *, grace_ms: int, min_confirmation_interval_ms: int
    ) -> bool:
        """Record corroborated exchange absence and release a reservation after a second check."""
        if (
            any(type(value) is not int for value in (checked_at_ms, grace_ms, min_confirmation_interval_ms))
            or checked_at_ms <= 0 or grace_ms < 0 or min_confirmation_interval_ms <= 0
        ):
            raise ValueError("Order recovery requires valid observation and interval times")
        with self._write() as connection:
            order = _get_order(connection, client_id)
            if (
                order.status != "pending" or order.order_id is not None
                or any(getattr(order, field) for field in _FILL_AMOUNT_FIELDS)
                or checked_at_ms - order.created_ms < grace_ms
            ):
                return False
            if order.first_missing_ms is None:
                connection.execute(
                    """
                    INSERT INTO live_order_recovery (client_id, first_missing_ms) VALUES (?, ?)
                    ON CONFLICT(client_id) DO UPDATE SET first_missing_ms = excluded.first_missing_ms
                    """,
                    (client_id, checked_at_ms),
                )
                return False
            if checked_at_ms - order.first_missing_ms < min_confirmation_interval_ms:
                return False
            connection.execute(
                "UPDATE live_order_recovery SET closed_without_record_ms = ? WHERE client_id = ?",
                (checked_at_ms, client_id),
            )
            # Reuse the ledger's terminal no-fill state. The recovery marker supplies the displayed status.
            connection.execute("UPDATE live_orders SET status = 'canceled' WHERE client_id = ?", (client_id,))
            return True

    def clear_missing_order_observation(self, client_id: str) -> None:
        with self._write() as connection:
            connection.execute(
                """
                UPDATE live_order_recovery SET first_missing_ms = NULL
                WHERE client_id = ? AND closed_without_record_ms IS NULL AND first_missing_ms IS NOT NULL
                """,
                (client_id,),
            )

    def remember_order_id(self, client_id: str, order_id: str) -> None:
        if not order_id:
            raise ValueError("The exchange order ID must not be empty")
        with self._write() as connection:
            order = _get_order(connection, client_id)
            if order.order_id == order_id:
                return
            if order.order_id is not None or order.status != "pending":
                raise ValueError("The exchange order ID conflicts with the recorded order")
            connection.execute("UPDATE live_orders SET order_id = ? WHERE client_id = ?", (order_id, client_id))
            connection.execute("UPDATE live_order_recovery SET first_missing_ms = NULL WHERE client_id = ?", (client_id,))

    def defer_buy_fees(
        self,
        client_id: str,
        *,
        order_id: str,
        status: str,
        executed_qty: Decimal,
        executed_quote: Decimal,
    ) -> None:
        """Release the venue reservation for an authenticated terminal BUY with unresolved fees."""
        if status not in {"filled", "canceled", "expired"} or not order_id or any(
            not value.is_finite() or value <= _ZERO for value in (executed_qty, executed_quote)
        ):
            raise ValueError("Deferred fees require a confirmed terminal BUY fill")

        with self._write() as connection:
            order = _get_order(connection, client_id)
            if (
                order.side != "BUY" or order.order_id not in (None, order_id)
                or executed_qty > order.quantity or (status == "filled" and executed_qty != order.quantity)
            ):
                raise ValueError("The confirmed fill contradicts the reserved BUY")
            if order.status != "pending":
                existing = connection.execute(
                    "SELECT 1 FROM live_buy_fee_deferrals WHERE client_id = ?", (client_id,),
                ).fetchone()
                if existing and (order.order_id, order.status, order.executed_qty, order.executed_quote) == (
                    order_id, status, executed_qty, executed_quote,
                ):
                    return
                raise ValueError("The confirmed fill contradicts the settled BUY")
            if _deferred_buy(connection) is not None:
                raise ValueError("An unresolved BUY already exists")

            connection.execute(
                """
                UPDATE live_orders SET order_id = ?, status = ?, executed_qty = ?, executed_quote = ? WHERE client_id = ?
                """,
                (order_id, status, str(executed_qty), str(executed_quote), client_id),
            )
            connection.execute("UPDATE live_order_recovery SET first_missing_ms = NULL WHERE client_id = ?", (client_id,))
            connection.execute("INSERT INTO live_buy_fee_deferrals (client_id) VALUES (?)", (client_id,))

    def finalize_deferred_buy_fees(
        self,
        client_id: str,
        *,
        order_id: str,
        status: str,
        executed_qty: Decimal,
        executed_quote: Decimal,
        commission_base: Decimal,
        commission_quote: Decimal,
        last_fill_ms: int | None = None,
    ) -> None:
        """Book the confirmed BUY and its protective SELL fills in execution order exactly once."""
        from .scalping_ai_live_data import record_scalping_settlement

        fees = (commission_base, commission_quote)
        if any(not fee.is_finite() or fee < _ZERO for fee in fees):
            raise ValueError("Final BUY fees must be finite and nonnegative")

        with self._write() as connection:
            order = _get_order(connection, client_id)
            deferral = connection.execute(
                "SELECT finalized FROM live_buy_fee_deferrals WHERE client_id = ?", (client_id,),
            ).fetchone()
            if deferral is None or (order.order_id, order.status, order.executed_qty, order.executed_quote) != (
                order_id, status, executed_qty, executed_quote,
            ):
                raise ValueError("The confirmed fees do not match the deferred BUY fill")
            if deferral["finalized"]:
                if fees != (order.commission_base, order.commission_quote):
                    raise ValueError("The confirmed fees contradict the finalized BUY")
                return
            if connection.execute(
                """
                SELECT 1 FROM live_deferred_sell_orders AS protective JOIN live_orders AS orders USING (client_id)
                WHERE protective.buy_client_id = ? AND orders.status = 'pending' LIMIT 1
                """,
                (client_id,),
            ).fetchone():
                raise ValueError("A protective SELL still awaits venue settlement")

            state = _with_fill(
                _read_state(connection), "BUY", order.executed_qty, order.executed_quote, commission_base, commission_quote,
            )
            state = _replay_deferred_sells(connection, state, client_id)
            connection.execute(
                "UPDATE live_orders SET commission_base = ?, commission_quote = ? WHERE client_id = ?",
                (str(commission_base), str(commission_quote), client_id),
            )
            connection.execute("UPDATE live_buy_fee_deferrals SET finalized = 1 WHERE client_id = ?", (client_id,))
            connection.execute(
                "UPDATE live_state SET quantity = ?, entry_cost = ?, realized_pnl = ? WHERE id = 1",
                (str(state.quantity), str(state.entry_cost), str(state.realized_pnl)),
            )
            record_scalping_settlement(connection, client_id, time_ns() // 1_000_000, last_fill_ms=last_fill_ms)

    def settle_order(
        self,
        client_id: str,
        *,
        order_id: str | None,
        status: str,
        executed_qty: Decimal,
        executed_quote: Decimal,
        commission_base: Decimal,
        commission_quote: Decimal,
        last_fill_ms: int | None = None,
    ) -> None:
        from .scalping_ai_live_data import record_scalping_settlement

        amounts = (executed_qty, executed_quote, commission_base, commission_quote)
        if status not in _TERMINAL or any(not value.is_finite() or value < _ZERO for value in amounts):
            raise ValueError("Settlement requires a terminal order status and nonnegative amounts")
        if not executed_qty and (any(amounts[1:]) or status == "filled"):
            raise ValueError("A no-fill result cannot have proceeds or commissions")
        if executed_qty and (not order_id or not executed_quote or status == "rejected"):
            raise ValueError("An executed order requires an exchange ID and positive execution amounts")

        with self._write() as connection:
            order = _get_order(connection, client_id)
            if order.order_id is not None and order_id not in (None, order.order_id):
                raise ValueError("Settlement conflicts with the exchange order ID")
            if order.status != "pending":
                if status != order.status or amounts != tuple(getattr(order, field) for field in _FILL_AMOUNT_FIELDS):
                    raise ValueError("Settlement conflicts with a completed order")
                return
            if executed_qty > order.quantity or (status == "filled" and executed_qty != order.quantity):
                raise ValueError("Executed quantity conflicts with the reserved order quantity")

            if not order.fee_accounting_pending:
                state = _with_fill(_read_state(connection), order.side, *amounts)
                connection.execute(
                    "UPDATE live_state SET quantity = ?, entry_cost = ?, realized_pnl = ? WHERE id = 1",
                    (str(state.quantity), str(state.entry_cost), str(state.realized_pnl)),
                )
            connection.execute(
                """
                UPDATE live_orders SET order_id = ?, status = ?, executed_qty = ?, executed_quote = ?,
                                       commission_base = ?, commission_quote = ?
                WHERE client_id = ?
                """,
                (order_id or order.order_id, status, *(str(value) for value in amounts), client_id),
            )
            record_scalping_settlement(connection, client_id, time_ns() // 1_000_000, last_fill_ms=last_fill_ms)

    def reconcile_filled_buy_fees(
        self,
        client_id: str,
        *,
        order_id: str,
        executed_qty: Decimal,
        executed_quote: Decimal,
        previous_commission_base: Decimal,
        previous_commission_quote: Decimal,
        commission_base: Decimal,
        commission_quote: Decimal,
        expected_position: tuple[Decimal, Decimal, Decimal],
        reconciled_ms: int,
    ) -> bool:
        """Apply confirmed additional fees on the latest filled buy once, preserving the original amounts."""
        from .scalping_ai_live_data import record_scalping_settlement

        previous = (previous_commission_base, previous_commission_quote)
        corrected = (commission_base, commission_quote)
        if (
            any(not amount.is_finite() or amount < _ZERO for amount in (*previous, *corrected))
            or not executed_qty.is_finite() or not executed_quote.is_finite()
            or commission_base >= executed_qty or executed_quote <= _ZERO
            or commission_base < previous_commission_base or commission_quote < previous_commission_quote
            or corrected == previous or not order_id
        ):
            raise ValueError("Fee reconciliation requires a positive fill and confirmed additional fees")

        with self._write() as connection:
            order = _get_order(connection, client_id)
            if order.fee_accounting_pending:
                raise ValueError("A deferred BUY requires its own fee finalization")
            if (order.side, order.status, order.order_id, order.executed_qty, order.executed_quote) != (
                "BUY", "filled", order_id, executed_qty, executed_quote,
            ) or type(reconciled_ms) is not int or reconciled_ms < order.created_ms:
                raise ValueError("The confirmed fill does not match the settled BUY order")

            recorded_fees = (order.commission_base, order.commission_quote)
            audit = connection.execute(
                """
                SELECT previous_commission_base, previous_commission_quote, commission_base, commission_quote
                FROM live_buy_fee_corrections WHERE client_id = ?
                """,
                (client_id,),
            ).fetchone()
            if audit is not None:
                if tuple(map(Decimal, audit)) == (*previous, *corrected) and recorded_fees == corrected:
                    return False
                raise ValueError("The requested fees conflict with the reconciled BUY order")
            if recorded_fees != previous or connection.execute(
                "SELECT 1 FROM live_orders WHERE status = 'pending' OR candle_close > ? LIMIT 1",
                (order.candle_close,),
            ).fetchone():
                raise ValueError("The recorded fees or latest order changed before reconciliation")

            state = _read_state(connection)
            if (
                (state.quantity, state.entry_cost, state.realized_pnl) != expected_position
                or state.quantity < executed_qty - previous_commission_base
                or state.entry_cost < executed_quote + previous_commission_quote
            ):
                raise ValueError("The managed position changed before fee reconciliation")

            quantity = state.quantity - (commission_base - previous_commission_base)
            entry_cost = state.entry_cost + (commission_quote - previous_commission_quote)
            connection.execute(
                "UPDATE live_orders SET commission_base = ?, commission_quote = ? WHERE client_id = ?",
                (str(commission_base), str(commission_quote), client_id),
            )
            connection.execute(
                "UPDATE live_state SET quantity = ?, entry_cost = ? WHERE id = 1",
                (str(quantity), str(entry_cost)),
            )
            connection.execute(
                """
                INSERT INTO live_buy_fee_corrections (client_id, reconciled_ms, previous_commission_base,
                                                     previous_commission_quote, commission_base, commission_quote)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (client_id, reconciled_ms, *(str(amount) for amount in (*previous, *corrected))),
            )
            record_scalping_settlement(connection, client_id, reconciled_ms)
            return True

    def orders_after(
        self, candle_close: int | None, *, initial_created_since: int, limit: int = 100
    ) -> list[LiveOrder]:
        if limit < 0:
            raise ValueError("Order limit must not be negative")
        with closing(self._connect(read_only=True)) as connection:
            if candle_close is None:
                rows = connection.execute(
                    _SELECT_ORDER + """
                    WHERE orders.created_ms >= ? OR orders.status = 'pending' OR deferral.finalized = 0
                       OR recovery.closed_without_record_ms >= ?
                    ORDER BY orders.candle_close LIMIT ?
                    """,
                    (initial_created_since, initial_created_since, limit),
                )
            else:
                rows = connection.execute(
                    _SELECT_ORDER + " WHERE orders.candle_close > ? ORDER BY orders.candle_close LIMIT ?",
                    (candle_close, limit),
                )
            return [_read_order(row) for row in rows]
