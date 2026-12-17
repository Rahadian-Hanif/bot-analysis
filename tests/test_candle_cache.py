import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from bot.candle_cache import CandleCache
from bot.full_universe import Pair
from bot.market import Candle
from bot.scanner_activity import ActivityCandle
from bot.training_strategy import BAR_MS


_END = 1_800_000_000_000
_BTC = Pair("BTC/USDT", 1, None)
_OTHER = Pair("ATH/USDT", 3, None)


def _window(end=_END):
    bars = [
        ActivityCandle(t, t + BAR_MS - 1, Decimal("1.0000000000000000001"),
                       Decimal("1.1"), Decimal("0.8"), Decimal("569.00300000001"))
        for t in range(end - 100 * BAR_MS, end, BAR_MS)
    ]
    bars[0] = Candle(bars[0].open_time, bars[0].close_time, Decimal("1"))
    return bars


class CandleCacheTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.cache = CandleCache(self.path)

    def test_restart_preserves_exact_prices_activity_and_missing_activity(self):
        self.assertEqual(self.cache.restore([_BTC], _END), {})
        self.assertFalse(self.cache.path.exists())
        bars = _window()
        self.assertEqual(self.cache.save([(_BTC, bars)], _END), 1)
        self.assertEqual(self.cache.save([(_OTHER, bars)], _END), 2)
        cache = CandleCache(self.path)
        self.assertEqual(cache.restore([_BTC, _OTHER], _END), {_BTC.market: bars, _OTHER.market: bars})
        self.assertEqual(cache.restore([replace(_BTC, kind=3)], _END), {})

    def test_overlap_never_fills_a_gap_or_returns_future_data(self):
        bars = _window()
        self.cache.save([(_BTC, bars)], _END)
        self.assertEqual(self.cache.restore([_BTC], _END - BAR_MS), {})
        later = _END + 99 * BAR_MS
        self.assertEqual(self.cache.restore([_BTC], later), {_BTC.market: bars})
        self.assertEqual(self.cache.restore([_BTC], later + BAR_MS), {})
        self.assertEqual(self.cache.save([(_OTHER, _window(later + BAR_MS))], later + BAR_MS), 1)
        self.assertEqual(self.cache.restore([_BTC], _END), {})

    def test_late_writes_cannot_replace_newer_history(self):
        later = _END + BAR_MS
        self.cache.save([(_BTC, _window(later))], later)
        self.cache.save([(_BTC, _window())], _END)
        self.assertEqual(self.cache.restore([_BTC], later), {_BTC.market: _window(later)})

    def test_incomplete_unaligned_and_malformed_windows_are_rejected(self):
        bars = _window()
        last = bars[-1]
        for bad in (
            bars[:-1], _window(_END + BAR_MS), _window(_END - BAR_MS),
            bars[:-1] + [bars[-2]], bars[:-1] + [replace(last, close_time=_END)],
            bars[:-1] + [replace(last, close=Decimal("NaN"))],
            bars[:-1] + [replace(last, high=Decimal("0.9"))],
            bars[:-1] + [replace(last, quote_volume=Decimal("-1"))],
        ):
            self.assertEqual(self.cache.save([(_BTC, bad), (_OTHER, bars)], _END), 1)
            self.assertEqual(self.cache.restore([_BTC, _OTHER], _END), {_OTHER.market: bars})
        with self.assertRaises(ValueError):
            self.cache.save([(_BTC, bars)], _END + 1)

    def test_misplaced_or_corrupt_payload_is_a_miss_for_only_its_market(self):
        bars = _window()
        self.cache.save([(_BTC, bars), (_OTHER, bars)], _END)
        with closing(sqlite3.connect(self.cache.path)) as db:
            other = db.execute("SELECT payload FROM windows WHERE market=?", (_OTHER.market,)).fetchone()[0]
            for payload in (other, b"damaged"):
                with db:
                    db.execute("UPDATE windows SET payload=? WHERE market=?", (payload, _BTC.market))
                self.assertEqual(self.cache.restore([_BTC, _OTHER], _END), {_OTHER.market: bars})
        self.cache.save([(_BTC, bars)], _END)
        self.assertEqual(self.cache.restore([_BTC], _END), {_BTC.market: bars})
