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
from bot.live_execution import execution_report
from bot.live_store import LiveDecision, LiveStore
from bot.live_worker import BUY_PAUSED, BUY_WAIT_NEW_CANDLE, ENTRY_COST_LIMIT, LiveWorker, now_ms, propose_order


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
            quote_expires_ms=now_ms() + 10_000,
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

    async def test_wide_execution_cost_skips_an_otherwise_valid_buy(self):
        market = replace(self.market, bid=Decimal("49750"))
        candidate, _ = propose_order(self.store.snapshot(), "BUY", market, self.settings)
        self.assertIsNotNone(candidate)
        with (
            patch("bot.live_worker.Credentials.from_env", return_value=Credentials("fake", "fake")),
            patch("bot.live_worker.read_status", return_value=self.source),
            patch("bot.live_worker.read_market", return_value=market),
            patch("bot.live_worker.submit_order") as send,
        ):
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: self.fail("Unexpected HTTP"))) as client:
                await LiveWorker(self.store, self.settings).tick(client)

        send.assert_not_awaited()
        self.assertEqual(self.store.recent_orders(), [])
        decision = self.store.recent_decisions()[0]
        self.assertEqual((decision.signal, decision.action, decision.reason), ("BUY", "SKIP", ENTRY_COST_LIMIT))
        self.assertGreater(decision.entry_cost.required_rise_bps, Decimal("120"))
        self.assertEqual(decision.entry_cost.fee_bps, Decimal("40.44"))
        self.assertGreater(decision.entry_cost.break_even_bid, market.ask)

    async def test_cost_limit_does_not_block_default_sell_path(self):
        market = self._managed_position()
        decision = {"candle_close": self.close + 1, "signal": "SELL"}
        settings = replace(self.settings, live_max_entry_rise_bps=Decimal("1"))
        receipt = OrderReport("99", "filled", Decimal("0.00029"), Decimal("6.96"), fees_complete=True)
        with (
            patch("bot.live_worker.Credentials.from_env", return_value=Credentials("fake", "fake")),
            patch("bot.live_worker.read_status", return_value={**self.source, "latest_decision": decision}),
            patch("bot.live_worker.read_market", return_value=market),
            patch("bot.live_worker.submit_order", return_value=receipt) as send,
        ):
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: self.fail("Unexpected HTTP"))) as client:
                await LiveWorker(self.store, settings).tick(client)

        send.assert_awaited_once()
        self.assertEqual(send.await_args.kwargs["side"], "SELL")
        self.assertIsNone(self.store.recent_decisions()[0].entry_cost)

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

    async def test_pause_during_signing_blocks_post_and_leaves_an_audited_order(self):
        requests = []

        def exchange(request):
            requests.append(request.method)
            self.assertTrue(request.url.path.endswith("/time"))
            state = self.store.snapshot()
            self.store.set_settings(True, state.order_limit, now_ms(), buy_paused=True, actor="owner")
            return httpx.Response(200, json={"code": 0, "timestamp": now_ms()})

        with (
            patch("bot.live_worker.Credentials.from_env", return_value=Credentials("fake", "fake")),
            patch("bot.live_worker.read_status", return_value=self.source),
            patch("bot.live_worker.read_market", return_value=self.market),
        ):
            async with httpx.AsyncClient(transport=httpx.MockTransport(exchange)) as client:
                await LiveWorker(self.store, self.settings).tick(client)

        self.assertEqual(requests, ["GET"])
        self.assertIsNone(self.store.pending_order())
        recorded = execution_report(self.store)["orders"][0]
        self.assertEqual(recorded["status"], "rejected")
        self.assertIsNone(recorded["signal_to_send_ms"])
        self.assertIn("sebelum order dikirim", recorded["message"])
        self.assertEqual(self.store.settings_history()[0].actor, "owner")

    async def test_buy_pause_allows_stop_and_records_fill_latency(self):
        market = self._managed_position()
        self.store.set_settings(True, Decimal("8"), now_ms(), buy_paused=True, actor="owner")
        settings = replace(self.settings, intrabar_stop_mode="active")

        async def submit(_client, _credentials, *, before_post, **order):
            self.assertEqual(order["side"], "SELL")
            before_post()
            return OrderReport("99", "filled", Decimal("0.00029"), Decimal("6.96"),
                               commission_quote=Decimal("0.02"), fees_complete=True, last_fill_ms=now_ms() + 50)

        with (
            patch("bot.live_worker.Credentials.from_env", return_value=Credentials("fake", "fake")),
            patch("bot.live_worker.read_market", return_value=market),
            patch("bot.live_worker.submit_order", side_effect=submit),
        ):
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: self.fail("Unexpected HTTP"))) as client:
                await LiveWorker(self.store, settings).tick(client)

        self.assertTrue(self.store.snapshot().buy_paused)
        self.assertIsNone(self.store.pending_order())
        recorded = execution_report(self.store)["orders"][0]
        self.assertEqual((recorded["side"], recorded["status"]), ("SELL", "filled"))
        self.assertGreaterEqual(recorded["send_to_fill_ms"], 50)
        self.assertEqual(Decimal(recorded["actual_fee_usdt"]), Decimal("0.02"))

    async def test_resume_ignores_buy_signal_generated_before_resume(self):
        self.store.set_settings(True, Decimal("8"), now_ms(), buy_paused=True, actor="owner")
        candidate, reason = propose_order(self.store.snapshot(), "BUY", self.market, self.settings)
        self.assertEqual((candidate, reason), (None, BUY_PAUSED))
        self.store.set_settings(True, Decimal("8"), now_ms(), buy_paused=False, actor="owner")
        with (
            patch("bot.live_worker.Credentials.from_env", return_value=Credentials("fake", "fake")),
            patch("bot.live_worker.read_status", return_value=self.source),
            patch("bot.live_worker.read_market", return_value=self.market),
            patch("bot.live_worker.submit_order") as send,
        ):
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: self.fail("Unexpected HTTP"))) as client:
                await LiveWorker(self.store, self.settings).tick(client)
        send.assert_not_awaited()
        self.assertEqual(self.store.recent_decisions()[0].reason, BUY_WAIT_NEW_CANDLE)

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

    def _managed_position(self):
        order = self.store.claim_order(
            side="BUY", candle_close=self.close, price=Decimal("25000"), quantity=Decimal("0.00030"),
            expected_revision=self.store.snapshot().revision, created_ms=now_ms(),
        )
        self.store.settle_order(
            order.client_id, order_id="15", status="filled", executed_qty=Decimal("0.00030"),
            executed_quote=Decimal("7.50"), commission_base=ZERO, commission_quote=ZERO,
        )
        return replace(self.market, bid=Decimal("24000"), ask=Decimal("24001"), free_base=Decimal("0.00030"))

    async def test_shadow_observes_trigger_without_a_candle_or_a_post(self):
        market = self._managed_position()
        with (
            patch("bot.live_worker.Credentials.from_env", return_value=Credentials("fake", "fake")),
            patch("bot.live_worker.read_status", return_value={**self.source, "latest_decision": None}),
            patch("bot.live_worker.read_market", return_value=market) as quote,
            patch("bot.live_worker.submit_order") as send,
        ):
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: self.fail("Unexpected HTTP"))) as client:
                worker = LiveWorker(self.store, self.settings)
                await worker.tick(client)
                await worker.tick(client)

        stop = self.store.stop_status()
        self.assertEqual((stop.mode, stop.status, stop.bid), ("shadow", "triggered", Decimal("24000")))
        self.assertGreater(stop.trigger_price, stop.bid)
        self.assertEqual(len(self.store.stop_events_after(0)), 1)
        self.assertEqual(quote.await_count, 2)
        send.assert_not_awaited()

    async def test_active_stop_blocks_expired_quote_and_short_wallet(self):
        market = self._managed_position()
        settings = replace(self.settings, intrabar_stop_mode="active")
        with (
            patch("bot.live_worker.Credentials.from_env", return_value=Credentials("fake", "fake")),
            patch("bot.live_worker.read_status", return_value=self.source),
            patch("bot.live_worker.read_market", side_effect=[
                replace(market, quote_expires_ms=now_ms() - 1), replace(market, free_base=ZERO),
            ]),
            patch("bot.live_worker.submit_order") as send,
        ):
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: self.fail("Unexpected HTTP"))) as client:
                worker = LiveWorker(self.store, settings)
                await worker.tick(client)
                self.assertEqual(self.store.stop_status().status, "blocked")
                self.assertIsNone(self.store.stop_status().bid)
                await worker.tick(client)
        self.assertEqual([event.status for event in self.store.stop_events_after(0)], ["blocked", "blocked"])
        self.assertIn("Saldo BTC", self.store.stop_status().message)
        send.assert_not_awaited()
        self.assertIsNone(self.store.pending_order())

    async def test_active_stop_reconciles_partial_after_restart_before_sizing_remaining_btc(self):
        at = now_ms()
        market = replace(self._managed_position(), quote_expires_ms=at + 100_000)
        settings = replace(self.settings, intrabar_stop_mode="active")
        expired = OrderReport(
            order_id="99", status="expired", executed_qty=Decimal("0.00008"), executed_quote=Decimal("1.92"),
            commission_quote=Decimal("0.01"), fees_complete=True,
        )
        with (
            patch("bot.live_worker.now_ms", side_effect=lambda: at),
            patch("bot.live_worker.Credentials.from_env", return_value=Credentials("fake", "fake")),
            patch("bot.live_worker.read_status", return_value={**self.source, "latest_decision": None}),
            patch("bot.live_worker.read_market", return_value=market) as quote,
            patch("bot.live_worker.submit_order", side_effect=VenueError("Timeout", http_status=504)) as send,
            patch("bot.live_worker.find_order", side_effect=[None, expired]) as find,
        ):
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: self.fail("Unexpected HTTP"))) as client:
                worker = LiveWorker(self.store, settings)
                with self.assertRaises(VenueError):
                    await worker.tick(client)
                first = self.store.pending_order()
                self.assertIsNotNone(first.stop_trigger_price)
                self.assertEqual(first.quantity, Decimal("0.00029"))
                self.assertEqual(send.await_args.kwargs["latest_submission_ms"], at + 60_000)

                worker = LiveWorker(self.store, settings)
                await worker.tick(client)
                await worker.tick(client)
                self.assertEqual(send.await_count, 1)
                self.assertEqual(quote.await_count, 1)
                self.assertEqual(find.await_count, 2)
                self.assertEqual(self.store.snapshot().quantity, Decimal("0.00022"))

                at += 30_000
                await worker.tick(client)
                self.assertEqual(self.store.stop_status().status, "cooldown")
                self.assertEqual(send.await_count, 1)
                at += 31_000
                with self.assertRaises(VenueError):
                    await worker.tick(client)
                next_order = self.store.pending_order()
                self.assertNotEqual(next_order.client_id, first.client_id)
                self.assertEqual(next_order.quantity, Decimal("0.00021"))
                self.assertEqual(send.await_args.kwargs["latest_submission_ms"], market.quote_expires_ms)

    async def test_signed_buy_protects_confirmed_exposure_while_fee_accounting_is_deferred(self):
        buy = self.store.claim_order(
            side="BUY", candle_close=self.close, price=Decimal("25000"), quantity=Decimal("0.00030"),
            expected_revision=self.store.snapshot().revision, created_ms=now_ms(),
        )
        receipt = OrderReport("42", "filled", Decimal("0.00030"), Decimal("7.50"), details_confirmed=True)
        mismatch = replace(receipt, executed_quote=Decimal("7.49"))
        final_buy = replace(receipt, commission_base=Decimal("0.0000012"), fees_complete=True)
        sell = OrderReport("43", "expired", Decimal("0.00008"), Decimal("1.92"),
                           commission_quote=Decimal("0.01"), fees_complete=True)
        market = replace(self.market, bid=Decimal("24000"), ask=Decimal("24001"), free_base=Decimal("0.00030"))
        settings = replace(self.settings, intrabar_stop_mode="active")
        with (
            patch("bot.live_worker.Credentials.from_env", return_value=Credentials("fake", "fake")),
            patch("bot.live_worker.read_status") as read_candle,
            patch("bot.live_worker.read_market", return_value=market),
            patch("bot.live_worker.find_order", side_effect=[receipt, mismatch, receipt, final_buy]) as find,
            patch("bot.live_worker.submit_order", return_value=sell) as send,
        ):
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: self.fail("Unexpected HTTP"))) as client:
                worker = LiveWorker(self.store, settings)
                worker.apply_report(buy, replace(receipt, details_confirmed=False))
                self.assertEqual(self.store.pending_order().client_id, buy.client_id)

                await worker.tick(client)
                self.assertTrue(self.store.deferred_buy().fee_accounting_pending)
                self.assertIsNone(self.store.pending_order())
                self.assertEqual(self.store.snapshot().quantity, ZERO)
                self.assertEqual(find.await_args.kwargs["expected_side"], "BUY")

                worker = LiveWorker(self.store, settings)
                await worker.tick(client)
                send.assert_not_awaited()
                self.assertEqual(self.store.stop_status().status, "blocked")

                await worker.tick(client)
                send.assert_awaited_once()
                self.assertEqual(send.await_args.kwargs["side"], "SELL")
                self.assertEqual(send.await_args.kwargs["quantity"], Decimal("0.00029"))
                self.assertEqual(self.store.snapshot().realized_pnl, ZERO)
                self.assertTrue(self.store.recent_orders(1)[0].fee_accounting_pending)

                await worker.tick(client)
        read_candle.assert_not_called()
        self.assertIsNone(self.store.deferred_buy())
        self.assertEqual(self.store.snapshot().quantity, Decimal("0.0002188"))
        self.assertLess(self.store.snapshot().realized_pnl, ZERO)
        self.assertFalse(any(order.fee_accounting_pending for order in self.store.recent_orders()))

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
                self.assertTrue(decision.entry_cost.within_limit)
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
