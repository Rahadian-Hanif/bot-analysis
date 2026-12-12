"""Publish an offline execution sensitivity report for the frozen BUY filter."""

import csv
import json
import sqlite3
import time
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from .config import Settings
from .execution_stress import replay_execution_stress
from .execution_stress_inputs import load_stress_inputs
from .forward_paper import ForwardStore
from .research import research_directory
from .training import _replace_file, read_training_report


_REPORT = "execution-stress-report.json"
_VERSION = 1


def read_stress_report(directory: Path | None = None) -> dict | None:
    directory = directory if directory is not None else research_directory()
    try:
        report = json.loads((directory / _REPORT).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if (
        not isinstance(report, dict) or report.get("mode") != "paper" or report.get("schema_version") != _VERSION
        or not isinstance(report.get("scenarios"), list)
    ):
        raise ValueError("Invalid execution stress report")
    return report


def _settings(directory: Path, training: dict) -> Settings:
    settings = Settings.from_env()
    frozen = ForwardStore(directory / "forward-paper.db").configuration()
    if frozen is not None and frozen.model_generated_ms == training["generated_ms"]:
        settings = replace(settings, max_position_quote=frozen.max_position, max_daily_loss_quote=frozen.max_daily_loss)
    initial = Decimal(training["initial_cash_usdt"])
    fee = Decimal(training["fee_bps"]) / 10_000
    slippage = Decimal(training["slippage_bps"]) / 10_000
    stop_loss = Decimal(training["stop_loss_pct"]) / 100
    if not all(value.is_finite() for value in (initial, fee, slippage, stop_loss)) or (
        initial < 8 or not 0 <= fee < 1 or not 0 <= slippage < 1 or not 0 < stop_loss < 1
    ):
        raise ValueError("The BUY filter report has invalid replay capital, costs, or risk settings")
    return replace(
        settings, symbol="BTC/USDT", interval="15m", fast_ma=9, slow_ma=21, initial_quote=initial,
        trade_quote=Decimal(8), fee_rate=fee, slippage=slippage, stop_loss=stop_loss,
    )


def run_stress_report(directory: Path | None = None) -> dict:
    directory = directory if directory is not None else research_directory()
    training = read_training_report(directory)
    if training is None:
        raise ValueError("The frozen BUY filter report is required")
    bars, start_ms, end_ms, accepted = load_stress_inputs(directory, training)
    settings = _settings(directory, training)
    scenarios = replay_execution_stress(bars, settings, start_ms, end_ms, accepted)
    report = {
        "schema_version": _VERSION, "mode": "paper", "market": settings.symbol, "interval": settings.interval,
        "start_ms": start_ms, "end_ms": end_ms, "generated_ms": time.time_ns() // 1_000_000,
        "model_generated_ms": training["generated_ms"], "cutoff": training["cutoff"], "selected_buys": len(accepted),
        "order_limit_usdt": settings.trade_quote, "initial_cash_usdt": settings.initial_quote,
        "slippage_bps": settings.slippage * 10_000, "scenarios": scenarios,
    }
    with _replace_file(directory / _REPORT) as destination:
        json.dump(report, destination, ensure_ascii=False, default=str, allow_nan=False, indent=2)
        destination.write("\n")
    return report


def main() -> None:
    try:
        report = run_stress_report()
    except (OSError, sqlite3.Error, csv.Error, ArithmeticError, KeyError, TypeError, ValueError) as error:
        raise SystemExit(f"Uji ketahanan eksekusi gagal. {error}") from None
    print(json.dumps(report, ensure_ascii=False, default=str, allow_nan=False))


if __name__ == "__main__":
    main()
