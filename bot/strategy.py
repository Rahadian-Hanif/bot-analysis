from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from typing import Sequence

from .config import Settings
from .market import Candle
from .store import PaperState


ZERO = Decimal(0)


@dataclass(frozen=True)
class Decision:
    state: PaperState
    signal: str
    action: str
    reason: str
    equity: Decimal
    fill_price: Decimal | None = None
    fill_quantity: Decimal | None = None
    fee: Decimal | None = None


def crossover(prices: Sequence[Decimal], fast: int, slow: int) -> str:
    previous_diff = sum(prices[-fast - 1 : -1]) * slow - sum(prices[-slow - 1 : -1]) * fast
    current_diff = sum(prices[-fast:]) * slow - sum(prices[-slow:]) * fast
    if previous_diff <= 0 < current_diff:
        return "BUY"
    if previous_diff >= 0 > current_diff:
        return "SELL"
    return "HOLD"


def decide(
    state: PaperState,
    candle: Candle,
    prices: Sequence[Decimal],
    settings: Settings,
) -> Decision:
    signal = crossover(prices, settings.fast_ma, settings.slow_ma)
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
        return Decision(closed, signal, "SELL", exit_reason, equity, sell_price, state.quantity, fee)
    if equity <= loss_floor:
        return Decision(state, signal, "HOLD", "daily_loss_limit", equity)
    if signal != "BUY":
        reason = "no_open_position" if signal == "SELL" else "no_crossover"
        return Decision(state, signal, "HOLD", reason, equity)
    if state.quantity > 0:
        return Decision(state, signal, "HOLD", "position_already_open", equity)

    budget = min(state.cash, settings.trade_quote, settings.max_position_quote)
    if budget <= 0:
        return Decision(state, signal, "HOLD", "insufficient_cash", equity)

    buy_price = candle.close * (1 + settings.slippage)
    fee = budget * settings.fee_rate / (1 + settings.fee_rate)
    quantity = (budget - fee) / buy_price
    remaining_cash = state.cash - budget
    position_value = quantity * sell_price * (1 - settings.fee_rate)
    projected_equity = remaining_cash + position_value
    if projected_equity <= loss_floor:
        return Decision(state, signal, "HOLD", "entry_would_breach_daily_loss_limit", equity)
    if position_value <= budget * (1 - settings.stop_loss):
        return Decision(state, signal, "HOLD", "entry_would_breach_stop_loss", equity)
    opened = replace(state, cash=remaining_cash, quantity=quantity, entry_cost=budget)
    return Decision(opened, signal, "BUY", "bullish_crossover", projected_equity, buy_price, quantity, fee)
