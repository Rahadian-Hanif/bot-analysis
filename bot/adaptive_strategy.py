"""Two paper portfolios sharing the pilot's signal, book and execution rules."""

import json
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal

from .forward_paper import (
    ForwardConfig, _MAX_SIGNAL_AGE_MS, _PORTFOLIO_DECIMALS, _Portfolio, _advance, _report_portfolio,
)
from .live_entry_cost import estimate_entry_cost
from .live_exchange import MarketSnapshot
from .live_store import SCALPING_PILOT_MAX_DAILY_BUYS
from .live_worker import FEE_RESERVE, JAKARTA, _size
from .scalping_store import MAX_HOLD_MINUTES, QUOTE_INTERVAL_SECONDS


HOLD_MS = MAX_HOLD_MINUTES * 60_000
_TRAIL = Decimal("0.0015")
_MOMENTUM_EXIT_BPS = -20
_BLOCKS = {
    "trend_down": "Tren 15 menit belum naik.",
    "trend_unavailable": "Data tren 15 menit belum lengkap.",
    "risk_or_size": "Batas risiko atau ukuran minimum order.",
    "cost_limit": "Biaya masuk melebihi batas.",
    "insufficient_depth": "Volume ask belum cukup.",
}


@dataclass(slots=True)
class Arm:
    portfolio: _Portfolio = field(default_factory=_Portfolio)
    last_signal_ms: int | None = None
    buy_signals: int = 0
    daily_buys: int = 0
    daily_loss_halts: int = 0
    trade_id: int | None = None
    opened_ms: int | None = None
    peak_bid: Decimal | None = None
    pending_exit: str | None = None
    comparison_ms: int | None = None
    comparison_net_usdt: str | None = None
    comparison_reason: str | None = None
    defer_until_ms: int | None = None

    @classmethod
    def decode(cls, data: str) -> "Arm":
        state = json.loads(data)
        portfolio = state.pop("portfolio")
        for key in _PORTFOLIO_DECIMALS:
            portfolio[key] = Decimal(portfolio[key])
        if state["peak_bid"] is not None:
            state["peak_bid"] = Decimal(state["peak_bid"])
        return cls(portfolio=_Portfolio(**portfolio), **state)

    def report(self) -> dict:
        return {
            **_report_portfolio(self.portfolio), "buy_signals": self.buy_signals,
            "daily_buys": self.daily_buys, "daily_loss_halts": self.daily_loss_halts,
            "open_position_ms": self.opened_ms, "pending_exit": self.pending_exit,
        }


def liquidation_net(portfolio: _Portfolio, market: MarketSnapshot, fee_rate: Decimal) -> Decimal | None:
    """Net P&L of the sellable lot only, with the same basis and depth as a paper SELL."""
    quantity = _size(portfolio.btc / (1 + FEE_RESERVE), market.bid, market)
    if not quantity or market.bid_quantity is None or market.bid_quantity < quantity:
        return None
    basis = portfolio.cost * quantity / portfolio.btc
    return market.bid * quantity * (1 - fee_rate) - basis


def _exit_reason(
    state: Arm, adaptive: bool, market: MarketSnapshot, config: ForwardConfig,
    now: int, signal: str, assessment: dict | None, max_hold_minutes: int | None,
    exit_policy: Callable[[str], str | None] | None = None,
) -> str | None:
    if state.opened_ms is None:
        return None
    if state.pending_exit:
        return state.pending_exit
    if max_hold_minutes is not None and now - state.opened_ms >= max_hold_minutes * 60_000:
        return f"Batas pegang {max_hold_minutes} menit."
    if exit_policy is not None:
        return exit_policy(signal)
    if signal == "SELL":
        return "Sinyal SELL SMA 9/21."
    if state.comparison_ms is not None:
        return None
    # Arm the trailing exit only after a profitable bid with sufficient volume.
    net = liquidation_net(state.portfolio, market, config.fee_rate)
    if net is not None and net > 0:
        state.peak_bid = max(state.peak_bid or market.bid, market.bid)
    trigger = None
    if state.peak_bid and market.bid <= state.peak_bid * (1 - _TRAIL):
        trigger = "Bid turun 0,15% dari puncak setelah biaya tertutup."
    elif assessment and assessment["signal_ms"] > state.opened_ms:
        if assessment["regime"] == "bearish" or assessment["momentum_bps"] <= _MOMENTUM_EXIT_BPS:
            trigger = "Tren melemah atau momentum 5 menit turun setidaknya 0,2%."
    if adaptive:
        return trigger
    # Observe the same exit on the pilot's position even for AI-rejected
    # entries. This hypothetical sale never changes cash or position size.
    if trigger and net is not None:
        state.comparison_ms = now
        state.comparison_net_usdt = str(net)
        state.comparison_reason = trigger
    return None


def _buy_block(
    state: Arm, adaptive: bool, config: ForwardConfig, now: int, trend_block: str | None,
    assessment: dict | None, max_hold_minutes: int,
) -> str | None:
    if trend_block:
        return _BLOCKS[trend_block]
    if state.opened_ms is not None:
        return "Posisi masih terbuka."
    if state.daily_buys >= SCALPING_PILOT_MAX_DAILY_BUYS:
        return "Batas BUY harian tercapai."
    if now >= config.ends_ms - max_hold_minutes * 60_000 - QUOTE_INTERVAL_SECONDS * 1000:
        return "Sisa periode kurang dari satu jendela posisi."
    if adaptive:
        if not assessment or assessment["signal_ms"] != state.last_signal_ms:
            return "Penilaian model untuk candle ini belum tersedia."
        if not assessment["admitted"]:
            return assessment["reason"]
    return None


