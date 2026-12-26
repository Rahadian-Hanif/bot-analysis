"""Closed-candle, fee-adjusted continuation estimates without an exchange connection."""

import json
import sqlite3
import unittest
from decimal import Decimal

from bot.buy_diagnostics import _SCHEMA
from bot.continuation_model import HORIZONS, load
from bot.training_strategy import BAR_MS

_CLOSE = 1_800_000_000_000 - 1
_PERIOD = _CLOSE - 86_400_000
_STAMP = _CLOSE - 30 * BAR_MS
_X = dict(trigger="Breakout 5m", momentum_5_pct=.6, momentum_15_pct=.8, momentum_60_pct=1.,
          sma_gap_pct=.2, volatility_pct=.24, volume_ratio=2.4, spread_pct=.12,
          accel_5_pp=.4, volume_growth_ratio=1.5, volume_accel=.2, volume_3_ratio=1.6)


class ContinuationTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(_SCHEMA)

    def add(self, key, *, net=(.08, .16, -.12), stamp=_STAMP, market=None, x=None, cap="8",
            period=_PERIOD, decision="rejected"):
        seen = stamp + 4_000
        features = x or _X
        entry = dict(trigger=features["trigger"], order_limit_usdt=cap)
        self.db.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?)",
                        (key, period, stamp, market or f"P{key}/USDT", 1, seen, json.dumps(entry), decision))
        self.db.execute("INSERT INTO momentum_cases VALUES(?,?,NULL,0,?)",
                        (key, json.dumps(features), seen + 64_000))
        for minutes, value in zip(HORIZONS, net):
            due = seen + minutes * 60_000
            self.db.execute("""INSERT INTO outcomes(observation,minutes,due,status,observed,net)
                               VALUES(?,?,?,'measured',?,?)""", (key, minutes, due, due + 1000, str(value)))

    def model(self):
        return load(self.db, _PERIOD, _CLOSE)

    def test_acceleration_uses_prior_bursts_and_reprices_wider_spreads(self):
        strong = dict(_X, volume_ratio=10, volume_growth_ratio=5)
        for i in range(25):
            self.add(i+1, x=strong, net=(.01, .10, .16))
            self.add(100+i, x=_X, net=(2., 2., 2.))
        model = self.model()
        self.assertLess(model.learned_until_ms, _CLOSE)
        self.assertEqual(model.trained, 50)
        self.assertEqual(model.predict(_X, Decimal(8), early=True)[0]["neighbors"], 0)
        result = model.predict(dict(strong, spread_pct=.30), Decimal(8), early=True)
        self.assertEqual([v["wins"] for v in result], [0,25,25])
        self.assertLess(result[0]["estimated_net_usdt"], 0)
        self.assertLess(result[1]["estimated_net_usdt"], .10)

    def test_distinct_horizons_and_budget_normalization(self):
        for i in range(25):
            self.add(i + 1, net=(.08 if i < 15 else -.04, .16 if i < 14 else -.04, -.12))
        self.db.execute("PRAGMA query_only=ON")
        model = self.model()
        self.assertEqual(model.trained, 25)
        forecasts = model.predict(_X, Decimal("6"))
        self.assertEqual([x["minutes"] for x in forecasts], [30, 60, 120])
        self.assertEqual([x["wins"] for x in forecasts], [15, 14, 0])
        self.assertEqual([x["qualified"] for x in forecasts], [True, False, False])
        self.assertAlmostEqual(forecasts[0]["probability"], .6)
        self.assertAlmostEqual(forecasts[0]["estimated_net_usdt"], .024)
        self.assertAlmostEqual(forecasts[0]["median_net_usdt"], .06)
        self.assertAlmostEqual(forecasts[2]["estimated_net_usdt"], -.09)
        self.assertFalse(model.predict(dict(_X, spread_pct=.201), Decimal("8"))[0]["qualified"])
        self.assertEqual(model.predict(_X, Decimal("8"))[0]["neighbors"], 25)

    def test_no_future_late_or_unverified_labels(self):
        self.add(1, stamp=_CLOSE - 15 * BAR_MS)  # 120 minutes not yet available.
        self.add(2)
        self.add(3, period=_PERIOD - 1)
        self.add(4, decision="excluded")
        self.add(5, market="FOO/IDR")
        self.add(6, x=dict(_X, trigger="SMA 9/21"))
        self.add(7, stamp=_STAMP + 1)
        self.add(8, cap="9")
        self.add(9)
        self.db.execute("UPDATE momentum_cases SET created=? WHERE observation=9", (_CLOSE,))
        self.db.execute("UPDATE outcomes SET observed=due+60001 WHERE observation=2 AND minutes=30")
        self.db.execute("UPDATE outcomes SET status='missing' WHERE observation=2 AND minutes=60")
        self.db.execute("UPDATE outcomes SET due=due-1 WHERE observation=2 AND minutes=120")
        self.add(10, stamp=_CLOSE - 7 * BAR_MS)
        self.db.execute("UPDATE observations SET observed=signal+60001 WHERE id=10")
        model = self.model()
        self.assertEqual(model.trained, 1)
        results = model.predict(_X, Decimal(8))
        self.assertEqual([x["neighbors"] for x in results], [1, 1, 0])
        self.assertIsNone(results[-1]["estimated_net_usdt"])
        self.assertFalse(any(x["qualified"] for x in results))

    def test_same_pair_cannot_vote_repeatedly_during_one_rally(self):
        for key, bars in enumerate((0, 1, 8, 16), start=1):
            self.add(key, stamp=_STAMP - bars * BAR_MS, market="TEST/USDT")
        results = self.model().predict(_X, Decimal(8))
        self.assertEqual([x["neighbors"] for x in results], [3, 2, 1])

    def test_large_positive_outlier_cannot_hide_expected_loss(self):
        for i in range(25):
            self.add(i + 1, net=(3. if i == 0 else .01 if i < 15 else -.05,))
        result = self.model().predict(_X, Decimal(8))[0]
        self.assertEqual(result["wins"], 15)
        self.assertGreater(result["median_net_usdt"], 0)
        self.assertLess(result["estimated_net_usdt"], 0)
        self.assertFalse(result["qualified"])

    def test_nearest_patterns_win_ties_without_using_the_outcome(self):
        for i in range(25):
            self.add(i + 1)
        self.add(26, net=(-.2,), x=dict(_X, volume_ratio=200))
        model = self.model()
        self.assertEqual(model.predict(_X, Decimal(8))[0]["wins"], 25)
        self.assertEqual(model.predict(dict(_X, volume_ratio=200), Decimal(8))[0]["wins"], 24)

    def test_bad_inputs_cannot_produce_a_qualified_forecast(self):
        self.add(1, cap=True)
        self.add(2, cap="0")
        self.add(3, net=("NaN", "inf", "-inf"))
        self.add(4, x=dict(_X, volume_ratio=1.99))
        self.add(5)
        self.db.execute("UPDATE momentum_cases SET features='{' WHERE observation=5")
        self.assertEqual(self.model().trained, 0)
        for i in range(25):
            self.add(6 + i)
        model = self.model()
        for x, cap in (({}, 8), (_X, Decimal("NaN")), (_X, True), (_X, 9), (_X, 0),
                       (dict(_X, momentum_5_pct=float("nan")), 8), (dict(_X, trigger="Volume Spike"), 8)):
            self.assertTrue(all(not r["qualified"] and not r["neighbors"] for r in model.predict(x, cap)))
