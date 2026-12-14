"""Read after-fee labels for completed automatic BTC live positions."""

from collections import Counter
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass, replace
from decimal import Decimal

from .live_journal import _FILL_STATUSES, _LEDGER_USDT_PRECISION
from .live_store import _SELECT_ORDER, LiveOrder, LiveState, LiveStore, _read_order, _read_state, _with_fill
from .training_strategy import BPS, SIGNAL_MS


_ZERO = Decimal(0)
_MAX_DUST_FRACTION = Decimal("0.10")
_MAX_DUST_USDT = Decimal("0.80")
_PROTECTIVE_SELL_REASONS = frozenset({
    "Batas rugi harian tercapai. Bot mencoba menutup posisi.",
    "Harga mencapai pemicu stop loss.",
})


@dataclass(frozen=True, slots=True)
class LiveOutcome:
    signal_ms: int
    closed_ms: int
    net_return_bps: Decimal
    net_usdt: Decimal
    sold_fraction: Decimal


@dataclass(frozen=True, slots=True)
class LiveOutcomeBatch:
    outcomes: tuple[LiveOutcome, ...]
    excluded: dict[str, int]
    ledger_consistent: bool


@dataclass(frozen=True, slots=True)
class _Execution:
    order: LiveOrder
    decision_signal: str | None = None
    decision_action: str | None = None
    decision_reason: str | None = None
    trace_signal_ms: int | None = None
    sent_ms: int | None = None
    fill_ms: int | None = None
    correction_ms: int | None = None
    fees_were_deferred: bool = False
    scalping_pilot: bool = False

    def has_strategy_decision(self) -> bool:
        order = self.order
        if order.stop_trigger_price is not None:
            return order.side == "SELL" and order.candle_close == order.created_ms
        return (order.candle_close + 1) % SIGNAL_MS == 0 and self.decision_action == order.side and (
            self.decision_signal == order.side
            or (order.side == "SELL" and self.decision_reason in _PROTECTIVE_SELL_REASONS)
        )

    def has_confirmed_timing(self) -> bool:
        return (
            self.trace_signal_ms == self.order.candle_close
            and self.sent_ms is not None
            and self.fill_ms is not None
            and self.order.created_ms <= self.sent_ms <= self.fill_ms
        )


@dataclass(slots=True)
class _Position:
    signal_ms: int
    received_btc: Decimal
    initial_btc: Decimal
    last_fill_ms: int
    available_ms: int
    net_usdt: Decimal = _ZERO
    sold_cost_usdt: Decimal = _ZERO
    reason: str | None = None
    labeled: bool = False

    @property
    def exclusion(self) -> str:
        return self.reason or ("residual_exceeds_tolerance" if self.sold_cost_usdt else "position_unclosed")


def _small_remainder(quantity: Decimal, bought: Decimal, price: Decimal) -> bool:
    return quantity <= bought * _MAX_DUST_FRACTION and quantity * price <= _MAX_DUST_USDT


def _exclusion(execution: _Execution, cutoff_ms: int) -> str | None:
    order = execution.order
    if execution.scalping_pilot:
        return "scalping_pilot"
    if not execution.has_strategy_decision():
        return "non_strategy_buy" if order.side == "BUY" else "non_strategy_sell"
    if order.fee_accounting_pending:
        return "fees_pending"
    # The ledger does not persist when a deferred fee was finalized, or when
    # an initially missing order was confirmed. Their fill times alone do not
    # prove that an outcome was available at a past cutoff.
    if execution.fees_were_deferred or order.first_missing_ms is not None or not execution.has_confirmed_timing():
        return "unconfirmed_timing"
    if execution.fill_ms >= cutoff_ms:
        return "position_unclosed"
    if execution.correction_ms is not None and execution.correction_ms >= cutoff_ms:
        return "fees_pending"
    return None


