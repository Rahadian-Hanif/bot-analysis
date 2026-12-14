"""Point-in-time BTC scalp features and labels from tagged live fills."""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal
from math import isfinite, log1p
from typing import TYPE_CHECKING

from .config import INTERVAL_MS

if TYPE_CHECKING:
    from .live_exchange import MarketSnapshot
    from .live_store import LiveStore


SCALPING_ORDER_SCHEMA = """
CREATE TABLE IF NOT EXISTS live_scalping_orders (
    client_id TEXT PRIMARY KEY REFERENCES live_orders(client_id),
    buy_client_id TEXT NOT NULL REFERENCES live_orders(client_id),
    signal_ms INTEGER NOT NULL CHECK (signal_ms > 0),
    observed_ms INTEGER CHECK (observed_ms >= signal_ms),
    features_json TEXT,
    settled_ms INTEGER CHECK (settled_ms >= signal_ms),
    CHECK (
        (client_id = buy_client_id AND observed_ms IS NOT NULL AND features_json IS NOT NULL)
        OR (client_id <> buy_client_id AND observed_ms IS NULL AND features_json IS NULL)
    )
)
"""
SCALPING_FEATURE_NAMES = (
    "sma_5m_gap_bps", "sma_15m_gap_bps", "spread_bps", "top_depth_imbalance", "log_min_depth_usdt",
)
_ZERO = Decimal(0)
_BPS = Decimal(10_000)
_MAX_SIGNAL_AGE_MS = 60_000
_DUST_FRACTION = Decimal("0.10")
_DUST_USDT = Decimal("0.80")
_FILL_STATUSES = ("filled", "canceled", "expired")


@dataclass(frozen=True, slots=True)
class ScalpingFeatures:
    signal_ms: int
    observed_ms: int
    values: tuple[float, ...]

    def __post_init__(self) -> None:
        if (
            type(self.signal_ms) is not int or type(self.observed_ms) is not int or self.signal_ms <= 0
            or (self.signal_ms + 1) % INTERVAL_MS["5m"]
            or not 0 <= self.observed_ms - self.signal_ms <= _MAX_SIGNAL_AGE_MS
            or len(self.values) != len(SCALPING_FEATURE_NAMES) or not all(isfinite(v) for v in self.values)
        ):
            raise ValueError("A scalp BUY needs verified features from its latest closed 5m candle and fresh quote.")


def scalping_features(
    signal_ms: int, observed_ms: int, market: "MarketSnapshot", fast_gap: Decimal, trend_gap: Decimal,
) -> ScalpingFeatures:
    """Capture only inputs available before entry; the gaps are expressed in basis points."""
    if (
        market.quote_expires_ms is None or observed_ms >= market.quote_expires_ms
        or market.bid_quantity is None or market.ask_quantity is None
        or not all(x.is_finite() for x in (market.bid, market.ask, market.bid_quantity, market.ask_quantity))
        or not _ZERO < market.bid <= market.ask
        or min(market.bid_quantity, market.ask_quantity) <= _ZERO
    ):
        raise ValueError("Scalping needs a current two-sided quote with displayed depth.")
    bid_value = market.bid * market.bid_quantity
    ask_value = market.ask * market.ask_quantity
    return ScalpingFeatures(signal_ms, observed_ms, (
        float(fast_gap), float(trend_gap), float((market.ask - market.bid) * _BPS / market.bid),
        float((bid_value - ask_value) / (bid_value + ask_value)), log1p(float(min(bid_value, ask_value))),
    ))


def record_scalping_order(
    connection: sqlite3.Connection, *, client_id: str, buy_client_id: str | None,
    features: ScalpingFeatures | None,
) -> None:
    """Tag a reservation in the same transaction as its insert, before venue submission."""
    order = connection.execute(
        "SELECT side, candle_close, created_ms FROM live_orders WHERE client_id = ?", (client_id,),
    ).fetchone()
    if order is None:
        raise ValueError("A scalp tag requires an order reservation.")
    side, signal_ms, created = order
    if side == "BUY":
        if (
            features is None or buy_client_id is not None
            or features.signal_ms != signal_ms or features.observed_ms > created
        ):
            raise ValueError("A scalp BUY requires its own pre-order signal features.")
        buy_client_id = client_id
    else:
        owner = connection.execute(
            """
            SELECT 1 FROM live_scalping_orders AS tag JOIN live_orders AS owner USING (client_id)
            WHERE tag.client_id = ? AND tag.buy_client_id = tag.client_id AND owner.side = 'BUY'
                AND CAST(owner.executed_qty AS NUMERIC) > 0 AND owner.candle_close < ?
            """,
            (buy_client_id, signal_ms),
        ).fetchone()
        if owner is None or features is not None:
            raise ValueError("A scalp SELL must reference its tagged, executed BUY.")
    connection.execute(
        """
        INSERT INTO live_scalping_orders (client_id, buy_client_id, signal_ms, observed_ms, features_json)
        VALUES (?, ?, ?, ?, ?)
        """,
        (client_id, buy_client_id, signal_ms, features.observed_ms if features else None,
         json.dumps(features.values, allow_nan=False) if features else None),
    )


