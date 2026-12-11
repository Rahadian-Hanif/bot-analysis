"""Select one moving-average candidate on early candles and score it on later periods."""

import time
from dataclasses import replace
from decimal import Decimal

from .config import INTERVAL_MS, Settings
from .evaluate import Metrics, _period, _replay, _window_candidates
from .market import Candle


_TEST_PERIODS = 4
_MIN_CANDLES_PER_TEST = 30
_MIN_SCORED_CANDLES = _MIN_CANDLES_PER_TEST * 6
_MIN_WINS = _TEST_PERIODS // 2 + 1
_MIN_COMPLETED_TRADES = 5


def _contiguous_tail(candles: list[Candle], interval_ms: int) -> list[Candle]:
    now = time.time_ns() // 1_000_000
    start = 0
    previous_open = None
    for index, candle in enumerate(candles):
        opened, closed = candle.open_time, candle.close_time
        if (
            type(opened) is not int or type(closed) is not int
            or opened <= 0 or opened % interval_ms or closed != opened + interval_ms - 1
            or closed >= now or not isinstance(candle.close, Decimal)
            or not candle.close.is_finite() or candle.close <= 0
        ):
            raise ValueError(f"Invalid historical candle at {opened}")
        if previous_open is not None:
            if opened <= previous_open:
                raise ValueError("Historical candles must be chronological and have unique timestamps")
            if opened != previous_open + interval_ms:
                start = index
        previous_open = opened
    return candles[start:]


def _totals(results: list[Metrics]) -> dict[str, Decimal | int]:
    return {
        "net_quote": sum((result.net_quote for result in results), Decimal(0)),
        "max_drawdown_pct": max(result.drawdown_pct for result in results),
        "completed_trades": sum(result.completed_trades for result in results),
        "fills": sum(result.fills for result in results),
        "profitable_periods": sum(result.net_quote > 0 for result in results),
    }


def _strategy_report(windows: tuple[int, int], training: Metrics, totals: dict[str, Decimal | int]) -> dict:
    return {
        "fast_ma": windows[0],
        "slow_ma": windows[1],
        "training": training.report(),
        "summary": {key: format(value, "f") if isinstance(value, Decimal) else value for key, value in totals.items()},
    }


def historical_backtest(settings: Settings, candles: list[Candle], expected_candles: int) -> dict:
    if expected_candles < len(candles) or expected_candles < 0:
        raise ValueError("Received more candles than requested")

    contiguous = _contiguous_tail(candles, INTERVAL_MS[settings.interval])
    baseline = settings.fast_ma, settings.slow_ma
    windows = _window_candidates(settings)
    alternatives = [pair for pair in windows if pair != baseline]
    warmup = max(slow for _, slow in windows)
    required = warmup + _MIN_SCORED_CANDLES
    report = {
        "status": "insufficient_data",
        "symbol": settings.symbol,
        "interval": settings.interval,
        "coverage": {
            "expected_candles": expected_candles,
            "received_candles": len(candles),
            "contiguous_candles": len(contiguous),
            "missing_candles": expected_candles - len(candles),
            "older_candles_before_gap": len(candles) - len(contiguous),
            "required_candles": required,
        },
        "settings": {
            "starting_quote_per_period": format(settings.initial_quote, "f"),
            "trade_quote": format(settings.trade_quote, "f"),
            "fee_bps": format(settings.fee_rate * 10_000, "f"),
            "slippage_bps": format(settings.slippage * 10_000, "f"),
        },
        "training_period": None,
        "periods": [],
        "baseline": None,
        "candidate": None,
        "candidate_count": len(alternatives),
        "candidate_eligible": False,
        "criteria": {},
        "thresholds": {"minimum_completed_trades": _MIN_COMPLETED_TRADES, "minimum_win_periods": _MIN_WINS},
        "candidate_win_periods": 0,
    }
    if len(contiguous) < required:
        return report

    split = warmup + (len(contiguous) - warmup) // 3
    training = {
        (fast, slow): _replay(contiguous, warmup, split, replace(settings, fast_ma=fast, slow_ma=slow))
        for fast, slow in windows
    }
    # Rank alternate settings using the early period only, then freeze one candidate.
    candidate = max(
        alternatives,
        key=lambda pair: (
            training[pair].net_quote, -training[pair].drawdown_pct,
            -abs(pair[0] - baseline[0]) - abs(pair[1] - baseline[1]),
        ),
        default=baseline,
    )
    candidate_settings = replace(settings, fast_ma=candidate[0], slow_ma=candidate[1])
    held_out = len(contiguous) - split
    periods = []
    baseline_results = []
    candidate_results = []
    for period in range(_TEST_PERIODS):
        start = split + held_out * period // _TEST_PERIODS
        end = split + held_out * (period + 1) // _TEST_PERIODS
        base_result = _replay(contiguous, start, end, settings)
        candidate_result = _replay(contiguous, start, end, candidate_settings)
        baseline_results.append(base_result)
        candidate_results.append(candidate_result)
        periods.append({
            **_period(contiguous, start, end),
            "baseline": base_result.report(),
            "candidate": candidate_result.report(),
        })

    base_totals = _totals(baseline_results)
    candidate_totals = _totals(candidate_results)
    wins = sum(result.net_quote > base.net_quote for base, result in zip(baseline_results, candidate_results))
    criteria = {
        "different_from_baseline": candidate != baseline,
        "positive_net_after_costs": candidate_totals["net_quote"] > 0,
        "better_net_than_baseline": candidate_totals["net_quote"] > base_totals["net_quote"],
        "drawdown_no_worse": candidate_totals["max_drawdown_pct"] <= base_totals["max_drawdown_pct"],
        "majority_periods": wins >= _MIN_WINS,
        "minimum_completed_trades": candidate_totals["completed_trades"] >= _MIN_COMPLETED_TRADES,
    }
    return {
        **report,
        "status": "ready",
        "training_period": _period(contiguous, warmup, split),
        "periods": periods,
        "baseline": _strategy_report(baseline, training[baseline], base_totals),
        "candidate": _strategy_report(candidate, training[candidate], candidate_totals),
        "candidate_eligible": all(criteria.values()),
        "criteria": criteria,
        "candidate_win_periods": wins,
    }
