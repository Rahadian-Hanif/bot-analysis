"""Forward BTC holding-time and entry-filter trial. No account or live database access."""

import asyncio
import logging
import sqlite3
import time
from pathlib import Path

import httpx

from .adaptive_paper import AdaptiveFeed, trial_config
from .aggressive_paper_market import PaperMarkets
from .forward_paper import ForwardConfig
from .hold_model import assess, train
from .hold_store import HoldStore
from .live_exchange import VenueError
from .quote_paper import _MARKET, _now_ms
from .research import research_directory
from .scalping_paper import _expected_close
from .scalping_store import QUOTE_INTERVAL_SECONDS
from .training_market import load_training_bars


logger = logging.getLogger(__name__)
_ERRORS = (OSError, sqlite3.Error, ValueError, ArithmeticError, httpx.HTTPError)


def read_hold_report(directory: Path | None = None, *, now_ms: int | None = None) -> dict | None:
    return HoldStore(directory or research_directory()).report(_now_ms() if now_ms is None else now_ms)


async def _prepare(
    client: httpx.AsyncClient, directory: Path, store: HoldStore,
) -> tuple[ForwardConfig, dict]:
    frozen = await asyncio.to_thread(store.initialize)
    if frozen:
        return frozen
    cutoff = _now_ms() // 3_600_000 * 3_600_000
    bars = await load_training_bars(
        client, directory / "hold-btc-bars.db", cutoff - 90 * 86_400_000, cutoff,
    )
    model = await asyncio.to_thread(train, bars, cutoff)
    # Start only after fitting. Take the same limits and 10-day duration as the pilot control.
    return await asyncio.to_thread(store.freeze, trial_config(_now_ms()), model)


async def _observe_once(
    client: httpx.AsyncClient, feed: AdaptiveFeed, books: PaperMarkets, store: HoldStore,
    config: ForwardConfig, model: dict,
) -> int | None:
    await feed.refresh(client, _now_ms())
    market = await books.quote(client, _MARKET)
    observed = _now_ms()
    _, signal, block = feed.pilot.signals(observed, config.started_ms)
    has_context = bool(feed.candles and feed.candles[-1].close_time == _expected_close(observed, "5m"))
    assessment = None
    if has_context and (signal[1] == "BUY" or block):
        try:
            assessment = assess(model, feed.candles, config, market)
        except (ArithmeticError, ValueError) as error:
            # Do not suppress risk checks, ordinary pilot entries or exits on scoring failure.
            logger.warning("BTC volatility forecast unavailable (%s)", type(error).__name__)
    return await asyncio.to_thread(
        store.observe, config, market, observed, signal, block, assessment, has_context=has_context,
    )


async def run() -> None:
    directory = research_directory()
    store = HoldStore(directory)
    async with httpx.AsyncClient(timeout=8, trust_env=False, follow_redirects=False) as client:
        while True:
            try:
                config, model = await _prepare(client, directory, store)
                break
            except _ERRORS as error:
                logger.warning("BTC trial preparation postponed (%s)", type(error).__name__)
                await asyncio.sleep(60)
        logger.info("BTC paper trial ready, %d historical crossovers", model["samples"])
        feed, books = AdaptiveFeed(), PaperMarkets()
        await asyncio.sleep(max(0, (config.started_ms - _now_ms()) / 1000))
        while _now_ms() < config.ends_ms:
            started = time.monotonic()
            deadline = retry = None
            try:
                deadline = await _observe_once(client, feed, books, store, config, model)
            except VenueError as error:
                retry = error.retry_after
                logger.warning("BTC paper quote delayed (%s)", type(error).__name__)
            except _ERRORS as error:
                logger.warning("BTC paper observation skipped (%s)", type(error).__name__)
            delay = QUOTE_INTERVAL_SECONDS - (time.monotonic() - started)
            now = _now_ms()
            if deadline is not None and deadline > now:
                delay = min(delay, (deadline - now) / 1000)
            await asyncio.sleep(max(0, min(delay, (config.ends_ms - now) / 1000), retry or 0))
    logger.info("BTC paper comparison finished")
    await asyncio.Event().wait()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
