"""Measure historical returns at fixed times after every paper BUY signal."""

from collections.abc import Sequence
from decimal import Decimal
from statistics import median

from .config import Settings
from .strategy import ZERO, analyze
from .training_market import TrainingBar
from .training_strategy import BAR_MS, BPS, SIGNAL_MS, _completed_groups, _signal_history, _validate_bars


_HORIZON_MINUTES = (45, 120, 240)


def audit_buy_horizons(bars: Sequence[TrainingBar], settings: Settings, start_ms: int, end_ms: int) -> dict:
    """Value each eligible BUY at the exact future open using the paper fee convention."""
    _validate_bars(bars)
    first_open = bars[0].open_ms
    if (
        type(start_ms) is not int or type(end_ms) is not int
        or not first_open <= start_ms < end_ms <= bars[-1].open_ms + BAR_MS
        or start_ms % BAR_MS or end_ms % BAR_MS
    ):
        raise ValueError("The BUY audit window must align to available five-minute bars.")
    histories = _signal_history(_completed_groups(bars, SIGNAL_MS), settings.slow_ma)
    if start_ms - start_ms % SIGNAL_MS not in histories:
        raise ValueError("Not enough completed candles to audit the first BUY signal.")

    fee, adjustment = settings.fee_rate, settings.slippage
    funds = (settings.initial_quote, settings.trade_quote, settings.max_position_quote)
    if any(not amount.is_finite() or not 0 <= amount < 1 for amount in (fee, adjustment)):
        raise ValueError("The BUY audit fees and price adjustment must be between 0% and 100%, exclusive of 100%.")
    if any(not amount.is_finite() or amount <= ZERO for amount in funds):
        raise ValueError("The BUY audit requires a positive paper order budget.")
    budget = min(funds)
    buy_factor = (1 + adjustment) * (1 + fee)
    sell_factor = (1 - adjustment) * (1 - fee)
    entries = [
        (opened_ms, bars[(opened_ms - first_open) // BAR_MS].open_price * buy_factor)
        for opened_ms, history in histories.items()
        if start_ms <= opened_ms < end_ms and analyze(history, settings.fast_ma, settings.slow_ma).signal == "BUY"
    ]

    horizons = []
    for minutes in _HORIZON_MINUTES:
        horizon_ms = minutes * 60_000
        returns = []
        for opened_ms, buy_cost in entries:
            target_ms = opened_ms + horizon_ms
            if target_ms >= end_ms:
                continue
            exit_open = bars[(target_ms - first_open) // BAR_MS].open_price
            returns.append((exit_open * sell_factor - buy_cost) / buy_cost)
        eligible = len(returns)
        breakeven = sum(result >= ZERO for result in returns)
        median_return = median(returns) if returns else None
        horizons.append({
            "minutes": minutes, "eligible_signals": eligible, "breakeven_count": breakeven,
            "breakeven_pct": Decimal(breakeven) * 100 / eligible if eligible else None,
            "median_net_bps": median_return * BPS if median_return is not None else None,
            "median_net_usdt": median_return * budget if median_return is not None else None,
        })
    return {"buy_signals": len(entries), "horizons": horizons}
