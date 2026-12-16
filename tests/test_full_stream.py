import asyncio
import json
import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from bot.full_stream import MarketStream, _subscribe
from bot.training_strategy import BAR_MS
from tests.test_full_universe import _NOW, _pairs, _row


_MARKET = "BTC/USDT"
_SYMBOLS = {"btcusdt": _MARKET}


def _ticker(now=_NOW, **fields):
    return {
        "stream": "btcusdt@ticker",
        "data": dict({
            "e": "24hrTicker", "s": "BTCUSDT", "C": now, "E": now, "P": "-4.512",
            "c": "100", "b": "99.99", "B": "2", "a": "100", "A": "4", "q": "123456",
        }, **fields),
    }


def _bar(now=_NOW, **fields):
    k = dict({
        "t": now - BAR_MS, "T": now - 1, "s": "BTCUSDT", "i": "5m", "o": "99",
        "c": "100", "h": "101", "l": "98", "v": "10", "q": "998", "x": True,
    }, **fields)
    return {"stream": "btcusdt@kline_5m", "data": {"e": "kline", "s": "BTCUSDT", "E": now, "k": k}}


class StreamTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stream = MarketStream()
        self.stream.configure(_pairs(_row("BTC"), _row("ATH", 3)))

    def test_bulk_ranking_and_executable_prices_have_different_expiry(self):
        self.stream._accept(_ticker(), _SYMBOLS, _NOW + 200)
        book = self.stream.books({_MARKET, "ATH/USDT"}, _NOW + 1000)[_MARKET]
        self.assertEqual(book.quote_expires_ms, _NOW + 10_000)
        self.assertEqual((book.bid, book.ask_quantity), (Decimal("99.99"), Decimal(4)))
        self.assertFalse(self.stream.books({_MARKET}, _NOW + 10_000))
        self.assertEqual(self.stream.tickers(_NOW + 60_000)[_MARKET].volume, 123456)
        self.assertFalse(self.stream.tickers(_NOW + 90_001))

    def test_invalid_conflicting_or_wrong_stream_messages_cannot_quote(self):
        for message in (
            {}, _ticker(s="ATHUSDT"), _ticker(b="NaN"), _ticker(B="-1"), _ticker(e="kline"),
            _ticker(C=_NOW + 5_000), _ticker(E=_NOW - 100_000), dict(_ticker(), stream="other@ticker"),
        ):
            self.stream._accept(message, _SYMBOLS, _NOW)
            self.assertEqual(self.stream.tickers(_NOW), {})
        self.stream._accept(_ticker(_NOW + 1), {}, _NOW + 1)
        self.assertFalse(self.stream.tickers(_NOW + 1))
        self.stream._accept(_ticker(_NOW + 1), _SYMBOLS, _NOW + 1)
        self.stream._accept(_ticker(_NOW + 1, b="99.90"), _SYMBOLS, _NOW + 1)
        self.stream._accept(_ticker(), _SYMBOLS, _NOW + 1)
        self.assertFalse(self.stream.tickers(_NOW + 1))
        self.stream._accept(_ticker(_NOW + 2), _SYMBOLS, _NOW + 2)
        self.assertIn(_MARKET, self.stream.tickers(_NOW + 2))

    def test_only_finalized_matching_candles_survive_in_bounded_history(self):
        for bad in (
            _bar(x=False), _bar(T=_NOW), _bar(i="1m"), _bar(s="OTHER"), _bar(h="90"),
            _bar(c="NaN"), _bar(q="-1"), _bar(_NOW - BAR_MS),
        ):
            self.stream._accept(bad, _SYMBOLS, _NOW)
        self.assertEqual(self.stream.closed(_MARKET), [])
        for n in range(101):
            now = _NOW + n * BAR_MS
            self.stream._accept(_bar(now), _SYMBOLS, now)
        bars = self.stream.closed(_MARKET)
        self.assertEqual(len(bars), 100)
        self.assertEqual(bars[0].open_time, _NOW)
        self.assertEqual(bars[-1].quote_volume, Decimal("998"))
        self.stream._accept(_bar(now, c="99"), _SYMBOLS, now)
        self.assertEqual(len(self.stream.closed(_MARKET)), 99)
        self.stream.configure(_pairs(_row("ETH")))
        self.assertEqual(self.stream.closed(_MARKET), [])

    async def test_paced_subscriptions_request_both_events_only(self):
        socket = AsyncMock()
        with patch("bot.full_stream.asyncio.sleep", AsyncMock()) as sleep:
            await _subscribe(socket, [f"c{x}usdt" for x in range(300)])
        sent = [json.loads(call.args[0]) for call in socket.send.await_args_list]
        self.assertEqual([len(m["params"]) for m in sent], [300, 300])
        self.assertEqual(sent[0]["params"][:2], ["c0usdt@ticker", "c0usdt@kline_5m"])
        self.assertTrue(all(m["method"] == "SUBSCRIBE" for m in sent))
        sleep.assert_awaited_once_with(1)

    async def test_background_stream_reconfigures_and_cancels_without_price_reuse(self):
        first, second = AsyncMock(), AsyncMock()
        ready, updated = asyncio.Event(), asyncio.Event()
        messages = iter(["bad json", '{"id":1,"result":null}', json.dumps(_ticker())])

        async def recv():
            raw = next(messages, None)
            if raw is None:
                ready.set()
                await asyncio.Future()
            return raw

        async def new_recv():
            updated.set()
            await asyncio.Future()

        first.__aenter__.return_value = first
        second.__aenter__.return_value = second
        first.recv.side_effect = recv
        second.recv.side_effect = new_recv
        with patch("bot.full_stream._connect", side_effect=[first, second]), patch(
            "bot.full_stream._now_ms", return_value=_NOW,
        ):
            task = asyncio.create_task(self.stream.run())
            try:
                await asyncio.wait_for(ready.wait(), 2)
                self.assertIn(_MARKET, self.stream.tickers(_NOW))
                self.stream.configure(_pairs(_row("ETH")))
                await asyncio.wait_for(updated.wait(), 2)
                self.assertEqual(self.stream.tickers(_NOW), {})
                self.assertEqual(json.loads(second.send.await_args.args[0])["params"][0], "ethusdt@ticker")
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        first.__aexit__.assert_awaited_once()
        second.__aexit__.assert_awaited_once()
