import sqlite3
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path

import httpx

from bot.historical_candles import HistoricalDataError
from bot.training_market import load_training_bars


WIDTH = 300_000
HOUR = 3_600_000
START = 1_700_000_000_000 // HOUR * HOUR
END = START + HOUR


def _sample():
    return [[opened, "10", "12", "9", "11", "0.25", opened + WIDTH - 1]
            for opened in range(START, END, WIDTH)]


class TrainingMarketTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "training-cache.db"

    def _feed(self, rows, symbol="BTCUSDT"):
        def handle(request):
            self.assertEqual(request.method, "GET")
            self.assertNotIn("X-MBX-APIKEY", request.headers)
            if request.url.path.endswith("/time"):
                return httpx.Response(200, json={"code": 0, "timestamp": END})
            self.assertEqual(dict(request.url.params), {
                "symbol": symbol, "interval": "5m", "limit": "12",
                "startTime": str(START), "endTime": str(END - 1),
            })
            return httpx.Response(200, json=rows)

        return httpx.MockTransport(handle)

    async def test_download_preserves_all_fields_and_replays_complete_cache_offline(self):
        async with httpx.AsyncClient(transport=self._feed(list(reversed(_sample())))) as client:
            bars = await load_training_bars(client, self.path, START, END)
        self.assertEqual([bar.open_ms for bar in bars], list(range(START, END, WIDTH)))
        self.assertEqual(bars[0].open_price, Decimal("10"))
        self.assertEqual(bars[0].high, Decimal("12"))
        self.assertEqual(bars[0].low, Decimal("9"))
        self.assertEqual(bars[0].close, Decimal("11"))
        self.assertEqual(bars[0].volume, Decimal("0.25"))
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: self.fail("Unexpected HTTP"))) as client:
            self.assertEqual(await load_training_bars(client, self.path, START, END), bars)

    async def test_non_btc_market_uses_its_public_symbol(self):
        for symbol in ("DOGEUSDT", "PEPEUSDT"):
            async with httpx.AsyncClient(transport=self._feed(_sample(), symbol)) as client:
                cache = self.path.with_name(f"{symbol}.db")
                bars = await load_training_bars(client, cache, START, END, symbol=symbol)
            self.assertEqual(len(bars), 12)

    async def test_incomplete_page_is_rejected_without_caching_partial_rows(self):
        async with httpx.AsyncClient(transport=self._feed(_sample()[:-1])) as client:
            with self.assertRaisesRegex(HistoricalDataError, "Missing five-minute"):
                await load_training_bars(client, self.path, START, END)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM training_bars_5m").fetchone()[0], 0)

    async def test_existing_non_training_database_is_left_alone(self):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("CREATE TABLE decisions (candle_open INTEGER)")
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: self.fail("Unexpected HTTP"))) as client:
            with self.assertRaisesRegex(HistoricalDataError, "non-training database"):
                await load_training_bars(client, self.path, START, END)
        with closing(sqlite3.connect(self.path)) as connection:
            names = connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            self.assertEqual(names, [("decisions",)])
