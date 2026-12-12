import unittest
from decimal import Decimal

from bot.live_journal import JournalFill
from bot.live_pnl_attribution import attribution_report
from bot.live_store import LiveOrder, LiveState


def _state(quantity="0", cost="0", pnl="0"):
    return LiveState(
        enabled=True, order_limit=Decimal(8), revision=1, enabled_since_ms=1,
        quantity=Decimal(quantity), entry_cost=Decimal(cost), realized_pnl=Decimal(pnl),
        day=None, day_start_equity=None, daily_halted=False,
        activity_state="watching", activity_message="", heartbeat_ms=None,
    )


def _fill(candle, side, qty, quote, *, base_fee="0", quote_fee="0", pending_fees=False, status="filled", reason=None):
    qty, quote = Decimal(qty), Decimal(quote)
    order = LiveOrder(
        client_id=str(candle), candle_close=candle, created_ms=candle + 100, side=side,
        price=quote / qty, quantity=qty, order_id=str(candle), status=status,
        executed_qty=qty, executed_quote=quote, commission_base=Decimal(base_fee), commission_quote=Decimal(quote_fee),
        fee_accounting_pending=pending_fees,
    )
    return JournalFill(order, reason, candle + 120)


class LivePnlAttributionTests(unittest.TestCase):
    def test_actual_fees_and_price_pnl_reconcile_through_partial_sell(self):
        fills = [
            _fill(1, "BUY", "0.30", "30", base_fee="0.01", quote_fee="0.9"),
            _fill(2, "BUY", "0.21", "21", quote_fee="0.1"),
            _fill(3, "SELL", "0.20", "25", base_fee="0.05", quote_fee="0.2", status="expired", reason="Stop loss."),
        ]
        result = attribution_report(_state("0.25", "26", "-1.2"), fills, entry_spreads={"1": Decimal(4)}, now_ms=300)
        self.assertTrue(result["consistent"])
        sale, = result["sells"]
        for key, expected in {
            "gross_pnl_usdt": "6.25", "entry_fees_usdt": "1", "exit_fees_usdt": "6.45", "net_pnl_usdt": "-1.2",
            "average_buy_usdt": "100", "average_sell_usdt": "125", "entry_spread_bps": "4",
            "entry_spread_coverage_pct": "58",
        }.items():
            self.assertEqual(Decimal(sale[key]), Decimal(expected))
        self.assertEqual((sale["status"], sale["reason"], sale["filled_ms"]), ("expired", "Stop loss.", 123))
        self.assertEqual(result["summary"]["profit_before_fees_loss_after_count"], 1)

    def test_remaining_basis_and_spread_are_carried_with_full_history_totals(self):
        fills = [
            _fill(1, "BUY", "0.20", "20"), _fill(2, "SELL", "0.15", "15"),
            _fill(3, "BUY", "0.05", "6"), _fill(4, "SELL", "0.10", "13"),
        ]
        result = attribution_report(
            _state(pnl="2"), reversed(fills), entry_spreads={"1": Decimal(4), "3": Decimal(12)}, now_ms=300, limit=1,
        )
        self.assertTrue(result["consistent"])
        sale, = result["sells"]
        self.assertEqual(Decimal(sale["entry_spread_bps"]), Decimal(8))
        self.assertEqual(Decimal(sale["entry_spread_coverage_pct"]), Decimal(100))
        self.assertEqual(Decimal(sale["average_buy_usdt"]), Decimal(110))
        self.assertEqual(Decimal(result["summary"]["net_pnl_usdt"]), Decimal(2))
        self.assertEqual(result["summary"]["sell_count"], 2)

    def test_deferred_sell_is_reported_as_pending_without_changing_settled_totals(self):
        fills = [
            _fill(1, "BUY", "0.10", "10"), _fill(2, "SELL", "0.10", "11"),
            _fill(3, "BUY", "0.20", "20", pending_fees=True), _fill(4, "SELL", "0.10", "9", pending_fees=True),
        ]
        result = attribution_report(_state(pnl="1"), fills, entry_spreads={}, now_ms=300)
        self.assertTrue(result["consistent"])
        self.assertEqual(result["pending_fee_sells"], 1)
        self.assertEqual(result["summary"]["sell_count"], 1)
        sale, = result["sells"]
        self.assertEqual(Decimal(sale["net_pnl_usdt"]), Decimal(1))
        self.assertIsNone(sale["entry_spread_bps"])
        self.assertEqual(Decimal(sale["entry_spread_coverage_pct"]), Decimal(0))

    def test_mismatch_hides_attribution_but_keeps_observed_sell_metadata(self):
        sell = _fill(1, "SELL", "0.10", "11", reason="Sinyal SELL.")
        result = attribution_report(_state(pnl="1"), [sell], entry_spreads={}, now_ms=300)
        self.assertFalse(result["consistent"])
        self.assertEqual(result["ledger_realized_pnl_usdt"], "1")
        self.assertIsNone(result["summary"]["net_pnl_usdt"])
        sale, = result["sells"]
        self.assertEqual(Decimal(sale["average_sell_usdt"]), Decimal(110))
        self.assertIsNone(sale["average_buy_usdt"])
        self.assertIsNone(sale["entry_spread_coverage_pct"])
