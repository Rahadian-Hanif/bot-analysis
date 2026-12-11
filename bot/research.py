"""Backtest completed public candles or run an eligible candidate on paper."""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import tempfile
import time
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx

from .config import MAX_SLOW_MA, Settings, is_recent
from .historical_backtest import historical_backtest
from .historical_candles import backfill_history
from .store import read_status
from .worker import run as run_paper


# Standard published Tokocrypto fee, including tax and the exchange fee for USDT pairs.
_DEFAULT_FEE_BPS = Decimal("40.44")
_REPORT_NAME = "backtest-report.json"


def research_directory() -> Path:
    return Path(os.getenv("RESEARCH_DIR", "data/research"))


def read_research_report() -> dict | None:
    try:
        with (research_directory() / _REPORT_NAME).open(encoding="utf-8") as handle:
            report = json.load(handle)
    except FileNotFoundError:
        return None
    if not isinstance(report, dict) or report.get("status") not in {"ready", "insufficient_data"}:
        raise ValueError("Invalid historical backtest report")
    return report


def _publish_report(directory: Path, report: dict) -> None:
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=directory, encoding="utf-8", delete=False) as handle:
            temporary_path = Path(handle.name)
            json.dump(report, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        temporary_path.replace(directory / _REPORT_NAME)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def _positive(value: Decimal, name: str) -> Decimal:
    if not value.is_finite() or value <= 0:
        raise ValueError(f"{name} must be positive and finite")
    return value


def _bounded_rate(rate: Decimal, name: str) -> Decimal:
    if not rate.is_finite() or not 0 <= rate < 1:
        raise ValueError(f"{name} must be between 0% inclusive and 100% exclusive")
    return rate


def _decimal_argument(value: str) -> Decimal:
    try:
        return Decimal(value)
    except InvalidOperation:
        raise argparse.ArgumentTypeError("value must be a decimal number") from None


async def run_backtest(settings: Settings, days: int) -> dict:
    directory = research_directory()
    directory.mkdir(parents=True, exist_ok=True)
    logging.info("Reading up to %d days of %s %s candles", days, settings.symbol, settings.interval)
    async with httpx.AsyncClient(timeout=12, trust_env=False, follow_redirects=False) as client:
        history = await backfill_history(client, directory / "historical-candles.db", settings.symbol, settings.interval, days)
    report = historical_backtest(settings, history.candles, history.expected_candles)
    report.update(
        requested_days=days,
        requested_start_ms=history.start_ms,
        requested_end_ms=history.end_ms,
        generated_ms=time.time_ns() // 1_000_000,
        risk={
            "max_position_quote": format(settings.max_position_quote, "f"),
            "max_daily_loss_quote": format(settings.max_daily_loss_quote, "f"),
            "stop_loss_pct": format(settings.stop_loss * 100, "f"),
        },
    )
    _publish_report(directory, report)
    return report


def candidate_configuration(report: dict) -> tuple[Settings, Path]:
    if report.get("status") != "ready" or report.get("candidate_eligible") is not True:
        raise ValueError("The historical report has no eligible candidate")
    current = Settings.from_env()
    if (report["symbol"], report["interval"]) != (current.symbol, current.interval):
        raise ValueError("Candidate market or interval no longer matches the application")
    candidate, assumptions, risk = report["candidate"], report["settings"], report["risk"]
    fast, slow = candidate["fast_ma"], candidate["slow_ma"]
    if type(fast) is not int or type(slow) is not int or not 1 <= fast < slow <= MAX_SLOW_MA:
        raise ValueError("The historical candidate has invalid moving-average windows")

    settings = replace(
        current, fast_ma=fast, slow_ma=slow,
        initial_quote=_positive(Decimal(assumptions["starting_quote_per_period"]), "Starting balance"),
        trade_quote=_positive(Decimal(assumptions["trade_quote"]), "Order limit"),
        fee_rate=_bounded_rate(Decimal(assumptions["fee_bps"]) / 10_000, "Fee"),
        slippage=_bounded_rate(Decimal(assumptions["slippage_bps"]) / 10_000, "Slippage"),
        max_position_quote=_positive(Decimal(risk["max_position_quote"]), "Position limit"),
        max_daily_loss_quote=_positive(Decimal(risk["max_daily_loss_quote"]), "Daily loss limit"),
        stop_loss=_bounded_rate(Decimal(risk["stop_loss_pct"]) / 100, "Stop loss"),
    )
    identity = json.dumps([settings.symbol, settings.interval, fast, slow, assumptions, risk], sort_keys=True)
    fingerprint = hashlib.sha256(identity.encode()).hexdigest()[:16]
    return settings, research_directory() / f"candidate-{fingerprint}.db"


def research_dashboard() -> dict:
    report = read_research_report()
    paper = None
    if report and report.get("candidate_eligible") is True:
        try:
            settings, path = candidate_configuration(report)
            if not path.is_file():
                paper = {"status": "waiting"}
            else:
                decision = read_status(str(path))["latest_decision"]
                if decision is None:
                    paper = {"status": "waiting"}
                else:
                    close = decision["candle_close"]
                    fresh = is_recent(close, settings.interval, grace_seconds=settings.poll_seconds + 20)
                    paper = {"status": "active" if fresh else "stale", "latest_action": decision["action"], "candle_close": close}
        except (sqlite3.Error, ValueError, InvalidOperation, KeyError, TypeError):
            paper = {"status": "unavailable"}
    return {"report": report, "paper_candidate": paper}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=180)
    parser.add_argument("--order-limit", type=_decimal_argument)
    parser.add_argument("--daily-loss", type=_decimal_argument)
    parser.add_argument("--fee-bps", type=_decimal_argument, default=_DEFAULT_FEE_BPS)
    parser.add_argument("--paper-candidate", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    try:
        if args.paper_candidate:
            report = read_research_report()
            if report is None:
                raise ValueError("Run the historical backtest before starting a candidate")
            settings, path = candidate_configuration(report)
            logging.info("Paper candidate MA %s/%s", settings.fast_ma, settings.slow_ma)
            asyncio.run(run_paper(settings, str(path)))
            return

        current = Settings.from_env()
        order_limit = current.trade_quote if args.order_limit is None else _positive(args.order_limit, "Order limit")
        loss_limit = current.max_daily_loss_quote if args.daily_loss is None else _positive(args.daily_loss, "Daily loss limit")
        settings = replace(
            current, trade_quote=order_limit, max_daily_loss_quote=loss_limit,
            fee_rate=_bounded_rate(args.fee_bps / 10_000, "Fee"),
        )
        report = asyncio.run(run_backtest(settings, args.days))
    except (OSError, sqlite3.Error, httpx.HTTPError, ValueError, InvalidOperation, KeyError) as exc:
        parser.exit(1, f"Historical research unavailable. {exc}\n")

    baseline, candidate = report.get("baseline"), report.get("candidate")
    print(json.dumps({
        "status": report["status"], "coverage": report["coverage"],
        "baseline": baseline["summary"] if baseline else None,
        "candidate": candidate["summary"] if candidate else None,
        "candidate_windows": [candidate["fast_ma"], candidate["slow_ma"]] if candidate else None,
        "candidate_eligible": report["candidate_eligible"], "criteria": report["criteria"],
    }, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
