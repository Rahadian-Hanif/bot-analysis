import unittest
from dataclasses import replace
from decimal import Decimal

from bot.live_exchange import MarketSnapshot
from bot.live_reconciliation import reconciliation_report
from bot.live_store import LiveOrder, LiveState


NOW = 1_800_000_000_000
ZERO = Decimal(0)
STATE = LiveState(
    enabled=True, order_limit=Decimal(8), revision=1, enabled_since_ms=NOW - 900_000,
    quantity=Decimal("0.0002"), entry_cost=Decimal("10"), realized_pnl=ZERO,
    day=None, day_start_equity=None, daily_halted=False,
    activity_state="watching", activity_message="", heartbeat_ms=NOW - 5_000,
)
MARKET = MarketSnapshot(
    bid=Decimal(50_000), ask=Decimal(50_001), free_base=ZERO, free_quote=ZERO,
    price_tick=Decimal("0.1"), quantity_min=Decimal("0.00001"), quantity_max=None,
    quantity_step=Decimal("0.00001"), min_notional=Decimal(5), max_notional=None,
    quote_expires_ms=NOW + 1,
)
ORDER = LiveOrder(
    client_id="17", candle_close=NOW - 900_000, created_ms=NOW - 660_000, side="SELL",
    price=Decimal(50_000), quantity=Decimal("0.00019"), order_id="21", status="pending",
    executed_qty=ZERO, executed_quote=ZERO, commission_base=ZERO, commission_quote=ZERO,
)


def _report(state=STATE, orders=(), *, free="0.0002", locked="0", market=MARKET, provisional=False):
    return reconciliation_report(
        state, orders, now_ms=NOW, market=market, comparison_provisional=provisional,
        account_observed_ms=NOW - 100 if free is not None else None,
        free_btc=Decimal(free) if free is not None else None, locked_btc=Decimal(locked),
    )


def _findings(report):
    return {item["code"] for item in report["findings"]}


class ReconciliationTests(unittest.TestCase):
    def test_sizes_managed_position_without_claiming_non_bot_btc(self):
        report = _report(free="0.0004", locked="0.0001")
        self.assertEqual(report["status"], "healthy")
        self.assertEqual(report["position"]["status"], "managed")
        self.assertEqual(report["position"]["sellable_btc"], "0.00019")
        self.assertEqual(report["account"]["total_btc"], "0.0005")
        self.assertIn("spot_excess", _findings(report))

    def test_pending_sell_or_changed_ledger_explains_unconfirmed_deficit(self):
        settled = _report(free="0.0001")
        self.assertIn("total_below_ledger", _findings(settled))
        locked = _report(free="0.0001", locked="0.0001")
        self.assertIn("free_below_ledger", _findings(locked))
        self.assertEqual(locked["position"]["sellable_btc"], "0")
        selling = _report(orders=(ORDER,), free="0.0001")
        self.assertEqual(selling["status"], "attention")
        self.assertEqual(selling["orders"][0]["age_seconds"], 660)
        self.assertEqual(selling["orders"][0]["fee_status"], "unknown")
        self.assertIn("pending_sell_balance", _findings(selling))
        self.assertNotIn("total_below_ledger", _findings(selling))
        changed = _report(free="0.0001", provisional=True)
        self.assertIn("ledger_changed", _findings(changed))
        self.assertNotIn("total_below_ledger", _findings(changed))

    def test_distinguishes_fee_deferred_fill_and_local_closure(self):
        buy = replace(ORDER, side="BUY", status="filled", executed_qty=Decimal("0.00019"), fee_accounting_pending=True)
        local = replace(ORDER, client_id="19", status="expired", order_id=None, closed_without_record_ms=NOW - 10_000)
        report = _report(orders=(buy, local))
        self.assertEqual(report["position"]["status"], "unknown")
        self.assertIn("fees_pending", _findings(report))
        self.assertEqual(report["orders"][0]["fee_status"], "pending")
        self.assertIsNone(report["orders"][0]["fee_usdt"])
        self.assertIn("ditutup oleh bot", report["orders"][1]["reason"])

    def test_estimates_dust_only_at_a_usable_bid(self):
        dust = replace(STATE, quantity=Decimal("0.0001"))
        valid = _report(dust)
        self.assertEqual(valid["position"]["status"], "dust")
        self.assertIn("dust", _findings(valid))
        for invalid_quote in (replace(MARKET, quote_expires_ms=NOW), replace(MARKET, bid=Decimal("49999.99"))):
            with self.subTest(market=invalid_quote):
                report = _report(dust, market=invalid_quote)
                self.assertEqual(report["position"]["status"], "unknown")
                self.assertIsNone(report["position"]["sellable_btc"])
                self.assertNotIn("dust", _findings(report))

    def test_unavailable_balance_keeps_ledger_and_unknown_sellable_amount(self):
        report = _report(free=None)
        self.assertEqual(report["status"], "unavailable")
        self.assertEqual(report["ledger"]["position_btc"], "0.0002")
        self.assertIsNone(report["account"]["total_btc"])
        self.assertIsNone(report["position"]["sellable_btc"])
