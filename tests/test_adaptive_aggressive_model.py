"""Synthetic paper signals and measured, time-bounded historical labels only."""

import json
import sqlite3
import unittest
from dataclasses import replace
from decimal import Decimal as D

from bot.adaptive_aggressive_model import setup, train
from bot.adaptive_paper import trial_config
from bot.buy_diagnostics import _SCHEMA
from bot.live_exchange import MarketSnapshot
from bot.scanner_activity import ActivityCandle
from bot.training_strategy import BAR_MS

_SIGNAL = 1_800_000_600_000 - 1
_PERIOD = _SIGNAL - 86_400_000
_STAMP = _SIGNAL - 30 * BAR_MS
_CONFIG = trial_config(_PERIOD)
_BOOK = MarketSnapshot(bid=D(".9995"), ask=D(1), free_base=D(0), free_quote=D(8), price_tick=D(".0001"),
                       quantity_min=D(".001"), quantity_step=D(".001"), quantity_max=None, min_notional=D(5),
                       max_notional=None, quote_expires_ms=_SIGNAL + 9000, bid_quantity=D(20), ask_quantity=D(20))


def _bars(prices=None):
    result = []
    for i, p in enumerate(prices or [100] * 99 + [101]):
        end = _SIGNAL + 1 - (99 - i) * BAR_MS
        result.append(ActivityCandle(end - BAR_MS, end - 1, D(p), D(p + 1), D(p - 1), D(300 if i == 99 else 100)))
    return result


class AdaptiveAggressiveModelTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(_SCHEMA)
        self.features = setup(_bars(), _SIGNAL)

    def add(self, i, net=.08, minutes=60, market=None, stamp=_STAMP, budget="8"):
        seen = stamp + 1_000
        x = dict(self.features, trigger="Volume Spike", spread_pct=.05)
        x.pop("signal_ms")
        self.db.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?)",
                        (i, _PERIOD, stamp, market or f"COIN{i}/USDT", 1, seen,
                         json.dumps(dict(order_limit_usdt=budget)), "rejected"))
        self.db.execute("INSERT INTO momentum_cases VALUES(?,?,NULL,0,?)", (i, json.dumps(x), seen + 61000))
        due = seen + minutes * 60000
        self.db.execute("""INSERT INTO outcomes(observation,minutes,due,status,observed,bid,net)
                           VALUES(?,?,?,'measured',?,'1.05',?)""", (i, minutes, due, due + 1000, str(net)))

    def model(self):
        self.db.execute("PRAGMA query_only=ON")
        return train(self.db, _PERIOD, _SIGNAL)

    def test_flat_quarter_allowed_only_with_rising_volume_and_momentum(self):
        self.assertEqual(self.features["trend_bps"], 0)
        self.assertEqual(self.features["volume_ratio"], 3)
        # Narrow and recovering, versus a widening negative gap.
        flat = setup(_bars([D("100.1")] * 65 + [100] * 34 + [101]), _SIGNAL)
        self.assertTrue(-10 < flat["trend_bps"] < 0)
        self.assertIsNone(setup(_bars([D("100.1")] * 89 + [100] * 10 + [101]), _SIGNAL))
        bars = _bars()
        self.assertIsNone(setup(bars, _SIGNAL - BAR_MS))
        self.assertIsNone(setup(bars[1:], _SIGNAL))
        self.assertIsNone(setup(_bars([110] * 65 + [100] * 34 + [101]), _SIGNAL))
        self.assertIsNone(setup(_bars([100] * 98 + [102, 103]), _SIGNAL))
        bars[-1] = replace(bars[-1], quote_volume=D(299))
        self.assertIsNone(setup(bars, _SIGNAL))
        bars[-1] = replace(bars[-1], quote_volume=D(300))
        bars[-2] = replace(bars[-2], quote_volume=D(301))
        self.assertIsNone(setup(bars, _SIGNAL))

    def test_horizon_and_budget_from_measured_labels(self):
        for i in range(15):
            self.add(i, net=.06, budget="6")
        model = self.model()
        result = model.predict(self.features, _BOOK, _CONFIG)
        self.assertEqual((result["minutes"], result["wins"], result["neighbors"]), (60, 15, 15))
        self.assertEqual((result["admitted"], result["budget"], result["risk"]), (True, "8", "low"))
        self.assertAlmostEqual(result["estimate"], .08)
        for book in (replace(_BOOK, bid=D(".996")), replace(_BOOK, bid_quantity=D(1)),
                     replace(_BOOK, quote_expires_ms=_SIGNAL), replace(_BOOK, bid=D(".99"), price_tick=D(".01"))):
            self.assertFalse(model.predict(self.features, book, _CONFIG)["admitted"])

    def test_batches_do_not_hold_a_read_transaction_and_cut_off_at_preparation(self):
        for i in range(129):
            self.add(i)
        self.add(130, stamp=_SIGNAL - 65 * 60_000)
        self.db.commit()
        self.db.execute("PRAGMA query_only=ON")
        early = train(self.db, _PERIOD, _SIGNAL, as_of=_SIGNAL - BAR_MS)
        self.assertEqual(early.trained, 129)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.model().trained, 130)

    def test_asymmetric_payoff_sizes_medium_at_six(self):
        for i in range(15):
            self.add(i, net=.40 if i < 5 else -.07, minutes=30)
        result = self.model().predict(self.features, _BOOK, _CONFIG)
        self.assertTrue(result["admitted"])
        self.assertEqual((result["budget"], result["risk"], result["minutes"]), ("6", "medium", 30))
        self.assertAlmostEqual(result["estimate"], .065)

    def test_no_isolated_winner_or_heavy_downside(self):
        for i in range(15):
            self.add(i, net=2.0 if i == 0 else .001 if i < 7 else -.08)
            self.add(i + 15, net=.30 if i < 12 else -.32, minutes=120)
        result = self.model().predict(self.features, _BOOK, _CONFIG)
        self.assertFalse(result["admitted"])
        self.assertEqual((result["budget"], result["risk"]), ("0", "high"))

    def test_exclude_future_and_unverified_labels_and_overlapping_votes(self):
        for i in range(15):
            self.add(i, market="TEST/USDT", stamp=_STAMP - i * BAR_MS)
        self.add(20, stamp=_SIGNAL - 2 * BAR_MS)
        self.add(21, budget="9")
        self.add(22, market="A/IDR")
        self.add(23)
        self.add(24)
        self.add(25)
        self.db.execute("UPDATE outcomes SET observed=due+60001 WHERE observation=23")
        self.db.execute("UPDATE momentum_cases SET created=? WHERE observation=24", (_SIGNAL,))
        self.db.execute("UPDATE outcomes SET bid=NULL WHERE observation=25")
        model = self.model()
        self.assertEqual(model.trained, 15)
        result = model.predict(self.features, _BOOK, _CONFIG)
        self.assertFalse(result["admitted"])
        self.assertEqual(result["neighbors"], 2)
