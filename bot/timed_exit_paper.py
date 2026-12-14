"""Run a paper-only comparison of BTC crossover and time-limited exits."""

import asyncio
import logging
import sqlite3
import time
from decimal import Decimal
from itertools import pairwise
from pathlib import Path

import httpx

from .forward_health import POLL_SECONDS
from .forward_paper import ForwardConfig, _MAX_SIGNAL_AGE_MS, _settings
from .live_exchange import VenueError, _backoff, read_public_market
from .market import MarketDataError, fetch_candles
from .policy_paper import _read_json, _write_json
from .quote_paper import (
    _INTERVAL, _MARKET, _QUOTE_GRACE_MS, _TRIAL_FILE as _SOURCE_TRIAL,
    _candle_signal, _now_ms,
)
from .research import research_directory
from .timed_exit_store import TIME_CHECK_GRACE_SECONDS, TimedExitStore
from .training_strategy import BPS, SIGNAL_MS


_TRIAL_FILE = "timed-exit-paper-trial.json"
_STORE_FILE = "timed-exit-paper.db"
_PERIOD_MS = 10 * 86_400_000
_PERIOD_COUNT = 3
logger = logging.getLogger(__name__)


def _config(trial: dict, starts: int, ends: int) -> ForwardConfig:
    return ForwardConfig(
        started_ms=starts, ends_ms=ends, model_generated_ms=trial["frozen_ms"],
        fee_rate=Decimal(trial["fee_rate"]), order_limit=Decimal(trial["order_limit_usdt"]),
        stop_loss=Decimal(trial["stop_loss"]), max_daily_loss=Decimal(trial["max_daily_loss_usdt"]),
        max_position=Decimal(trial["max_position"]), max_rise_bps=Decimal(trial["max_rise_bps"]),
        cutoff=0, model=None, slippage=Decimal(trial["slippage_bps"]) / BPS,
    )


