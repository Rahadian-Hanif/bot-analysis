"""Frozen BTC crossover analogs and a closed-candle trend alternative for paper only."""

from dataclasses import asdict
from decimal import Decimal
from math import sqrt
from statistics import fmean

from .aggressive_paper_filters import _validate_model
from .breakeven_model import AnalogExample, fit_move_estimator
from .forward_paper import ForwardConfig
from .live_entry_cost import estimate_entry_cost
from .live_exchange import MarketSnapshot
from .live_learning_paper import _decode_model
from .market import Candle
from .strategy import analyze
from .training_market import TrainingBar
from .training_strategy import BAR_MS, BPS, SIGNAL_MS, _validate_bars


HOLD_MINUTES = (15, 30, 60, 120)
_QUARTER = SIGNAL_MS // BAR_MS
_VOL_PERIODS = 24
_NEIGHBORS = 25
_MIN_WINS = 3


def _windows(minutes: tuple[int, ...]) -> tuple[dict[str, int], int, int]:
    steps = {str(m): m * 60_000 // BAR_MS for m in minutes}
    longest = max(steps.values())
    return steps, longest, (_VOL_PERIODS - 1) * _QUARTER + longest + 1


def _trend(closes: list[Decimal], end_ms: int) -> tuple[Decimal, bool]:
    # Drop the incomplete quarter even when the 5m BUY itself is final.
    offset = (end_ms % SIGNAL_MS) // BAR_MS
    quarters = closes[-1 - offset::-_QUARTER][:23]

    def averages(skip: int) -> tuple[Decimal, Decimal]:
        fast = sum(quarters[skip:skip + 9]) / 9
        slow = sum(quarters[skip:skip + 21]) / 21
        return fast, BPS * (fast / slow - 1)

    fast, gap = averages(0)
    prior_fast, prior_gap = averages(1)
    _, older_gap = averages(2)
    recovering = older_gap < prior_gap < gap <= 0 and quarters[0] > fast > prior_fast
    return gap, recovering


def _features(closes: list[Decimal], gap: Decimal, steps: int) -> tuple[float, ...]:
    def move(end: int, lag: int) -> float:
        return float(BPS * (closes[end] / closes[end - lag] - 1))

    # RMS of 24 trailing moves of this holding length, sampled every 15 minutes.
    volatility = sqrt(fmean(move(-1 - i * _QUARTER, steps) ** 2 for i in range(_VOL_PERIODS)))
    return move(-1, 1), move(-1, 3), move(-1, 12), volatility, float(gap)


def train(bars: list[TrainingBar], cutoff_ms: int, *, minutes: tuple[int, ...] = HOLD_MINUTES) -> dict:
    """Use the same BUYs for all caps, requiring even the longest window to be final."""
    if type(cutoff_ms) is not int or cutoff_ms <= 0:
        raise ValueError("A positive BTC history cutoff is required.")
    start = cutoff_ms - 90 * 86_400_000
    history = [bar for bar in bars if start <= bar.open_ms and bar.open_ms + BAR_MS <= cutoff_ms]
    if history:
        _validate_bars(history)
    closes = [bar.close for bar in history]
    signals = {i: analyze(closes[i - 21:i + 1], 9, 21).signal for i in range(21, len(history))}
    horizons, longest, lookback = _windows(minutes)
    examples = {key: [] for key in horizons}
    for entry in range(lookback, len(history) - longest + 1):
        if signals[entry - 1] != "BUY":
            continue
        first = history[entry]
        window = closes[entry - lookback:entry]
        gap, _ = _trend(window, first.open_ms)
        # Next open to the first SMA SELL close or cap, never the best price in hindsight.
        sell = next((i for i in range(entry, entry + longest) if signals[i] == "SELL"), entry + longest)
        for key, steps in horizons.items():
            exit_price = closes[min(sell, entry + steps - 1)]
            examples[key].append(AnalogExample(
                first.open_ms - 1, _features(window, gap, steps), BPS * (exit_price / first.open_price - 1),
            ))

    samples = len(examples[str(minutes[0])])
    summary = {"samples": samples, "cutoff_ms": cutoff_ms}
    if samples < _NEIGHBORS:
        return {**summary, "status": "insufficient_samples"}
    models = {}
    for key, rows in examples.items():
        fitted = asdict(fit_move_estimator(rows, neighbors=_NEIGHBORS))
        for row in fitted["normalized_examples"]:
            row["move_bps"] = str(row["move_bps"])
        models[key] = fitted
    return {**summary, "status": "ready", "models": models}


def assess(
    model: dict, candles: list[Candle], config: ForwardConfig, market: MarketSnapshot,
    *, minutes: tuple[int, ...] = HOLD_MINUTES,
) -> dict:
    """Keep the volatility decision independent of the fixed and dynamic trend gates."""
    windows, longest, lookback = _windows(minutes)
    history = candles[-lookback:]
    if len(history) != lookback or history[0].open_time % BAR_MS or any(
        bar.open_time != history[0].open_time + i * BAR_MS
        or bar.close_time != bar.open_time + BAR_MS - 1
        or not bar.close.is_finite() or bar.close <= 0
        for i, bar in enumerate(history)
    ):
        raise ValueError("BTC hold filters need consecutive finalized 5m closes.")
    if not 0 < model["cutoff_ms"] <= config.started_ms:
        raise ValueError("The BTC hold model must precede the paper trial.")
    closes = [bar.close for bar in history]
    signal_ms = history[-1].close_time
    is_buy = config.started_ms <= signal_ms < config.ends_ms and analyze(closes, 9, 21).signal == "BUY"
    gap, recovering = _trend(closes, signal_ms + 1)
    cost = estimate_entry_cost(
        bid=market.bid, ask=market.ask, fee_rate=config.fee_rate,
        slippage=config.slippage, max_rise_bps=config.max_rise_bps,
    )
    required = cost.required_rise_bps
    horizons = {}
    for key, steps in windows.items():
        features = _features(closes, gap, steps)
        volatility = features[3]
        row = horizons[key] = {
            "neighbors": 0, "wins": 0, "probability": None, "expected_net_usdt": None,
            "volatility_bps": volatility, "admitted": False,
        }
        if not is_buy:
            row["reason"] = "Menunggu BUY SMA 9/21 lima menit."
            continue
        if model["status"] != "ready":
            row["reason"] = "Belum ada 25 pembanding historis."
            continue
        estimator = _decode_model(model["models"][key])
        _validate_model(estimator, model["cutoff_ms"] - longest * BAR_MS)
        if estimator.neighbors != _NEIGHBORS or len(estimator.normalized_examples) != model["samples"]:
            raise ValueError("BTC hold estimator differs from its frozen sample counts.")
        nearest = estimator.nearest_examples(features)
        # The cost hurdle includes current spread, both fees and two-sided slippage.
        returns = [(example.move_bps - required) / (BPS + required) for example in nearest]
        wins = sum(value > 0 for value in returns)
        expected = config.order_limit * sum(returns) / len(returns)
        row.update(neighbors=len(returns), wins=wins, probability=wins / len(returns),
                   expected_net_usdt=float(expected))
        if not cost.within_limit:
            row["reason"] = "Biaya masuk melebihi batas."
        elif 2 * volatility < float(required):
            row["reason"] = f"Volatilitas {key} menit terlalu rendah untuk menutup biaya."
        elif expected <= 0:
            row["reason"] = "Estimasi laba bersih tidak positif."
        elif wins < _MIN_WINS:
            row["reason"] = "Kurang dari tiga pembanding menghasilkan laba bersih."
        else:
            row.update(admitted=True, reason="Volatilitas dan estimasi laba bersih lolos.")
    return {
        "signal_ms": signal_ms, "trend_up": gap > 0, "recovering": recovering,
        "trend_gap_bps": float(gap), "required_rise_bps": float(required), "horizons": horizons,
    }
