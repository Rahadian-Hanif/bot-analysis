"""Chronological paper examples and replay for a BUY filter on BTC/USDT."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

from .config import INTERVAL_MS, Settings
from .market import Candle
from .store import PaperState
from .strategy import Analysis, ZERO, analyze, decide
from .training_market import TrainingBar


BAR_MS = INTERVAL_MS["5m"]
SIGNAL_MS = INTERVAL_MS["15m"]
HOUR_MS = INTERVAL_MS["1h"]
HORIZONS = (1, 3, 6)
BPS = Decimal(10_000)
FEATURE_NAMES = (
    "sma_gap_bps",
    "hourly_sma50_gap_bps",
    "hourly_sma50_slope_bps",
    "atr14_bps",
    "volume_ratio20",
)


@dataclass(frozen=True, slots=True)
class Sample:
    signal_ms: int
    entry_ms: int
    features: tuple[float, ...]
    horizon_returns_bps: dict[int, Decimal]
    policy_return_bps: Decimal | None
    policy_exit_ms: int | None


def _validate_bars(bars: Sequence[TrainingBar]) -> None:
    if not bars or type(bars[0].open_ms) is not int or bars[0].open_ms <= 0 or bars[0].open_ms % BAR_MS:
        raise ValueError("Expected a positive, aligned five-minute starting timestamp.")
    start = bars[0].open_ms
    for index, bar in enumerate(bars):
        if type(bar.open_ms) is not int or bar.open_ms != start + index * BAR_MS:
            raise ValueError("Five-minute bars must be contiguous and chronological.")
        if (
            not all(value.is_finite() for value in (bar.open_price, bar.high, bar.low, bar.close, bar.volume))
            or not ZERO < bar.low <= min(bar.close, bar.open_price)
            or bar.high < max(bar.close, bar.open_price)
            or bar.volume < ZERO
        ):
            raise ValueError("Invalid five-minute candle price or volume.")


def _completed_groups(bars: Sequence[TrainingBar], interval_ms: int) -> list[TrainingBar]:
    stride = interval_ms // BAR_MS
    offset = (-bars[0].open_ms % interval_ms) // BAR_MS
    result = []
    for index in range(offset, len(bars) - stride + 1, stride):
        group = bars[index:index + stride]
        result.append(TrainingBar(
            group[0].open_ms, group[0].open_price, max(bar.high for bar in group), min(bar.low for bar in group),
            group[-1].close, sum((bar.volume for bar in group), ZERO),
        ))
    return result


def _signal_history(quarters: Sequence[TrainingBar], slow_ma: int) -> dict[int, tuple[Decimal, ...]]:
    closes = tuple(bar.close for bar in quarters)
    return {
        quarters[index].open_ms + SIGNAL_MS: closes[index - slow_ma:index + 1]
        for index in range(slow_ma, len(quarters))
    }


def _buy_features(quarters: Sequence[TrainingBar], hours: Sequence[TrainingBar], quarter_count: int, hour_count: int,
                  analysis: Analysis) -> tuple[float, ...] | None:
    if analysis.signal != "BUY" or quarter_count < 21 or hour_count < 51:
        return None
    recent = quarters[quarter_count - 21:quarter_count]
    prior_volume = sum((bar.volume for bar in recent[:-1]), ZERO) / 20
    if prior_volume == ZERO:
        return None
    atr = sum((
        max(bar.high - bar.low, abs(bar.high - previous.close), abs(bar.low - previous.close))
        for previous, bar in zip(recent[-15:-1], recent[-14:])
    ), ZERO) / 14
    hourly = hours[hour_count - 51:hour_count]
    average = sum((bar.close for bar in hourly[1:]), ZERO) / 50
    previous_average = sum((bar.close for bar in hourly[:-1]), ZERO) / 50
    return tuple(map(float, (
        (analysis.fast_ma_value / analysis.slow_ma_value - 1) * BPS,
        (hourly[-1].close / average - 1) * BPS,
        (average / previous_average - 1) * BPS,
        atr / recent[-1].close * BPS,
        recent[-1].volume / prior_volume,
    )))


def features_for_buy_signal(
    bars: Sequence[TrainingBar], signal_ms: int, settings: Settings,
) -> tuple[float, ...] | None:
    """Score only the BUY confirmed by bars ending on the exact signal close."""
    _validate_bars(bars)
    end_ms = bars[-1].open_ms + BAR_MS
    if type(signal_ms) is not int or signal_ms != end_ms - 1 or end_ms % SIGNAL_MS:
        raise ValueError("The finalized five-minute history must end at the exact fifteen-minute signal close.")
    quarters = _completed_groups(bars, SIGNAL_MS)
    hours = _completed_groups(bars, HOUR_MS)
    if len(quarters) <= settings.slow_ma:
        return None
    closes = [bar.close for bar in quarters[-settings.slow_ma - 1:]]
    analysis = analyze(closes, settings.fast_ma, settings.slow_ma)
    return _buy_features(quarters, hours, len(quarters), len(hours), analysis)


def _opening_candle(bar: TrainingBar) -> Candle:
    return Candle(bar.open_ms, bar.open_ms + BAR_MS - 1, bar.open_price)


def _marked_equity(state: PaperState, raw_price: Decimal, settings: Settings) -> Decimal:
    return state.cash + state.quantity * raw_price * (1 - settings.slippage) * (1 - settings.fee_rate)


def _sample_labels(bars: Sequence[TrainingBar], entry: int, bearish_times: set[int], settings: Settings,
                   neutral: tuple[Decimal, ...]) -> tuple[dict[int, Decimal], Decimal | None, int | None]:
    """Run a standalone hypothetical BUY even when the portfolio skipped its signal."""
    initial = settings.initial_quote
    budget = min(initial, settings.trade_quote, settings.max_position_quote)
    bar = bars[entry]
    buy_price = bar.open_price * (1 + settings.slippage)
    entry_fee = budget * settings.fee_rate / (1 + settings.fee_rate)
    state = PaperState(
        initial - budget, (budget - entry_fee) / buy_price, budget, bar.open_ms,
        datetime.fromtimestamp(bar.open_ms / 1000, timezone.utc).date().isoformat(), initial,
    )
    targets = {entry + horizon * SIGNAL_MS // BAR_MS: horizon for horizon in HORIZONS}
    horizon_returns: dict[int, Decimal] = {}
    policy_return = None
    policy_exit = None
    for index in range(entry + 1, len(bars)):
        bar = bars[index]
        risk = decide(state, _opening_candle(bar), neutral, settings)
        state = risk.state
        net_bps = (risk.equity - initial) * BPS / budget
        if policy_exit is None and (risk.action == "SELL" or bar.open_ms in bearish_times):
            policy_return, policy_exit = net_bps, bar.open_ms
        if risk.action == "SELL":
            # A stop closes the position before any longer holding horizon.
            for horizon in HORIZONS:
                horizon_returns.setdefault(horizon, net_bps)
            break
        if index in targets:
            horizon_returns[targets[index]] = net_bps
        if policy_exit is not None and len(horizon_returns) == len(HORIZONS):
            break
    return horizon_returns, policy_return, policy_exit


def _signal_inputs(
    bars: Sequence[TrainingBar], settings: Settings,
) -> tuple[dict[int, tuple[float, ...]], set[int]]:
    _validate_bars(bars)
    quarters = _completed_groups(bars, SIGNAL_MS)
    hours = _completed_groups(bars, HOUR_MS)
    if not quarters or not hours:
        return {}, set()
    histories = _signal_history(quarters, settings.slow_ma)
    first_quarter, first_hour = quarters[0].open_ms, hours[0].open_ms
    last_bar = bars[-1].open_ms
    inputs = {}
    bearish_times = set()
    for entry_ms, history in histories.items():
        analysis = analyze(history, settings.fast_ma, settings.slow_ma)
        if analysis.signal == "SELL":
            bearish_times.add(entry_ms)
        if entry_ms > last_bar:
            continue
        features = _buy_features(
            quarters, hours, (entry_ms - first_quarter) // SIGNAL_MS, (entry_ms - first_hour) // HOUR_MS, analysis,
        )
        if features is not None:
            inputs[entry_ms] = features
    return inputs, bearish_times


def buy_signal_inputs(bars: Sequence[TrainingBar], settings: Settings) -> dict[int, tuple[float, ...]]:
    """Return chronological BUY features keyed by the next five-minute bar's opening time."""
    inputs, _ = _signal_inputs(bars, settings)
    return inputs


