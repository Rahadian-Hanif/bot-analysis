"""Evaluate a fixed historical BUY filter against the cost of breaking even."""

import json
import sqlite3
import time
from collections.abc import Sequence
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from statistics import median

from .breakeven_model import AnalogExample, MoveEstimator, fit_move_estimator
from .buy_horizon_audit import audit_buy_horizons
from .config import Settings
from .execution_stress_inputs import _split
from .execution_stress_report import _settings as replay_settings
from .historical_candles import _MAX_CANDLES
from .research import research_directory
from .training import _replace_file, read_training_report
from .training_market import TrainingBar, _read_window
from .training_strategy import BAR_MS, BPS, FEATURE_NAMES, buy_signal_inputs, replay_training


_REPORT = "break-even-filter-report.json"
_VERSION = 1
_HORIZON_MINUTES = 45
_HORIZON_MS = _HORIZON_MINUTES * 60_000
_NEIGHBORS = 25
_SPREAD_BPS = Decimal(2)


def read_breakeven_report(directory: Path | None = None) -> dict | None:
    directory = directory if directory is not None else research_directory()
    try:
        report = json.loads((directory / _REPORT).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if (
        not isinstance(report, dict) or report.get("mode") != "paper" or report.get("schema_version") != _VERSION
        or not all(isinstance(report.get(arm), dict) for arm in ("baseline", "candidate"))
    ):
        raise ValueError("Invalid paper break-even evaluation report")
    return report


def _cached_bars(path: Path, start_ms: int, end_ms: int) -> list[TrainingBar]:
    if (end_ms - start_ms) // BAR_MS > _MAX_CANDLES:
        raise ValueError("The evaluation period exceeds the training cache limit")
    cache = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(cache, uri=True, timeout=5)) as connection:
        bars = _read_window(connection, start_ms, end_ms)
    try:
        return [bars[opened] for opened in range(start_ms, end_ms, BAR_MS)]
    except KeyError as error:
        raise ValueError(f"A finalized five-minute bar is missing at {error.args[0]}.") from error


def _training_examples(
    bars: Sequence[TrainingBar], inputs: dict[int, tuple[float, ...]], fit_end_ms: int,
    *, horizon_ms: int = _HORIZON_MS,
) -> list[AnalogExample]:
    first = bars[0].open_ms
    examples = []
    for entry_ms, features in inputs.items():
        target = entry_ms + horizon_ms
        if not first <= entry_ms < target < fit_end_ms:
            continue
        entry = bars[(entry_ms - first) // BAR_MS].open_price
        future = bars[(target - first) // BAR_MS].open_price
        examples.append(AnalogExample(entry_ms - 1, features, (future / entry - 1) * BPS))
    return examples


def _break_even_bps(fee_rate: Decimal, price_adjustment: Decimal) -> Decimal:
    # Same quote-fee and symmetric price-adjustment convention as strategy.decide.
    buy_factor = (1 + price_adjustment) * (1 + fee_rate)
    sell_factor = (1 - price_adjustment) * (1 - fee_rate)
    if sell_factor <= 0:
        raise ValueError("Paper fees and price adjustment must stay below 100%")
    return (buy_factor / sell_factor - 1) * BPS


def _evaluate_period(
    bars: Sequence[TrainingBar], settings: Settings, inputs: dict[int, tuple[float, ...]], model: MoveEstimator,
    threshold: Decimal, start_ms: int, end_ms: int,
) -> dict:
    estimates = {entry - 1: model.estimate(features) for entry, features in inputs.items() if start_ms <= entry < end_ms}
    accepted = frozenset(signal for signal, move in estimates.items() if move >= threshold)
    return {
        "start_ms": start_ms, "end_ms": end_ms, "test_buy_signals": len(estimates), "accepted_signals": len(accepted),
        "median_estimated_move_bps": median(estimates.values()) if estimates else None,
        "max_estimated_move_bps": max(estimates.values(), default=None),
        "baseline": replay_training(bars, settings, start_ms, end_ms),
        "candidate": replay_training(bars, settings, start_ms, end_ms, accepted),
    }


def run_breakeven_report(directory: Path | None = None) -> dict:
    directory = directory if directory is not None else research_directory()
    source = read_training_report(directory)
    if source is None or (source.get("market"), source.get("interval")) != ("BTC/USDT", "15m"):
        raise ValueError("A BTC/USDT 15-minute training report is required")
    start, validation, test, end, generated = _split(source)
    bars = _cached_bars(directory / "buy-filter-bars.db", start, end)
    source_settings = replay_settings(directory, source)
    adjustment = source_settings.slippage + _SPREAD_BPS / (2 * BPS)
    threshold = _break_even_bps(source_settings.fee_rate, adjustment)
    settings = replace(source_settings, slippage=adjustment)

    inputs = buy_signal_inputs(bars, settings)
    examples = _training_examples(bars, inputs, validation)
    model = fit_move_estimator(examples, neighbors=_NEIGHBORS)
    validation_result = _evaluate_period(bars, settings, inputs, model, threshold, validation, test)
    test_result = _evaluate_period(bars, settings, inputs, model, threshold, test, end)
    report = {
        "schema_version": _VERSION, "mode": "paper", "market": settings.symbol, "interval": settings.interval,
        "generated_ms": time.time_ns() // 1_000_000, "source_report_generated_ms": generated,
        "fit_start_ms": start, "fit_end_ms": validation, "neighbors": _NEIGHBORS, "horizon_minutes": _HORIZON_MINUTES,
        "train_samples": len(examples), "features": FEATURE_NAMES, "break_even_bps": threshold,
        "fee_bps": settings.fee_rate * BPS, "spread_bps": _SPREAD_BPS, "slippage_bps": source_settings.slippage * BPS,
        "order_limit_usdt": settings.trade_quote, "initial_cash_usdt": settings.initial_quote,
        "validation": validation_result, "buy_audit": audit_buy_horizons(bars, settings, test, end), **test_result,
    }
    with _replace_file(directory / _REPORT) as destination:
        json.dump(report, destination, ensure_ascii=False, default=str, allow_nan=False, indent=2)
        destination.write("\n")
    return report


def main() -> None:
    try:
        report = run_breakeven_report()
    except (OSError, sqlite3.Error, ArithmeticError, KeyError, TypeError, ValueError) as error:
        raise SystemExit(f"Uji penyaring biaya impas gagal. {error}") from None
    print(json.dumps(report, ensure_ascii=False, default=str, allow_nan=False))


if __name__ == "__main__":
    main()
