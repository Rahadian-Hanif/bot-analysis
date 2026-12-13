"""Score a paper BUY against the net outcomes of comparable policy exits."""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from statistics import mean

from .breakeven_model import AnalogExample, MoveEstimator, fit_move_estimator
from .config import Settings
from .store import PaperState
from .strategy import ZERO, analyze, decide
from .training_market import TrainingBar
from .training_strategy import (
    BAR_MS, BPS, SIGNAL_MS, _completed_groups, _opening_candle, _signal_history,
    buy_signal_inputs, replay_training,
)


NEIGHBORS = 25
MIN_BREAKEVEN_PCT = Decimal(20)


@dataclass(frozen=True, slots=True)
class _Outcome:
    entry_cost: Decimal
    exit_ms: int | None = None
    exit_reason: str | None = None
    net_usdt: Decimal | None = None
    entry_blocked_reason: str | None = None


def _sample_policy_exit(
    bars: Sequence[TrainingBar], entry_index: int,
    histories: dict[int, tuple[Decimal, ...]], settings: Settings,
) -> _Outcome:
    """Run one isolated BUY using the same fills and risk rules as the paper portfolios."""
    neutral = (Decimal(1),) * (settings.slow_ma + 1)
    entry = bars[entry_index]
    initial = PaperState(settings.initial_quote, ZERO, ZERO, None, None, None)
    opened = decide(initial, _opening_candle(entry), histories[entry.open_ms], settings)
    if opened.action != "BUY":
        return _Outcome(ZERO, entry_blocked_reason=opened.reason)

    state = opened.state
    for index in range(entry_index + 1, len(bars)):
        bar = bars[index]
        decision = decide(state, _opening_candle(bar), histories.get(bar.open_ms, neutral), settings)
        if decision.action == "SELL":
            return _Outcome(opened.state.entry_cost, bar.open_ms, decision.reason, decision.equity - initial.cash)
        state = decision.state
    return _Outcome(opened.state.entry_cost)


def fit_policy_model(bars: Sequence[TrainingBar], settings: Settings, fit_end_ms: int) -> MoveEstimator:
    """Fit only to paper positions whose realized exit is strictly before the cutoff."""
    if (
        not bars or type(fit_end_ms) is not int or fit_end_ms % BAR_MS
        or not bars[0].open_ms < fit_end_ms <= bars[-1].open_ms + BAR_MS
    ):
        raise ValueError("The policy fit endpoint must align with the available five-minute bars.")
    first = bars[0].open_ms
    fit_bars = bars[:(fit_end_ms - first) // BAR_MS]
    inputs = buy_signal_inputs(fit_bars, settings)
    histories = _signal_history(_completed_groups(fit_bars, SIGNAL_MS), settings.slow_ma)
    examples = []
    for entry_ms, features in inputs.items():
        outcome = _sample_policy_exit(fit_bars, (entry_ms - first) // BAR_MS, histories, settings)
        if outcome.net_usdt is not None:
            net_bps = outcome.net_usdt * BPS / outcome.entry_cost
            examples.append(AnalogExample(entry_ms - 1, features, net_bps))
    return fit_move_estimator(examples, neighbors=NEIGHBORS)


def _score_buy(
    model: MoveEstimator, features: tuple[float, ...] | None, budget: Decimal, min_breakeven_pct: Decimal,
) -> dict:
    if features is None:
        return {
            "accepted": False, "reason": "missing_features", "break_even_count": 0, "neighbors": 0,
            "break_even_probability_pct": None, "expected_net_usdt": None,
        }
    nearest = model.nearest_examples(features)
    break_even_count = sum(example.move_bps >= ZERO for example in nearest)
    probability = Decimal(100) * break_even_count / len(nearest)
    expected_net = mean(example.move_bps for example in nearest) * budget / BPS
    reason = "accepted"
    if probability < min_breakeven_pct:
        reason = "low_break_even_probability"
    elif expected_net <= ZERO:
        reason = "nonpositive_expected_net"
    return {
        "accepted": reason == "accepted", "reason": reason, "break_even_count": break_even_count,
        "neighbors": len(nearest), "break_even_probability_pct": probability, "expected_net_usdt": expected_net,
    }


def evaluate_policy_window(
    bars: Sequence[TrainingBar], settings: Settings, model: MoveEstimator,
    start_ms: int, end_ms: int, *, min_breakeven_pct: Decimal,
) -> dict:
    """Use the frozen scores for BUY admission and the same exit policy in both arms."""
    if (
        not bars or not bars[0].open_ms <= start_ms < end_ms <= bars[-1].open_ms + BAR_MS
        or start_ms % BAR_MS or end_ms % BAR_MS
    ):
        raise ValueError("The evaluation window must align to available five-minute bars.")
    first = bars[0].open_ms
    covered = bars[:(end_ms - first) // BAR_MS]
    inputs = buy_signal_inputs(covered, settings)
    histories = _signal_history(_completed_groups(covered, SIGNAL_MS), settings.slow_ma)
    budget = min(settings.initial_quote, settings.trade_quote, settings.max_position_quote)
    rows = []
    for entry_ms, history in histories.items():
        if not start_ms <= entry_ms < end_ms or analyze(history, settings.fast_ma, settings.slow_ma).signal != "BUY":
            continue
        score = _score_buy(model, inputs.get(entry_ms), budget, min_breakeven_pct)
        outcome = _sample_policy_exit(covered, (entry_ms - first) // BAR_MS, histories, settings)
        rows.append({
            "signal_ms": entry_ms - 1, "entry_ms": entry_ms, **score,
            "observed_exit_ms": outcome.exit_ms, "observed_exit_reason": outcome.exit_reason,
            "observed_net_usdt": outcome.net_usdt, "observed_entry_blocked_reason": outcome.entry_blocked_reason,
        })
    accepted = frozenset(row["signal_ms"] for row in rows if row["accepted"])
    return {
        "test_buy_signals": len(rows), "accepted_signals": len(accepted), "buy_signals": rows,
        "baseline": replay_training(covered, settings, start_ms, end_ms),
        "candidate": replay_training(covered, settings, start_ms, end_ms, accepted),
    }
