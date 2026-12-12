"""Describe ledger balances and reconciliation progress without changing the trading state."""

from collections.abc import Sequence
from decimal import Decimal

from .live_exchange import MarketSnapshot
from .live_store import LiveOrder, LiveState
from .live_worker import FEE_RESERVE, MISSING_ORDER_GRACE_MS, _size


_ZERO = Decimal(0)


def _amount(value: Decimal | None) -> str | None:
    return format(value, "f") if value is not None else None


def _finding(code: str, message: str, *, warning: bool = False) -> dict:
    return {"code": code, "message": message, "severity": "warning" if warning else "info"}


def _order_report(order: LiveOrder, now_ms: int) -> dict:
    if order.fee_accounting_pending:
        fee_status = "pending"
    elif order.status == "pending":
        fee_status = "unknown"
    else:
        fee_status = "confirmed" if order.executed_qty > _ZERO else "none"

    reason = None
    if order.status == "pending":
        if order.first_missing_ms is not None:
            reason = "Order belum ditemukan di riwayat Tokocrypto. Worker akan memeriksa ulang."
        elif order.order_id is None:
            reason = "ID Tokocrypto belum tercatat. Worker menunggu konfirmasi status order."
        else:
            reason = "ID Tokocrypto tercatat. Worker masih menunggu status final dan biaya terkait."
    elif order.fee_accounting_pending:
        reason = "Fill sudah tercatat. Pembukuan posisi menunggu rekonsiliasi biaya yang terkait."
    elif order.closed_without_record_ms is not None:
        reason = "Catatan order ditutup oleh bot setelah pengecekan riwayat Tokocrypto."

    return {
        "side": order.side, "order_id": order.order_id, "client_id": order.client_id,
        "source": "ledger", "status": order.status, "created_ms": order.created_ms,
        "age_seconds": max(0, now_ms - order.created_ms) // 1000,
        "quantity_btc": _amount(order.quantity), "executed_btc": _amount(order.executed_qty),
        "fee_status": fee_status, "fee_btc": _amount(order.commission_base) if fee_status == "confirmed" else None,
        "fee_usdt": _amount(order.commission_quote) if fee_status == "confirmed" else None, "reason": reason,
    }


def _position_report(
    quantity: Decimal, free_btc: Decimal | None, market: MarketSnapshot | None, *, provisional: bool,
) -> dict:
    status, sellable = "unknown", None
    if not provisional and quantity == _ZERO:
        status, sellable = "flat", _ZERO
    elif not provisional and market is not None:
        supported_minimum = max(market.quantity_min, market.min_notional / market.bid) + market.quantity_step
        capacity = _size(quantity / (1 + FEE_RESERVE), market.bid, market)
        if capacity > _ZERO:
            status = "managed"
            if free_btc is not None:
                sellable = capacity if free_btc >= quantity else _ZERO
        elif _size(supported_minimum, market.bid, market) > _ZERO:
            status, sellable = "dust", _ZERO
    return {
        "status": status, "sellable_btc": _amount(sellable),
        "min_btc": _amount(market.quantity_min) if market is not None else None,
        "min_notional_usdt": _amount(market.min_notional) if market is not None else None,
        "bid_usdt": _amount(market.bid) if market is not None else None,
    }


def reconciliation_report(
    state: LiveState,
    orders: Sequence[LiveOrder],
    *,
    now_ms: int,
    free_btc: Decimal | None = None,
    locked_btc: Decimal | None = None,
    account_observed_ms: int | None = None,
    market: MarketSnapshot | None = None,
    comparison_provisional: bool = False,
) -> dict:
    """Compare a confirmed local ledger with a separately observed spot balance."""
    if market is not None and (market.quote_expires_ms is None or now_ms >= market.quote_expires_ms or market.bid <= 0):
        market = None
    has_balance = (
        account_observed_ms is not None and 0 < account_observed_ms <= now_ms
        and free_btc is not None and free_btc.is_finite() and free_btc >= _ZERO
        and locked_btc is not None and locked_btc.is_finite() and locked_btc >= _ZERO
    )
    free = free_btc if has_balance else None
    locked = locked_btc if has_balance else None
    total = free + locked if free is not None and locked is not None else None
    spot = {
        "status": "available" if has_balance else "unavailable",
        "observed_ms": account_observed_ms if has_balance else None,
        "free_btc": _amount(free), "locked_btc": _amount(locked), "total_btc": _amount(total),
    }

    pending = [order for order in orders if order.status == "pending"]
    fees_pending = any(order.fee_accounting_pending for order in orders)
    position = _position_report(state.quantity, free, market, provisional=bool(pending) or fees_pending or comparison_provisional)
    findings = []
    if pending:
        aged = any(now_ms - order.created_ms >= MISSING_ORDER_GRACE_MS for order in pending)
        message = "Order masih menunggu rekonsiliasi worker."
        if aged:
            message = "Order sudah menunggu setidaknya 10 menit dan masih direkonsiliasi worker."
        findings.append(_finding("pending_order", message, warning=True))
    if fees_pending:
        findings.append(_finding(
            "fees_pending", "Biaya fill belum lengkap. Posisi di buku bot masih menunggu pembukuan final.", warning=True,
        ))
    if comparison_provisional:
        findings.append(_finding("ledger_changed", "Buku bot berubah saat saldo dibaca. Perbandingan ini bersifat sementara."))

    if free is None or total is None:
        findings.append(_finding("account_unavailable", "Saldo spot belum dapat diverifikasi."))
    elif not comparison_provisional and not fees_pending:
        if free < state.quantity and any(order.side == "SELL" for order in pending):
            findings.append(_finding("pending_sell_balance", "Selisih saldo bebas dapat terkait dengan SELL yang masih diverifikasi."))
        elif total < state.quantity:
            findings.append(_finding("total_below_ledger", "Total BTC spot yang terbaca lebih kecil dari posisi di buku bot.", warning=True))
        elif free < state.quantity:
            findings.append(_finding("free_below_ledger", "Saldo BTC bebas yang terbaca belum cukup untuk posisi di buku bot.", warning=True))
        elif total > state.quantity and not any(order.side == "BUY" for order in pending):
            findings.append(_finding("spot_excess", "Total BTC dari API baca melebihi posisi yang tercatat di buku bot."))

    if position["status"] == "dust":
        findings.append(_finding("dust", "Sisa BTC di buku bot di bawah ukuran jual minimum pada bid saat ini."))
    elif state.quantity > _ZERO and market is None:
        findings.append(_finding("market_unavailable", "Aturan jual dan bid terbaru belum dapat diverifikasi."))

    if any(item["severity"] == "warning" for item in findings):
        status = "attention"
    elif not has_balance or position["status"] == "unknown":
        status = "unavailable"
    else:
        status = "healthy"
    return {
        "generated_ms": now_ms, "status": status, "account": spot, "position": position,
        "ledger": {
            "position_btc": _amount(state.quantity), "entry_cost_usdt": _amount(state.entry_cost),
            "pending_order_btc": _amount(sum((order.quantity for order in pending), _ZERO)),
            "source_updated_ms": state.heartbeat_ms, "buy_paused": state.buy_paused,
        },
        "orders": [_order_report(order, now_ms) for order in orders], "findings": findings,
    }
