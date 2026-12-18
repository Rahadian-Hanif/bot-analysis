"""Frozen analog forecasts for additional holding periods in the full scanner."""

from dataclasses import asdict
from decimal import Decimal
from math import isfinite, sqrt
from statistics import fmean

from .adaptive_model import _HISTORY, _MIN_WINS, _NEIGHBORS, _features, _robust_net, _trend_gap
from .aggressive_paper_filters import _validate_model
from .breakeven_model import AnalogExample, MoveEstimator, fit_move_estimator
from .forward_paper import ForwardConfig
from .live_entry_cost import estimate_entry_cost
from .live_exchange import MarketSnapshot
from .live_learning_paper import _decode_model
from .market import Candle
from .strategy import analyze
from .training_market import TrainingBar
from .training_strategy import BAR_MS, BPS, _validate_bars


HORIZONS = (30, 60, 120)
_VERSION = 1


def train_horizons(
    bars: list[TrainingBar], cutoff_ms: int, *, horizons: tuple[int, ...] = HORIZONS,
) -> dict:
    """Each label spans a complete, non-overlapping open-to-close interval."""
    if type(cutoff_ms) is not int or cutoff_ms <= 0:
        raise ValueError("A positive training cutoff is required.")
    history = [bar for bar in bars if bar.open_ms + BAR_MS <= cutoff_ms]
    if history:
        _validate_bars(history)
    closes = [bar.close for bar in history]
    models = {}
    for minutes in horizons:
        duration = minutes * 60_000
        stride = duration // BAR_MS
        examples = []
        for entry in range(_HISTORY, len(history) - stride + 1):
            first = history[entry]
            if first.open_ms % duration:
                continue
            # Retain both up and down regimes in the fit. The trend is a distance
            # feature and a separate BUY gate. No outcome is used as a feature.
            window = closes[entry - _HISTORY:entry]
            features = _features(window, _trend_gap(window, first.open_ms))
            move = (closes[entry + stride - 1] / first.open_price - 1) * BPS
            examples.append(AnalogExample(first.open_ms - 1, features, move))
        record = {"minutes": minutes, "samples": len(examples), "status": "insufficient_samples"}
        if len(examples) >= _NEIGHBORS:
            estimator = asdict(fit_move_estimator(examples, neighbors=_NEIGHBORS))
            for row in estimator["normalized_examples"]:
                row["move_bps"] = str(row["move_bps"])
            record.update(status="ready", estimator=estimator)
        models[str(minutes)] = record
    return {"version": _VERSION, "cutoff_ms": cutoff_ms, "models": models}


def decode_horizons(
    payload: dict, cutoff_ms: int, *, horizons: tuple[int, ...] = HORIZONS,
) -> dict[int, MoveEstimator]:
    """Reject mismatched periods and labels extending beyond the frozen cutoff."""
    decoded = {}
    try:
        if (type(cutoff_ms) is not int or cutoff_ms <= 0 or type(payload["cutoff_ms"]) is not int
                or payload["cutoff_ms"] != cutoff_ms or type(payload["version"]) is not int
                or payload["version"] != _VERSION or set(payload["models"]) != set(map(str, horizons))):
            raise ValueError("Invalid horizon model metadata.")
        for minutes in horizons:
            record = payload["models"][str(minutes)]
            count = record["samples"]
            if (type(count) is not int or count < 0 or type(record["minutes"]) is not int
                    or record["minutes"] != minutes):
                raise ValueError("Invalid horizon sample count or duration.")
            if count < _NEIGHBORS:
                if record["status"] != "insufficient_samples" or "estimator" in record:
                    raise ValueError("An insufficient horizon must not offer an estimator.")
                continue
            if record["status"] != "ready":
                raise ValueError("Invalid horizon estimator status.")
            model = _decode_model(record["estimator"])
            duration = minutes * 60_000
            _validate_model(model, cutoff_ms - duration)
            rows = model.normalized_examples
            if (model.neighbors != _NEIGHBORS or len(rows) != count
                    or any((row.signal_ms + 1) % duration or row.move_bps <= -BPS
                           or not isfinite(float(row.move_bps)) for row in rows)
                    or any(b.signal_ms - a.signal_ms < duration for a, b in zip(rows, rows[1:]))):
                raise ValueError("Invalid horizon labels.")
            decoded[minutes] = model
    except (KeyError, TypeError, ArithmeticError) as exc:
        raise ValueError("Malformed horizon model.") from exc
    return decoded


