import unittest
from dataclasses import replace
from decimal import Decimal

from bot.live_journal import JournalFill, position_journal
from bot.live_store import LiveOrder, LiveState


def _state(quantity="0", cost="0", pnl="0"):
    return LiveState(
        enabled=True, order_limit=Decimal(8), revision=1, enabled_since_ms=1,
        quantity=Decimal(quantity), entry_cost=Decimal(cost), realized_pnl=Decimal(pnl),
        day=None, day_start_equity=None, daily_halted=False,
        activity_state="watching", activity_message="", heartbeat_ms=None,
    )


def _fill(candle, side, qty, quote, *, base="0", fee="0", reserved=None, status="filled", pending=False,
          filled_ms=None, reason=None, stop_trigger_price=None, created_ms=None):
    return JournalFill(
        LiveOrder(
            client_id=str(candle), candle_close=candle, created_ms=candle + 100 if created_ms is None else created_ms,
            side=side, price=Decimal(100), quantity=Decimal(reserved or qty), order_id=str(candle), status=status,
            executed_qty=Decimal(qty), executed_quote=Decimal(quote), commission_base=Decimal(base),
            commission_quote=Decimal(fee), fee_accounting_pending=pending, stop_trigger_price=stop_trigger_price,
        ), reason, filled_ms,
    )


class LiveJournalTests(unittest.TestCase):
    def test_gross_average_prices_and_realized_pnl_follow_the_book_through_partial_sell(self):
        buy = _fill(1, "BUY", "0.30", "30", base="0.01", fee="0.9", filled_ms=150, reason="Crossover.")
        second_buy = _fill(2, "BUY", "0.21", "21", fee="0.1")
        sell = _fill(3, "SELL", "0.20", "25", base="0.05", fee="0.2", reserved="0.24", status="canceled")
        pending = _fill(4, "SELL", "0", "0", reserved="0.24", status="pending")
        report = position_journal(_state("0.25", "26", "-1.2"), [buy, second_buy, sell, pending], now_ms=900)
        self.assertTrue(report["consistent"])
        position, = report["positions"]
        self.assertEqual((position["status"], position["opened_ms"], position["closed_ms"]), ("partially_sold", 150, None))
        self.assertEqual(Decimal(position["remaining_btc"]), Decimal("0.25"))
        self.assertTrue(position["pending_order"])
        self.assertEqual((Decimal(position["average_buy_usdt"]), Decimal(position["average_sell_usdt"])), (100, 125))
        self.assertEqual(Decimal(position["fee_btc"]), Decimal("0.06"))
        self.assertEqual(Decimal(position["fee_usdt"]), Decimal("1.2"))
        self.assertEqual(Decimal(position["realized_pnl_usdt"]), Decimal("-1.2"))
        self.assertEqual(position["orders"][0]["reason"], "Crossover.")
        self.assertTrue(position["orders"][2]["partial_fill"])
        self.assertEqual(position["orders"][3]["fee_status"], "pending")

    def test_next_buy_carries_residual_basis_until_actual_flat_close(self):
        buy = _fill(1, "BUY", "0.20", "20", filled_ms=500)
        sell = _fill(2, "SELL", "0.19", "20", filled_ms=200)
        next_buy = _fill(3, "BUY", "0.20", "21", filled_ms=300)
        close = _fill(4, "SELL", "0.21", "25", filled_ms=400)
        report = position_journal(_state(pnl="4"), [close, buy, next_buy, sell], now_ms=900)
        self.assertTrue(report["consistent"])
        recent, previous = report["positions"]
        self.assertEqual((previous["status"], previous["carried_ms"], previous["closed_ms"]), ("carried", 300, None))
        self.assertEqual(Decimal(previous["remaining_btc"]), Decimal("0.01"))
        self.assertEqual(Decimal(previous["remaining_cost_usdt"]), Decimal("1"))
        self.assertEqual(Decimal(previous["realized_pnl_usdt"]), Decimal("1"))
        self.assertEqual((recent["status"], recent["closed_ms"]), ("closed", 400))
        self.assertEqual(Decimal(recent["carry_in_btc"]), Decimal("0.01"))
        self.assertEqual(Decimal(recent["carry_in_cost_usdt"]), Decimal("1"))
        self.assertEqual(Decimal(recent["realized_pnl_usdt"]), Decimal("3"))

    def test_deferred_buy_and_protective_sell_gross_fills_do_not_enter_book_before_finalization(self):
        buy = _fill(1, "BUY", "0.20", "20", pending=True)
        sell = _fill(2, "SELL", "0.15", "13", pending=True, stop_trigger_price=Decimal(90))
        report = position_journal(_state(), [buy, sell], now_ms=900)
        self.assertTrue(report["consistent"])
        position, = report["positions"]
        self.assertEqual(position["status"], "fees_pending")
        self.assertIsNone(position["remaining_btc"])
        self.assertIsNone(position["realized_pnl_usdt"])
        self.assertIsNone(position["fee_btc"])
        self.assertEqual(Decimal(position["sold_btc"]), Decimal("0.15"))
        self.assertEqual(position["orders"][-1]["reason"], "Stop-loss intrakandle.")

    def test_deferred_next_buy_keeps_prior_realized_result_visible(self):
        buy = _fill(1, "BUY", "0.20", "20")
        sell = _fill(2, "SELL", "0.19", "20")
        deferred = _fill(3, "BUY", "0.20", "21", pending=True)
        report = position_journal(_state("0.01", "1", "1"), [buy, sell, deferred], now_ms=900)
        self.assertTrue(report["consistent"])
        recent, previous = report["positions"]
        self.assertEqual((recent["status"], previous["status"]), ("fees_pending", "carried"))
        self.assertEqual(Decimal(recent["carry_in_btc"]), Decimal("0.01"))
        self.assertIsNone(recent["fee_btc"])
        self.assertEqual(Decimal(previous["realized_pnl_usdt"]), Decimal("1"))

    def test_unmatched_ledger_keeps_observed_fills_and_hides_reconstructed_pnl(self):
        sell = _fill(2, "SELL", "0.20", "30")
        report = position_journal(_state(pnl="8"), [sell], now_ms=900)
        self.assertFalse(report["consistent"])
        self.assertEqual(report["ledger"]["realized_pnl_usdt"], "8")
        position, = report["positions"]
        self.assertEqual(position["status"], "unreconciled")
        self.assertIsNone(position["realized_pnl_usdt"])
        self.assertIsNone(position["orders"][0]["realized_pnl_usdt"])
        self.assertEqual(Decimal(position["average_sell_usdt"]), Decimal("150"))

    def test_pending_buy_while_flat_is_listed_without_creating_position(self):
        pending = _fill(1, "BUY", "0", "0", reserved="0.2", status="pending")
        pending = replace(pending, order=replace(pending.order, order_id=None))
        report = position_journal(_state(), [pending], now_ms=900)
        self.assertTrue(report["consistent"])
        self.assertFalse(report["positions"])
        self.assertEqual(report["pending_orders"][0]["status"], "pending")