def record_scalping_settlement(
    connection: sqlite3.Connection, client_id: str, settled_ms: int, *, last_fill_ms: int | None = None,
) -> None:
    """Persist tagged order accounting and verified fill timing in the settlement transaction."""
    if type(settled_ms) is not int or settled_ms <= 0:
        raise ValueError("An accounting timestamp must be positive.")
    tagged = connection.execute(
        """
        UPDATE live_scalping_orders
        SET settled_ms = MAX(?, signal_ms, COALESCE(settled_ms, 0))
        WHERE client_id = ?
        """,
        (settled_ms, client_id),
    ).rowcount
    if tagged and type(last_fill_ms) is int and 0 < last_fill_ms < 2**63:
        connection.execute(
            """
            INSERT INTO live_order_execution (client_id, last_fill_ms) VALUES (?, ?)
            ON CONFLICT (client_id) DO UPDATE SET
                last_fill_ms = MAX(excluded.last_fill_ms, COALESCE(live_order_execution.last_fill_ms, 0))
            """,
            (client_id, last_fill_ms),
        )


@dataclass(frozen=True, slots=True)
class ScalpingOpenBuy:
    client_id: str
    executed_qty: Decimal
    remaining_qty: Decimal
    opened_ms: int | None
    created_ms: int
    signal_ms: int
    has_sell: bool


def latest_scalping_entry(connection: sqlite3.Connection) -> ScalpingOpenBuy | None:
    """Get the latest executed BUY only if the global live position owner is the scalp."""
    row = connection.execute(
        """
        SELECT o.client_id, o.executed_qty, o.commission_base, trace.last_fill_ms,
               o.created_ms, o.candle_close
        FROM live_orders AS o
        JOIN live_scalping_orders AS tag ON tag.client_id = o.client_id AND tag.buy_client_id = o.client_id
        LEFT JOIN live_order_execution AS trace ON trace.client_id = o.client_id
        WHERE o.client_id = (
            SELECT client_id FROM live_orders
            WHERE side = 'BUY' AND CAST(executed_qty AS NUMERIC) > 0 ORDER BY candle_close DESC LIMIT 1
        )
        """,
    ).fetchone()
    if row is None:
        return None
    client_id, gross, fee, opened_ms, created_ms, signal_ms = row
    executed_qty = Decimal(gross)
    received = executed_qty - Decimal(fee)
    released = sum((Decimal(qty) + Decimal(base_fee) for qty, base_fee in connection.execute(
        """
        SELECT o.executed_qty, o.commission_base
        FROM live_orders AS o JOIN live_scalping_orders AS tag USING (client_id)
        WHERE tag.buy_client_id = ? AND o.side = 'SELL' AND CAST(o.executed_qty AS NUMERIC) > 0
        """,
        (client_id,),
    )), _ZERO)
    return ScalpingOpenBuy(client_id, executed_qty, max(_ZERO, received - released),
                           opened_ms, created_ms, signal_ms, bool(released))


@dataclass(frozen=True, slots=True)
class ScalpingOutcome:
    signal_ms: int
    closed_ms: int
    net_return_bps: Decimal
    net_usdt: Decimal
    features: tuple[float, ...]


