import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from bot.config import INTERVAL_MS
from bot.live_evaluation import live_evaluation
from bot.live_store import LiveStore
from bot.store import PaperState, initialize, record_decision


ZERO = Decimal(0)
WIDTH = INTERVAL_MS["15m"]


class LiveEvaluationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        directory = Path(temp.name)
        self.paper_path = str(directory / "paper.db")
        self.live = LiveStore(directory / "live.db")
        self.live.initialize()
        initialize(self.paper_path, Decimal("100"), "BTC/USDT", "15m")
        self.opened = 1_750_000_000_000
        self.live.set_settings(True, Decimal("8"), self.opened)
        self.previous_paper_open = None

    def paper_fill(self, index, side, price, fee):
        opened = self.opened + index * WIDTH
        numeric_fee = Decimal(fee) if fee is not None else None
        self.assertTrue(record_decision(
            self.paper_path, self.previous_paper_open,
            PaperState(Decimal("100"), ZERO, ZERO, opened, None, None),
            candle_close=opened + WIDTH - 1, price=Decimal(price), signal=side, action=side,
            reason="fixture", equity=Decimal("100"), fill_price=Decimal(price),
            fill_quantity=Decimal("0.0001"), fee=numeric_fee,
        ))
        self.previous_paper_open = opened

    def live_order(self, index, side, price, quantity):
        close = self.opened + (index + 1) * WIDTH - 1
        order = self.live.claim_order(
            side=side, candle_close=close, price=Decimal(price), quantity=Decimal(quantity),
            expected_revision=self.live.snapshot().revision, created_ms=close + 1_000,
        )
        self.assertIsNotNone(order)
        return order

    def partial_round_trip(self):
        buy = self.live_order(0, "BUY", "100000", "0.00008")
        self.live.settle_order(
            buy.client_id, order_id="101", status="expired", executed_qty=Decimal("0.00007"),
            executed_quote=Decimal("7"), commission_base=Decimal("0.000001"), commission_quote=Decimal("0.02"),
        )
        sell = self.live_order(1, "SELL", "110000", "0.000062")
        self.live.settle_order(
            sell.client_id, order_id="102", status="canceled", executed_qty=Decimal("0.00006"),
            executed_quote=Decimal("6.60"), commission_base=Decimal("0.000001"), commission_quote=Decimal("0.02"),
        )

    def test_partial_round_trip_has_size_matched_prices_fees_and_realized_pnl(self):
        self.paper_fill(0, "BUY", "99000", "0.01")
        self.paper_fill(1, "SELL", "111000", "0.02")
        self.partial_round_trip()
        self.live_order(2, "SELL", "110000", "0.000005")  # Unsettled order stays outside the comparison.

        report = live_evaluation(self.live, self.paper_path)
        sell, buy = report["orders"]
        self.assertEqual(report["live_fills"], 2)
        self.assertEqual(report["matched_fills"], 2)
        self.assertEqual(report["comparable_closes"], 1)
        self.assertEqual(buy["live_price_usdt"], "100000")
        self.assertEqual(Decimal(buy["live_fee_usdt"]), Decimal("0.12"))
        self.assertEqual(Decimal(buy["paper_fee_usdt"]), Decimal("0.007"))
        self.assertGreater(Decimal(buy["slippage_bps"]), ZERO)
        self.assertGreater(Decimal(sell["slippage_bps"]), ZERO)
        self.assertEqual(Decimal(report["live_realized_pnl_usdt"]), self.live.snapshot().realized_pnl)
        self.assertAlmostEqual(Decimal(report["matched_live_pnl_usdt"]), self.live.snapshot().realized_pnl, places=22)
        self.assertEqual(Decimal(report["matched_paper_pnl_usdt"]), Decimal("0.7137"))

    def test_a_wrong_side_and_missing_fee_only_produce_available_metrics(self):
        self.paper_fill(0, "SELL", "99900", "0.01")
        self.paper_fill(1, "SELL", "109000", None)
        self.partial_round_trip()

        report = live_evaluation(self.live, self.paper_path)
        sell, buy = report["orders"]
        self.assertIsNone(buy["paper_price_usdt"])
        self.assertIsNone(sell["paper_fee_usdt"])
        self.assertLess(Decimal(sell["slippage_bps"]), ZERO)
        self.assertEqual((report["unmatched_fills"], report["missing_paper_fees"], report["comparable_closes"]), (1, 1, 0))
        self.assertIsNone(report["matched_live_pnl_usdt"])
        self.assertIsNone(report["matched_paper_pnl_usdt"])
        self.assertIsNotNone(report["live_realized_pnl_usdt"])

    def test_empty_and_truncated_history_do_not_claim_an_unknown_cost_basis(self):
        report = live_evaluation(self.live, self.paper_path)
        self.assertEqual((report["orders"], report["live_fills"], report["comparable_closes"]), ([], 0, 0))
        self.assertIsNone(report["live_realized_pnl_usdt"])
        self.paper_fill(0, "BUY", "99000", "0.01")
        self.paper_fill(1, "SELL", "111000", "0.02")
        self.partial_round_trip()

        with patch("bot.live_evaluation._MAX_ORDERS", 1):
            truncated = live_evaluation(self.live, self.paper_path)
        self.assertTrue(truncated["history_truncated"])
        self.assertEqual(truncated["matched_fills"], 1)
        self.assertIsNone(truncated["matched_paper_pnl_usdt"])
        self.assertEqual(Decimal(truncated["live_realized_pnl_usdt"]), self.live.snapshot().realized_pnl)

    def test_unavailable_paper_data_preserves_actual_live_fills(self):
        self.partial_round_trip()
        missing = str(Path(self.paper_path).with_name("missing.db"))
        report = live_evaluation(self.live, missing)
        self.assertFalse(report["paper_available"])
        self.assertEqual((report["live_fills"], report["unmatched_fills"]), (2, 2))
        self.assertIsNotNone(report["live_realized_pnl_usdt"])
        self.assertFalse(Path(missing).exists())
