"""Frozen per-market model for the net result of holding a paper BUY for 15 minutes."""

from dataclasses import asdict
from decimal import Decimal
from math import isfinite, sqrt
from statistics import fmean, median

from .aggressive_paper_filters import _validate_model
from .breakeven_model import AnalogExample, MoveEstimator, fit_move_estimator
from .forward_paper import ForwardConfig
from .live_entry_cost import estimate_entry_cost
from .live_exchange import MarketSnapshot
from .live_learning_paper import _decode_model
from .market import Candle
from .strategy import analyze
from .training_market import TrainingBar
from .training_strategy import BAR_MS, BPS, SIGNAL_MS, _validate_bars


_NEIGHBORS = 25
_MIN_WINS = 3
_HOLD_BARS = SIGNAL_MS // BAR_MS
# Even between quarter-hours we need 21 fully closed 15m prices.
_HISTORY = 21 * _HOLD_BARS + _HOLD_BARS - 1


def _trend_gap(closes: list[Decimal], end_ms: int) -> Decimal:
    offset = (end_ms % SIGNAL_MS) // BAR_MS
    quarters = closes[-1 - offset::-_HOLD_BARS][:21]
    fast = sum(quarters[:9]) / 9
    slow = sum(quarters) / 21
    return (fast / slow - 1) * BPS


def _features(closes: list[Decimal], trend_gap: Decimal) -> tuple[float, ...]:
    """Use identical close-only inputs for the historical and forward samples."""
    def move(end: int, bars: int) -> float:
        return float((closes[end] / closes[end - bars] - 1) * BPS)

    # Root mean square of twelve non-overlapping 15m moves over the last 3 hours.
    volatility = sqrt(fmean(move(-1 - i * _HOLD_BARS, _HOLD_BARS) ** 2 for i in range(12)))
    return move(-1, 1), move(-1, 3), move(-1, 12), volatility, float(trend_gap)


def train(bars: list[TrainingBar], cutoff_ms: int) -> dict:
    """Sample non-overlapping 15m outcomes in the pilot's upward trend regime."""
    if type(cutoff_ms) is not int or cutoff_ms <= 0:
        raise ValueError("A positive training cutoff is required.")
    history = [bar for bar in bars if bar.open_ms + BAR_MS <= cutoff_ms]
    if history:
        _validate_bars(history)
    closes = [bar.close for bar in history]
    examples = []
    for entry in range(_HISTORY, len(history) - _HOLD_BARS + 1):
        first = history[entry]
        # A crossover is required to trade, but those signals alone are too
        # sparse to fit a distribution of moves above the round-trip cost.
        if first.open_ms % SIGNAL_MS:
            continue
        window = closes[entry - _HISTORY:entry]
        trend_gap = _trend_gap(window, first.open_ms)
        if trend_gap <= 0:
            continue
        # Store the gross open-to-close move. Apply the current spread and costs at inference.
        exit_price = closes[entry + _HOLD_BARS - 1]
        move_bps = (exit_price / first.open_price - 1) * BPS
        examples.append(AnalogExample(first.open_ms - 1, _features(window, trend_gap), move_bps))

    summary = {"samples": len(examples), "cutoff_ms": cutoff_ms}
    if len(examples) < _NEIGHBORS:
        return {**summary, "status": "insufficient_samples"}
    estimator = asdict(fit_move_estimator(examples, neighbors=_NEIGHBORS))
    for row in estimator["normalized_examples"]:
        row["move_bps"] = str(row["move_bps"])
    return {**summary, "status": "ready", "estimator": estimator}


def load_estimator(model: dict) -> MoveEstimator:
    estimator = _decode_model(model["estimator"])
    _validate_model(estimator, model["cutoff_ms"] - SIGNAL_MS)
    if estimator.neighbors != _NEIGHBORS or len(estimator.normalized_examples) != model["samples"]:
        raise ValueError("The adaptive model does not match its saved sample counts.")
    return estimator


def _robust_net(returns: list[Decimal], limit: Decimal) -> dict:
    """Summarize one complete neighborhood after spread, fees and slippage."""
    if len(returns) != _NEIGHBORS or not all(r.is_finite() for r in returns):
        raise ValueError("Expected 25 finite net returns.")
    wins = sum(r > 0 for r in returns)
    # Exclude the best outlier from the mean, but always count all 25 for the
    # win rate and median, including losses and break-even outcomes.
    expected = float(limit * (sum(returns) - max(returns)) / (len(returns) - 1))
    middle = float(limit * median(returns))
    if not isfinite(expected) or not isfinite(middle):
        raise ValueError("Invalid net distribution.")
    return dict(neighbors=len(returns), wins=wins, probability=wins / len(returns),
                estimated_net_usdt=expected, median_net_usdt=middle)


