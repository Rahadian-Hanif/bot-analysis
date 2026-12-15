"""Forward comparison of a single eight-market paper portfolio and adaptive BTC."""

import asyncio
import logging
import sqlite3
import time
from pathlib import Path

import httpx

from .adaptive_paper import trial_config
from .config import INTERVAL_MS
from .quote_paper import _now_ms
from .research import research_directory
from .scalping_store import QUOTE_INTERVAL_SECONDS
from .scanner_feed import ScannerFeed, train_markets
from .scanner_store import ScannerStore
from .scanner_strategy import Scanner


logger = logging.getLogger(__name__)
_TEMPORARY_ERRORS = (OSError, ValueError, ArithmeticError, sqlite3.Error, httpx.HTTPError, asyncio.TimeoutError)


def read_scanner_report(directory: Path | None = None, *, now_ms: int | None = None) -> dict | None:
    return ScannerStore(directory or research_directory()).report(_now_ms() if now_ms is None else now_ms)


async def _prepare(client: httpx.AsyncClient, store: ScannerStore) -> Scanner:
    saved = await asyncio.to_thread(store.initialize)
    if saved is None:
        hour = INTERVAL_MS["1h"]
        cutoff = _now_ms() // hour * hour
        models = await train_markets(client, store.path.parent, cutoff)
        saved = await asyncio.to_thread(store.freeze, trial_config(_now_ms()), models)
    return await asyncio.to_thread(Scanner, *saved)


async def _observe_once(
    client: httpx.AsyncClient, feed: ScannerFeed, scanner: Scanner, store: ScannerStore,
) -> int | None:
    books, candles = await feed.snapshot(client)
    now = _now_ms()
    fresh, rows, enhanced = await asyncio.to_thread(scanner.scan_pair, books, candles, now)
    return await asyncio.to_thread(store.observe, scanner.config, now, fresh, rows, enhanced)


async def run() -> None:
    store = ScannerStore(research_directory())
    async with httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False) as client:
        while True:
            try:
                scanner = await _prepare(client, store)
                break
            except _TEMPORARY_ERRORS as error:
                logger.warning("Scanner training postponed (%s)", type(error).__name__)
                await asyncio.sleep(60)
        feed = ScannerFeed()
        config = scanner.config
        logger.info("Scanner ready with %d markets, start %d", len(scanner.models), config.started_ms)
        await asyncio.sleep(max(0, (config.started_ms - _now_ms()) / 1000))
        while _now_ms() < config.ends_ms:
            started = time.monotonic()
            deadline = None
            try:
                deadline = await _observe_once(client, feed, scanner, store)
            except _TEMPORARY_ERRORS as error:
                logger.warning("Scanner observation skipped (%s)", type(error).__name__)
            now = _now_ms()
            delay = QUOTE_INTERVAL_SECONDS - (time.monotonic() - started)
            if deadline and deadline > now:
                delay = min(delay, (deadline - now) / 1000)
            await asyncio.sleep(max(0, min(delay, (config.ends_ms - now) / 1000)))
    logger.info("Scanner comparison finished")
    await asyncio.Event().wait()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
