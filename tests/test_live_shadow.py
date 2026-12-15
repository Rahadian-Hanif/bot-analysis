import json
import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from bot import live_shadow, sell_timing
from bot.live_store import LiveStore
from bot.scalping_ai import ScalpingShadow
from tests import test_scalping_ai_live_data as fixtures
from tests.test_sell_timing import _bid

SIGNAL = 1_800_000_000_000 - 1


class LiveShadowTests(unittest.TestCase):
    add_fill = fixtures.ScalpingLiveDataTests.add_fill

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.store = LiveStore(self.root / "live.db")
        self.store.initialize()
        self.model = ScalpingShadow(self.store)
        self.audit = self.root / sell_timing._FILE
        sell_timing._initialize(self.audit, SIGNAL)
        with patch.dict(os.environ, LIVE_FEE_BPS="40", SLIPPAGE_BPS="10"):
            live_shadow.initialize(self.root, self.store, SIGNAL)

    def observe(self, delay):
        now = SIGNAL + delay
        # Any accidental write transaction on the pilot store fails this test.
        with patch.object(self.store, "_write", side_effect=AssertionError):
            live_shadow.observe_once(self.root, self.store, self.model, now)
        report = live_shadow.read_shadow_report(self.root, now_ms=now)
        self.assertNotIn("private-", json.dumps(report))
        return report

    def buy(self):
        self.add_fill("private-b", "BUY", SIGNAL, "0.00020", "7.99", "0", "0.01")

    def sell(self, quantity="0.00019"):
        self.add_fill("private-s", "SELL", SIGNAL + 300000, quantity, "7.60", "0", "0.030", owner="private-b")

    def bid(self, delay, price, depth="1"):
        sample = _bid(SIGNAL + delay, price, depth=depth)
        sell_timing._record(self.audit, sample.observed_ms, "sampling", "private-b", sample)

    def test_first_executable_after_fees_is_frozen_before_actual_sale(self):
        self.assertIsNone(live_shadow.read_shadow_report(self.root))
        self.buy()
        self.bid(50, "49000")  # Before settlement
        self.bid(15000, "48000", "0.00018")  # Insufficient depth
        self.bid(30000, "40170")  # Gross profit, net below the target
        self.bid(45000, "40200")
        self.bid(60000, "42500")
        preview = self.observe(70000)["sell"]
        self.assertEqual((preview["positions"], preview["triggered"], preview["matched"]), (1, 1, 0))
        self.assertIsNone(preview["delta_net_usdt"])
        row, = preview["rows"]
        self.assertEqual((row["target_ms"], row["bid"], row["samples"]), (SIGNAL + 45000, "40200", 2))
        self.assertEqual(Decimal(row["shadow_net_usdt"]), Decimal("0.007448"))
        self.assertLess(Decimal(row["stressed_net_usdt"]), 0)
        self.sell()
        live_shadow.initialize(self.root, self.store, SIGNAL + 301000)
        report = self.observe(302000)
        self.assertEqual((report["started_ms"], report["fee_bps"]), (SIGNAL, "40"))
        self.assertEqual((report["model"]["closed_positions"], report["model"]["examples"]), (1, 0))
        self.assertEqual(report["sell"]["rows"][0]["sold_ms"], SIGNAL + 300051)
        self.assertEqual(report["sell"]["better"], 1)
        self.assertEqual(Decimal(report["sell"]["delta_net_usdt"]), Decimal("0.037448"))
        self.assertEqual(report["risk"]["signals"][0]["actual_net_usdt"], report["sell"]["actual_net_usdt"])
        self.assertEqual(self.observe(303000)["sell"], report["sell"])

    def test_fallback_skips_quotes_at_sell_and_later(self):
        self.buy()
        for delay in range(30000, 300000, 30000):
            self.bid(delay, "40000")
        self.sell()
        self.bid(300001, "50000")
        sell = self.observe(310000)["sell"]
        self.assertEqual((sell["triggered"], sell["matched"], sell["tied"]), (0, 1, 1))
        self.assertEqual(sell["rows"][0]["status"], "fallback")

    def test_data_gap_is_not_a_tie(self):
        self.buy()
        self.bid(30000, "39900")
        self.sell()
        report = self.observe(310000)
        self.assertEqual(report["status"], "stale")
        self.assertEqual(report["sell"]["rows"][0]["status"], "missing")
        self.assertEqual(report["sell"]["matched"], 0)
        self.assertIsNone(report["sell"]["actual_net_usdt"])

    def test_size_mismatch_keeps_results_separate(self):
        self.buy()
        self.bid(20000, "42000")
        self.sell("0.00020")
        sell = self.observe(310000)["sell"]
        self.assertEqual(sell["rows"][0]["status"], "unmatched")
        self.assertIsNone(sell["delta_net_usdt"])

    def test_partial_fill_stays_unmatched_until_position_closes(self):
        self.buy()
        self.bid(20000, "42000")
        self.add_fill("private-s1", "SELL", SIGNAL + 300000, "0.00010", "4.00", "0", "0.02", owner="private-b")
        self.assertEqual(self.observe(310000)["sell"]["matched"], 0)
        self.add_fill("private-s2", "SELL", SIGNAL + 600000, "0.00009", "3.60", "0", "0.01", owner="private-b")
        sell = self.observe(610000)["sell"]
        self.assertEqual(sell["matched"], 1)
        self.assertEqual(Decimal(sell["actual_net_usdt"]), Decimal("-0.03"))

    def test_only_tagged_pilot_positions_in_new_window(self):
        self.add_fill("old", "BUY", SIGNAL - 300000, "0.0002", "8", "0", "0")
        self.add_fill("sma", "BUY", SIGNAL, "0.0002", "8", "0", "0", tagged=False)
        report = self.observe(1000)
        self.assertEqual((report["sell"]["positions"], report["risk"]["total"]), (0, 0))
        stale = live_shadow.read_shadow_report(self.root, now_ms=SIGNAL + 100000)
        self.assertEqual(stale["status"], "observer_stale")

    def test_risk_observation_survives_missing_audit(self):
        self.buy()
        with patch("bot.shadow_sell.AUDIT_FILE", "missing.db"):
            report = self.observe(1000)
        self.assertEqual(report["status"], "unavailable")
        self.assertEqual(report["risk"]["total"], 1)
        self.assertEqual(report["model"]["status"], "insufficient_samples")
