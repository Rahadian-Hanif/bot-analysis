import asyncio
import json
import unittest
from decimal import Decimal as D
from unittest.mock import AsyncMock, patch

import httpx

from bot.diagnostic_quotes import QuoteFeed, _LIST
from tests.test_full_stream import _MARKET, _SYMBOLS, _ticker
from tests.test_full_universe import _NOW, _pairs, _row


_BTC = (_MARKET, 1)
_ETH = ("ETH/USDT", 1)


class QuoteFeedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        clock = patch("bot.diagnostic_quotes._now_ms", return_value=_NOW + 200)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.feed = QuoteFeed()
        self.feed._pairs = _pairs(_row("BTC"), _row("ETH"), _row("ATH", 3),
                                  dict(_row("OFF"), spotTradingEnable=0))
        self.feed._expires_ms = _NOW + 100_000

    def test_public_rules_and_exact_quote_expiry(self):
        feed = self.feed
        feed.set_markets({_BTC, ("ETH/USDT", 3), ("ATH/USDT", 3), ("OFF/USDT", 1)})
        feed._configure()
        self.assertEqual(set(feed._active), {_MARKET})
        self.assertEqual(feed.rules("ATH/USDT", 3).min_notional, D(5))
        self.assertIsNone(feed.rules("ATH/USDT", 1))
        self.assertIsNone(feed.rules("OFF/USDT", 1))
        feed._stream._accept(_ticker(), _SYMBOLS, _NOW + 200)
        self.assertFalse(feed.books(_NOW - 1))
        stamp, book = feed.books(_NOW + 9999)[_BTC]
        self.assertEqual(stamp, _NOW)
        self.assertEqual((book.bid, book.ask, book.bid_quantity, book.ask_quantity),
                         (D("99.99"), D(100), D(2), D(4)))
        self.assertFalse(feed.books(_NOW + 10_000))
        self.clock.return_value = feed._expires_ms
        self.assertIsNone(feed.rules(*_BTC))

    def test_reconfigure_keeps_only_unexpired_unchanged_markets(self):
        feed = self.feed
        feed.set_markets({_BTC})
        self.assertTrue(feed._configure())
        feed._stream._accept(_ticker(), _SYMBOLS, _NOW)
        feed.set_markets({_BTC, _ETH})
        self.assertTrue(feed._configure())
        self.assertFalse(feed._configure())
        self.assertEqual(feed.books(_NOW + 400)[_BTC][0], _NOW)
        self.assertFalse(feed.books(_NOW + 10_000))
        feed._stream._accept(_ticker(_NOW + 11_000), _SYMBOLS, _NOW + 11_000)
        self.assertEqual(feed.books(_NOW + 11_100)[_BTC][0], _NOW + 11_000)
        feed.set_markets({_ETH})
        self.assertFalse(feed.books(_NOW + 11_200))

    def test_delisted_or_changed_venue_no_longer_quotes(self):
        self.feed.set_markets({_BTC})
        self.feed._configure()
        self.feed._stream._accept(_ticker(), _SYMBOLS, _NOW)
        self.feed._pairs = _pairs(_row("BTC", 3))
        self.assertFalse(self.feed.books(_NOW + 500))
        self.assertIsNone(self.feed.rules(*_BTC))
        self.feed._configure()
        self.assertFalse(self.feed._active)

    async def test_only_public_listing_and_active_websocket_cancel_cleanly(self):
        feed = QuoteFeed()
        feed.set_markets({_BTC})
        request = AsyncMock(return_value=httpx.Response(200, json={
            "code": 0, "data": {"list": [_row("BTC"), _row("ETH"), _row("ATH", 3)]}
        }))
        socket = AsyncMock()
        socket.__aenter__.return_value = socket
        ready = asyncio.Event()

        async def recv():
            if not ready.is_set():
                ready.set()
                return json.dumps(_ticker())
            await asyncio.Future()

        socket.recv.side_effect = recv
        with (patch.object(httpx.AsyncClient, "send", request),
              patch("bot.full_stream._connect", return_value=socket),
              patch("bot.full_stream._now_ms", return_value=_NOW)):
            task = asyncio.create_task(feed.run())
            try:
                await asyncio.wait_for(ready.wait(), timeout=2)
                self.assertEqual(feed.rules(*_BTC).price_tick, D(".01"))
                request.assert_awaited_once()
                listing = request.await_args.args[0]
                self.assertEqual((listing.method, str(listing.url)), ("GET", _LIST))
                self.assertIsNone(request.await_args.kwargs["auth"])
                self.assertFalse(request.await_args.kwargs["follow_redirects"])
                self.assertEqual(json.loads(socket.send.await_args.args[0])["params"],
                                 ["btcusdt@ticker", "btcusdt@kline_5m"])
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        socket.__aexit__.assert_awaited_once()
        self.assertIsNone(feed.rules(*_BTC))
        self.assertFalse(feed.books(_NOW))

    async def test_listing_rate_limit_backs_off_and_expires_stale_rules(self):
        self.feed._expires_ms = _NOW - 1
        send = AsyncMock(return_value=httpx.Response(429, headers={"Retry-After": "210"}))
        sleep = AsyncMock(side_effect=asyncio.CancelledError())
        with (patch.object(httpx.AsyncClient, "send", send),
              patch("bot.diagnostic_quotes.asyncio", wraps=asyncio, sleep=sleep),
              self.assertLogs("bot.diagnostic_quotes", level="WARNING"),
              self.assertRaises(asyncio.CancelledError)):
            async with httpx.AsyncClient(trust_env=False) as client:
                await self.feed._directory(client)
        sleep.assert_awaited_once_with(210)
        self.assertFalse(self.feed._pairs)