def _confirmed_amounts(row: sqlite3.Row, cutoff_ms: int) -> tuple[Decimal, Decimal, Decimal, Decimal] | None:
    if (
        row["status"] not in _FILL_STATUSES or not row["order_id"]
        or row["fee_pending"] or row["settled_ms"] is None or row["settled_ms"] >= cutoff_ms
        or row["last_fill_ms"] is None or row["last_fill_ms"] >= cutoff_ms
        or row["trace_signal_ms"] != row["signal_ms"] or row["sent_ms"] is None
        or not row["created_ms"] <= row["sent_ms"] <= row["last_fill_ms"]
    ):
        return None
    qty, quote, base_fee, quote_fee = values = tuple(Decimal(row[key]) for key in (
        "executed_qty", "executed_quote", "commission_base", "commission_quote",
    ))
    if not all(v.is_finite() and v >= _ZERO for v in values) or not qty or not quote:
        return None
    if qty > Decimal(row["quantity"]) or quote_fee > quote or (row["side"] == "BUY" and base_fee >= qty):
        return None
    return values


def _closed_outcome(buy: sqlite3.Row, sells: list[sqlite3.Row], cutoff_ms: int) -> ScalpingOutcome | None:
    amounts = _confirmed_amounts(buy, cutoff_ms)
    if amounts is None:
        return None
    qty, quote, base_fee, quote_fee = amounts
    received = remaining = qty - base_fee
    # Allocate cost and proceeds only to the BTC attributable to this BUY.
    proceeds = _ZERO
    known_at = max(buy["settled_ms"], buy["last_fill_ms"])
    last_fill_ms = buy["last_fill_ms"]
    for sell in sells:
        amounts = _confirmed_amounts(sell, cutoff_ms)
        if amounts is None or sell["last_fill_ms"] < last_fill_ms:
            return None
        sold, sell_quote, sell_base_fee, sell_quote_fee = amounts
        debit = sold + sell_base_fee
        sale_price = sell_quote / sold
        # A small inherited residual may round into the sale, but a material
        # excess signals mixed positions and cannot be used as a model label.
        excess = max(_ZERO, debit - remaining)
        if excess > _DUST_FRACTION * received or excess * sale_price > _DUST_USDT:
            return None
        attributable = min(remaining, debit)
        proceeds += (sell_quote - sell_quote_fee) * (attributable / debit)
        remaining -= attributable
        last_fill_ms = sell["last_fill_ms"]
        known_at = max(known_at, sell["settled_ms"], last_fill_ms)
        if remaining <= _DUST_FRACTION * received and remaining * sale_price <= _DUST_USDT:
            basis = (quote + quote_fee) * ((received - remaining) / received)
            net = proceeds - basis
            features = ScalpingFeatures(buy["signal_ms"], buy["observed_ms"], tuple(json.loads(buy["features_json"])))
            return ScalpingOutcome(features.signal_ms, known_at, net * _BPS / basis, net, features.values)
    return None


def read_scalping_outcomes(store: "LiveStore", *, cutoff_ms: int) -> tuple[ScalpingOutcome, ...]:
    """Read immutable, settled strategy labels that were available before the training cutoff."""
    if type(cutoff_ms) is not int or cutoff_ms <= 0:
        raise ValueError("The training cutoff must be a positive timestamp.")
    if not store.path.is_file():
        return ()
    with closing(store._connect(read_only=True)) as connection:
        connection.execute("BEGIN")
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'live_scalping_orders'",
        ).fetchone() is None:
            return ()
        rows = list(connection.execute(
            """
            SELECT o.*, tag.buy_client_id, tag.signal_ms, tag.observed_ms, tag.features_json, tag.settled_ms,
                   trace.sent_ms, trace.last_fill_ms, trace.signal_ms AS trace_signal_ms,
                   COALESCE(deferral.finalized = 0, 0) AS fee_pending
            FROM live_orders AS o
            JOIN live_scalping_orders AS tag USING (client_id)
            LEFT JOIN live_order_execution AS trace USING (client_id)
            LEFT JOIN live_buy_fee_deferrals AS deferral ON deferral.client_id = tag.buy_client_id
            WHERE o.created_ms < ? AND CAST(o.executed_qty AS NUMERIC) > 0
            ORDER BY o.candle_close
            """,
            (cutoff_ms,),
        ))
    buys = {}
    sells = {}
    for row in rows:
        if row["side"] == "BUY":
            buys[row["client_id"]] = row
        else:
            sells.setdefault(row["buy_client_id"], []).append(row)
    outcomes = []
    for client_id, buy in buys.items():
        outcome = _closed_outcome(buy, sells.get(client_id, []), cutoff_ms)
        if outcome is not None:
            outcomes.append(outcome)
    return tuple(outcomes)
