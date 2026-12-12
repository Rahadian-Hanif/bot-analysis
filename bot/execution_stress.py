"""Stress a historical paper strategy with deterministic execution conditions."""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import Decimal

from .config import Settings
from .store import PaperState
from .strategy import Decision, ZERO, decide
from .training_market import TrainingBar
from .training_strategy import (
    BAR_MS, BPS, SIGNAL_MS, _completed_groups, _marked_equity, _opening_candle, _signal_history, _validate_bars,
)


_ORDER_LIMIT = Decimal("8")


@dataclass(frozen=True, slots=True)
class _Scenario:
    key: str
    label: str
    spread_bps: int = 2
    extra_fee_bps: int = 0
    delay_bars: int = 0
    fill_pct: int = 100
    partial_every: int | None = None

    def fill_fraction(self, timestamp_ms: int) -> Decimal:
        if self.partial_every and timestamp_ms // BAR_MS % self.partial_every == 1:
            return Decimal(self.fill_pct) / 100
        return Decimal(1)


_SCENARIOS = (
    _Scenario("reference", "Acuan"),
    _Scenario("wide_spread", "Spread melebar", spread_bps=12),
    _Scenario("higher_fee", "Biaya naik", extra_fee_bps=10),
    _Scenario("delayed", "Order terlambat", delay_bars=1),
    _Scenario("partial", "Fill parsial", fill_pct=60, partial_every=2),
    _Scenario("combined", "Gabungan", spread_bps=12, extra_fee_bps=10, delay_bars=1, fill_pct=60, partial_every=2),
)


def _settle(previous: PaperState, decision: Decision, fraction: Decimal) -> PaperState:
    """Scale only the fill; preserve the clock and risk reference from the decision."""
    next_state = decision.state
    if fraction == 1:
        return next_state
    return replace(
        next_state,
        cash=previous.cash + (next_state.cash - previous.cash) * fraction,
        quantity=previous.quantity + (next_state.quantity - previous.quantity) * fraction,
        entry_cost=previous.entry_cost + (next_state.entry_cost - previous.entry_cost) * fraction,
    )


def _replay(
    bars: Sequence[TrainingBar], histories: dict[int, tuple[Decimal, ...]], settings: Settings,
    scenario: _Scenario, accepted_signals: frozenset[int] | None,
) -> dict[str, Decimal | int]:
    neutral = (Decimal(1),) * (settings.slow_ma + 1)
    protective_sell = (*neutral[:-1], Decimal("0.5"))
    state = PaperState(settings.initial_quote, ZERO, ZERO, None, None, None)
    equity = peak = settings.initial_quote
    drawdown = ZERO
    filled_orders = partial_fills = completed_trades = 0
    pending: tuple[str, tuple[Decimal, ...]] | None = None

    for bar in bars:
        opening = _opening_candle(bar)
        before_fill = _marked_equity(state, bar.open_price, settings)
        if pending is not None:
            side, original_history = pending
            pending = None
            # Preserve the original trigger at arrival. Recheck eligibility and the BUY budget
            # using the then-current opening quote instead of the earlier price.
            decision = decide(state, opening, original_history, settings)
            fraction = scenario.fill_fraction(bar.open_ms) if decision.action == side else ZERO
        else:
            history = histories.get(bar.open_ms, neutral)
            decision = decide(state, opening, history, settings)
            fraction = ZERO
            blocked_buy = (
                decision.action == "BUY" and accepted_signals is not None and bar.open_ms - 1 not in accepted_signals
            )
            if decision.action != "HOLD" and not blocked_buy:
                if scenario.delay_bars:
                    # A triggered risk exit arrives as a SELL even if price has since rebounded.
                    pending = (decision.action, protective_sell if decision.action == "SELL" else history)
                else:
                    fraction = scenario.fill_fraction(bar.open_ms)

        state = _settle(state, decision, fraction)
        if fraction:
            filled_orders += 1
            partial_fills += fraction < 1
            completed_trades += decision.action == "SELL" and state.quantity == ZERO

        after_fill = _marked_equity(state, bar.open_price, settings)
        equity = _marked_equity(state, bar.close, settings)
        for mark in (before_fill, after_fill, equity):
            peak = max(peak, mark)
            drawdown = max(drawdown, (peak - mark) / peak * 100)

    return {
        "net_usdt": equity - settings.initial_quote,
        "drawdown_pct": drawdown,
        "orders_filled": filled_orders,
        "partial_fills": partial_fills,
        "completed_trades": completed_trades,
        "open_btc": state.quantity,
        "pending_at_end": int(pending is not None),
    }


def replay_execution_stress(
    bars: Sequence[TrainingBar], settings: Settings, start_ms: int, end_ms: int, accepted_signals: frozenset[int],
) -> list[dict]:
    """Compare both strategies on an end-exclusive slice of validated historical candles."""
    _validate_bars(bars)
    first_bar = bars[0].open_ms
    if not first_bar <= start_ms < end_ms <= bars[-1].open_ms + BAR_MS or start_ms % BAR_MS or end_ms % BAR_MS:
        raise ValueError("The execution stress window must align to available five-minute bars.")
    if (settings.symbol, settings.interval, settings.fast_ma, settings.slow_ma) != ("BTC/USDT", "15m", 9, 21):
        raise ValueError("Execution stress expects BTC/USDT 15m SMA 9/21 settings.")
    histories = _signal_history(_completed_groups(bars, SIGNAL_MS), settings.slow_ma)
    if start_ms - start_ms % SIGNAL_MS not in histories:
        raise ValueError("Not enough completed candles before the execution stress window.")

    window = bars[(start_ms - first_bar) // BAR_MS:(end_ms - first_bar) // BAR_MS]
    results = []
    for scenario in _SCENARIOS:
        fee = settings.fee_rate + Decimal(scenario.extra_fee_bps) / BPS
        edge = settings.slippage + Decimal(scenario.spread_bps) / (2 * BPS)
        if not (0 <= fee < 1 and 0 <= edge < 1):
            raise ValueError("Execution stress fees and price adjustments must stay below 100%.")
        replay_settings = replace(settings, trade_quote=_ORDER_LIMIT, fee_rate=fee, slippage=edge)
        results.append({
            "key": scenario.key, "label": scenario.label, "fee_bps": fee * BPS, "spread_bps": scenario.spread_bps,
            "slippage_bps": settings.slippage * BPS, "delay_bars": scenario.delay_bars, "fill_pct": scenario.fill_pct,
            "partial_every": scenario.partial_every,
            "arms": {
                "baseline": _replay(window, histories, replay_settings, scenario, None),
                "candidate": _replay(window, histories, replay_settings, scenario, accepted_signals),
            },
        })
    return results
