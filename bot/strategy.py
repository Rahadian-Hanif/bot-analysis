from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from typing import Sequence

from .config import Settings
from .market import Candle
from .store import PaperState


ZERO = Decimal(0)


@dataclass(frozen=True)
class Analysis:
    signal: str
    fast_ma_value: Decimal
    slow_ma_value: Decimal


@dataclass(frozen=True)
class Decision:
    state: PaperState
    analysis: Analysis
    action: str
    reason: str
    equity: Decimal
    fill_price: Decimal | None = None
    fill_quantity: Decimal | None = None
    fee: Decimal | None = None

    @property
    def signal(self) -> str:
        return self.analysis.signal


def analyze(prices: Sequence[Decimal], fast: int, slow: int) -> Analysis:
    previous_fast = sum(prices[-fast - 1 : -1], ZERO)
    previous_slow = sum(prices[-slow - 1 : -1], ZERO)
    fast_total = sum(prices[-fast:], ZERO)
    slow_total = sum(prices[-slow:], ZERO)
    previous_diff = previous_fast * slow - previous_slow * fast
    current_diff = fast_total * slow - slow_total * fast
    if previous_diff <= 0 < current_diff:
        signal = "BUY"
    elif previous_diff >= 0 > current_diff:
        signal = "SELL"
    else:
        signal = "HOLD"
    return Analysis(signal, fast_total / fast, slow_total / slow)


def decide(
    state: PaperState,
    candle: Candle,
    prices: Sequence[Decimal],
    settings: Settings,
) -> Decision:
    analysis = analyze(prices, settings.fast_ma, settings.slow_ma)
    signal = analysis.signal
    sell_price = candle.close * (1 - settings.slippage)
    liquidation_value = state.quantity * sell_price * (1 - settings.fee_rate)
    equity = state.cash + liquidation_value
    day = datetime.fromtimestamp(candle.close_time / 1000, timezone.utc).date().isoformat()
    if state.day != day or state.day_start_equity is None:
        state = replace(state, day=day, day_start_equity=equity)
    state = replace(state, last_candle_open=candle.open_time)
    loss_floor = state.day_start_equity - settings.max_daily_loss_quote

    exit_reason = None
    if equity <= loss_floor:
        exit_reason = "daily_loss_limit"
    elif state.quantity > 0 and liquidation_value <= state.entry_cost * (1 - settings.stop_loss):
        exit_reason = "stop_loss"
    elif signal == "SELL":
        exit_reason = "bearish_crossover"

    if exit_reason and state.quantity > 0:
        fee = state.quantity * sell_price * settings.fee_rate
        closed = replace(state, cash=equity, quantity=ZERO, entry_cost=ZERO)
        return Decision(closed, analysis, "SELL", exit_reason, equity, sell_price, state.quantity, fee)
    if equity <= loss_floor:
        return Decision(state, analysis, "HOLD", "daily_loss_limit", equity)
    if signal != "BUY":
        reason = "no_open_position" if signal == "SELL" else "no_crossover"
        return Decision(state, analysis, "HOLD", reason, equity)
    if state.quantity > 0:
        return Decision(state, analysis, "HOLD", "position_already_open", equity)

    budget = min(state.cash, settings.trade_quote, settings.max_position_quote)
    if budget <= 0:
        return Decision(state, analysis, "HOLD", "insufficient_cash", equity)

    buy_price = candle.close * (1 + settings.slippage)
    fee = budget * settings.fee_rate / (1 + settings.fee_rate)
    quantity = (budget - fee) / buy_price
    remaining_cash = state.cash - budget
    position_value = quantity * sell_price * (1 - settings.fee_rate)
    projected_equity = remaining_cash + position_value
    if projected_equity <= loss_floor:
        return Decision(state, analysis, "HOLD", "entry_would_breach_daily_loss_limit", equity)
    if position_value <= budget * (1 - settings.stop_loss):
        return Decision(state, analysis, "HOLD", "entry_would_breach_stop_loss", equity)
    opened = replace(state, cash=remaining_cash, quantity=quantity, entry_cost=budget)
    return Decision(opened, analysis, "BUY", "bullish_crossover", projected_equity, buy_price, quantity, fee)
