import unittest
from dataclasses import replace
from decimal import Decimal

from bot.live_learning_labels import _Execution, _replay
from bot.live_store import LiveOrder, LiveState, _with_fill
from bot.training_strategy import SIGNAL_MS


def _fill(candle, side, quantity, quote, *, base_fee="0", quote_fee="0", manual=False):
    signal = candle * SIGNAL_MS - 1
    qty, amount = Decimal(quantity), Decimal(quote)
    order = LiveOrder(
        client_id=str(signal), candle_close=signal, created_ms=signal + 20, side=side,
        price=amount / qty, quantity=qty, order_id=str(signal), status="filled",
        executed_qty=qty, executed_quote=amount, commission_base=Decimal(base_fee),
        commission_quote=Decimal(quote_fee),
    )
    return _Execution(
        order, decision_signal="HOLD" if manual else side, decision_action=side,
        trace_signal_ms=signal, sent_ms=signal + 25, fill_ms=signal + 40,
    )


def _ledger(*executions):
    state = LiveState(
        enabled=True, order_limit=Decimal(8), revision=1, enabled_since_ms=1,
        quantity=Decimal(0), entry_cost=Decimal(0), realized_pnl=Decimal(0),
        day=None, day_start_equity=None, daily_halted=False,
        activity_state="watching", activity_message="", heartbeat_ms=None,
    )
    for execution in executions:
        order = execution.order
        state = _with_fill(
            state, order.side, order.executed_qty, order.executed_quote,
            order.commission_base, order.commission_quote,
        )
    return state


class LiveLearningLabelsTests(unittest.TestCase):
    def test_two_sells_close_one_automatic_buy_and_retain_dust(self):
        buy = _fill(1, "BUY", "0.000161", "7.245", base_fee="0.000001", quote_fee="0.019")
        sells = (
            _fill(2, "SELL", "0.000060", "2.790", quote_fee="0.020"),
            _fill(3, "SELL", "0.000095", "4.210", quote_fee="0.025"),
        )
        ledger = _ledger(buy, *sells)
        result = _replay(ledger, [buy, *sells], cutoff_ms=4 * SIGNAL_MS)
        label, = result.outcomes
        self.assertTrue(result.ledger_consistent)
        self.assertEqual(result.excluded, {})
        self.assertEqual(label.signal_ms, buy.order.candle_close)
        self.assertEqual(label.closed_ms, sells[-1].fill_ms)
        self.assertEqual(label.net_usdt, ledger.realized_pnl)
        self.assertEqual(label.sold_fraction, Decimal("0.96875"))
        self.assertEqual(ledger.quantity, Decimal("0.000005"))
        self.assertLess(label.net_return_bps, 0)

    def test_manual_buy_is_not_a_label_and_small_dust_can_be_carried_in(self):
        fills = [
            _fill(1, "BUY", "0.00016", "7.20", manual=True),
            _fill(2, "SELL", "0.00015", "6.80", manual=True),
            _fill(3, "BUY", "0.00016", "7.36"),
            _fill(4, "SELL", "0.00016", "7.42", quote_fee="0.02"),
        ]
        ledger = _ledger(*fills)
        result = _replay(ledger, fills, cutoff_ms=5 * SIGNAL_MS)
        self.assertTrue(result.ledger_consistent)
        self.assertEqual(result.excluded, {"non_strategy_buy": 1})
        label, = result.outcomes
        self.assertEqual(label.signal_ms, fills[2].order.candle_close)
        self.assertEqual(label.net_usdt, ledger.realized_pnl - _ledger(*fills[:2]).realized_pnl)

    def test_partial_exit_before_cutoff_does_not_use_later_sale(self):
        fills = [
            _fill(1, "BUY", "0.00016", "7.20"),
            _fill(2, "SELL", "0.00006", "2.79"),
            _fill(3, "SELL", "0.00010", "4.35"),
        ]
        result = _replay(_ledger(*fills), fills, cutoff_ms=fills[-1].fill_ms)
        self.assertTrue(result.ledger_consistent)
        self.assertFalse(result.outcomes)
        self.assertEqual(result.excluded, {"position_unclosed": 1})

    def test_unknown_fill_time_or_late_fee_correction_excludes_label(self):
        buy = _fill(1, "BUY", "0.00016", "7.20")
        sell = _fill(2, "SELL", "0.00016", "7.40")
        ledger = _ledger(buy, sell)
        cutoff = 3 * SIGNAL_MS
        result = _replay(ledger, [buy, replace(sell, fill_ms=None)], cutoff_ms=cutoff)
        self.assertFalse(result.outcomes)
        self.assertEqual(result.excluded, {"unconfirmed_timing": 1})
        result = _replay(ledger, [replace(buy, correction_ms=cutoff), sell], cutoff_ms=cutoff)
        self.assertFalse(result.outcomes)
        self.assertEqual(result.excluded, {"fees_pending": 1})

    def test_large_inherited_position_cannot_be_linked_to_the_new_buy(self):
        fills = [
            _fill(1, "BUY", "0.00016", "7.20"),
            _fill(2, "SELL", "0.00006", "2.79"),
            _fill(3, "BUY", "0.00016", "7.20"),
            _fill(4, "SELL", "0.00026", "12.30"),
        ]
        result = _replay(_ledger(*fills), fills, cutoff_ms=5 * SIGNAL_MS)
        self.assertTrue(result.ledger_consistent)
        self.assertFalse(result.outcomes)
        self.assertEqual(result.excluded, {"residual_exceeds_tolerance": 2})

    def test_ledger_mismatch_discards_otherwise_valid_labels(self):
        fills = [_fill(1, "BUY", "0.00016", "7.20"), _fill(2, "SELL", "0.00016", "7.40")]
        mismatched = replace(_ledger(*fills), realized_pnl=Decimal(0))
        result = _replay(mismatched, fills, cutoff_ms=3 * SIGNAL_MS)
        self.assertFalse(result.ledger_consistent)
        self.assertFalse(result.outcomes)
        self.assertEqual(result.excluded, {"ledger_mismatch": 1})
