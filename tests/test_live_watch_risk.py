import os
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from bot.config import Settings
from bot.live_store import LiveStopState, LiveStore
from bot.live_watch_risk import effective_limits, risk_report
from bot.live_worker import JAKARTA


_NOW = int(datetime(2026, 12, 16, 23, 59, 50, tzinfo=JAKARTA).timestamp()) * 1000
_DAY = "2026-12-16"


class LiveWatchRiskTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"LIVE_SCALPING_PILOT": "collect"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.settings = Settings.from_env()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.live = LiveStore(Path(tmp.name) / "live.db")
        self.live.initialize()
        self.live.set_settings(True, Decimal(20), _NOW - 4000, max_daily_buy_orders=15)
        self.live.start_day(_DAY, Decimal(0))
        self.live.update_activity("waiting", "Watching", _NOW)

    def report(self, now=_NOW, bid=None, quote_ms=None):
        return risk_report(self.live, self.settings, now, bid=bid, quote_ms=quote_ms)

    def buy(self, pending=False):
        order = self.live.claim_order(
            side="BUY", price=Decimal(50000), quantity=Decimal("0.00015"),
            candle_close=_NOW - 2000, created_ms=_NOW - 1000, expected_revision=self.live.snapshot().revision,
        )
        if not pending:
            self.live.settle_order(
                order.client_id, status="expired", order_id="partial", executed_qty=Decimal("0.00001"),
                executed_quote=Decimal("0.5"), commission_base=Decimal(0), commission_quote=Decimal(0),
            )

    def test_pilot_caps_do_not_replace_lower_limits_or_edit_saved_values(self):
        state = self.live.snapshot()
        self.assertEqual(effective_limits(state, self.settings), {
            "pilot": True, "order_limit_usdt": "8", "max_daily_loss_usdt": "1", "max_daily_buy_orders": 2,
        })
        lower = replace(state, max_daily_buy_orders=0, order_limit=Decimal(6), max_daily_loss=Decimal("0.4"))
        self.assertEqual(effective_limits(lower, self.settings), {
            "pilot": True, "order_limit_usdt": "6", "max_daily_loss_usdt": "0.4", "max_daily_buy_orders": 0,
        })
        uncapped = replace(state, max_daily_buy_orders=None)
        self.assertEqual(effective_limits(uncapped, self.settings)["max_daily_buy_orders"], 2)
        with patch.dict(os.environ, {"LIVE_SCALPING_PILOT": "off"}):
            self.assertEqual(effective_limits(uncapped, self.settings), {
                "pilot": False, "order_limit_usdt": "20", "max_daily_loss_usdt": "30", "max_daily_buy_orders": None,
            })
        self.assertEqual(self.live.snapshot(), state)

    def test_freshest_mark_includes_dust_and_worker_reserve_on_a_read_only_snapshot(self):
        self.buy()
        self.live.record_stop_status(LiveStopState("active", "dust", "Small", _NOW - 200, Decimal(49000), None))
        with patch.object(self.live, "_connect", wraps=self.live._connect) as connection:
            row = self.report(bid=Decimal(48000), quote_ms=_NOW - 500)
            connection.assert_called_once_with(read_only=True)
        self.assertEqual((row["status"], row["daily_buy_orders"], row["remaining_buys"]), ("active", 1, 1))
        self.assertEqual(row["configured_max_daily_buy_orders"], 15)
        self.assertTrue(row["dust"])
        self.assertEqual(Decimal(row["exposure_usdt"]), Decimal("0.49"))
        self.assertEqual(Decimal(row["daily_pnl_usdt"]), Decimal("-0.0149"))
        self.assertEqual(Decimal(row["loss_headroom_usdt"]), Decimal("0.9851"))
        self.assertEqual(self.report(bid=Decimal(49900), quote_ms=_NOW)["bid"], "49900")

    def test_pending_stale_and_missing_quotes_do_not_imply_available_budget(self):
        self.buy(pending=True)
        self.live.record_stop_status(LiveStopState("active", "pending", "Pending", _NOW, Decimal(49900), None))
        pending = self.report()
        self.assertEqual(pending["status"], "pending")
        for key in ("bid", "daily_pnl_usdt", "loss_headroom_usdt", "remaining_buys", "exposure_usdt"):
            self.assertIsNone(pending[key])

    def test_no_valuation_on_stale_or_future_bid(self):
        self.buy()
        for stamp in (_NOW - 60_000, _NOW + 1, None):
            row = self.report(bid=Decimal(50000), quote_ms=stamp)
            for key in ("bid", "daily_pnl_usdt", "loss_headroom_usdt", "exposure_usdt"):
                self.assertIsNone(row[key])
        stale = self.report(now=_NOW + 120_000)
        self.assertEqual(stale["status"], "stale")
        self.assertIsNone(stale["remaining_buys"])

    def test_midnight_wib_forgets_yesterdays_halt_without_writing_a_new_reference(self):
        self.buy()
        self.live.halt_for_day(_DAY)
        halted = self.report(bid=Decimal(50000), quote_ms=_NOW)
        self.assertEqual((halted["status"], halted["remaining_buys"], halted["loss_headroom_usdt"]),
                         ("halted", 0, "0"))
        row = self.report(_NOW + 10_000, Decimal(50000), _NOW + 10_000)
        self.assertFalse(row["reference_ready"])
        self.assertEqual((row["status"], row["daily_buy_orders"], row["remaining_buys"]), ("active", 0, 2))
        self.assertIsNone(row["daily_pnl_usdt"])
        self.assertIsNone(row["loss_headroom_usdt"])
        self.assertEqual(self.live.snapshot().day, _DAY)