def _volatility(prices: list[Decimal], minutes: int) -> float:
    """RMS of actual prior moves at this duration, ending at the latest closed candle."""
    stride = minutes * 60_000 // BAR_MS
    count = min(12, (len(prices) - 1) // stride)
    return sqrt(fmean(
        float((prices[-1 - i * stride] / prices[-1 - (i + 1) * stride] - 1) * BPS) ** 2
        for i in range(count)
    ))


def forecasts(
    models: dict[int, MoveEstimator], history: list[Candle], config: ForwardConfig, book: MarketSnapshot,
    *, horizons: tuple[int, ...] = HORIZONS, breakout: bool = False, dynamic_trend: bool = False,
    combined: bool = False,
) -> list[dict]:
    """Recompute entry gates and net estimates against this particular executable quote."""
    bars = history[-100:]
    if (len(bars) < _HISTORY or bars[0].open_time % BAR_MS or any(
        bar.open_time != bars[0].open_time + index * BAR_MS or bar.close_time != bar.open_time + BAR_MS - 1
        or not bar.close.is_finite() or bar.close <= 0 for index, bar in enumerate(bars)
    )):
        raise ValueError("Horizon forecasts need contiguous, finalized five-minute bars.")
    signal_ms = bars[-1].close_time
    prices = [bar.close for bar in bars]
    gap = _trend_gap(prices, signal_ms + 1)
    features = _features(prices, gap)
    bullish = features[2] > features[3] / 2
    signal = analyze(prices, 9, 21).signal
    # Only the combined strategy opts in. Its alternative trigger can replace
    # HOLD, never SELL. A recovering quarter requires the actual 5m crossover.
    recovering = False
    if dynamic_trend and signal == "BUY" and len(prices) >= 69:
        from .hold_model import _trend

        _, recovering = _trend(prices, signal_ms + 1)
    if breakout and signal == "HOLD":
        signal = "BUY"
    cost = estimate_entry_cost(
        bid=book.bid, ask=book.ask, fee_rate=config.fee_rate, slippage=config.slippage,
        max_rise_bps=config.max_rise_bps,
    )
    hurdle = cost.required_rise_bps
    results = []
    for minutes in horizons:
        duration = minutes * 60_000
        volatility = _volatility(prices, minutes)
        if not isfinite(volatility):
            raise ValueError("Invalid realized volatility.")
        result = dict(
            minutes=minutes, signal_ms=signal_ms, neighbors=0, probability=None, estimated_net_usdt=None,
            volatility_bps=volatility, volatility_ok=2 * volatility >= float(hurdle),
            required_rise_bps=float(hurdle), admitted=False,
        )
        if combined:
            result.update(wins=None, median_net_usdt=None)
        results.append(result)
        model = models.get(minutes)
        if model is None:
            result["reason"] = f"Belum ada 25 pembanding untuk {minutes} menit."
            continue
        if model.normalized_examples[-1].signal_ms + duration >= config.started_ms:
            raise ValueError("Horizon outcomes must precede the start of the trial.")
        nearest = model.nearest_examples(features)
        if len(nearest) != _NEIGHBORS:
            raise ValueError("Incomplete horizon neighborhood.")
        returns = [(row.move_bps - hurdle) / (BPS + hurdle) for row in nearest]
        net = _robust_net(returns, config.order_limit)
        result.update(neighbors=net["neighbors"], probability=net["probability"],
                      estimated_net_usdt=net["estimated_net_usdt"])
        if combined:
            result.update(wins=net["wins"], median_net_usdt=net["median_net_usdt"])
        if signal != "BUY" or signal_ms < config.started_ms:
            reason = "Menunggu sinyal BUY SMA 9/21 lima menit."
        elif signal_ms + 1 + duration > config.ends_ms:
            reason = "Sisa waktu uji tidak cukup."
        elif not cost.within_limit:
            reason = "Kenaikan untuk impas melewati batas biaya."
        elif gap <= 0 and not recovering:
            reason = "Tren SMA 15 menit belum naik."
        elif not bullish:
            reason = "Tren satu jam mendatar atau turun."
        elif not result["volatility_ok"]:
            reason = f"Volatilitas {minutes} menit terlalu rendah untuk menutup biaya."
        elif net["estimated_net_usdt"] <= 0:
            reason = f"Estimasi laba bersih {minutes} menit tidak positif."
        elif net["wins"] < _MIN_WINS:
            reason = "Kurang dari tiga pembanding menghasilkan laba bersih."
        else:
            result["admitted"] = True
            reason = f"Tren, volatilitas dan estimasi bersih {minutes} menit lolos."
        result["reason"] = reason
    return results
