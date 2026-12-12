"""Attribute recorded live SELL profit and loss to price movement and fees."""

from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from decimal import Decimal

from .live_journal import JournalFill, _LEDGER_USDT_PRECISION, _amount
from .live_store import LiveState, _with_fill


_ZERO = Decimal(0)
_HUNDRED = Decimal(100)
_ATTRIBUTION_FIELDS = (
    "average_buy_usdt", "gross_pnl_usdt", "entry_fees_usdt", "exit_fees_usdt", "net_pnl_usdt",
    "entry_spread_bps", "entry_spread_coverage_pct",
)


@dataclass(frozen=True, slots=True)
class _SellAmounts:
    average_buy_usdt: Decimal
    gross_pnl_usdt: Decimal
    entry_fees_usdt: Decimal
    exit_fees_usdt: Decimal
    net_pnl_usdt: Decimal
    entry_spread_bps: Decimal | None
    entry_spread_coverage_pct: Decimal


def _sell_row(fill: JournalFill, amounts: _SellAmounts | None) -> dict:
    order = fill.order
    values = asdict(amounts) if amounts is not None else dict.fromkeys(_ATTRIBUTION_FIELDS)
    return {
        "order_id": order.order_id, "client_id": order.client_id, "status": order.status,
        "reason": fill.reason or ("Stop-loss intrakandle." if order.stop_trigger_price is not None else None),
        "created_ms": order.created_ms, "filled_ms": fill.filled_ms,
        "quantity_btc": _amount(order.executed_qty),
        "average_sell_usdt": _amount(order.executed_quote / order.executed_qty),
        **{key: _amount(value) for key, value in values.items()},
    }


def attribution_report(
    state: LiveState,
    fills: Iterable[JournalFill],
    *,
    entry_spreads: Mapping[str, Decimal],
    now_ms: int,
    limit: int = 20,
) -> dict:
    """Use the bot's average basis for each settled SELL and validate it against the ledger."""
    replayed = replace(state, quantity=_ZERO, entry_cost=_ZERO, realized_pnl=_ZERO)
    price_basis = entry_fee_basis = known_spread_btc = spread_weight = _ZERO
    sales: list[tuple[JournalFill, _SellAmounts | None]] = []
    pending_fee_sells = 0
    complete = True
    for fill in sorted(fills, key=lambda entry: entry.order.candle_close):
        order = fill.order
        if not fill.has_execution:
            if order.executed_qty and order.status != "pending":
                complete = False
            continue
        if order.fee_accounting_pending:
            pending_fee_sells += order.side == "SELL"
            continue

        try:
            updated = _with_fill(
                replayed, order.side, order.executed_qty, order.executed_quote, order.commission_base,
                order.commission_quote,
            )
        except ValueError:
            complete = False
            if order.side == "SELL":
                sales.append((fill, None))
            continue

        average = order.executed_quote / order.executed_qty
        base_fee_value = order.commission_base * average
        if order.side == "BUY":
            price_basis += order.executed_quote - base_fee_value
            entry_fee_basis += order.commission_quote + base_fee_value
            spread = entry_spreads.get(order.client_id)
            if spread is not None and spread.is_finite() and spread >= _ZERO:
                received = order.executed_qty - order.commission_base
                known_spread_btc += received
                spread_weight += received * spread
        else:
            debit = order.executed_qty + order.commission_base
            released_basis = price_basis * debit / replayed.quantity if updated.quantity else price_basis
            entry_fees = entry_fee_basis * debit / replayed.quantity if updated.quantity else entry_fee_basis
            exit_fees = base_fee_value + order.commission_quote
            gross = order.executed_quote + base_fee_value - released_basis
            net = updated.realized_pnl - replayed.realized_pnl
            if abs(gross - entry_fees - exit_fees - net) > _LEDGER_USDT_PRECISION:
                complete = False
            sales.append((fill, _SellAmounts(
                price_basis / replayed.quantity, gross, entry_fees, exit_fees, net,
                spread_weight / known_spread_btc if known_spread_btc else None,
                min(_HUNDRED, known_spread_btc / replayed.quantity * _HUNDRED),
            )))
            price_basis -= released_basis
            entry_fee_basis -= entry_fees
            fraction_remaining = updated.quantity / replayed.quantity
            known_spread_btc *= fraction_remaining
            spread_weight *= fraction_remaining
        replayed = updated

    consistent = (
        complete and replayed.quantity == state.quantity
        and abs(replayed.entry_cost - state.entry_cost) <= _LEDGER_USDT_PRECISION
        and abs(replayed.realized_pnl - state.realized_pnl) <= _LEDGER_USDT_PRECISION
    )
    amounts = [sale for _, sale in sales if sale is not None] if consistent else []
    totals = {
        key: _amount(sum((getattr(sale, key) for sale in amounts), _ZERO)) if consistent else None
        for key in ("gross_pnl_usdt", "entry_fees_usdt", "exit_fees_usdt", "net_pnl_usdt")
    }
    fee_flips = sum(
        sale.gross_pnl_usdt > _LEDGER_USDT_PRECISION and sale.net_pnl_usdt < -_LEDGER_USDT_PRECISION for sale in amounts
    )
    return {
        "generated_ms": now_ms, "consistent": consistent, "ledger_realized_pnl_usdt": _amount(state.realized_pnl),
        "pending_fee_sells": pending_fee_sells,
        "summary": {"sell_count": len(sales), **totals,
                    "profit_before_fees_loss_after_count": fee_flips if consistent else None},
        "sells": [
            _sell_row(fill, sale if consistent else None) for fill, sale in reversed(sales[-limit:])
        ] if limit else [],
    }
