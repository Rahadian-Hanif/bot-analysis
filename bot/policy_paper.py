"""Run a forward paper trial with a frozen BUY model based on policy exits."""

import asyncio
import json
import logging
import sqlite3
import time
from dataclasses import asdict, dataclass
from decimal import Decimal
from pathlib import Path

import httpx

from .breakeven_model import AnalogExample, MoveEstimator
from .breakeven_report import _cached_bars
from .config import Settings
from .policy_evaluation import MIN_BREAKEVEN_PCT, evaluate_policy_window, fit_policy_model
from .research import research_directory
from .training import _replace_file
from .training_market import load_training_bars
from .training_strategy import BAR_MS, BPS, HOUR_MS
from .two_hour_paper import _DECIMAL_SETTINGS, _TRIAL_FILE as _SOURCE_TRIAL, _read_json as _read_source


_TRIAL_FILE = "policy-paper-trial.json"
_REPORT_FILE = "policy-paper-report.json"
_FIT_CACHE = "buy-filter-bars.db"
_EVALUATION_CACHE = "policy-paper-bars.db"
_VERSION = 1
_DURATION_MS = 30 * 24 * HOUR_MS
_WARMUP_MS = 51 * HOUR_MS
_FINALIZATION_DELAY_MS = 20_000
_RETRY_SECONDS = 60
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _Trial:
    frozen_ms: int
    start_ms: int
    end_ms: int
    fit_start_ms: int
    fit_end_ms: int
    spread_bps: Decimal
    slippage_bps: Decimal
    min_breakeven_pct: Decimal
    settings: Settings
    model: MoveEstimator


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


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
        json.dump({"schema_version": _VERSION, **value}, destination, default=str, allow_nan=False)
        destination.write("\n")


def read_policy_report(directory: Path | None = None) -> dict | None:
    directory = directory if directory is not None else research_directory()
    report = _read_json(directory / _REPORT_FILE)
    if report is not None and (
        report.get("mode") != "paper" or report.get("status") not in {"waiting", "running", "complete"}
        or not isinstance(report.get("buy_signals"), list)
    ):
        raise ValueError("Invalid policy paper report")
    return report


def _settings(stored: dict) -> Settings:
    return Settings(**{key: Decimal(value) if key in _DECIMAL_SETTINGS else value for key, value in stored.items()})


def _decode_trial(stored: dict) -> _Trial:
    model = stored["model"]
    return _Trial(
        frozen_ms=stored["frozen_ms"], start_ms=stored["start_ms"], end_ms=stored["end_ms"],
        fit_start_ms=stored["fit_start_ms"], fit_end_ms=stored["fit_end_ms"],
        spread_bps=Decimal(stored["spread_bps"]), slippage_bps=Decimal(stored["slippage_bps"]),
        min_breakeven_pct=Decimal(stored["min_breakeven_pct"]), settings=_settings(stored["settings"]),
        model=MoveEstimator(
            centers=tuple(model["centers"]), scales=tuple(model["scales"]), neighbors=model["neighbors"],
            normalized_examples=tuple(
                AnalogExample(row["signal_ms"], tuple(row["features"]), Decimal(row["move_bps"]))
                for row in model["normalized_examples"]
            ),
        ),
    )


