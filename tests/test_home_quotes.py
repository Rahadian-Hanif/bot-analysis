"""Independent, simulated 3/5 minute observations on synthetic quotes only."""

import json
import os
import unittest
from dataclasses import replace
from decimal import Decimal as D
from unittest.mock import patch

import test_adaptive_aggressive_model as fixtures
import test_profit_learning as profit
from bot import home_live, home_model
from bot.full_universe import Pair
from bot import buy_selection, home_quotes, profit_evaluation as evaluation, profit_observer
from tests.test_live_aggressive import BOOK, NAME, NOW, SIGNAL


class DecisionQuoteTests(unittest.TestCase):
    def setUp(self):
        profit.MeasurementTests.setUp(self)
        self.stamp = NOW + 25000
        self.quote = dict(market=NAME, kind=1, signal=SIGNAL,
                          observed_ms=self.stamp, expires_ms=self.stamp+8000,
                          ask="1.02", bid="1.0195", quantity="7.765", ask_volume_usdt="99", order_limit_usdt="8",
                          fee=str(self.settings.live_fee_rate), slip=str(self.settings.slippage), cost_bps=113.,
                          features=dict(close_ms=SIGNAL, phase="continuation", change=.5, volume=4.,
                                        momentum=1.5, acceleration=.1, growth=1., volatility=.5, momentum15=1.,
                                        high_gap=0., volume_accel=2., persistence=2),
                          prediction=dict(phase="continuation", n=45, ready=True, probability=.02),
                          extra=True)
        with self.store._write() as db:
            db.execute(buy_selection.SCHEMA)
        self.db = evaluation.connect()
        self.addCleanup(self.db.close)

    def save(self, quote):
        with self.store._write() as db:
            db.execute("INSERT OR REPLACE INTO multi_buy_checks VALUES(?,?,?,?,?,?,?,?,?)",
                       (SIGNAL, NAME, 1, NOW, "Early Breakout", "rejected", "AI Turbo 3/5", "Reject",
                        json.dumps(dict(home=quote))))

    def observe(self, now, bid="1.014", qty="50", stamp=None):
        book = replace(BOOK, bid=D(bid), ask=D(bid)+D(".001"), bid_quantity=D(qty), quote_expires_ms=now+9000)
        profit_observer.observe(self.start, self.models, {"1m": [], "5m": []},
                                {(NAME, 1): (now if stamp is None else stamp, book)}, self.settings, now)

    def results(self, cutoff=None):
        return home_quotes.measured(self.db, self.start, cutoff or self.stamp+400000)

    def _capture(self, book):
        check = buy_selection.Check(SIGNAL, NAME, "Early Breakout", forecasts={})
        with patch.dict(os.environ, LIVE_HOME_CONTINUATION="additional"):
            home_live.capture(home_model.fit([], SIGNAL), Pair(NAME, 1, book), book,
                              fixtures._bars(), (.5, 4.), check, self.settings, NOW)
        self.save(check.forecasts.get("home"))
        for delay in (0, 180000, 300000):
            self.observe(NOW + delay, bid="1.025")

    def test_impossible_buy_cannot_become_a_win_when_minimum_falls(self):
        self._capture(replace(BOOK, min_notional=D(10)))
        self.assertEqual(self.results(), [])
        self.assertEqual(self.db.execute("SELECT count(*) FROM samples WHERE state='measured'").fetchone()[0], 0)

    def test_exit_does_not_resize_the_original_buy(self):
        self._capture(replace(BOOK, quantity_max=D(6)))
        row, = self.results()
        fee, slip = self.settings.live_fee_rate, self.settings.slippage
        sell = (D(6) * (1-fee) / D("1.01") // D(".001")) * D(".001")
        expected = sell * (D("1.025") * (1-slip) * (1-fee) - (1+slip) / (1-fee))
        for horizon in ("net3", "net5"):
            self.assertAlmostEqual(row[horizon], float(expected))

    def test_unpriced_legacy_pending_quote_cannot_settle(self):
        self.quote.pop("quantity")
        with self.db:
            home_quotes.capture(self.db, [self.quote])
        for delay in (180000, 300000):
            self.observe(self.stamp + delay)
        self.assertEqual(self.db.execute("SELECT count(*) FROM samples WHERE state='measured'").fetchone()[0], 0)

    def test_unproven_legacy_quantity_cannot_train(self):
        self.quote.pop("quantity")
        self.save(self.quote)
        for delay in (0, 180000, 300000):
            self.observe(self.stamp + delay)
        self.assertEqual(self.results(), [])

    def test_worker_ask_is_independent_and_both_exits_are_required(self):
        # Earlier scanner ask would turn the losing 3m observation into a winner.
        with self.db:
            evaluation.capture(self.db, "1m", SIGNAL, NOW, [
                dict(market=NAME, kind=1, entry=dict(ask="1", ask_volume_usdt="99", order_limit_usdt="8",
                     quantity="7.92", fee=str(self.settings.live_fee_rate), slip=str(self.settings.slippage)),
                     key="1.1.1", cost=110., tick=.1, cap=120, feasible=True, score=None)])
        self.save(self.quote)
        self.observe(self.stamp)
        self.observe(self.stamp+3000)
        due = self.stamp+180000
        self.observe(due-1)
        self.observe(due, stamp=due-1)
        self.observe(due+10, qty=".01")
        self.assertEqual(self.db.execute("SELECT count(*) FROM samples").fetchone()[0], 4)
        self.assertIsNone(self.db.execute("SELECT net FROM samples WHERE source='decision3'").fetchone()[0])
        self.observe(due+100)
        self.assertEqual(self.results(), [])
        self.observe(self.stamp+300000, bid="1.06")
        self.assertEqual(self.results(self.stamp+300000), [])
        row, = self.results(self.stamp+300001)
        self.assertTrue(row["aligned"])
        self.assertLess(row["net3"], 0)
        self.assertGreater(row["net5"], 0)
        self.assertEqual(row["features"], self.quote["features"])
        self.assertEqual(row["observed"], self.stamp)
        scanner = self.db.execute("SELECT net FROM samples WHERE source='3m'").fetchone()[0]
        self.assertGreater(scanner, 0)

    def test_missing_bid_cannot_be_filled_retroactively(self):
        self.save(self.quote)
        self.observe(self.stamp)
        self.observe(self.stamp+210001)
        self.observe(self.stamp+300000)
        self.assertEqual(self.db.execute("SELECT state FROM samples WHERE source='decision3'").fetchone()[0],
                         "missing")
        self.assertEqual(self.results(), [])

    def test_no_unsafe_or_mismatched_entries(self):
        for field, value in (("observed_ms", NOW-1), ("observed_ms", self.stamp+5),
                             ("kind", False), ("market", "OTHER/USDT"), ("expires_ms", self.stamp),
                             ("signal", SIGNAL-60000), ("ask", "NaN"), ("ask_volume_usdt", "-1"),
                             ("quantity", "0"), ("quantity", "8"), ("quantity", "NaN"),
                             ("ask_volume_usdt", "7"), ("order_limit_usdt", "6"), ("fee", ".25"), ("slip", ".33"),
                             ("features", dict(self.quote["features"], close_ms=SIGNAL+300000))):
            with self.subTest(field=field):
                self.save(dict(self.quote, **{field:value}))
                self.assertEqual(home_quotes.decisions(self.start, self.stamp, self.settings), [])

    def test_allowlist_excludes_unknown_fields_even_inside_features(self):
        self.quote["features"]["extra_data"] = "private"
        self.quote["prediction"]["token"] = "private"
        self.save(dict(self.quote, details="private"))
        self.observe(self.stamp)
        raw = self.db.execute("SELECT entry FROM samples WHERE source='decision5'").fetchone()[0]
        self.assertNotIn("private", raw)
        self.assertTrue(json.loads(raw)["extra"])

    def test_same_usdt_markets_as_worker(self):
        for market, kind in (("1000TEST/USDT", 1), ("测试/USDT", 3)):
            q = dict(self.quote, market=market, kind=kind)
            self.assertTrue(home_quotes._quote(json.dumps(q), SIGNAL, market,
                                               self.settings.live_fee_rate, self.settings.slippage))

    def test_inconsistent_labels_cannot_train_model(self):
        self.save(self.quote)
        for delay in (0, 180000, 300000):
            self.observe(self.stamp+delay)
        self.assertEqual(len(self.results()), 1)
        for column, value in (("kind", 3), ("entry", "{}"), ("measured", self.stamp+330001),
                              ("cost", 112.), ("net", float("inf")), ("net", -9.)):
            with self.subTest(column=column):
                self.db.execute(f"UPDATE samples SET {column}=? WHERE source='decision5'", (value,))
                self.assertFalse(self.results())
                self.db.rollback()
        self.db.execute("UPDATE run SET fee='.1'")
        self.assertFalse(self.results())
