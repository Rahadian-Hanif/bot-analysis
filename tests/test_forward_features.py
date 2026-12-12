import os
import unittest
from unittest.mock import patch

import httpx

from bot.config import Settings
from bot.forward_features import public_buy_features
from bot.historical_candles import HistoricalDataError
from bot.market import _KLINES_URL, _TIME_URL
from bot.training_strategy import BAR_MS, HOUR_MS, training_samples
from test_training_strategy import candles


class ForwardFeaturesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        with patch.dict(os.environ, {}, clear=True):
            self.settings = Settings.from_env()
        self.bars = candles()
        self.example = training_samples(self.bars, self.settings)[0]
        self.end_ms = self.example.entry_ms
        self.start_ms = self.end_ms // HOUR_MS * HOUR_MS - 51 * HOUR_MS
        self.rows = [
            [bar.open_ms, str(bar.open_price), str(bar.high), str(bar.low), str(bar.close), str(bar.volume),
             bar.open_ms + BAR_MS - 1]
            for bar in self.bars if self.start_ms <= bar.open_ms < self.end_ms
        ]

    def transport(self, rows, clock_ms):
        urls = []

        def respond(request):
            resource = str(request.url).split("?")[0]
            urls.append(resource)
            self.assertNotIn("X-MBX-APIKEY", request.headers)
            if resource == _TIME_URL:
                return httpx.Response(200, json={"code": 0, "timestamp": clock_ms})
            self.assertEqual(resource, _KLINES_URL)
            self.assertEqual(dict(request.url.params), {
                "symbol": "BTCUSDT", "interval": "5m", "limit": str(len(self.rows)),
                "startTime": str(self.start_ms), "endTime": str(self.example.signal_ms),
            })
            return httpx.Response(200, json=rows)

        return httpx.MockTransport(respond), urls

    async def test_finalized_range_matches_historical_features(self):
        transport, urls = self.transport(self.rows, self.end_ms)
        async with httpx.AsyncClient(transport=transport) as client:
            result = await public_buy_features(client, self.example.signal_ms, self.settings)
        self.assertEqual(urls, [_TIME_URL, _KLINES_URL])
        self.assertEqual(result, self.example.features)

    async def test_unfinalized_signal_does_not_fetch_candles(self):
        transport, urls = self.transport(self.rows, self.end_ms - 1)
        async with httpx.AsyncClient(transport=transport) as client:
            with self.assertRaisesRegex(HistoricalDataError, "not finalized"):
                await public_buy_features(client, self.example.signal_ms, self.settings)
        self.assertEqual(urls, [_TIME_URL])

    async def test_future_or_missing_candle_is_rejected(self):
        future = [self.end_ms, "100", "100", "100", "100", "0", self.end_ms + BAR_MS - 1]
        for rows, error in ((self.rows[:-1] + [future], "misaligned"), (self.rows[:-1], "incomplete")):
            transport, _ = self.transport(rows, self.end_ms)
            async with httpx.AsyncClient(transport=transport) as client:
                with self.assertRaisesRegex(HistoricalDataError, error):
                    await public_buy_features(client, self.example.signal_ms, self.settings)
