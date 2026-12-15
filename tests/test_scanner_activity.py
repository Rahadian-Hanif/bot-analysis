import unittest
from dataclasses import replace
from decimal import Decimal

import httpx

from bot.market import Candle, MarketDataError
from bot.scanner_activity import ActivityCandle, fetch_activity_candles, measure


_WIDTH = 300_000
_NOW = 1_800_000_000_000


def _bars():
    bars = [
        ActivityCandle(
            _NOW - i * _WIDTH, _NOW - (i - 1) * _WIDTH - 1,
            Decimal(100), Decimal(101), Decimal(99), Decimal(50),
        )
        for i in range(22, 0, -1)
    ]
    bars[-1] = replace(bars[-1], high=Decimal(102), quote_volume=Decimal(100))
    return bars


class ActivityTests(unittest.TestCase):
    def test_both_exact_thresholds_and_single_spikes(self):
        bars = _bars()
        bars[1] = replace(bars[1], high=Decimal(400), quote_volume=Decimal(5000))
        self.assertEqual(measure(bars), dict(
            volume_ratio=2.0, volatility_ratio=1.5, volume_spike=True, volatility_spike=True, spike=True,
        ))
        smaller = replace(bars[-1], high=Decimal("101.999"))
        self.assertFalse(measure(bars[:-1] + [smaller])["spike"])
        smaller = replace(bars[-1], quote_volume=Decimal("99.9"))
        self.assertFalse(measure(bars[:-1] + [smaller])["spike"])

    def test_prior_close_normalization_and_no_leakage(self):
        bars = _bars()
        bars[-1] = replace(bars[-1], close=Decimal(102))
        for i in range(1, 11):
            bars[i] = replace(bars[i], quote_volume=Decimal(30))
        self.assertEqual(measure(bars)["volume_ratio"], 2.5)
        self.assertEqual(measure(bars)["volatility_ratio"], 1.5)

    def test_missing_bad_or_gapped_history_and_zero_medians(self):
        bars = _bars()
        plain = Candle(bars[-1].open_time, bars[-1].close_time, bars[-1].close)
        for invalid in (
            bars[1:], bars[:10] + [bars[9]] + bars[11:], bars[:-1] + [plain],
            bars[:-1] + [replace(bars[-1], low=Decimal(101))],
            bars[:-1] + [replace(bars[-1], quote_volume=Decimal("NaN"))],
        ):
            self.assertIsNone(measure(invalid)["volume_ratio"])
            self.assertFalse(measure(invalid)["spike"])
        flat = [replace(x, high=x.close, low=x.close, quote_volume=Decimal(0)) for x in bars[:-1]]
        result = measure(flat + bars[-1:])
        self.assertIsNone(result["volume_ratio"])
        self.assertIsNone(result["volatility_ratio"])
        self.assertFalse(result["spike"])


class ActivityFeedTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_request_pair_supplies_closed_prices_and_quote_activity(self):
        rows = [
            [x.open_time, "100", str(x.high), str(x.low), "100", "1", x.close_time, str(x.quote_volume)]
            for x in _bars()
        ]
        rows.append([_NOW, "100", "500", "50", "200", "80", _NOW + _WIDTH - 1, "40000"])
        calls = []

        def respond(request):
            calls.append(request.url.path)
            if request.url.path.endswith("/time"):
                return httpx.Response(200, json={"code": 0, "timestamp": _NOW})
            self.assertEqual(dict(request.url.params), {"symbol": "SHIBUSDT", "interval": "5m", "limit": "23"})
            return httpx.Response(200, json={"code": 0, "data": rows[::-1]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            async def fetch():
                return await fetch_activity_candles(client, "SHIB/USDT", "5m", 22)

            self.assertEqual(await fetch(), _bars())
            self.assertEqual(len(calls), 2)
            rows.append(rows[-2][:-1] + ["300"])
            self.assertIs(type((await fetch())[-1]), Candle)
            rows.pop()
            for bad in ("-1", "NaN", "oops", None):
                rows[-2][7] = bad
                self.assertIs(type((await fetch())[-1]), Candle)
            rows[-2].pop()
            self.assertIs(type((await fetch())[-1]), Candle)
            rows[-2][4] = "NaN"
            with self.assertRaises(MarketDataError):
                await fetch()
