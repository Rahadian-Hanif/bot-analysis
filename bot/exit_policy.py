"""Paired BTC SELL policies for the independent paper trial and rejected BUY replays."""

from dataclasses import replace
from decimal import Decimal
from functools import partial

from .adaptive_strategy import Arm, liquidation_net
from .forward_paper import ForwardConfig
from .hold_arms import execute_variant
from .live_exchange import MarketSnapshot


MINUTES = (15, 30, 60, 120, 180, 240)
VARIANTS = tuple(
    (minutes, trend, ai, adaptive)
    for minutes in MINUTES
    for trend in ("strict", "dynamic")
    for ai in (False, True)
    for adaptive in (False, True)
)
TRAIL_START_USDT = Decimal("0.002")
TRAIL_DROP = Decimal("0.0015")
GRACE_MS = 15 * 60_000


def _adaptive_exit(
    arm: Arm, market: MarketSnapshot, observed: int, fee_rate: Decimal,
    trend_up: bool | None, signal: str,
) -> str | None:
    # Called after signal freshness, pending SELL and the hard hold cap are checked.
    # Risk exits still run in the common executor on every quote.
    net = liquidation_net(arm.portfolio, market, fee_rate)
    if arm.defer_until_ms is not None:
        if observed >= arm.defer_until_ms:
            return "Batas tunda SELL 15 menit tercapai."
        if trend_up is not True:
            return "Tren 15 menit tidak lagi mendukung penundaan SELL."
        if net is None:
            return "Volume bid tidak cukup untuk melanjutkan penundaan SELL."
        if net > 0:
            return "Posisi kembali untung setelah biaya selama penundaan SELL."
        return None

    if net is not None and net >= TRAIL_START_USDT:
        arm.peak_bid = max(arm.peak_bid or market.bid, market.bid)
    if arm.peak_bid and market.bid <= arm.peak_bid * (1 - TRAIL_DROP):
        return "Bid turun 0,15% dari puncak setelah laba bersih mencapai 0,002 USDT."
    if signal == "SELL":
        if trend_up is True and net is not None and net < 0:
            arm.defer_until_ms = observed + GRACE_MS
        else:
            return "Sinyal SELL SMA 9/21."
    return None


def advance_exit(
    arm: Arm, variant: tuple[int, str, bool, bool], config: ForwardConfig,
    market: MarketSnapshot, observed: int, signal_ms: int | None, signal: str,
    trend_block: str | None, assessment: dict | None, trend_up: bool | None,
) -> dict | None:
    """Apply a single validated book to an isolated arm. Never postpone protective exits."""
    if variant not in VARIANTS:
        raise ValueError("Unknown BTC exit variant.")
    minutes, trend, ai, adaptive = variant
    # The common executor reserves its own maximum hold and one polling interval.
    # Keep the final four hours free of new entries for all 48 variants.
    cutoff = config.ends_ms - (MINUTES[-1] - minutes) * 60_000
    window = replace(config, ends_ms=max(config.started_ms + 1, cutoff))
    policy = partial(_adaptive_exit, arm, market, observed, config.fee_rate, trend_up) if adaptive else None
    previous_deadline = arm.defer_until_ms
    event = execute_variant(
        arm, (minutes, trend, ai), window, market, observed, signal_ms, signal, trend_block, assessment,
        exit_policy=policy,
    )
    if event is None:
        if previous_deadline is not None or arm.defer_until_ms is None:
            return None
        arm.defer_until_ms = min(arm.defer_until_ms, arm.opened_ms + minutes * 60_000)
        event = {
            "action": "DEFER", "reason": "SELL SMA ditunda karena posisi rugi dan tren 15 menit masih naik.",
            "signal_ms": signal_ms, "observed_ms": observed, "trade_id": arm.trade_id,
            "hold_minutes": minutes, "trend": trend, "ai": ai, "neighbors": 0,
            "price": None, "quantity": None, "realized_usdt": None,
            "probability": None, "estimated_net_usdt": None,
        }
    if event["action"] in {"SELL", "WAIT", "BUY"}:
        arm.defer_until_ms = None
    arm_name = f"{minutes}-{trend}-{'ai' if ai else 'plain'}-{'adaptive' if adaptive else 'sma'}"
    event.update(arm=arm_name, adaptive_sell=adaptive, defer_until_ms=arm.defer_until_ms)
    return event
