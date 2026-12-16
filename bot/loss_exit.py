"""Compare BTC loss checks against the SMA and scalping controls, on public data only."""

import asyncio
import logging
import sqlite3
import time
from pathlib import Path

import httpx

from .aggressive_paper_market import PaperMarkets
from .live_exchange import VenueError
from .loss_exit_store import LossExitStore
from .quote_paper import _MARKET, _now_ms
from .research import research_directory
from .scalping_paper import _SignalFeed
from .scalping_store import QUOTE_INTERVAL_SECONDS


logger = logging.getLogger(__name__)


def read_loss_exit_report(directory: Path | None = None, *, now_ms: int | None = None) -> dict | None:
    return LossExitStore(directory or research_directory()).report(_now_ms() if now_ms is None else now_ms)


async def run() -> None:
    store = LossExitStore(research_directory())
    config = await asyncio.to_thread(store.initialize, _now_ms())
    logger.info("BTC 30/45-minute paper loss checks, window %d to %d", config.started_ms, config.ends_ms)
    feed, books = _SignalFeed(), PaperMarkets()
    await asyncio.sleep(max(0, (config.started_ms - _now_ms()) / 1_000))
    async with httpx.AsyncClient(timeout=8, trust_env=False, follow_redirects=False) as client:
        while _now_ms() < config.ends_ms:
            started = time.monotonic()
            deadline = retry = None
            try:
                await feed.refresh(client, _now_ms())
                book = await books.quote(client, _MARKET)
                observed = _now_ms()
                baseline, scalp, block = feed.signals(observed, config.started_ms)
                deadline = await asyncio.to_thread(
                    store.observe, config, book, observed, baseline=baseline, scalp=scalp, scalp_buy_block=block,
                )
            except VenueError as error:
                retry = error.retry_after
                logger.warning("BTC exit comparison quote postponed (%s)", type(error).__name__)
            except (OSError, ValueError, ArithmeticError, sqlite3.Error, httpx.HTTPError) as error:
                logger.warning("BTC exit comparison observation skipped (%s)", type(error).__name__)
            delay = QUOTE_INTERVAL_SECONDS - (time.monotonic() - started)
            now = _now_ms()
            if deadline and deadline > now:
                delay = min(delay, (deadline - now) / 1_000)
            await asyncio.sleep(max(0, min(delay, (config.ends_ms - now) / 1_000), retry or 0))
    logger.info("BTC paper loss checks finished")
    await asyncio.Event().wait()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
