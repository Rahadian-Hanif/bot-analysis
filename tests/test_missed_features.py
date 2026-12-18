import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from bot.candle_cache import CandleCache, _pack
from bot.full_universe import Pair
from bot.market import Candle
from bot.missed_features import candle_features
from bot.scanner_activity import ActivityCandle
from bot.training_strategy import BAR_MS


_END = 1_800_000_000_000
_PAIR = Pair("STRK/USDT", 1, None)


def _signal(key=1, end=_END, kind=1):
    return dict(id=key, market=_PAIR.market, kind=kind, signal=end - 1, observed=end + 4200)


class MissedFeatureTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.cache = CandleCache(self.path)
        self.bars = [
            ActivityCandle(t, t + BAR_MS - 1, Decimal(100), Decimal(300), Decimal(1), Decimal(40))
            for t in range(_END - 100 * BAR_MS, _END, BAR_MS)
        ]

    def test_each_signal_uses_only_its_own_closed_history(self):
        rows = [_signal(1, _END - BAR_MS), _signal(2)]
        self.bars[-2] = replace(self.bars[-2], close=Decimal(112), quote_volume=Decimal(70))
        self.cache.save([(_PAIR, self.bars)], _END)
        first = candle_features(self.path, rows)[1]
        for minutes in (5, 15, 60):
            self.assertEqual(first[f"momentum_{minutes}_pct"], 12)
        self.assertAlmostEqual(first["sma_gap_pct"], ((512 / 5) / (1312 / 13) - 1) * 100)
        self.assertAlmostEqual(first["volatility_pct"], 11 ** .5)
        self.assertEqual(first["volume_ratio"], 1.75)
        self.bars[-1] = replace(self.bars[-1], close=Decimal(224), quote_volume=Decimal(4000))
        self.cache.save([(_PAIR, self.bars)], _END)
        updated = candle_features(self.path, rows)
        self.assertEqual(updated[1], first)
        self.assertEqual(updated[2]["momentum_5_pct"], 100)
        self.assertEqual(updated[2]["volume_ratio"], 100)

    def test_absent_activity_or_zero_baseline_is_not_zero_volume(self):
        # The current candle must not shift the 20-bar median from 40 to 60.
        for i in range(-21, -1):
            self.bars[i] = replace(self.bars[i], quote_volume=Decimal(20 if i < -11 else 60))
        self.bars[-1] = replace(self.bars[-1], quote_volume=Decimal(120))
        self.cache.save([(_PAIR, self.bars)], _END)
        self.assertEqual(candle_features(self.path, [_signal()])[1]["volume_ratio"], 3)
        bar = self.bars[-21]
        self.bars[-21] = Candle(bar.open_time, bar.close_time, bar.close)
        self.cache.save([(_PAIR, self.bars)], _END)
        self.assertNotIn("volume_ratio", candle_features(self.path, [_signal()])[1])
        self.bars[-21] = bar
        self.bars[-21:-1] = [replace(b, quote_volume=Decimal(0)) for b in self.bars[-21:-1]]
        self.cache.save([(_PAIR, self.bars)], _END)
        self.assertNotIn("volume_ratio", candle_features(self.path, [_signal()])[1])

    def test_no_database_creation_and_no_cross_venue_or_stale_fallback(self):
        self.assertEqual(candle_features(self.path, [_signal()]), {})
        self.assertFalse(self.cache.path.exists())
        self.cache.save([(_PAIR, self.bars)], _END)
        rows = [
            _signal(1, _END - 79 * BAR_MS), _signal(2, _END - 80 * BAR_MS),
            _signal(3, _END + BAR_MS), _signal(4, kind=3), _signal(5, _END - 1),
            dict(_signal(6), observed=_END - 1),
        ]
        self.assertEqual(set(candle_features(self.path, rows)), {1})

    def test_a_gap_cannot_be_silently_skipped(self):
        self.cache.save([(_PAIR, self.bars)], _END)
        self.bars[-3] = self.bars[-4]
        with closing(sqlite3.connect(self.cache.path)) as db, db:
            db.execute("UPDATE windows SET payload=?", (_pack(_PAIR, self.bars),))
        self.assertEqual(candle_features(self.path, [_signal()]), {})
