"""Shared paper and live constraints. No I/O or order submission."""

import os
from dataclasses import replace
from decimal import Decimal

from .adaptive_model import assess
from .forward_paper import ForwardConfig
from .horizon_model import forecasts
from .live_exchange import MarketSnapshot
from .live_store import SCALPING_DUST_FRACTION, SCALPING_DUST_MAX_USDT
from .live_worker import FEE_RESERVE, _size


ZERO = Decimal(0)
RECOVERY_LIMIT = Decimal("0.005")


def enabled() -> bool:
    return os.getenv("LIVE_MULTI_OPPORTUNITIES", "off").strip().lower() == "on"


def recovery_ok(net: Decimal | None, basis: Decimal) -> bool:
    return bool(net is not None and net.is_finite() and basis.is_finite()
                and basis > 0 and -RECOVERY_LIMIT * basis <= net <= 0)


def safe_size(book: MarketSnapshot, budget: Decimal, stop_loss: Decimal) -> Decimal:
    """Enforce the original two-sided size, fee reserve, and sellability at the stop tick."""
    if (not budget.is_finite() or not 0 < budget <= 8 or not 0 < book.bid <= book.ask
            or not book.ask_quantity or not book.bid_quantity or book.price_tick <= 0):
        return ZERO
    size = _size(budget / (book.ask * (1 + FEE_RESERVE)), book.ask, book)
    if not size or size > min(book.ask_quantity, book.bid_quantity):
        return ZERO
    net_qty = size * (1 - FEE_RESERVE)
    factor = 1 - min(stop_loss, Decimal("0.03"))
    at_stop = book.bid * factor
    if at_stop < book.price_min:
        return ZERO
    at_stop -= (at_stop - book.price_min) % book.price_tick
    for price in (at_stop, book.bid):
        sell = _size(net_qty / (1 + FEE_RESERVE), price, book)
        # A coarse lot step can strand a remainder larger than the ledger permits.
        residual = size - sell
        if (not sell or residual > net_qty * SCALPING_DUST_FRACTION
                or residual * price > SCALPING_DUST_MAX_USDT):
            return ZERO
    if net_qty * book.bid * (1 - FEE_RESERVE) <= size * book.ask * factor:
        return ZERO
    return size


def sized_limit(book: MarketSnapshot, cap: Decimal, stop_loss: Decimal) -> Decimal:
    """Never increase the cap. When either side is thin leave room for fee reserve."""
    if not cap.is_finite() or not 0 < cap <= 8 or not book.ask_quantity or not book.bid_quantity:
        return ZERO
    if safe_size(book, cap, stop_loss):
        return cap
    limit = min(cap, book.ask * min(book.ask_quantity, book.bid_quantity))
    return limit if limit < cap and safe_size(book, limit, stop_loss) else ZERO


def opportunity(model, estimator, horizons, history, cfg: ForwardConfig, book: MarketSnapshot) -> dict:
    """Preserve 15m admissions. A longer horizon must pass its own net, trend and cost tests."""
    limit = sized_limit(book, cfg.order_limit, cfg.stop_loss)
    sized = replace(cfg, order_limit=limit) if limit else cfg
    base = assess(model, history, sized, book, scanner_estimator=estimator)
    longer = forecasts(horizons, history, sized, book) if horizons else []
    fields = ("neighbors", "probability", "estimated_net_usdt", "volatility_ok", "admitted", "reason")
    current = dict(minutes=15, **{key: base[key] for key in fields})
    options = [current, *longer]
    selected = current
    if not current["admitted"]:
        passed = [f for f in longer if f["admitted"]]
        if passed:
            selected = max(passed, key=lambda f: f["estimated_net_usdt"])
    result = {**base, **{k: selected[k] for k in fields}, "horizon_minutes": selected["minutes"],
              "order_limit_usdt": str(limit), "forecasts": options}
    if not limit:
        result.update(admitted=False, reason="Volume atau lot tidak cukup untuk BUY dan SELL saat stop-loss.")
    elif result["admitted"]:
        result["reason"] = f"Estimasi bersih {selected['minutes']} menit lolos. Batas BUY {limit.normalize():f} USDT."
    return result