def _replay(
    state: LiveState, executions: Iterable[_Execution], cutoff_ms: int,
) -> LiveOutcomeBatch:
    ledger = replace(state, quantity=_ZERO, entry_cost=_ZERO, realized_pnl=_ZERO)
    excluded: Counter[str] = Counter()
    outcomes = []
    position = None
    latest_correction_ms = 0
    consistent = True
    for execution in executions:
        order = execution.order
        if order.executed_qty == _ZERO:
            continue
        if (
            not all(value.is_finite() and value >= _ZERO for value in (
                order.executed_qty, order.executed_quote, order.commission_base, order.commission_quote,
            ))
            or order.executed_quote == _ZERO or order.executed_qty > order.quantity
        ):
            consistent = False
            break
        before = ledger
        settled = order.status in _FILL_STATUSES and not order.fee_accounting_pending
        if settled:
            try:
                ledger = _with_fill(
                    before, order.side, order.executed_qty, order.executed_quote,
                    order.commission_base, order.commission_quote,
                )
            except ValueError:
                consistent = False
                break
        elif order.status != "pending" and not order.fee_accounting_pending:
            consistent = False
            break
        if order.created_ms >= cutoff_ms:
            continue
        latest_correction_ms = max(latest_correction_ms, execution.correction_ms or 0)
        if order.side == "BUY":
            if position is not None and not position.labeled:
                excluded[position.exclusion] += 1
            received = ledger.quantity - before.quantity
            reason = _exclusion(execution, cutoff_ms)
            if reason is None and not settled:
                reason = "fees_pending"
            if reason is None and latest_correction_ms >= cutoff_ms:
                reason = "fees_pending"
            if reason is None and not _small_remainder(before.quantity, received, order.executed_quote / order.executed_qty):
                reason = "residual_exceeds_tolerance"
            position = _Position(
                order.candle_close, received, ledger.quantity, execution.fill_ms or 0,
                max(execution.fill_ms or 0, latest_correction_ms), reason=reason,
            )
        elif position is not None and not position.labeled and position.reason is None:
            # A small between-order remainder is normal because live sizing reserves
            # commission and rounds to lots. Aggregate only actual SELLs through the
            # first near-close, releasing their exact share of ledger cost basis.
            reason = _exclusion(execution, cutoff_ms)
            if reason is None and not settled:
                reason = "fees_pending"
            if reason is None and execution.fill_ms <= position.last_fill_ms:
                reason = "unconfirmed_timing"
            if reason is not None:
                position.reason = reason
            else:
                position.net_usdt += ledger.realized_pnl - before.realized_pnl
                position.sold_cost_usdt += before.entry_cost - ledger.entry_cost
                position.last_fill_ms = execution.fill_ms
                position.available_ms = max(position.available_ms, execution.fill_ms, latest_correction_ms)
                price = order.executed_quote / order.executed_qty
                if _small_remainder(ledger.quantity, position.received_btc, price) and position.sold_cost_usdt > _ZERO:
                    outcomes.append(LiveOutcome(
                        position.signal_ms, position.available_ms,
                        BPS * position.net_usdt / position.sold_cost_usdt, position.net_usdt,
                        (position.initial_btc - ledger.quantity) / position.initial_btc,
                    ))
                    position.labeled = True
        if not ledger.quantity:
            latest_correction_ms = 0

    if position is not None and not position.labeled:
        excluded[position.exclusion] += 1
    consistent = (
        consistent and ledger.quantity == state.quantity
        and abs(ledger.entry_cost - state.entry_cost) <= _LEDGER_USDT_PRECISION
        and abs(ledger.realized_pnl - state.realized_pnl) <= _LEDGER_USDT_PRECISION
    )
    if not consistent and outcomes:
        excluded["ledger_mismatch"] += len(outcomes)
        outcomes.clear()
    return LiveOutcomeBatch(tuple(outcomes), dict(excluded), consistent)


def read_live_outcomes(store: LiveStore, *, cutoff_ms: int) -> LiveOutcomeBatch:
    """Read one immutable snapshot of settled fills before a prospective fit cutoff.

    Manual orders still take part in ledger reconciliation. Training uses only
    verified strategy decisions, automatic protection, and known fill times.
    The small dust left at a near-close is never marked as cash or a fresh SELL.
    """
    if type(cutoff_ms) is not int or cutoff_ms <= 0:
        raise ValueError("A live-outcome cutoff must be a positive timestamp.")
    with closing(store._connect(read_only=True)) as connection:
        connection.execute("BEGIN")
        state = _read_state(connection)
        tagged_scalps = set()
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'live_scalping_orders'",
        ).fetchone():
            tagged_scalps = {row[0] for row in connection.execute("SELECT client_id FROM live_scalping_orders")}
        rows = connection.execute(
            f"""
            SELECT tracked.*, decisions.signal AS decision_signal, decisions.action AS decision_action,
                   decisions.reason AS decision_reason, trace.signal_ms AS trace_signal_ms, trace.sent_ms,
                   trace.last_fill_ms AS fill_ms, corrections.reconciled_ms AS correction_ms,
                   deferred.client_id IS NOT NULL AS fees_were_deferred
            FROM ({_SELECT_ORDER}) AS tracked
            LEFT JOIN live_decisions AS decisions ON decisions.candle_close = tracked.candle_close
            LEFT JOIN live_order_execution AS trace ON trace.client_id = tracked.client_id
            LEFT JOIN live_buy_fee_corrections AS corrections ON corrections.client_id = tracked.client_id
            LEFT JOIN live_buy_fee_deferrals AS deferred ON deferred.client_id = tracked.client_id
            WHERE CAST(tracked.executed_qty AS NUMERIC) > 0
            ORDER BY tracked.candle_close
            """
        )
        executions = []
        for row in rows:
            values = dict(row)
            metadata = {key: values.pop(key) for key in (
                "decision_signal", "decision_action", "decision_reason", "trace_signal_ms",
                "sent_ms", "fill_ms", "correction_ms", "fees_were_deferred",
            )}
            metadata["scalping_pilot"] = values["client_id"] in tagged_scalps
            executions.append(_Execution(_read_order(values), **metadata))
    return _replay(state, executions, cutoff_ms)
