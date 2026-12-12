"""Train and compare a buy filter in isolated historical paper replays."""

import argparse
import asyncio
import csv
import json
import logging
import os
import sqlite3
import tempfile
import time
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from decimal import Decimal
from pathlib import Path
from statistics import median

import httpx

from .config import Settings
from .historical_candles import _download
from .live_store import LiveStore, live_database_path
from .market import _TIME_URL
from .research import read_research_report, research_directory
from .training_market import TrainingBar, load_training_bars
from .training_model import fit_buy_score
from .training_strategy import FEATURE_NAMES, Sample, replay_training, training_samples


_DAY_MS = 86_400_000
_REPORT = "buy-filter-report.json"
_DAYS = 180
_HORIZONS = (1, 3, 6)
_MIN_VALIDATION_TRADES = 10


def read_training_report(directory: Path | None = None) -> dict | None:
    directory = directory if directory is not None else research_directory()
    try:
        report = json.loads((directory / _REPORT).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(report, dict) or report.get("status") != "ready" or report.get("mode") != "paper":
        raise ValueError("Invalid paper buy-filter report")
    return report


def _known_outcomes(samples: list[Sample], start: int, end: int) -> list[Sample]:
    return [sample for sample in samples if start <= sample.entry_ms < end
            and sample.policy_return_bps is not None and sample.policy_exit_ms is not None
            and sample.policy_exit_ms < end]


def _scored_entries(samples: list[Sample], scores: dict[int, float], start: int, end: int, cutoff: float) -> frozenset[int]:
    return frozenset(sample.signal_ms for sample in samples if start <= sample.entry_ms < end
                     and scores[sample.signal_ms] >= cutoff)


def evaluate_buy_filter(bars: list[TrainingBar], samples: list[Sample], settings: Settings, start: int, end: int) -> tuple[dict, dict[int, float]]:
    validation_start = start + 90 * _DAY_MS
    test_start = start + 135 * _DAY_MS
    if test_start >= end:
        raise ValueError("The replay needs strictly later test data")
    training = _known_outcomes(samples, start, validation_start)
    model = fit_buy_score([(sample.features, sample.policy_return_bps > 0) for sample in training])
    scores = {sample.signal_ms: model.score(sample.features) for sample in samples}

    # Fix possible thresholds from training only. Validation selects one, the test sees it once.
    ordered = sorted(scores[sample.signal_ms] for sample in training)
    cutoffs = sorted({ordered[(len(ordered) - 1) * percentile // 100] for percentile in (25, 50, 75)})
    trials = []
    for cutoff in cutoffs:
        allowed = _scored_entries(samples, scores, validation_start, test_start, cutoff)
        trials.append((cutoff, replay_training(bars, settings, validation_start, test_start, allowed)))
    eligible_trials = [trial for trial in trials if trial[1]["completed_trades"] >= _MIN_VALIDATION_TRADES]
    cutoff, validation_candidate = max(
        eligible_trials or trials,
        key=lambda item: (item[1]["net_usdt"], -item[1]["drawdown_pct"], item[1]["completed_trades"]),
    )
    validation_baseline = replay_training(bars, settings, validation_start, test_start)
    baseline = replay_training(bars, settings, test_start, end)
    test_allowed = _scored_entries(samples, scores, test_start, end, cutoff)
    candidate = replay_training(bars, settings, test_start, end, test_allowed)
    test_labels = _known_outcomes(samples, test_start, end)
    selected_labels = [sample for sample in test_labels if sample.signal_ms in test_allowed]
    horizon_counts = {f"{h}x15m": sum(sample.horizon_returns_bps.get(h) is not None for sample in samples)
                      for h in _HORIZONS}
    return {
        "model": asdict(model), "features": FEATURE_NAMES, "cutoff": cutoff,
        "trials": [{"cutoff": threshold, **result} for threshold, result in trials],
        "dataset": {"signals": len(samples), "horizon_labeled": horizon_counts,
                    "training_labeled": len(training), "training_profitable": sum(s.policy_return_bps > 0 for s in training),
                    "test_labeled": len(test_labels), "test_profitable": sum(s.policy_return_bps > 0 for s in test_labels),
                    "selected_test_labeled": len(selected_labels),
                    "selected_test_profitable": sum(s.policy_return_bps > 0 for s in selected_labels)},
        "split": {"start_ms": start, "validation_start_ms": validation_start, "test_start_ms": test_start, "end_ms": end},
        "validation": {"baseline": validation_baseline, "candidate": validation_candidate},
        "test": {"baseline": baseline, "candidate": candidate},
        "criteria": {
            "sufficient_validation_trades": bool(eligible_trials),
            "positive_validation_net": validation_candidate["net_usdt"] > 0,
            "positive_test_net": candidate["net_usdt"] > 0,
            "beats_baseline_on_test": candidate["net_usdt"] > baseline["net_usdt"],
            "test_drawdown_no_worse": candidate["drawdown_pct"] <= baseline["drawdown_pct"],
        },
    }, scores


def _quote_rows(directory: Path) -> dict[int, dict]:
    path = directory / "paper-signal-quotes.db"
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            "SELECT candle_close_ms, observed_ms, bid, ask, spread_bps, break_even_bps, paper_action, paper_reason "
            "FROM signal_quotes"
        )
        return {row["candle_close_ms"]: dict(row) for row in rows}


def observed_execution_costs() -> dict:
    path = Path(live_database_path())
    rates = {"BUY": [], "SELL": []}
    if path.is_file():
        for order in LiveStore(path).recent_orders(200):
            if (order.status == "pending" or order.fee_accounting_pending
                    or order.executed_qty <= 0 or order.executed_quote <= 0):
                continue
            price = order.executed_quote / order.executed_qty
            total = order.commission_base * price + order.commission_quote
            rates[order.side].append(total / order.executed_quote * 10_000)
    return {side: {"fills": len(values), "median_fee_bps": median(values) if values else None}
            for side, values in rates.items()}


@contextmanager
def _replace_file(destination: Path):
    staged = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=destination.parent, delete=False) as file:
            staged = Path(file.name)
            yield file
            file.flush()
            os.fsync(file.fileno())
        staged.replace(destination)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def _publish(directory: Path, report: dict, samples: list[Sample], scores: dict[int, float], quotes: dict[int, dict]) -> None:
    split = report["split"]
    filename = f"buy-filter-dataset-{report['generated_ms']}.csv"
    report["dataset"]["csv"] = filename
    report["dataset"]["matched_bid_ask"] = sum(sample.signal_ms in quotes for sample in samples)
    with _replace_file(directory / filename) as destination:
        quote_fields = ("observed_ms", "bid", "ask", "spread_bps", "break_even_bps", "paper_action", "paper_reason")
        fields = ("signal_ms", "entry_ms", "period", *FEATURE_NAMES,
                  *(f"net_bps_{h}x15m" for h in _HORIZONS), "policy_net_bps", "policy_exit_ms",
                  "score", "selected_by_model", *quote_fields)
        writer = csv.writer(destination)
        writer.writerow(fields)
        for sample in samples:
            period = ("train" if sample.entry_ms < split["validation_start_ms"]
                      else "validation" if sample.entry_ms < split["test_start_ms"] else "test")
            quote = quotes.get(sample.signal_ms, {})
            reason = quote.get("paper_reason", "") or ""
            if reason.lstrip().startswith(("=", "+", "-", "@")):
                quote = {**quote, "paper_reason": "'" + reason}
            score = scores[sample.signal_ms]
            writer.writerow((sample.signal_ms, sample.entry_ms, period, *sample.features,
                             *(sample.horizon_returns_bps.get(h) for h in _HORIZONS),
                             sample.policy_return_bps, sample.policy_exit_ms, score, int(score >= report["cutoff"]),
                             *(quote.get(key) for key in quote_fields)))
    with _replace_file(directory / _REPORT) as destination:
        json.dump(report, destination, ensure_ascii=False, default=str, indent=2)
        destination.write("\n")


async def run_training(use_latest: bool = False) -> dict:
    directory = research_directory()
    directory.mkdir(parents=True, exist_ok=True)
    reference = read_research_report() if not use_latest else None
    async with httpx.AsyncClient(timeout=12, trust_env=False, follow_redirects=False) as client:
        if reference is not None and reference.get("symbol") == "BTC/USDT":
            end = reference["requested_end_ms"] // 3_600_000 * 3_600_000
        else:
            response = await _download(client, _TIME_URL)
            clock = response.get("timestamp") if isinstance(response, dict) else None
            if type(clock) is not int or clock <= _DAYS * _DAY_MS:
                raise ValueError("Tokocrypto server time is unavailable")
            end = clock // 3_600_000 * 3_600_000
        start = end - _DAYS * _DAY_MS
        bars = await load_training_bars(client, directory / "buy-filter-bars.db", start, end)
    settings = Settings.from_env()
    settings = replace(settings, symbol="BTC/USDT", interval="15m", fast_ma=9, slow_ma=21,
                       initial_quote=Decimal("1000"), trade_quote=Decimal("8"), fee_rate=settings.live_fee_rate)
    samples = training_samples(bars, settings)
    report, scores = evaluate_buy_filter(bars, samples, settings, start, end)
    report.update({"status": "ready", "mode": "paper", "generated_ms": time.time_ns() // 1_000_000,
                   "market": "BTC/USDT", "interval": "15m", "source_candles": len(bars),
                   "fee_bps": settings.fee_rate * 10_000, "slippage_bps": settings.slippage * 10_000,
                   "order_limit_usdt": settings.trade_quote, "initial_cash_usdt": settings.initial_quote,
                   "stop_loss_pct": settings.stop_loss * 100, "observed_fill_fees": observed_execution_costs()})
    report["candidate_passes_paper_criteria"] = all(report["criteria"].values())
    _publish(directory, report, samples, scores, _quote_rows(directory))
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--latest", action="store_true", help="End at the most recent completed hour")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        result = asyncio.run(run_training(args.latest))
    except (OSError, sqlite3.Error, ValueError, ArithmeticError, httpx.HTTPError) as error:
        parser.exit(1, f"Paper training unavailable. {error}\n")
    print(json.dumps({key: result[key] for key in ("dataset", "split", "validation", "test", "criteria")}, default=str))


if __name__ == "__main__":
    main()
