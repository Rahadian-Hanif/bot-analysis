"""Compare BTC 5m scalping with the 15m SMA crossover on the same public quotes."""

import asyncio
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from pathlib import Path

import httpx

from .config import INTERVAL_MS
from .forward_paper import ForwardConfig, _MAX_SIGNAL_AGE_MS
from .live_exchange import VenueError, _backoff, read_public_market
from .live_worker import JAKARTA
from .market import Candle, MarketDataError, fetch_candles
from .policy_paper import _read_json, _write_json
from .quote_paper import _MARKET, _TRIAL_FILE as _QUOTE_TRIAL, _now_ms
from .research import research_directory
from .scalping_store import MAX_HOLD_MINUTES, QUOTE_INTERVAL_SECONDS, ScalpingStore
from .strategy import Analysis, analyze
from .training_strategy import BPS


_TRIAL_FILE = "scalping-paper-trial.json"
_STORE_FILE = "scalping-paper.db"
_FAST_INTERVAL = "5m"
_TREND_INTERVAL = "15m"
_PERIOD_MS = 10 * 86_400_000
_PERIOD_COUNT = 3
_ORDER_USDT = Decimal(8)
_DAILY_LOSS_USDT = Decimal(1)
_SMA_FAST = 9
_SMA_SLOW = 21
_QUOTE_GRACE_MS = 3 * QUOTE_INTERVAL_SECONDS * 1000
_MIN_COMPLETE_QUOTE_COVERAGE = 0.90
_CANDLE_TIMEOUT_SECONDS = 5
_NO_SIGNAL = (None, "HOLD")
logger = logging.getLogger(__name__)


def _expected_close(now: int, interval: str) -> int:
    width = INTERVAL_MS[interval]
    return now // width * width - 1


def _confirmed_analysis(candles: list[Candle], interval: str, expected: int) -> Analysis | None:
    closed = [candle for candle in candles if candle.close_time <= expected][-_SMA_SLOW - 1:]
    if len(closed) < _SMA_SLOW + 1 or closed[-1].close_time != expected:
        return None
    width = INTERVAL_MS[interval]
    first = expected + 1 - len(closed) * width
    if any(
        candle.open_time != first + index * width or candle.close_time != candle.open_time + width - 1
        for index, candle in enumerate(closed)
    ):
        raise MarketDataError("BTC scalping requires consecutive finalized candles.")
    return analyze([candle.close for candle in closed], _SMA_FAST, _SMA_SLOW)


