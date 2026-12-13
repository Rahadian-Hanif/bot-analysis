"""Run a fixed 30-day BTC/USDT paper comparison on new finalized candles."""

import asyncio
import json
import logging
import sqlite3
import time
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from pathlib import Path

import httpx

from .breakeven_model import AnalogExample, MoveEstimator
from .breakeven_report import _break_even_bps, _cached_bars, read_breakeven_report
from .config import Settings
from .execution_stress_report import _settings as replay_settings
from .research import research_directory
from .training import _replace_file, read_training_report
from .training_market import TrainingBar, load_training_bars
from .training_strategy import BPS, HOUR_MS
from .two_hour_evaluation import HORIZON_MINUTES, evaluate_two_hour_window, fit_two_hour_model


_TRIAL_FILE = "two-hour-paper-trial.json"
_REPORT_FILE = "two-hour-paper-report.json"
_OLD_CACHE = "buy-filter-bars.db"
_NEW_CACHE = "two-hour-paper-bars.db"
_VERSION = 1
_DURATION_MS = 30 * 86_400_000
_FINALIZATION_DELAY_MS = 20_000
_RETRY_SECONDS = 60
_DECIMAL_SETTINGS = (
    "initial_quote", "trade_quote", "max_position_quote", "max_daily_loss_quote", "stop_loss",
    "fee_rate", "slippage", "live_fee_rate", "live_max_entry_rise_bps",
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _Trial:
    start_ms: int
    end_ms: int
    audit_generated_ms: int
    fit_start_ms: int
    fit_end_ms: int
    spread_bps: Decimal
    slippage_bps: Decimal
    settings: Settings
    model: MoveEstimator


def _read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(value, dict) or value.get("schema_version") != _VERSION:
        raise ValueError(f"Invalid {path.name}")
    return value


def _write_json(path: Path, value: dict) -> None:
    with _replace_file(path) as destination:
        json.dump(value, destination, default=str, ensure_ascii=False, allow_nan=False)
        destination.write("\n")


def read_two_hour_report(directory: Path | None = None) -> dict | None:
    directory = directory if directory is not None else research_directory()
    report = _read_json(directory / _REPORT_FILE)
    if report is not None and (report.get("mode") != "paper" or report.get("status") not in {"waiting", "running", "complete"}):
        raise ValueError("Invalid two-hour paper report")
    return report


def _load_trial(directory: Path) -> _Trial:
    path = directory / _TRIAL_FILE
    encoded = _read_json(path)
    if encoded is not None:
        settings = encoded["settings"]
        for field in _DECIMAL_SETTINGS:
            settings[field] = Decimal(settings[field])
        stored = encoded["model"]
        model = MoveEstimator(
            centers=tuple(stored["centers"]), scales=tuple(stored["scales"]), neighbors=stored["neighbors"],
            normalized_examples=tuple(AnalogExample(row["signal_ms"], tuple(row["features"]), Decimal(row["move_bps"]))
                                      for row in stored["normalized_examples"]),
        )
        return _Trial(
            start_ms=encoded["start_ms"], end_ms=encoded["end_ms"], audit_generated_ms=encoded["audit_generated_ms"],
            fit_start_ms=encoded["fit_start_ms"], fit_end_ms=encoded["fit_end_ms"],
            spread_bps=Decimal(encoded["spread_bps"]), slippage_bps=Decimal(encoded["slippage_bps"]),
            settings=Settings(**settings), model=model,
        )

    audit = read_breakeven_report(directory)
    training = read_training_report(directory)
    if audit is None or training is None or not audit.get("buy_audit"):
        raise ValueError("The original BUY horizon audit and training report are required")
    if audit["source_report_generated_ms"] != training["generated_ms"]:
        raise ValueError("The audit and training report must refer to the same historical window")
    fit_start, fit_end, start_ms = (audit[key] for key in ("fit_start_ms", "fit_end_ms", "end_ms"))
    split = training["split"]
    if (
        (fit_start, fit_end, start_ms) != (split["start_ms"], split["validation_start_ms"], split["end_ms"])
        or not 0 < fit_start < fit_end < start_ms or any(ms % HOUR_MS for ms in (fit_start, fit_end, start_ms))
        or start_ms - fit_end < 51 * HOUR_MS
    ):
        raise ValueError("The BUY audit must have aligned fit and fresh test periods")

    settings = replay_settings(directory, training)
    spread_bps = Decimal(audit["spread_bps"])
    slippage_bps = Decimal(audit["slippage_bps"])
    fee_bps = Decimal(audit["fee_bps"])
    if any(not value.is_finite() or value < 0 for value in (spread_bps, slippage_bps, fee_bps)):
        raise ValueError("The BUY audit cost assumptions are invalid")
    adjustment = (slippage_bps + spread_bps / 2) / BPS
    if adjustment >= 1 or fee_bps >= BPS:
        raise ValueError("The BUY audit cost assumptions exceed the simulation limit")
    settings = replace(settings, fee_rate=fee_bps / BPS, slippage=adjustment)
    fit_bars = _cached_bars(directory / _OLD_CACHE, fit_start, fit_end)
    model, _ = fit_two_hour_model(fit_bars, settings, fit_end)
    trial = _Trial(
        start_ms, start_ms + _DURATION_MS, audit["generated_ms"], fit_start, fit_end,
        spread_bps, slippage_bps, settings, model,
    )
    _write_json(path, {"schema_version": _VERSION, **asdict(trial)})
    return trial


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _ready_until(trial: _Trial, now_ms: int) -> int:
    available = (now_ms - _FINALIZATION_DELAY_MS) // HOUR_MS * HOUR_MS
    return max(trial.start_ms, min(trial.end_ms, available))


async def refresh_two_hour_report(
    client: httpx.AsyncClient, directory: Path, trial: _Trial, warmup: list[TrainingBar],
    previous: dict | None, *, now_ms: int,
) -> dict:
    target = _ready_until(trial, now_ms)
    if previous is not None:
        if (previous["start_ms"], previous["end_ms"], previous["audit_generated_ms"]) != (
            trial.start_ms, trial.end_ms, trial.audit_generated_ms,
        ):
            raise ValueError("The displayed report does not match the frozen two-hour trial")
        last_end = previous["observed_until_ms"]
        if target <= last_end:
            return previous
    else:
        last_end = trial.start_ms

    results = {"baseline": None, "candidate": None, "test_buy_signals": 0, "accepted_signals": 0,
               "max_estimated_move_bps": None}
    if target > trial.start_ms:
        cache = directory / _NEW_CACHE
        fresh = await load_training_bars(client, cache, last_end, target)
        bars = warmup + fresh
        if last_end > trial.start_ms:
            history = await asyncio.to_thread(_cached_bars, cache, trial.start_ms, last_end)
            bars = warmup + history + fresh
        results = await asyncio.to_thread(
            evaluate_two_hour_window, bars, trial.settings, trial.model, trial.start_ms, target,
        )
    status = "complete" if target == trial.end_ms else "running" if target > trial.start_ms else "waiting"
    report = {
        **results, "schema_version": _VERSION, "mode": "paper", "status": status,
        "market": trial.settings.symbol, "interval": trial.settings.interval, "generated_ms": now_ms,
        "start_ms": trial.start_ms, "end_ms": trial.end_ms, "observed_until_ms": target,
        "audit_generated_ms": trial.audit_generated_ms, "fit_start_ms": trial.fit_start_ms, "fit_end_ms": trial.fit_end_ms,
        "neighbors": trial.model.neighbors, "train_samples": len(trial.model.normalized_examples),
        "horizon_minutes": HORIZON_MINUTES, "order_limit_usdt": trial.settings.trade_quote,
        "break_even_bps": _break_even_bps(trial.settings.fee_rate, trial.settings.slippage),
        "fee_bps": trial.settings.fee_rate * BPS, "spread_bps": trial.spread_bps, "slippage_bps": trial.slippage_bps,
    }
    await asyncio.to_thread(_write_json, directory / _REPORT_FILE, report)
    return report


async def run() -> None:
    directory = research_directory()
    trial = await asyncio.to_thread(_load_trial, directory)
    warmup = await asyncio.to_thread(_cached_bars, directory / _OLD_CACHE, trial.start_ms - 51 * HOUR_MS, trial.start_ms)
    report = read_two_hour_report(directory)
    logger.info("Loaded the fixed two-hour paper trial")
    async with httpx.AsyncClient(timeout=12, trust_env=False, follow_redirects=False) as client:
        while True:
            try:
                report = await refresh_two_hour_report(client, directory, trial, warmup, report, now_ms=_now_ms())
            except (OSError, sqlite3.Error, ArithmeticError, ValueError, httpx.HTTPError) as error:
                logger.warning("Two-hour paper data update postponed (%s)", type(error).__name__)
                await asyncio.sleep(_RETRY_SECONDS)
                continue
            if report["status"] == "complete":
                break
            now = _now_ms()
            next_hour = report["observed_until_ms"] + HOUR_MS + _FINALIZATION_DELAY_MS
            await asyncio.sleep(max(1, (next_hour - now) / 1_000))
    logger.info("Two-hour paper trial completed and sealed")
    await asyncio.Event().wait()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
