import unittest
from collections import Counter
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

from bot.live_exchange import VenueError
from bot.market import Candle
from bot.scanner_feed import MARKETS, ScannerFeed, train_markets
from tests.test_quote_paper import _quote


_NOW = 1_800_000_000_000
_WIDTH = 300_000


def _candles(now):
    return [
        Candle(now - index * _WIDTH, now - (index - 1) * _WIDTH - 1, Decimal(100))
        for index in range(100, 0, -1)
    ]


class ScannerFeedTests(unittest.IsolatedAsyncioTestCase):
    async def test_history_has_one_cutoff_and_distinct_symbol_caches(self):
        directory = Path("research")
        with patch("bot.scanner_feed.load_training_bars", AsyncMock(return_value=[])) as load:
            models = await train_markets(None, directory, _NOW)
        self.assertEqual(tuple(models), MARKETS)
        self.assertEqual(len(models), 8)
        calls = {call.kwargs["symbol"]: call.args[1:] for call in load.await_args_list}
        for market in MARKETS:
            base = market.split("/")[0]
            self.assertEqual(
                calls[base + "USDT"],
                (directory / f"scanner-{base.lower()}-bars.db", _NOW - 90 * 86_400_000, _NOW),
            )
            self.assertEqual(models[market]["cutoff_ms"], _NOW)

    async def test_stale_and_failed_books_do_not_hide_other_markets_or_reuse_gapped_candles(self):
        feed = ScannerFeed()
        reads = Counter()
        now = _NOW

        async def candles(client, market, interval, limit):
            reads[market] += 1
            bars = _candles(now)
            if market == "SOL/USDT" and now > _NOW:
                bars[5] = bars[4]
            return bars

        async def quote(client, market):
            if market == "XRP/USDT":
                raise VenueError("Missing book")
            return _quote("100", "100.01", now - 10_000 if market == "ETH/USDT" else now)

        with (
            patch("bot.scanner_feed._now_ms", side_effect=lambda: now),
            patch("bot.scanner_feed.fetch_activity_candles", candles),
            patch("bot.scanner_feed.PaperMarkets.quote", side_effect=quote),
        ):
            await feed.snapshot(None)
            await feed.snapshot(None)
            self.assertEqual(reads, Counter(MARKETS))
            now += _WIDTH
            books, history = await feed.snapshot(None)
        self.assertEqual(set(books), set(MARKETS) - {"XRP/USDT", "ETH/USDT"})
        self.assertEqual(set(history), set(MARKETS) - {"SOL/USDT"})
        self.assertTrue(all(bars[-1].close_time == now - 1 for bars in history.values()))

    async def test_exchange_throttle_pauses_new_book_requests_until_retry(self):
        feed = ScannerFeed()
        with (
            patch("bot.scanner_feed._now_ms", return_value=_NOW) as clock,
            patch("bot.scanner_feed.fetch_activity_candles", AsyncMock(return_value=_candles(_NOW))),
            patch("bot.scanner_feed.PaperMarkets.quote", side_effect=VenueError("Throttle", retry_after=60)) as book,
        ):
            await feed.snapshot(None)
            attempts = book.await_count
            self.assertLessEqual(attempts, 3)
            clock.return_value += 59_000
            await feed.snapshot(None)
            self.assertEqual(book.await_count, attempts)
            clock.return_value += 1_000
            book.side_effect = None
            book.return_value = _quote("100", "100.01", clock.return_value)
            books, _ = await feed.snapshot(None)
        self.assertEqual(set(books), set(MARKETS))
