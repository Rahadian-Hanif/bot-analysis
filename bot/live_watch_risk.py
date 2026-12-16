"""Read-only, WIB-aligned view of the live BTC worker's risk limits."""

import os
from contextlib import closing
from datetime import datetime
from decimal import Decimal

from .config import Settings
from .live_store import (
    SCALPING_PILOT_MAX_DAILY_BUYS, SCALPING_PILOT_MAX_DAILY_LOSS, SCALPING_PILOT_MAX_ORDER,
    LiveState, LiveStore, _daily_buy_orders, _read_state,
)
from .live_worker import FEE_RESERVE, JAKARTA, ZERO
from .scalping_store import QUOTE_INTERVAL_SECONDS


_QUOTE_MAX_AGE_MS = 3 * QUOTE_INTERVAL_SECONDS * 1000


def effective_limits(state: LiveState, settings: Settings) -> dict:
    mode = os.getenv("LIVE_SCALPING_PILOT", "off").strip().lower()
    if mode not in {"off", "collect"}:
        raise ValueError("LIVE_SCALPING_PILOT must be off or collect")
    order = state.order_limit
    loss = state.daily_loss_limit(settings.max_daily_loss_quote)
    buys = state.max_daily_buy_orders
    if mode == "collect":
        order = min(order, SCALPING_PILOT_MAX_ORDER)
        loss = min(loss, SCALPING_PILOT_MAX_DAILY_LOSS)
        buys = SCALPING_PILOT_MAX_DAILY_BUYS if buys is None else min(buys, SCALPING_PILOT_MAX_DAILY_BUYS)
    return {
        "pilot": mode == "collect", "order_limit_usdt": format(order, "f"),
        "max_daily_loss_usdt": format(loss, "f"), "max_daily_buy_orders": buys,
    }


def _amount(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def risk_report(
    store: LiveStore, settings: Settings, now: int, *, bid: Decimal | None, quote_ms: int | None,
) -> dict:
    with closing(store._connect(read_only=True)) as db:
        db.execute("BEGIN")
        state = _read_state(db)
        used = _daily_buy_orders(db, now)
        pending = db.execute(
            """SELECT EXISTS(SELECT 1 FROM live_orders WHERE status='pending')
                   OR EXISTS(SELECT 1 FROM live_buy_fee_deferrals WHERE finalized=0)"""
        ).fetchone()[0]
        stop = db.execute("SELECT status,checked_ms,bid FROM live_stop_state WHERE id=1").fetchone()

    limits = effective_limits(state, settings)
    cap = limits["max_daily_buy_orders"]
    today = datetime.fromtimestamp(now / 1000, JAKARTA).date().isoformat()
    reference_ready = state.day == today and state.day_start_equity is not None
    halted = state.day == today and state.daily_halted
    interval = min(settings.poll_seconds, QUOTE_INTERVAL_SECONDS) if limits["pilot"] else settings.poll_seconds
    if pending:
        status = "pending"
    elif not state.enabled:
        status = "disabled"
    elif (state.activity_state == "offline" or state.heartbeat_ms is None
          or not 0 <= now - state.heartbeat_ms <= 3 * interval * 1000):
        status = "stale"
    elif state.activity_state == "error":
        status = "error"
    elif halted:
        status = "halted"
    elif state.buy_paused:
        status = "paused"
    else:
        status = "active"

    # An order price copied into a pending stop record is not a fresh market bid.
    if (quote_ms is None or not 0 <= now - quote_ms <= _QUOTE_MAX_AGE_MS
            or bid is None or not bid.is_finite() or bid <= ZERO):
        bid = quote_ms = None
    fresh_stop = (stop is not None and stop["status"] != "pending" and stop["bid"] is not None
                  and 0 <= now - stop["checked_ms"] <= _QUOTE_MAX_AGE_MS)
    if fresh_stop and (quote_ms is None or stop["checked_ms"] >= quote_ms):
        bid, quote_ms = Decimal(stop["bid"]), stop["checked_ms"]
    dust = bool(state.quantity and not pending and fresh_stop and stop["status"] == "dust")
    exposure = daily = headroom = remaining = None
    if not pending and (bid is not None or not state.quantity):
        exposure = state.quantity * bid if state.quantity else ZERO
    reliable = status not in {"pending", "stale", "error"}
    if reliable and reference_ready and exposure is not None:
        # Mirror the worker's conservative reserve, not a simulated fee or cash balance.
        equity = state.realized_pnl + exposure * (1 - FEE_RESERVE) - state.entry_cost
        daily = equity - state.day_start_equity
        headroom = ZERO if halted else max(ZERO, Decimal(limits["max_daily_loss_usdt"]) + daily)
    if status in {"paused", "disabled", "halted"} or headroom == ZERO:
        remaining = 0
    elif reliable and cap is not None:
        remaining = max(0, cap - used)

    return {
        **limits, "status": status, "heartbeat_ms": state.heartbeat_ms, "reference_ready": reference_ready,
        "configured_max_daily_buy_orders": state.max_daily_buy_orders, "daily_buy_orders": used,
        "remaining_buys": remaining, "daily_pnl_usdt": _amount(daily), "loss_headroom_usdt": _amount(headroom),
        "exposure_usdt": _amount(exposure), "quantity_btc": _amount(state.quantity), "dust": dust,
        "bid": _amount(bid), "quote_ms": quote_ms, "stop_loss_pct": _amount(settings.stop_loss * 100),
    }
