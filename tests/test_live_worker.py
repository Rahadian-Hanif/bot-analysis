import os
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx

from bot.config import Settings
from bot.live_exchange import Credentials, MarketSnapshot, OrderReport, VenueError
from bot.live_store import LiveDecision, LiveStore
from bot.live_worker import LiveWorker, now_ms, propose_order


ZERO = Decimal(0)


class LiveWorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = LiveStore(str(Path(temp.name) / "live.db"))
        self.store.initialize()
        with patch.dict(os.environ, {}, clear=True):
            self.settings = Settings.from_env()
        self.close = now_ms() - 1_000
        self.store.set_settings(True, Decimal("8"), self.close - 1_000)
        self.source = {
            "symbol": "BTC/USDT", "interval": "15m",
            "latest_decision": {"candle_close": self.close, "signal": "BUY"},
        }
        self.market = MarketSnapshot(
            bid=Decimal("49999"), ask=Decimal("50000"), free_base=ZERO, free_quote=Decimal("80"),
            price_tick=Decimal("0.01"), quantity_min=Decimal("0.00001"), quantity_max=None,
            quantity_step=Decimal("0.00001"), min_notional=Decimal("5"), max_notional=None,
        )

    def test_sizing_reserves_fees_and_honors_the_real_order_minimum(self):
        state = self.store.snapshot()
        candidate, _ = propose_order(state, "BUY", self.market, self.settings)
        self.assertEqual(candidate.quantity, Decimal("0.00015"))
        self.assertLessEqual(candidate.quantity * candidate.price * Decimal("1.01"), state.order_limit)
        self.store.set_settings(True, Decimal("4"), now_ms())
        candidate, _ = propose_order(self.store.snapshot(), "BUY", self.market, self.settings)
        self.assertIsNone(candidate)

    def test_projected_entry_at_a_wide_spread_honors_stop_loss(self):
        wider_spread = replace(self.market, bid=Decimal("48000"))
        candidate, message = propose_order(self.store.snapshot(), "BUY", wider_spread, self.settings)
        self.assertIsNone(candidate)
        self.assertIn("stop loss", message)

    def test_projected_entry_uses_configured_daily_loss(self):
        self.store.set_settings(True, Decimal("8"), now_ms(), max_daily_loss=Decimal("0.1"))
        state = self.store.start_day("2026-12-12", ZERO)
        candidate, message = propose_order(state, "BUY", self.market, self.settings)
        self.assertIsNone(candidate)
        self.assertIn("batas rugi harian", message)

    def test_buy_limit_blocks_new_buys(self):
        self.store.set_settings(True, Decimal("8"), now_ms(), max_daily_buy_orders=1)
        candidate, message = propose_order(self.store.snapshot(), "BUY", self.market, self.settings, daily_buy_orders=1)
        self.assertIsNone(candidate)
        self.assertIn("jumlah pembelian harian", message)

    def test_sell_uses_net_btc_and_leaves_unsellable_remainder_in_position(self):
        state = replace(self.store.snapshot(), quantity=Decimal("0.00015935"), entry_cost=Decimal("7.5988864"))
        market = replace(self.market, bid=Decimal("47489.50"), ask=Decimal("47489.51"), free_base=Decimal("0.00015937"))
        sale, _ = propose_order(state, "SELL", market, self.settings)
        self.assertEqual(sale.quantity, Decimal("0.00015"))

        short_balance = replace(market, free_base=Decimal("0.00015934"))
        blocked, reason = propose_order(state, "SELL", short_balance, self.settings)
        self.assertIsNone(blocked)
        self.assertIn("Saldo BTC tersedia lebih kecil", reason)

        dust = state.quantity - sale.quantity
        remainder = replace(state, quantity=dust, entry_cost=state.entry_cost * dust / state.quantity)
        next_sale, reason = propose_order(remainder, "SELL", market, self.settings)
        self.assertIsNone(next_sale)
        self.assertIn("ukuran minimum", reason)

    async def test_restart_reconciles_unknown_order_without_resubmission(self):
        skipped = LiveDecision(self.close, "BUY", "SKIP", "Data pasar belum tersedia.")
        self.store.record_decision(skipped)
        fill = OrderReport(
            order_id="21", status="expired", executed_qty=Decimal("0.00011"),
            executed_quote=Decimal("5.50"), commission_base=Decimal("0.00000011"),
            commission_quote=ZERO, fees_complete=True,
        )
        with (
            patch("bot.live_worker.Credentials.from_env", return_value=Credentials("fake", "fake")),
            patch("bot.live_worker.read_status", return_value=self.source),
            patch("bot.live_worker.read_market", return_value=self.market),
            patch("bot.live_worker.submit_order", side_effect=VenueError("Timeout", http_status=504)) as send,
            patch("bot.live_worker.find_order", side_effect=[None, fill]) as find,
        ):
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: self.fail("Unexpected HTTP"))) as client:
                with self.assertRaises(VenueError):
                    await LiveWorker(self.store, self.settings).tick(client)
                order = self.store.pending_order()
                self.assertIsNotNone(order)
                self.assertEqual(order.submission_http_status, 504)
                self.store.record_decision(skipped)
                decision = self.store.recent_decisions()[0]
                self.assertEqual(decision.action, "BUY")
                self.assertIn("lolos", decision.reason)
                await LiveWorker(self.store, self.settings).tick(client)
                self.assertEqual(self.store.pending_order().client_id, order.client_id)
                self.store.set_settings(False, Decimal("8"), now_ms())
                await LiveWorker(self.store, self.settings).tick(client)
                await LiveWorker(self.store, self.settings).tick(client)

        self.assertEqual(send.await_count, 1)
        self.assertEqual(find.await_count, 2)
        self.assertIsNone(self.store.pending_order())
        self.assertEqual(self.store.snapshot().quantity, Decimal("0.00010989"))
        self.assertEqual(self.store.snapshot().entry_cost, Decimal("5.50"))

    async def test_old_unknown_requires_two_clear_checks_after_uncertain_evidence(self):
        checked_at = now_ms()
        created_ms = checked_at - 11 * 60 * 1000
        self.store.set_settings(False, Decimal("8"), created_ms - 3000)
        state = self.store.set_settings(True, Decimal("8"), created_ms - 2000)
        order = self.store.claim_order(
            side="BUY", candle_close=created_ms - 1000, price=Decimal("50000"), quantity=Decimal("0.00015"),
            expected_revision=state.revision, created_ms=created_ms,
        )
        self.assertIsNotNone(order)

        with (
            patch("bot.live_worker.Credentials.from_env", return_value=Credentials("fake", "fake")),
            patch("bot.live_worker.now_ms", side_effect=lambda: checked_at),
            patch("bot.live_worker.find_order", return_value=None),
            patch("bot.live_worker.probe_unknown_submission", side_effect=[True, False, True, True]) as probe,
            patch("bot.live_worker.submit_order") as send,
        ):
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: self.fail("Unexpected HTTP"))) as client:
                await LiveWorker(self.store, self.settings).tick(client)
                self.assertEqual(self.store.pending_order().first_missing_ms, checked_at)
                checked_at += 31_000
                await LiveWorker(self.store, self.settings).tick(client)
                self.assertIsNone(self.store.pending_order().first_missing_ms)
                checked_at += 31_000
                await LiveWorker(self.store, self.settings).tick(client)
                self.assertEqual(self.store.pending_order().first_missing_ms, checked_at)
                checked_at += 31_000
                await LiveWorker(self.store, self.settings).tick(client)

        self.assertEqual(probe.await_count, 4)
        self.assertEqual(send.await_count, 0)
        self.assertIsNone(self.store.pending_order())
        self.assertEqual(self.store.recent_orders()[0].status, "closed_without_record")
        self.assertEqual(self.store.snapshot().quantity, ZERO)
