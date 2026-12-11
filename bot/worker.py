import asyncio
import logging
import math
import sqlite3
import time
from dataclasses import replace
from uuid import uuid4

import httpx

from .config import INTERVAL_MS, Settings, database_path, is_recent
from .market import MarketDataError, fetch_candles
from .monitor_health import WorkerHealth, start_worker_health, write_worker_health
from .store import initialize, load_state, record_decision
from .strategy import decide


logger = logging.getLogger(__name__)


async def process_latest_candle(client: httpx.AsyncClient, path: str, settings: Settings) -> None:
    candles = await fetch_candles(client, settings.symbol, settings.interval, settings.slow_ma + 1)
    if len(candles) <= settings.slow_ma:
        raise MarketDataError("Too few closed candles to evaluate the strategy")

    width = INTERVAL_MS[settings.interval]
    if any(candle.close_time - candle.open_time + 1 != width for candle in candles) or any(
        previous.close_time + 1 != current.open_time
        for previous, current in zip(candles, candles[1:])
    ):
        raise MarketDataError("Closed candles have a gap or unexpected interval")

    candle = candles[-1]
    if not is_recent(candle.close_time, settings.interval):
        raise MarketDataError("Latest closed candle is stale or ahead of the local clock")

    state = await asyncio.to_thread(load_state, path)
    if state.last_candle_open is not None and state.last_candle_open >= candle.open_time:
        return

    result = decide(state, candle, [item.close for item in candles], settings)
    if not is_recent(candle.close_time, settings.interval):
        return
    saved = await asyncio.to_thread(
        record_decision,
        path,
        state.last_candle_open,
        result.state,
        candle_close=candle.close_time,
        price=candle.close,
        signal=result.signal,
        action=result.action,
        reason=result.reason,
        equity=result.equity,
        fill_price=result.fill_price,
        fill_quantity=result.fill_quantity,
        fee=result.fee,
        fast_ma_value=result.analysis.fast_ma_value,
        slow_ma_value=result.analysis.slow_ma_value,
    )
    if saved:
        logger.info(
            "paper %s %s candle=%d signal=%s action=%s reason=%s equity=%s",
            settings.symbol, settings.interval, candle.open_time, result.signal,
            result.action, result.reason, result.equity,
        )


def retry_after(error: httpx.HTTPError) -> float:
    if not isinstance(error, httpx.HTTPStatusError) or error.response.status_code not in (418, 429, 503):
        return 0
    try:
        delay = float(error.response.headers.get("Retry-After", "0"))
    except ValueError:
        return 0
    return max(0, delay) if math.isfinite(delay) else 0


async def _persist_worker_health(path: str, health: WorkerHealth, registered: bool) -> bool:
    persist = write_worker_health if registered else start_worker_health
    try:
        await asyncio.to_thread(persist, path, health)
    except sqlite3.Error:
        logger.warning("Could not update worker health in SQLite")
        return registered
    return True


async def run(settings: Settings | None = None, path: str | None = None) -> None:
    settings = settings or Settings.from_env()
    path = path or database_path()
    await asyncio.to_thread(initialize, path, settings.initial_quote, settings.symbol, settings.interval)
    logger.info("Starting paper worker for %s %s", settings.symbol, settings.interval)

    started_at = time.time_ns() // 1_000_000
    health = WorkerHealth(uuid4().hex, started_at, started_at, None, 0, None, None)
    registered = await _persist_worker_health(path, health, registered=False)
    backoff = float(settings.poll_seconds)
    loop = asyncio.get_running_loop()
    async with httpx.AsyncClient(timeout=10.0, headers={"User-Agent": "bot-analysis/1.0"}) as client:
        while True:
            try:
                await process_latest_candle(client, path, settings)
            except (MarketDataError, httpx.HTTPError) as exc:
                exchange_delay = retry_after(exc) if isinstance(exc, httpx.HTTPError) else 0
                delay = max(backoff, exchange_delay)
                next_poll = loop.time() + delay
                now = time.time_ns() // 1_000_000
                error = (
                    f"HTTP {exc.response.status_code}"
                    if isinstance(exc, httpx.HTTPStatusError)
                    else type(exc).__name__
                )
                health = replace(
                    health,
                    updated_at=now,
                    consecutive_failures=health.consecutive_failures + 1,
                    last_error=error,
                    retry_at=min(now + math.ceil(delay) * 1000, (1 << 63) - 1),
                )
                logger.warning("Market poll failed. Retrying in %.0fs. %s", delay, exc)
                backoff = min(backoff * 2, 300)
            else:
                backoff = delay = settings.poll_seconds
                next_poll = loop.time() + delay
                now = time.time_ns() // 1_000_000
                health = replace(
                    health,
                    updated_at=now,
                    last_success_at=now,
                    consecutive_failures=0,
                    last_error=None,
                    retry_at=None,
                )
            registered = await _persist_worker_health(path, health, registered)
            await asyncio.sleep(max(0, next_poll - loop.time()))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