def _load_trial(directory: Path) -> _Trial:
    path = directory / _TRIAL_FILE
    stored = _read_json(path)
    if stored is not None:
        return _decode_trial(stored)

    source = _read_source(directory / _SOURCE_TRIAL)
    if source is None:
        raise ValueError("The frozen two-hour paper trial is required as the source of costs and risk settings.")
    settings = _settings(source["settings"])
    fit_start, fit_end = source["fit_start_ms"], source["fit_end_ms"]
    if (settings.symbol, settings.interval, settings.fast_ma, settings.slow_ma) != ("BTC/USDT", "15m", 9, 21):
        raise ValueError("The policy paper trial requires BTC/USDT SMA 9/21 on 15-minute candles.")
    if not 0 < fit_start < fit_end < _now_ms() or fit_start % HOUR_MS or fit_end % HOUR_MS:
        raise ValueError("The historical fit window must end before the new trial.")

    bars = _cached_bars(directory / _FIT_CACHE, fit_start, fit_end)
    model = fit_policy_model(bars, settings, fit_end)
    frozen_ms = _now_ms()
    start_ms = (frozen_ms // HOUR_MS + 1) * HOUR_MS
    trial = _Trial(
        frozen_ms, start_ms, start_ms + _DURATION_MS, fit_start, fit_end,
        Decimal(source["spread_bps"]), Decimal(source["slippage_bps"]), MIN_BREAKEVEN_PCT, settings, model,
    )
    _write_json(path, asdict(trial))
    return trial


async def refresh_policy_report(
    client: httpx.AsyncClient, directory: Path, trial: _Trial, previous: dict | None, *, now_ms: int,
) -> dict:
    available = (now_ms - _FINALIZATION_DELAY_MS) // HOUR_MS * HOUR_MS
    target = max(trial.start_ms, min(trial.end_ms, available))
    last_end = trial.start_ms
    if previous is not None:
        if (previous["frozen_ms"], previous["start_ms"], previous["end_ms"]) != (
            trial.frozen_ms, trial.start_ms, trial.end_ms,
        ):
            raise ValueError("The policy paper report does not match the frozen trial.")
        last_end = previous["observed_until_ms"]
        if target <= last_end:
            return previous

    results = {"baseline": None, "candidate": None, "test_buy_signals": 0, "accepted_signals": 0, "buy_signals": []}
    if target > trial.start_ms:
        cache = directory / _EVALUATION_CACHE
        warmup_start = trial.start_ms - _WARMUP_MS
        fetch_start = last_end if last_end > trial.start_ms else warmup_start
        bars = await load_training_bars(client, cache, fetch_start, target)
        if fetch_start > warmup_start:
            history = await asyncio.to_thread(_cached_bars, cache, warmup_start, fetch_start)
            bars = history + bars
        results = await asyncio.to_thread(
            evaluate_policy_window, bars, trial.settings, trial.model, trial.start_ms, target,
            min_breakeven_pct=trial.min_breakeven_pct,
        )

    status = "complete" if target == trial.end_ms else "running" if target > trial.start_ms else "waiting"
    settings = trial.settings
    report = {
        **results, "mode": "paper", "status": status, "market": settings.symbol, "interval": settings.interval,
        "generated_ms": now_ms, "frozen_ms": trial.frozen_ms, "start_ms": trial.start_ms, "end_ms": trial.end_ms,
        "observed_until_ms": target, "fit_start_ms": trial.fit_start_ms, "fit_end_ms": trial.fit_end_ms,
        "neighbors": trial.model.neighbors, "train_samples": len(trial.model.normalized_examples),
        "training_break_even_count": sum(row.move_bps >= 0 for row in trial.model.normalized_examples),
        "min_breakeven_pct": trial.min_breakeven_pct, "stop_loss_pct": settings.stop_loss * 100,
        "stop_check_minutes": BAR_MS // 60_000, "order_limit_usdt": settings.trade_quote,
        "initial_cash_usdt": settings.initial_quote, "fee_bps": settings.fee_rate * BPS,
        "spread_bps": trial.spread_bps, "slippage_bps": trial.slippage_bps,
    }
    await asyncio.to_thread(_write_json, directory / _REPORT_FILE, report)
    return report


async def run() -> None:
    directory = research_directory()
    trial = await asyncio.to_thread(_load_trial, directory)
    report = await asyncio.to_thread(read_policy_report, directory)
    logger.info("Loaded frozen BUY policy paper trial")
    async with httpx.AsyncClient(timeout=12, trust_env=False, follow_redirects=False) as client:
        while True:
            try:
                report = await refresh_policy_report(client, directory, trial, report, now_ms=_now_ms())
            except (OSError, sqlite3.Error, ArithmeticError, ValueError, httpx.HTTPError) as error:
                logger.warning("Policy paper data update postponed (%s)", type(error).__name__)
                await asyncio.sleep(_RETRY_SECONDS)
                continue
            if report["status"] == "complete":
                break
            next_hour = report["observed_until_ms"] + HOUR_MS + _FINALIZATION_DELAY_MS
            await asyncio.sleep(max(1, (next_hour - _now_ms()) / 1_000))
    logger.info("BUY policy paper trial completed and sealed")
    await asyncio.Event().wait()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
