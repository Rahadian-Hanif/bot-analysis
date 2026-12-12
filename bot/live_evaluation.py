"""Compare settled live fills to matched paper decisions without writing either ledger."""

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .config import INTERVAL_MS
from .live_store import LiveOrder, LiveStore
from .store import read_status


_MAX_ORDERS = 200
_MAX_ROWS = 50
_ZERO = Decimal(0)


@dataclass(frozen=True, slots=True)
class PaperFill:
    price: Decimal
    fee_per_btc: Decimal | None


def _amount(value: str | None, *, allow_zero: bool = False) -> Decimal | None:
    if value is None:
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        return None
    if not number.is_finite() or number < 0 or (not allow_zero and number == 0):
        return None
    return number


def _paper_fills(path: str, candle_closes: set[int]) -> dict[tuple[int, str], PaperFill] | None:
    if not candle_closes:
        return {}
    try:
        status = read_status(path)
        if status["symbol"] != "BTC/USDT" or status["interval"] not in INTERVAL_MS:
            return None
        # The paper ledger indexes candle_open. Derive those keys from the recorded interval.
        width = INTERVAL_MS[status["interval"]]
        opens = [close - width + 1 for close in candle_closes]
        placeholders = ",".join("?" for _ in opens)
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
            rows = connection.execute(
                f"""SELECT candle_close, action, fill_price, fill_quantity, fee FROM decisions
                    WHERE candle_open IN ({placeholders}) AND action IN ('BUY', 'SELL')""",
                opens,
            ).fetchall()
    except sqlite3.Error:
        return None

    result = {}
    for close, side, raw_price, raw_quantity, raw_fee in rows:
        price = _amount(raw_price)
        quantity = _amount(raw_quantity)
        fee = _amount(raw_fee, allow_zero=True)
        if close in candle_closes and price is not None:
            fee_per_btc = fee / quantity if fee is not None and quantity is not None else None
            result[close, side] = PaperFill(price, fee_per_btc)
    return result


def _quote(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _compare_fill(order: LiveOrder, paper: PaperFill | None) -> dict:
    price = order.executed_quote / order.executed_qty
    live_fee = order.commission_quote + order.commission_base * price
    paper_fee = None
    slippage_bps = None
    if paper is not None:
        if paper.fee_per_btc is not None:
            paper_fee = paper.fee_per_btc * order.executed_qty
        price_difference = price - paper.price if order.side == "BUY" else paper.price - price
        slippage_bps = price_difference / paper.price * 10_000
    return {
        "client_id": order.client_id,
        "candle_close": order.candle_close,
        "side": order.side,
        "executed_qty_btc": _quote(order.executed_qty),
        "live_price_usdt": _quote(price),
        "paper_price_usdt": _quote(paper.price if paper else None),
        "live_fee_usdt": _quote(live_fee),
        "paper_fee_usdt": _quote(paper_fee),
        "slippage_bps": _quote(slippage_bps),
    }


def _matched_realized(
    fills: list[LiveOrder], paper_fills: dict[tuple[int, str], PaperFill]
) -> tuple[int, Decimal, Decimal]:
    quantity = matched_qty = live_cost = paper_cost = live_pnl = paper_pnl = _ZERO
    closes = 0
    for order in reversed(fills):
        paper = paper_fills.get((order.candle_close, order.side)) if order.stop_trigger_price is None else None
        fee = paper.fee_per_btc if paper else None
        if order.side == "BUY":
            net_qty = order.executed_qty - order.commission_base
            quantity += net_qty
            if paper is not None and fee is not None:
                matched_qty += net_qty
                live_cost += order.executed_quote + order.commission_quote
                paper_cost += (paper.price + fee) * net_qty
            continue

        debit = order.executed_qty + order.commission_base
        if quantity <= 0 or debit > quantity:
            # A prefix with unknown starting inventory has no comparable cost basis.
            return 0, _ZERO, _ZERO
        closed_fraction = debit / quantity
        if matched_qty > 0 and paper is not None and fee is not None:
            comparable_fraction = matched_qty / quantity
            live_proceeds = order.executed_quote - order.commission_quote
            # Match the BTC removed from inventory, including any live commission charged in BTC.
            paper_proceeds = debit * (paper.price - fee)
            live_pnl += live_proceeds * comparable_fraction - live_cost * closed_fraction
            paper_pnl += paper_proceeds * comparable_fraction - paper_cost * closed_fraction
            closes += 1
        # Even if the sale had no paper fill, remove its consumed acquisition basis.
        keep = 1 - closed_fraction
        quantity -= debit
        matched_qty *= keep
        live_cost *= keep
        paper_cost *= keep
    return closes, live_pnl, paper_pnl


def live_evaluation(store: LiveStore, paper_path: str) -> dict:
    recent = store.recent_orders(_MAX_ORDERS + 1)
    truncated = len(recent) > _MAX_ORDERS
    fills = [
        order for order in recent[:_MAX_ORDERS]
        if order.status != "pending" and not order.fee_accounting_pending
        and order.executed_qty > 0 and order.executed_quote > 0
    ]
    paper = _paper_fills(paper_path, {order.candle_close for order in fills if order.stop_trigger_price is None})
    matches = paper or {}
    rows = [
        _compare_fill(order, matches.get((order.candle_close, order.side)) if order.stop_trigger_price is None else None)
        for order in fills
    ]
    matched_count = sum(row["paper_price_usdt"] is not None for row in rows)
    count, live_pnl, paper_pnl = (0, _ZERO, _ZERO) if truncated else _matched_realized(fills, matches)
    realized = store.snapshot().realized_pnl
    has_realized = realized != 0 or any(order.side == "SELL" for order in fills)
    return {
        "symbol": "BTC/USDT",
        "live_realized_pnl_usdt": _quote(realized) if has_realized else None,
        "matched_live_pnl_usdt": _quote(live_pnl) if count else None,
        "matched_paper_pnl_usdt": _quote(paper_pnl) if count else None,
        "comparable_closes": count,
        "live_fills": len(rows),
        "matched_fills": matched_count,
        "unmatched_fills": len(rows) - matched_count,
        "missing_paper_fees": sum(row["paper_price_usdt"] is not None and row["paper_fee_usdt"] is None for row in rows),
        "window_start_ms": fills[-1].candle_close if fills else None,
        "window_end_ms": fills[0].candle_close if fills else None,
        "history_truncated": truncated,
        "paper_available": paper is not None if fills else None,
        "orders": rows[:_MAX_ROWS],
    }
