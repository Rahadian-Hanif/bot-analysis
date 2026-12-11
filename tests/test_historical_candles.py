import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import httpx

from bot.historical_candles import HistoricalDataError, backfill_history


END = 1_800_000_000_000
MINUTE_MS = 60_000
HOUR_MS = 3_600_000


def candle(opened: int, width: int, price: str = "23123.12345678") -> list:
    return [opened, "0", "0", "0", price, "0", opened + width - 1]


class HistoricalCandlesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "historical.db"

    async def test_pages_use_exact_inclusive_ranges_and_only_retry_missing_data(self):
        requested = []
        missing = END - MINUTE_MS
        introduce_gap = True

        def venue(request):
            if request.url.path.endswith("/common/time"):
                return httpx.Response(200, json={"code": 0, "timestamp": END + 123})
            self.assertEqual(request.url.host, "www.tokocrypto.site")
            self.assertEqual(request.url.path, "/api/v3/klines")
            self.assertEqual(request.url.params["symbol"], "BTCUSDT")
            self.assertEqual(request.url.params["interval"], "1m")
            start = int(request.url.params["startTime"])
            end = int(request.url.params["endTime"])
            limit = int(request.url.params["limit"])
            self.assertEqual(end - start + 1, limit * MINUTE_MS)
            self.assertLessEqual(limit, 1000)
            requested.append((start, end, limit))
            data = [candle(opened, MINUTE_MS) for opened in range(start, end + 1, MINUTE_MS)
                    if not introduce_gap or opened != missing]
            return httpx.Response(200, json={"code": 0, "data": data})

        day_start = END - 1440 * MINUTE_MS
        async with httpx.AsyncClient(transport=httpx.MockTransport(venue)) as client:
            first = await backfill_history(client, self.path, "btc/usdt", "1m", days=1)
            self.assertEqual((first.start_ms, first.end_ms, first.expected_candles), (day_start, END, 1440))
            self.assertEqual(len(first.candles), 1439)
            self.assertEqual(requested, [
                (day_start, day_start + 1000 * MINUTE_MS - 1, 1000),
                (day_start + 1000 * MINUTE_MS, END - 1, 440),
            ])
            introduce_gap = False
            second = await backfill_history(client, self.path, "BTC/USDT", "1m", days=1)
            self.assertEqual(len(second.candles), 1440)
            self.assertEqual(requested[2:], [requested[1]])
            last = second.candles[-1]
            self.assertEqual((last.open_time, last.close_time), (missing, END - 1))
            third = await backfill_history(client, self.path, "BTC/USDT", "1m", days=1)
            self.assertEqual(second, third)
            self.assertEqual(len(requested), 3)

    async def test_rejects_wrong_page_alignment_and_does_not_cache_it(self):
        def venue(request):
            if request.url.path.endswith("/common/time"):
                return httpx.Response(200, json={"code": 0, "timestamp": END})
            start = int(request.url.params["startTime"])
            return httpx.Response(200, json=[candle(start + 1, HOUR_MS)])

        async with httpx.AsyncClient(transport=httpx.MockTransport(venue)) as client:
            with self.assertRaisesRegex(HistoricalDataError, "outside the requested interval"):
                await backfill_history(client, self.path, "BTC/USDT", "1h", days=1)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM historical_candles").fetchone(), (0,))

    async def test_conflicting_finalized_history_preserves_previously_cached_rows(self):
        fetches = 0

        def venue(request):
            nonlocal fetches
            if request.url.path.endswith("/common/time"):
                return httpx.Response(200, json={"code": 0, "timestamp": END})
            fetches += 1
            start = int(request.url.params["startTime"])
            rows = [candle(start, HOUR_MS, "20" if fetches == 1 else "21")]
            if fetches == 2:
                rows.append(candle(start + HOUR_MS, HOUR_MS))
            return httpx.Response(200, json=rows)

        async with httpx.AsyncClient(transport=httpx.MockTransport(venue)) as client:
            first = await backfill_history(client, self.path, "BTC/USDT", "1h", days=1)
            self.assertEqual(len(first.candles), 1)
            with self.assertRaisesRegex(HistoricalDataError, "conflicting values"):
                await backfill_history(client, self.path, "BTC/USDT", "1h", days=1)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute("SELECT closing_price FROM historical_candles").fetchall(), [("20",)])

    async def test_retry_is_bounded_and_long_retry_after_is_respected(self):
        fetches = 0

        def venue(request):
            nonlocal fetches
            if request.url.path.endswith("/common/time"):
                return httpx.Response(200, json={"code": 0, "timestamp": END})
            fetches += 1
            if fetches == 1:
                return httpx.Response(503, headers={"Retry-After": "2"})
            return httpx.Response(429, headers={"Retry-After": "70"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(venue)) as client:
            with patch("bot.historical_candles.asyncio.sleep") as sleep:
                with self.assertRaisesRegex(HistoricalDataError, "longer wait"):
                    await backfill_history(client, self.path, "BTC/USDT", "1h", days=1)
        self.assertEqual(fetches, 2)
        sleep.assert_awaited_once_with(2)