def advance(
    state: Arm, name: str, config: ForwardConfig, market: MarketSnapshot, observed: int,
    signal_ms: int | None, signal: str, trend_block: str | None, assessment: dict | None,
    *, other_value: Decimal = Decimal(0), other_risk_pnl: Decimal = Decimal(0),
    max_hold_minutes: int | None = MAX_HOLD_MINUTES, entry_rejection: str | None = None,
    entry_window_minutes: int | None = None,
    exit_policy: Callable[[str], str | None] | None = None,
) -> dict | None:
    """Apply one quote. Automatic loss protection runs even without a new candle."""
    previous = state.portfolio
    day = datetime.fromtimestamp(observed / 1000, JAKARTA).date().isoformat()
    if day != previous.day:
        state.daily_buys = 0
    if (
        signal_ms is None or not config.started_ms <= signal_ms <= observed
        or observed - signal_ms > _MAX_SIGNAL_AGE_MS
        or state.last_signal_ms is not None and signal_ms <= state.last_signal_ms
    ):
        signal_ms, signal, trend_block = None, "HOLD", None
    else:
        state.last_signal_ms = signal_ms
    adaptive = name == "adaptive"
    exit_reason = _exit_reason(
        state, adaptive, market, config, observed, signal, assessment, max_hold_minutes, exit_policy,
    )
    buy_signal = signal == "BUY" or trend_block is not None
    entry = block = None
    filtered = False
    if buy_signal:
        state.buy_signals += 1
        # Paired paper exits may share an entry cutoff even when only one has a hard time cap.
        window = entry_window_minutes if entry_window_minutes is not None else (max_hold_minutes or 0)
        block = _buy_block(state, adaptive, config, observed, trend_block, assessment, window)
        if not block and not exit_reason:
            entry = estimate_entry_cost(
                bid=market.bid, ask=market.ask, fee_rate=config.fee_rate, slippage=config.slippage,
                max_rise_bps=config.max_rise_bps,
            )
            # The common cost cap takes precedence over an optional AI rejection.
            if entry_rejection and entry.within_limit:
                block, entry, filtered = entry_rejection, None, True
    action = "HOLD"
    if exit_reason:
        action = "SELL"
    elif entry:
        action = "BUY"
    portfolio, fill, decision = _advance(
        previous, config, market, "baseline", observed, signal_ms, action, None, entry,
        other_value=other_value, other_risk_pnl=other_risk_pnl,
    )
    if block:
        portfolio = replace(portfolio, skipped_buys=portfolio.skipped_buys + 1)
    state.portfolio = portfolio
    if portfolio.daily_halted and (not previous.daily_halted or previous.day != day):
        state.daily_loss_halts += 1

    event = {
        "observed_ms": observed, "signal_ms": signal_ms, "arm": name, "trade_id": state.trade_id,
        "price": None, "quantity": None, "realized_usdt": None,
        "probability": None, "estimated_net_usdt": None,
    }
    if adaptive and buy_signal and assessment and assessment["signal_ms"] == signal_ms:
        event.update(assessment=assessment, probability=assessment["probability"],
                     estimated_net_usdt=assessment["estimated_net_usdt"])
    if buy_signal:
        event.update(
            bid=str(market.bid), ask=str(market.ask),
            bid_quantity=str(market.bid_quantity) if market.bid_quantity is not None else None,
            ask_quantity=str(market.ask_quantity) if market.ask_quantity is not None else None,
        )
    stop_hit = previous.btc * market.bid * (1 - FEE_RESERVE) <= previous.cost * (1 - config.stop_loss)
    if fill is None:
        if state.opened_ms is not None:
            if portfolio.daily_halted:
                exit_reason = "Batas rugi harian tercapai."
            elif stop_hit:
                exit_reason = "Stop-loss tercapai."
        if exit_reason and not state.pending_exit:
            state.pending_exit = exit_reason
            return dict(event, action="WAIT", reason=exit_reason + " Menunggu bid dan volume yang cukup.")
        if buy_signal:
            reason = block or _BLOCKS.get(decision.code if decision else "", "Syarat BUY belum terpenuhi.")
            if filtered:
                event["block"] = "ai"
            return dict(event, action="SKIP", reason=reason)
        return None

    _, _, _, side, _, _, price, quantity, fee, asset, reason = fill
    event.update(action=side, price=price, quantity=quantity, fee=fee, fee_asset=asset)
    if side == "BUY":
        state.daily_buys += 1
        state.opened_ms = observed
        state.comparison_ms = state.comparison_net_usdt = state.comparison_reason = None
        reason = assessment["reason"] if adaptive else "SMA 9/21 naik dan tren 15 menit mendukung."
    else:
        if not portfolio.daily_halted and not stop_hit:
            reason = exit_reason or reason
        event["realized_usdt"] = str(portfolio.realized - previous.realized)
        if _size(portfolio.btc / (1 + FEE_RESERVE), market.bid, market):
            state.pending_exit = reason
        else:
            state.opened_ms = state.peak_bid = state.pending_exit = None
    return dict(event, reason=reason)
