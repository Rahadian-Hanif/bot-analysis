"""Public order books, finalized candles and per-market history for the paper scanner."""

import asyncio
import logging
from pathlib import Path

import httpx

from .adaptive_model import train
from .adaptive_paper import AdaptiveFeed
from .aggressive_paper_market import SCANNER_MARKETS, PaperMarkets
from .live_exchange import MarketSnapshot, VenueError
from .market import Candle
from .quote_paper import _now_ms
from .scalping_paper import _expected_close
from .scanner_activity import fetch_activity_candles
from .training_market import load_training_bars


MARKETS = SCANNER_MARKETS
_HISTORY_MS = 90 * 86_400_000
_REQUEST_ERRORS = (asyncio.TimeoutError, OSError, ValueError, ArithmeticError, httpx.HTTPError)
logger = logging.getLogger(__name__)


async def train_markets(client: httpx.AsyncClient, directory: Path, cutoff_ms: int) -> dict[str, dict]:
    """Fit all eight markets to one cutoff. Each completed page survives a failed batch."""
    async def fit(market: str) -> dict:
        base, quote = market.split("/")
        bars = await load_training_bars(
            client, directory / f"scanner-{base.lower()}-bars.db",
            cutoff_ms - _HISTORY_MS, cutoff_ms, symbol=base + quote,
        )
        return await asyncio.to_thread(train, bars, cutoff_ms)

    models = {}
    for offset in range(0, len(MARKETS), 2):
        batch = MARKETS[offset:offset + 2]
        results = await asyncio.gather(*(fit(market) for market in batch), return_exceptions=True)
        for market, result in zip(batch, results):
            if isinstance(result, BaseException):
                raise result
            models[market] = result
            logger.info("Scanner %s trained on %s windows", market, result["samples"])
    return models


class ScannerFeed:
    def __init__(self):
        self.feeds = {market: AdaptiveFeed(market) for market in MARKETS}
        self.books = PaperMarkets()
        self.candle_retry_ms = 0
        self.book_retry_ms = 0

    async def snapshot(
        self, client: httpx.AsyncClient,
    ) -> tuple[dict[str, MarketSnapshot], dict[str, list[Candle]]]:
        """Return only fresh data. A missing candle must not hide a usable exit bid."""
        lanes = asyncio.Semaphore(3)
        books = {}

        async def refresh(feed: AdaptiveFeed) -> None:
            async with lanes:
                now = _now_ms()
                if now < self.candle_retry_ms:
                    return
                try:
                    await asyncio.wait_for(feed.refresh(client, now, fetch=fetch_activity_candles), timeout=2)
                    self.candle_retry_ms = max(self.candle_retry_ms, feed.retry_ms)
                except _REQUEST_ERRORS as error:
                    logger.warning("Scanner %s candles delayed (%s)", feed.market, type(error).__name__)

        async def quote(market: str) -> None:
            async with lanes:
                if _now_ms() < self.book_retry_ms:
                    return
                try:
                    books[market] = await asyncio.wait_for(self.books.quote(client, market), timeout=2)
                except VenueError as error:
                    if error.retry_after:
                        self.book_retry_ms = max(self.book_retry_ms, _now_ms() + error.retry_after * 1000)
                    logger.warning("Scanner %s quote unavailable (%s)", market, type(error).__name__)
                except _REQUEST_ERRORS as error:
                    logger.warning("Scanner %s quote delayed (%s)", market, type(error).__name__)

        # Refresh candle caches first to keep the book ages close together across markets.
        await asyncio.gather(*(refresh(feed) for feed in self.feeds.values()))
        await asyncio.gather(*(quote(market) for market in MARKETS))
        now = _now_ms()
        expected = _expected_close(now, "5m")
        candles = {
            market: feed.candles for market, feed in self.feeds.items()
            if feed.candles and feed.candles[-1].close_time == expected
        }
        fresh = {
            market: book for market, book in books.items()
            if book.quote_expires_ms is not None and book.quote_expires_ms > now
        }
        return fresh, candles
