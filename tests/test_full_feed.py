import tempfile
import unittest
from decimal import Decimal
from email.utils import formatdate
from pathlib import Path
from unittest.mock import patch

import httpx

from bot.candle_cache import CandleCache
from bot.full_feed import Feed, Public, _quiet_delay
from bot.full_stream import MarketStream
from bot.training_strategy import BAR_MS
from tests.test_full_universe import _CONFIG, _NOW, _row


class FullFeedTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = _NOW + 6_000
        self.rows = [_row("BTC"), _row("ATH", 3), _row("BIG", minimum="10")]
        self.requests = []
        self.fail = set()
        clock = patch("bot.full_feed._now_ms", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))
        self.addAsyncCleanup(client.aclose)
        self.feed = Feed(Public(client, spacing=0), _CONFIG)
        self.feed.stream = MarketStream()
        original = self.feed.stream.tickers

        def tickers(now):
            if "tickers" in self.fail:
                return {}
            for key in ("BTC", "ATH", "BIG", "NEW", "FOREIGN"):
                symbol = key + "USDT"
                data = dict(e="24hrTicker", E=now, C=now, s=symbol, c="100", P="3", q="1000000",
                            b="99.99", a="100", B="5", A="6")
                self.feed.stream._accept(dict(stream=symbol.lower() + "@ticker", data=data),
                                         self.feed.stream._symbols, now)
            return original(now)
        self.feed.stream.tickers = tickers

    def handle(self, request):
        self.requests.append(request)
        url, p = request.url, request.url.params
        headers = {"Date": formatdate(self.now / 1000, usegmt=True)}
        if "limited" in self.fail:
            return httpx.Response(429, headers={"Retry-After": "12"})
        if url.path == "/open/v1/common/symbols":
            result = {"code": 0, "data": {"list": self.rows}}
        elif url.path == "/api/v1/depth":
            result = {
                "symbol": "WRONG" if "wrong" in self.fail else p["symbol"],
                "bids": [["99.98", "5"]], "asks": [["100", "2"]],
            }
        elif url.path.endswith("/klines"):
            count, end = int(p["limit"]), int(p["endTime"]) + 1
            result = [
                [t, "99", "101", "98", "100", "10", t + BAR_MS - 1, "1000"]
                for t in range(end - count * BAR_MS, end, BAR_MS)
            ]
            if "open" in self.fail and p["symbol"] == "BTCUSDT":
                result[-1][6] = self.now + BAR_MS
        else:
            raise AssertionError(str(url))
        return httpx.Response(200, headers=headers, json=result)

    def test_history_requests_avoid_close_and_live_checks(self):
        for offset, wait in [(0, 90), (1, 89), (89, 1), (90, 0), (239, 0), (240, 150), (299, 91)]:
            self.assertEqual(_quiet_delay(_NOW + offset * 1000), wait)

    async def test_restart_and_gap_repair_use_only_the_missing_suffix(self):
        with tempfile.TemporaryDirectory() as d:
            cache = self.feed.cache = CandleCache(Path(d))
            _, bars, _ = await self.feed.snapshot(set())
            self.assertEqual(self.feed.cached, 2)
            self.requests.clear()
            another = Feed(self.feed.api, _CONFIG, cache)
            another.stream = self.feed.stream
            _, restored, _ = await another.snapshot(set())
            self.assertEqual(bars, restored)
            self.assertFalse(any(r.url.params.get("symbol") == "BTCUSDT" for r in self.requests))
            self.now += BAR_MS * 3
            _, current, _ = await another.snapshot(set())
            request, = [r for r in self.requests if r.url.params.get("symbol") == "BTCUSDT"]
            self.assertEqual(request.url.params["limit"], "4")
            self.assertEqual(len(current["BTC/USDT"]), 100)
            self.assertEqual(current["BTC/USDT"][-1].close_time, _NOW + 3 * BAR_MS - 1)

    async def test_warm_names_are_never_added_to_active_books_or_rankings(self):
        self.rows += [_row("NEW")]
        self.feed.dynamic = True
        with patch("bot.full_feed.shortlist", side_effect=[["BTC/USDT"], ["BTC/USDT"], ["NEW/USDT"]]):
            await self.feed.snapshot(set())
            self.now += 90_000
            books, candles, coverage = await self.feed.snapshot(set())
        self.assertEqual(self.feed.standby, ["NEW/USDT"])
        self.assertEqual(self.feed.dynamic_selected, ["BTC/USDT"])
        self.assertIn("NEW/USDT", self.feed.candles)
        self.assertNotIn("NEW/USDT", candles)
        self.assertNotIn("NEW/USDT", books)
        self.assertEqual(coverage["shortlisted"], 1)
        self.assertEqual(coverage["ticker_ms"], _NOW + 6000)

    async def test_cache_io_failure_keeps_public_scanner_usable(self):
        self.feed.cache = CandleCache(Path("unavailable"))
        with patch.object(CandleCache, "restore", side_effect=OSError), patch.object(
                CandleCache, "save", side_effect=OSError):
            _, bars, _ = await self.feed.snapshot(set())
        self.assertFalse(self.feed.cache_ok)
        self.assertIn("BTC/USDT", bars)

    async def test_venues_use_separate_books_and_only_final_five_minute_candles(self):
        books, candles, coverage = await self.feed.snapshot(set())
        self.assertEqual((coverage["total"], coverage["eligible"], coverage["tickers"]), (3, 2, 3))
        self.assertEqual(set(self.feed.selected), {"BTC/USDT", "ATH/USDT"})
        self.assertEqual(set(books), set(self.feed.selected))
        self.assertEqual(books["ATH/USDT"].bid, Decimal("99.98"))
        self.assertEqual(self.feed.tickers["ATH/USDT"].volume, 288_000)
        self.assertEqual(self.feed.tickers["ATH/USDT"].change_pct, 100 * (Decimal(100) / 99 - 1))
        for market in books:
            self.assertEqual(len(candles[market]), 100)
            self.assertEqual(candles[market][-1].close_time, _NOW - 1)
            self.assertGreater(books[market].quote_expires_ms, self.now)
        for request in self.requests:
            self.assertEqual(request.method, "GET")
            self.assertNotIn("X-MBX-APIKEY", request.headers)
            self.assertNotIn("Authorization", request.headers)
            url = request.url
            if url.path.endswith("/klines"):
                self.assertEqual(url.params["interval"], "5m")
                self.assertEqual(int(url.params["endTime"]), _NOW - 1)
                alternate = url.params["symbol"] == "ATHUSDT"
                self.assertEqual(url.host, "cloudme-toko.2meta.app" if alternate else "www.tokocrypto.site")
            self.assertNotIn("/ticker/", url.path)

    async def test_universe_refresh_replaces_delisted_assets_and_discovers_new_pairs(self):
        await self.feed.snapshot(set())
        self.rows = [_row("BTC"), _row("NEW")]
        self.now += 15_000
        self.requests.clear()
        await self.feed.snapshot(set())
        self.assertFalse(any(r.url.path.endswith(("/symbols", "/24hr", "/klines")) for r in self.requests))
        self.now += 3_600_000
        books, candles, _ = await self.feed.snapshot(set())
        self.assertEqual(set(books), {"BTC/USDT", "NEW/USDT"})
        self.assertEqual(set(candles), set(books))
        self.assertNotIn("ATH/USDT", self.feed.tickers)

    async def test_bad_or_expired_books_do_not_reuse_last_poll(self):
        await self.feed.snapshot(set())
        self.fail.update(("old", "wrong"))
        self.now += 15_000
        books, _, _ = await self.feed.snapshot(set())
        self.assertEqual(books, {})
        self.fail.clear()
        books, _, _ = await self.feed.snapshot(set())
        self.assertEqual(set(books), {"ATH/USDT"})

    async def test_unfinished_candle_and_ticker_timeout_preserve_fresh_exit_book(self):
        self.fail.add("open")
        books, candles, _ = await self.feed.snapshot(set())
        self.assertNotIn("BTC/USDT", candles)
        self.assertIn("BTC/USDT", books)
        self.fail = {"tickers"}
        self.now += BAR_MS
        self.feed.stream._accept(dict(stream="btcusdt@ticker", data=dict(
            e="24hrTicker", E=self.now, C=self.now, s="BTCUSDT", c="100", P="3", q="10000",
            b="99.99", a="100", B="5", A="6",
        )), self.feed.stream._symbols, self.now)
        books, _, coverage = await self.feed.snapshot({"ATH/USDT"})
        self.assertTrue(coverage["reason"])
        self.assertEqual(coverage["tickers"], 0)
        self.assertIn("ATH/USDT", books)
        self.assertIn("BTC/USDT", books)
        self.fail.clear()
        _, candles, coverage = await self.feed.snapshot(set())
        self.assertIsNone(coverage["reason"])
        self.assertEqual(candles["BTC/USDT"][-1].close_time, _NOW + BAR_MS - 1)

    async def test_shared_backoff_suppresses_network_until_retry_after(self):
        self.fail.add("limited")
        books, _, coverage = await self.feed.snapshot(set())
        self.assertFalse(books)
        self.assertTrue(coverage["reason"])
        self.fail.clear()
        self.now += 11_999
        await self.feed.snapshot(set())
        self.assertEqual(len(self.requests), 1)
        self.now += 1
        books, _, coverage = await self.feed.snapshot(set())
        self.assertTrue(books)
        self.assertIsNone(coverage["reason"])
