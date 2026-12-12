"""Reconstruct a display-only position journal from the bot's settled fills."""

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from decimal import Decimal

from .live_store import LiveOrder, LiveState, _with_fill


_ZERO = Decimal(0)
_LEDGER_USDT_PRECISION = Decimal("0.0000000000000001")
_FILL_STATUSES = frozenset({"filled", "expired", "canceled"})


@dataclass(frozen=True, slots=True)
class JournalFill:
    order: LiveOrder
    reason: str | None = None
    filled_ms: int | None = None

    @property
    def displayed_ms(self) -> int:
        return self.filled_ms if self.filled_ms is not None else self.order.created_ms

    @property
    def has_execution(self) -> bool:
        return self.order.status in _FILL_STATUSES and self.order.executed_qty > _ZERO


@dataclass(slots=True)
class _Position:
    first: JournalFill
    carry_in_btc: Decimal
    carry_in_cost: Decimal
    remaining_btc: Decimal
    remaining_cost: Decimal
    rows: list[tuple[JournalFill, Decimal | None]] = field(default_factory=list)
    last_sell: JournalFill | None = None
    closed: bool = False
    carried_at: JournalFill | None = None


def _amount(value: Decimal | None) -> str | None:
    return format(value, "f") if value is not None else None


def _order_row(fill: JournalFill, realized: Decimal | None) -> dict:
    order = fill.order
    fee_status = "none"
    if order.fee_accounting_pending or order.status == "pending":
        fee_status = "pending"
    elif fill.has_execution:
        fee_status = "confirmed"
    reason = fill.reason or ("Stop-loss intrakandle." if order.stop_trigger_price is not None else None)
    return {
        "order_id": order.order_id, "client_id": order.client_id, "side": order.side,
        "status": order.status, "created_ms": order.created_ms, "filled_ms": fill.filled_ms, "reason": reason,
        "quantity_btc": _amount(order.quantity), "executed_btc": _amount(order.executed_qty),
        "quote_usdt": _amount(order.executed_quote),
        "fill_price_usdt": _amount(order.executed_quote / order.executed_qty if fill.has_execution else None),
        "fee_btc": _amount(order.commission_base) if fee_status == "confirmed" else None,
        "fee_usdt": _amount(order.commission_quote) if fee_status == "confirmed" else None,
        "fee_status": fee_status, "partial_fill": fill.has_execution and order.executed_qty < order.quantity,
        "realized_pnl_usdt": _amount(realized),
    }


def _position_row(position: _Position, *, consistent: bool) -> dict:
    executions = [fill.order for fill, _ in position.rows if fill.has_execution]
    buys = [order for order in executions if order.side == "BUY"]
    sells = [order for order in executions if order.side == "SELL"]
    bought = sum((order.executed_qty for order in buys), _ZERO)
    sold = sum((order.executed_qty for order in sells), _ZERO)
    buy_quote = sum((order.executed_quote for order in buys), _ZERO)
    sell_quote = sum((order.executed_quote for order in sells), _ZERO)
    fees_pending = any(fill.order.fee_accounting_pending for fill, _ in position.rows)
    if not consistent:
        status = "unreconciled"
    elif fees_pending:
        status = "fees_pending"
    elif position.closed:
        status = "closed"
    elif position.carried_at is not None:
        status = "carried"
    elif position.last_sell is not None:
        status = "partially_sold"
    else:
        status = "open"
    opened = position.first if position.first.order.side == "BUY" else None
    closed = position.last_sell if position.closed and consistent else None
    carried = position.carried_at if consistent else None
    usable_remaining = consistent and not fees_pending
    amounts = {
        "remaining_btc": position.remaining_btc if usable_remaining else None,
        "remaining_cost_usdt": position.remaining_cost if usable_remaining else None,
        "carry_in_btc": position.carry_in_btc if consistent else None,
        "carry_in_cost_usdt": position.carry_in_cost if consistent else None,
        "bought_btc": bought, "sold_btc": sold,
        "average_buy_usdt": buy_quote / bought if bought else None,
        "average_sell_usdt": sell_quote / sold if sold else None,
        "fee_btc": None if fees_pending else sum((order.commission_base for order in executions), _ZERO),
        "fee_usdt": None if fees_pending else sum((order.commission_quote for order in executions), _ZERO),
        "realized_pnl_usdt": sum((delta for _, delta in position.rows if delta is not None), _ZERO)
        if consistent and not fees_pending else None,
    }
    return {
        "position_id": position.first.order.client_id, "status": status,
        "opened_ms": opened.displayed_ms if opened else None, "opened_at_order_time": bool(opened and opened.filled_ms is None),
        "closed_ms": closed.displayed_ms if closed else None, "closed_at_order_time": bool(closed and closed.filled_ms is None),
        "carried_ms": carried.displayed_ms if carried else None, "fees_pending": fees_pending,
        "pending_order": any(fill.order.status == "pending" for fill, _ in position.rows),
        **{key: _amount(value) for key, value in amounts.items()},
        "orders": [_order_row(fill, delta if consistent else None) for fill, delta in position.rows],
    }


def position_journal(state: LiveState, fills: Iterable[JournalFill], *, now_ms: int, limit: int = 20) -> dict:
    """Use ledger accounting and show realized amounts only when the journal reconciles."""
    replayed = replace(state, quantity=_ZERO, entry_cost=_ZERO, realized_pnl=_ZERO)
    positions = []
    pending_orders = []
    current = None
    complete = True
    for fill in sorted(fills, key=lambda entry: entry.order.candle_close):
        order = fill.order
        if not fill.has_execution:
            if order.status == "pending":
                if current is None:
                    pending_orders.append(_order_row(fill, None))
                else:
                    current.rows.append((fill, None))
            elif order.executed_qty:
                complete = False
            continue

        if (
            current is not None and current.last_sell is not None and replayed.quantity > _ZERO
            and order.side == "BUY"
        ):
            current.carried_at = fill
            current = None
        if current is None:
            current = _Position(fill, replayed.quantity, replayed.entry_cost, replayed.quantity, replayed.entry_cost)
            positions.append(current)
        if order.fee_accounting_pending:
            current.rows.append((fill, None))
            continue

        try:
            updated = _with_fill(
                replayed, order.side, order.executed_qty, order.executed_quote, order.commission_base, order.commission_quote,
            )
        except ValueError:
            complete = False
            current.rows.append((fill, None))
            continue
        delta = updated.realized_pnl - replayed.realized_pnl if order.side == "SELL" else None
        current.rows.append((fill, delta))
        current.remaining_btc, current.remaining_cost = updated.quantity, updated.entry_cost
        if order.side == "SELL":
            current.last_sell = fill
            if updated.quantity == _ZERO:
                current.closed = True
                current = None
        replayed = updated

    consistent = (
        complete and replayed.quantity == state.quantity
        and abs(replayed.entry_cost - state.entry_cost) <= _LEDGER_USDT_PRECISION
        and abs(replayed.realized_pnl - state.realized_pnl) <= _LEDGER_USDT_PRECISION
    )
    return {
        "generated_ms": now_ms, "consistent": consistent, "positions_count": len(positions),
        "ledger": {
            "position_btc": _amount(state.quantity), "entry_cost_usdt": _amount(state.entry_cost),
            "realized_pnl_usdt": _amount(state.realized_pnl),
        },
        "positions": [_position_row(position, consistent=consistent) for position in reversed(positions[-limit:])] if limit else [],
        "pending_orders": pending_orders,
    }