def training_samples(bars: Sequence[TrainingBar], settings: Settings) -> list[Sample]:
    """Create samples without letting the entry candle or future prices enter the features."""
    inputs, bearish_times = _signal_inputs(bars, settings)
    neutral = (Decimal(1),) * (settings.slow_ma + 1)
    first_bar = bars[0].open_ms
    samples = []
    for entry_ms, features in inputs.items():
        horizons, policy_return, policy_exit = _sample_labels(
            bars, (entry_ms - first_bar) // BAR_MS, bearish_times, settings, neutral,
        )
        samples.append(Sample(entry_ms - 1, entry_ms, features, horizons, policy_return, policy_exit))
    return samples


def replay_training(
    bars: Sequence[TrainingBar], settings: Settings, start_ms: int, end_ms: int,
    accepted_signals: frozenset[int] | None = None,
) -> dict[str, Decimal | int]:
    """Mark a single paper portfolio across an exclusive chronological evaluation window."""
    _validate_bars(bars)
    begin = bars[0].open_ms
    if not begin <= start_ms < end_ms <= bars[-1].open_ms + BAR_MS or start_ms % BAR_MS or end_ms % BAR_MS:
        raise ValueError("The evaluation window must align to available five-minute bars.")
    histories = _signal_history(_completed_groups(bars, SIGNAL_MS), settings.slow_ma)
    signal_boundary = start_ms - start_ms % SIGNAL_MS
    if signal_boundary not in histories:
        raise ValueError("Not enough completed candles before the evaluation window.")
    neutral = (Decimal(1),) * (settings.slow_ma + 1)
    state = PaperState(settings.initial_quote, ZERO, ZERO, None, None, None)
    equity = peak = settings.initial_quote
    drawdown = ZERO
    buys = sells = blocked = 0
    for index in range((start_ms - begin) // BAR_MS, (end_ms - begin) // BAR_MS):
        bar = bars[index]
        opening_equity = _marked_equity(state, bar.open_price, settings)
        decision = decide(state, _opening_candle(bar), histories.get(bar.open_ms, neutral), settings)
        if decision.action == "BUY" and accepted_signals is not None and bar.open_ms - 1 not in accepted_signals:
            blocked += 1
            decision = decide(state, _opening_candle(bar), neutral, settings)
        state = decision.state
        buys += decision.action == "BUY"
        sells += decision.action == "SELL"
        equity = _marked_equity(state, bar.close, settings)
        for mark in (opening_equity, decision.equity, equity):
            peak = max(peak, mark)
            drawdown = max(drawdown, (peak - mark) / peak)
    return {
        "net_usdt": equity - settings.initial_quote,
        "drawdown_pct": drawdown * 100,
        "completed_trades": sells,
        "buy_entries": buys,
        "blocked_signals": blocked,
    }
