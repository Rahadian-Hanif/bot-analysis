import json
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from bot import live_time_shadow as shadow
from bot.live_store import LiveStore
from tests import test_scalping_ai_live_data as fixtures
from tests.test_timed_exit_paper import _book


_SIGNAL = 1_800_000_000_000 - 1


class LiveTimeShadowTests(unittest.TestCase):
    add_fill = fixtures.ScalpingLiveDataTests.add_fill

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.store = LiveStore(root / "live.db")
        self.store.initialize()
        self.path = root / "observer.db"
        self.connect()

    def connect(self):
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(shadow.SCHEMA)

    def buy(self, delay=100):
        self.add_fill("private-b", "BUY", _SIGNAL, "0.00020", "7.99", "0", "0.01", settled_delay=delay)

    def sell(self, qty="0.00019"):
        self.add_fill("private-s", "SELL", _SIGNAL + 900_000, qty, "7.60", "0", "0.030", owner="private-b")

    def tick(self, seconds, price="40000", *, depth="1", action="HOLD", stale=False, halt=False):
        now = _SIGNAL + seconds * 1000 + 1000
        signal = (_SIGNAL + seconds * 1000, action) if seconds % 300 == 0 and action else (None, "HOLD")
        book = _book(now, price, depth)
        if stale:
            book = replace(book, quote_expires_ms=now)
        with self.db, patch.object(self.store, "_write", side_effect=AssertionError):
            shadow.observe(self.db, self.store, _SIGNAL, now, book, signal, Decimal(".004"), Decimal(".03"), halt)

    def row(self):
        result = shadow.report(self.db)
        self.assertNotIn("private-", json.dumps(result))
        return result["rows"][0]

    def to_actual_sale(self):
        self.buy()
        for s in range(0, 900, 30):
            self.tick(s)
        self.sell()
        for s in range(900, 1800, 30):
            self.tick(s)

    def test_checks_continue_after_real_sell_and_restart_at_the_first_executable_bid(self):
        self.to_actual_sale()
        self.tick(1800, "40500", depth="0.00001")
        self.assertEqual(self.row()["30"]["status"], "waiting")
        self.connect()
        self.tick(1830, "40100")
        self.tick(1830, "40500")
        row = self.row()
        self.assertEqual(row["opened_ms"], _SIGNAL + 51)
        self.assertEqual(row["actual_ms"], _SIGNAL + 900051)
        self.assertEqual(row["30"]["exit_ms"], _SIGNAL + 1831000)
        self.assertEqual(Decimal(row["actual_net_usdt"]), Decimal("-0.03"))
        self.assertEqual(Decimal(row["30"]["shadow_net_usdt"]), Decimal("-0.011476"))
        for s in range(1860, 2700, 30):
            self.tick(s)
        self.tick(2700, "39900")
        arms = shadow.report(self.db)["arms"]
        self.assertEqual((arms["30"]["better"], arms["45"]["worse"]), (1, 1))
        self.assertEqual(Decimal(arms["30"]["delta_net_usdt"]), Decimal("0.018524"))
        self.assertEqual(Decimal(arms["45"]["delta_net_usdt"]), Decimal("-0.019324"))

    def test_positive_check_does_not_sell_at_later_loss_without_sma_or_stop(self):
        self.to_actual_sale()
        self.tick(1800, "40500")
        for s in range(1830, 2100, 30):
            self.tick(s)
        self.assertEqual(self.row()["30"]["status"], "holding")
        self.tick(2100, action="SELL")
        row = self.row()
        self.assertGreater(Decimal(row["30"]["fixed_net_usdt"]), 0)
        for m in ("30", "45"):
            self.assertEqual(row[m]["exit_ms"], _SIGNAL + 2101000)
            self.assertEqual(row[m]["status"], "matched")

    def test_stop_and_late_settlement_or_different_size_never_create_a_false_match(self):
        self.buy(delay=5000)
        self.tick(0)
        self.assertIsNone(self.row()["opened_ms"])
        self.tick(15, "37000", stale=True)
        self.tick(30, "38000")
        self.assertEqual(self.row()["30"]["status"], "settling")
        self.sell(qty="0.00020")
        self.tick(901)
        self.assertEqual(self.row()["30"]["status"], "unmatched")
        self.assertIsNone(shadow.report(self.db)["arms"]["45"]["delta_net_usdt"])

    def test_missing_quotes_only_allow_independent_marks(self):
        self.buy()
        self.tick(0)
        self.sell()
        self.tick(1800)
        row = self.row()
        self.assertEqual(row["30"]["status"], "missing")
        self.assertIsNotNone(row["30"]["fixed_net_usdt"])
        self.assertIsNone(row["30"]["delta_net_usdt"])
        self.assertEqual(shadow.report(self.db)["arms"]["30"]["matched"], 0)

    def test_missing_candle_despite_continuous_quotes(self):
        self.buy()
        for s in range(0, 390, 30):
            self.tick(s, action=None)
        self.assertEqual(self.row()["45"]["status"], "missing")

    def test_halt_precedes_the_timed_rule_and_retries_thin_bids(self):
        self.buy()
        self.tick(0, depth="0.00001", halt=True)
        self.tick(15)
        self.assertEqual(self.row()["30"]["exit_ms"], _SIGNAL + 16000)
        self.assertIsNone(self.row()["45"]["delta_net_usdt"])

    def test_older_or_untagged_buys_do_not_start_a_replay(self):
        self.add_fill("old", "BUY", _SIGNAL - 300000, "0.00020", "8.00", "0", "0")
        self.add_fill("sma", "BUY", _SIGNAL, "0.00020", "8.00", "0", "0", tagged=False)
        self.tick(0)
        self.assertEqual(shadow.report(self.db)["positions"], 0)