@dataclass(slots=True)
class _SignalFeed:
    confirmed: dict[str, tuple[int, Analysis]] = field(default_factory=dict)

    async def refresh(self, client: httpx.AsyncClient, now: int) -> None:
        pending = []
        for interval in (_TREND_INTERVAL, _FAST_INTERVAL):
            expected = _expected_close(now, interval)
            previous = self.confirmed.get(interval)
            if previous is not None and previous[0] >= expected:
                continue
            if interval == _FAST_INTERVAL and now - expected > _MAX_SIGNAL_AGE_MS:
                continue
            pending.append(self._read(client, interval, expected))
        if pending:
            retry = max(await asyncio.gather(*pending))
            if retry:
                raise VenueError("Public BTC candles are throttled.", retry_after=retry)

    async def _read(self, client: httpx.AsyncClient, interval: str, expected: int) -> int:
        try:
            candles = await asyncio.wait_for(
                fetch_candles(client, _MARKET, interval, _SMA_SLOW + 2), timeout=_CANDLE_TIMEOUT_SECONDS,
            )
            result = _confirmed_analysis(candles, interval, expected)
        except (MarketDataError, httpx.HTTPError, TimeoutError) as error:
            retry = _backoff(error.response) if isinstance(error, httpx.HTTPStatusError) else None
            logger.warning("BTC %s paper candle unavailable (%s)", interval, type(error).__name__)
            return retry or 0
        if result is not None:
            self.confirmed[interval] = (expected, result)
        return 0

    def _current_signal(self, interval: str, observed: int, starts: int) -> tuple[int | None, str]:
        cached = self.confirmed.get(interval)
        if cached is None:
            return _NO_SIGNAL
        timestamp, analysis = cached
        if timestamp < starts or timestamp != _expected_close(observed, interval) or observed - timestamp > _MAX_SIGNAL_AGE_MS:
            return _NO_SIGNAL
        return timestamp, analysis.signal

    def signals(self, observed: int, starts: int) -> tuple[tuple[int | None, str], tuple[int | None, str], str | None]:
        baseline = self._current_signal(_TREND_INTERVAL, observed, starts)
        scalp = self._current_signal(_FAST_INTERVAL, observed, starts)
        timestamp, signal = scalp
        if signal != "BUY":
            return baseline, scalp, None
        trend = self.confirmed.get(_TREND_INTERVAL)
        required_close = _expected_close(timestamp + 1, _TREND_INTERVAL)
        if trend is None or trend[0] != required_close:
            return baseline, (timestamp, "HOLD"), "trend_unavailable"
        if trend[1].fast_ma_value <= trend[1].slow_ma_value:
            return baseline, (timestamp, "HOLD"), "trend_down"
        return baseline, scalp, None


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
    existing = _read_json(path)
    if existing is not None:
        return existing
    source = _read_json(directory / _QUOTE_TRIAL)
    if source is None:
        raise ValueError("The saved BTC quote paper settings are required.")
    policy = source["policy"]
    settings = policy["settings"]
    if (settings["symbol"], settings["interval"], settings["fast_ma"], settings["slow_ma"]) != (_MARKET, _TREND_INTERVAL, _SMA_FAST, _SMA_SLOW):
        raise ValueError("Scalping paper requires a BTC/USDT SMA 9/21 baseline.")
    frozen = _now_ms()
    start_grid = INTERVAL_MS[_TREND_INTERVAL]
    starts = (frozen // start_grid + 1) * start_grid
    first_end = datetime.fromtimestamp((starts + _PERIOD_MS) / 1000, JAKARTA)
    midnight = first_end.replace(hour=0, minute=0, second=0, microsecond=0)
    if first_end != midnight:
        midnight += timedelta(days=1)
    # Restart the independent portfolios only when the daily loss budget also resets.
    first_ends_ms = int(midnight.timestamp()) * 1000
    trial = {
        "schema_version": 1, "frozen_ms": frozen,
        "bounds_ms": [starts, *(first_ends_ms + index * _PERIOD_MS for index in range(_PERIOD_COUNT))],
        "order_limit_usdt": str(_ORDER_USDT), "max_daily_loss_usdt": str(_DAILY_LOSS_USDT),
        "fee_rate": settings["fee_rate"], "stop_loss": settings["stop_loss"],
        "max_position": settings["max_position_quote"], "max_rise_bps": settings["live_max_entry_rise_bps"],
        "slippage_bps": policy["slippage_bps"],
    }
    _config(trial, starts, first_ends_ms)
    _write_json(path, trial)
    return trial


def read_scalping_paper_report(directory: Path | None = None, *, now_ms: int | None = None) -> dict | None:
    directory = directory if directory is not None else research_directory()
    trial = _read_json(directory / _TRIAL_FILE)
    if trial is None:
        return None
    now = _now_ms() if now_ms is None else now_ms
    first, *_, end = trial["bounds_ms"]
    data = ScalpingStore(directory / _STORE_FILE).report()
    latest = None
    periods = []
    for starts, ends in pairwise(trial["bounds_ms"]):
        row = data.get(starts)
        observed = row["last_observed_ms"] if row else None
        samples = row["quote_samples"] if row else 0
        if observed is None:
            status = "waiting" if now < ends else "no_data"
        else:
            latest = observed
            low_coverage = samples < (ends - starts) / (QUOTE_INTERVAL_SECONDS * 1000) * _MIN_COMPLETE_QUOTE_COVERAGE
            stale = min(now, ends) - observed > _QUOTE_GRACE_MS
            if now >= ends:
                status = "incomplete" if stale or low_coverage else "complete"
            else:
                status = "stale" if stale else "running"
        periods.append({
            "starts_ms": starts, "ends_ms": ends, "status": status, "last_observed_ms": observed,
            "first_observed_ms": row["first_observed_ms"] if row else None,
            "quote_samples": samples, "arms": row["arms"] if observed is not None else None,
        })
    return {
        "mode": "paper", "status": "complete" if now >= end else "running" if latest is not None else "waiting",
        "market": _MARKET, "signal_interval": _FAST_INTERVAL, "trend_interval": _TREND_INTERVAL,
        "baseline_interval": _TREND_INTERVAL, "started_ms": first, "ends_ms": end, "last_observed_ms": latest,
        "order_limit_usdt": trial["order_limit_usdt"], "max_daily_loss_usdt": trial["max_daily_loss_usdt"],
        "fee_bps": str(Decimal(trial["fee_rate"]) * BPS), "stop_loss_pct": str(Decimal(trial["stop_loss"]) * 100),
        "quote_interval_seconds": QUOTE_INTERVAL_SECONDS, "max_hold_minutes": MAX_HOLD_MINUTES, "periods": periods,
    }


async def _observe_once(
    client: httpx.AsyncClient, store: ScalpingStore, config: ForwardConfig, feed: _SignalFeed,
) -> int | None:
    await feed.refresh(client, _now_ms())
    market = await read_public_market(client)
    observed = _now_ms()
    if market.quote_expires_ms is None or observed >= market.quote_expires_ms:
        raise VenueError("Public quote expired before the BTC scalping comparison.")
    if observed >= config.ends_ms:
        return None
    baseline, scalp, block = feed.signals(observed, config.started_ms)
    return await asyncio.to_thread(
        store.observe, config, market, observed, baseline=baseline, scalp=scalp, scalp_buy_block=block,
    )


async def run() -> None:
    directory = research_directory()
    directory.mkdir(parents=True, exist_ok=True)
    trial = await asyncio.to_thread(_freeze_trial, directory)
    store = ScalpingStore(directory / _STORE_FILE)
    await asyncio.to_thread(store.initialize)
    logger.info("Loaded frozen BTC scalping paper trial")
    async with httpx.AsyncClient(timeout=8, trust_env=False, follow_redirects=False) as client:
        feed = _SignalFeed()
        for starts, ends in pairwise(trial["bounds_ms"]):
            await asyncio.sleep(max(0, (starts - _now_ms()) / 1000))
            config = _config(trial, starts, ends)
            while _now_ms() < ends:
                started = time.monotonic()
                retry_after = None
                deadline = None
                try:
                    deadline = await _observe_once(client, store, config, feed)
                except VenueError as error:
                    retry_after = error.retry_after
                    logger.warning("BTC scalping quote unavailable (%s)", type(error).__name__)
                except (OSError, ValueError, ArithmeticError, sqlite3.Error, httpx.HTTPError) as error:
                    logger.warning("BTC scalping observation postponed (%s)", type(error).__name__)
                remaining = QUOTE_INTERVAL_SECONDS - (time.monotonic() - started)
                now = _now_ms()
                if deadline is not None and deadline > now:
                    remaining = min(remaining, (deadline - now) / 1000)
                await asyncio.sleep(max(0, min(remaining, (ends - now) / 1000), retry_after or 0))
    logger.info("BTC scalping paper comparison completed")
    await asyncio.Event().wait()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