def assess(
    model: dict, candles: list[Candle], config: ForwardConfig, market: MarketSnapshot, *,
    scanner_estimator: MoveEstimator | None = None, breakout: bool = False, combined: bool = False,
) -> dict:
    """Only admit fresh BUYs. The scanner also displays indicative forecasts between signals."""
    history = candles[-_HISTORY:]
    if len(history) != _HISTORY or history[0].open_time % BAR_MS or any(
        bar.open_time != history[0].open_time + index * BAR_MS
        or bar.close_time != bar.open_time + BAR_MS - 1
        or not bar.close.is_finite() or bar.close <= 0
        for index, bar in enumerate(history)
    ):
        raise ValueError("Adaptive scalping needs consecutive finalized five-minute closes.")
    if not 0 < model["cutoff_ms"] <= config.started_ms:
        raise ValueError("The adaptive training cutoff must precede the paper period.")
    closes = [bar.close for bar in history]
    trend_gap = _trend_gap(closes, history[-1].close_time + 1)
    features = _features(closes, trend_gap)
    momentum, _, hour_move, volatility, _ = features
    # A positive 15m SMA gap can lag a reversal or coexist with a flat hour.
    regime = "sideways"
    if hour_move > volatility / 2:
        regime = "bullish"
    elif hour_move < -volatility / 2:
        regime = "bearish"
    cost = estimate_entry_cost(
        bid=market.bid, ask=market.ask, fee_rate=config.fee_rate,
        slippage=config.slippage, max_rise_bps=config.max_rise_bps,
    )
    required = cost.required_rise_bps
    volatility_ok = 2 * volatility >= float(required)
    result = {
        "signal_ms": history[-1].close_time,
        "regime": regime, "volatility_bps": volatility, "momentum_bps": momentum,
        "required_rise_bps": float(required), "volatility_ok": volatility_ok,
        "probability": None, "estimated_net_usdt": None, "neighbors": 0, "admitted": False,
    }
    if combined:
        result.update(wins=None, median_net_usdt=None)
    signal = analyze(closes, 9, 21).signal
    # A verified scanner breakout replaces only the crossover trigger. The
    # original SELL and every entry gate below take precedence.
    if breakout and signal == "HOLD":
        signal = "BUY"
    result["signal"] = signal
    result["trend_up"] = trend_gap > 0
    waiting = None
    if history[-1].close_time < config.started_ms or signal != "BUY":
        waiting = "Menunggu sinyal BUY SMA 9/21 lima menit."
    elif trend_gap <= 0:
        waiting = "Tren SMA 15 menit belum naik."
    if waiting and scanner_estimator is None:
        return {**result, "reason": waiting}
    if model["status"] != "ready":
        return {**result, "reason": "Belum ada 25 pembanding historis."}

    estimator = scanner_estimator or load_estimator(model)
    nearest = estimator.nearest_examples(features)
    # The hurdle includes the current bid/ask, both fees and symmetric slippage.
    # Net return equals (1 + historical move) / (1 + hurdle) - 1.
    returns = [(row.move_bps - required) / (BPS + required) for row in nearest]
    if combined:
        result.update(_robust_net(returns, config.order_limit))
        wins, expected_net = result["wins"], result["estimated_net_usdt"]
    else:
        wins = sum(value > 0 for value in returns)
        expected_net = config.order_limit * sum(returns) / len(returns)
        result.update(
            probability=wins / len(returns), estimated_net_usdt=float(expected_net), neighbors=len(returns),
        )
    if not cost.within_limit:
        reason = "Kenaikan untuk impas melewati batas biaya."
    elif waiting:
        reason = waiting
    elif regime != "bullish":
        reason = "Tren satu jam mendatar atau turun."
    elif not volatility_ok:
        reason = "Volatilitas 15 menit terlalu rendah untuk menutup biaya."
    elif expected_net <= 0:
        reason = "Estimasi laba bersih 15 menit tidak positif."
    elif wins < _MIN_WINS:
        reason = "Kurang dari tiga pembanding menghasilkan laba bersih."
    else:
        result["admitted"] = True
        reason = "Tren, volatilitas, dan estimasi laba bersih lolos."
    return {**result, "reason": reason}