def _freeze_trial(directory: Path) -> dict:
    path = directory / _TRIAL_FILE
    trial = _read_json(path)
    if trial is not None:
        return trial
    source = _read_json(directory / _SOURCE_TRIAL)
    if source is None:
        raise ValueError("The saved BTC quote paper settings are required.")
    policy = source["policy"]
    settings = policy["settings"]
    if (settings["symbol"], settings["interval"], settings["fast_ma"], settings["slow_ma"]) != (_MARKET, _INTERVAL, 9, 21):
        raise ValueError("Timed exits require BTC/USDT 15-minute SMA 9/21.")
    frozen = _now_ms()
    starts = (frozen // SIGNAL_MS + 1) * SIGNAL_MS
    trial = {
        "schema_version": 1,
        "frozen_ms": frozen,
        "bounds_ms": [starts + index * _PERIOD_MS for index in range(_PERIOD_COUNT + 1)],
        "order_limit_usdt": settings["trade_quote"],
        "fee_rate": settings["fee_rate"],
        "stop_loss": settings["stop_loss"],
        "max_daily_loss_usdt": source["max_daily_loss_usdt"],
        "max_position": settings["max_position_quote"],
        "max_rise_bps": settings["live_max_entry_rise_bps"],
        "slippage_bps": policy["slippage_bps"],
    }
    _config(trial, starts, starts + _PERIOD_MS)
    _write_json(path, trial)
    return trial


def read_timed_exit_paper_report(directory: Path | None = None, *, now_ms: int | None = None) -> dict | None:
    directory = directory if directory is not None else research_directory()
    trial = _read_json(directory / _TRIAL_FILE)
    if trial is None:
        return None
    now = _now_ms() if now_ms is None else now_ms
    first, *_, end = trial["bounds_ms"]
    data = TimedExitStore(directory / _STORE_FILE).report()
    latest = None
    periods = []
    for starts, ends in pairwise(trial["bounds_ms"]):
        row = data.get(starts)
        observed = row["last_observed_ms"] if row else None
        if observed is None:
            status = "waiting" if now < ends else "no_data"
        else:
            latest = row
            if min(now, ends) - observed > _QUOTE_GRACE_MS:
                status = "stale" if now < ends else "incomplete"
            else:
                status = "running" if now < ends else "complete"
        periods.append({
            "starts_ms": starts, "ends_ms": ends, "status": status, "last_observed_ms": observed,
            "quote_samples": row["quote_samples"] if row else 0,
            "buy_signals": row["buy_signals"] if row else 0, "arms": row["arms"] if row else None,
        })
    return {
        "mode": "paper", "status": "complete" if now >= end else "running" if latest else "waiting",
        "market": _MARKET, "interval": _INTERVAL, "started_ms": first, "ends_ms": end,
        "last_observed_ms": latest and latest["last_observed_ms"],
        "last_bid": latest and latest["last_bid"], "last_ask": latest and latest["last_ask"],
        "order_limit_usdt": trial["order_limit_usdt"], "fee_bps": str(Decimal(trial["fee_rate"]) * BPS),
        "stop_loss_pct": str(Decimal(trial["stop_loss"]) * 100), "max_daily_loss_usdt": trial["max_daily_loss_usdt"],
        "quote_interval_seconds": POLL_SECONDS, "time_check_grace_seconds": TIME_CHECK_GRACE_SECONDS,
        "periods": periods,
    }


async def _observe_once(
    client: httpx.AsyncClient, store: TimedExitStore, config: ForwardConfig, last_checked_ms: int,
) -> int:
    now = _now_ms()
    expected = now // SIGNAL_MS * SIGNAL_MS - 1
    signal = "HOLD"
    checked = last_checked_ms
    if config.started_ms <= expected and checked < expected and now - expected <= _MAX_SIGNAL_AGE_MS:
        settings = _settings(config)
        try:
            candles = await fetch_candles(client, _MARKET, _INTERVAL, settings.slow_ma + 1)
            result = _candle_signal(candles, settings, expected)
            if result is not None:
                signal, checked = result, expected
        except (MarketDataError, httpx.HTTPError) as error:
            retry_after = _backoff(error.response) if isinstance(error, httpx.HTTPStatusError) else None
            if retry_after:
                raise VenueError("Public candles are throttled", retry_after=retry_after) from None
            logger.warning("BTC timed paper candle check postponed (%s)", type(error).__name__)
    market = await read_public_market(client)
    observed = _now_ms()
    if market.quote_expires_ms is None or observed >= market.quote_expires_ms:
        raise VenueError("Public quote expired before the timed-exit comparison.")
    await asyncio.to_thread(store.observe, config, market, observed, checked if signal != "HOLD" else None, signal)
    return checked


async def run() -> None:
    directory = research_directory()
    directory.mkdir(parents=True, exist_ok=True)
    trial = await asyncio.to_thread(_freeze_trial, directory)
    store = TimedExitStore(directory / _STORE_FILE)
    await asyncio.to_thread(store.initialize)
    logger.info("Loaded the frozen BTC timed-exit paper trial")
    async with httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False) as client:
        for starts, ends in pairwise(trial["bounds_ms"]):
            if _now_ms() >= ends:
                continue
            await asyncio.sleep(max(0, (starts - _now_ms()) / 1_000))
            config = _config(trial, starts, ends)
            checked = 0
            while _now_ms() < ends:
                started = time.monotonic()
                delay = POLL_SECONDS
                try:
                    checked = await _observe_once(client, store, config, checked)
                except VenueError as error:
                    delay = max(delay, error.retry_after or 0)
                    logger.warning("BTC timed paper quote unavailable (%s)", type(error).__name__)
                except (OSError, ValueError, ArithmeticError, sqlite3.Error, httpx.HTTPError) as error:
                    logger.warning("BTC timed observation postponed (%s)", type(error).__name__)
                await asyncio.sleep(max(0, min(delay - (time.monotonic() - started), (ends - _now_ms()) / 1_000)))
    logger.info("BTC timed-exit paper trial completed")
    await asyncio.Event().wait()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
