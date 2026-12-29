"""Synthetic Turbo position. No live directory, network, or real exchange credentials."""

import os
import unittest
from dataclasses import replace
from decimal import Decimal as D
from unittest.mock import AsyncMock, MagicMock, patch

import test_turbo_pair_ledger as paired
from bot import live_exchange, live_turbo, live_worker, native_stops, turbo_exit
from bot.config import Settings
from bot.live_multi import MultiWorker
from tests.test_live_multi import _BOOK
from tests.test_multi_ledger import _FIRST, _NOW, _receipt


class ExitTests(unittest.IsolatedAsyncioTestCase):
    buy = paired.TurboPairLedgerTests.buy

    def enable(self, p):
        self.addCleanup(p.stop)
        return p.start()

    def setUp(self):
        paired.TurboPairLedgerTests.setUp(self)
        self.enable(patch.dict(os.environ, LIVE_TURBO_ADAPTIVE_EXIT="on"))
        self.now = _NOW + 3
        for module in ("live_multi", "live_worker", "native_stops"):
            self.enable(patch(f"bot.{module}.now_ms", side_effect=lambda: self.now))
        self.worker = MultiWorker(self.store, Settings.from_env())
        self.control = self.store.snapshot(multi=True)
        self.read = self.enable(patch.object(live_exchange, "read_market",
                                             side_effect=live_exchange.VenueError("simulated SELL")))
        self.submit = self.enable(patch.object(live_exchange, "submit_order",
                                               side_effect=AssertionError("no exchange calls")))
        order = self.buy(self.prediction)
        self.assertEqual(self.ledger.authorize(order.client_id, _NOW+1), "allowed")
        self.ledger.settle(order.client_id, _receipt(1, "5.9", "5.9"), _NOW+2)
        self.opened = self.ledger.snapshot().opened_ms
        stop = self.ledger.reserve(self.now, _FIRST, 1, "SELL", D("5.84"), D(".975"), native_stops.REASON,
                                   self.revision, stop_price=D(".980"))
        self.assertEqual(self.ledger.authorize(stop.client_id, self.now), "allowed")
        self.ledger.remember(stop.client_id, "123")
        self.stop = self.ledger.snapshot().pending

    async def quote(self, second, price, *, fail=False, stale=False, qty=100, mode="open"):
        self.now = self.opened + second * 1000
        book = replace(_BOOK, bid=D(price), ask=D(price) + D(".001"), price_tick=D(".0001"), bid_quantity=D(qty),
                       quote_expires_ms=self.now + (0 if stale else 8000))
        if mode == "open":
            self.worker.stops._note(self.stop, mode, D(0))
        state = self.ledger.mark(self.now, {_FIRST: book.bid}, D(1))
        if mode != "open":
            self.worker.stops._note(self.stop, mode, D(0))
        result = self.worker._exit(None, None, state, self.control, {_FIRST: book})
        if fail:
            with self.assertRaisesRegex(live_exchange.VenueError, "simulated SELL"):
                await result
            self.assertTrue(self.ledger.snapshot().exit_reason)
        else:
            await result
            self.read.assert_not_called()
        self.submit.assert_not_called()
        return turbo_exit.report(self.store, self.now)

    async def start(self):
        await self.quote(176, "1.001")
        result = await self.quote(180, "1.002")
        self.assertTrue(result["active"])
        self.assertEqual(result["deadline_ms"], self.opened + 300000)
        self.assertEqual(result["started_today"], 1)

    async def after_stop_cancel(self, bid, volume="50"):
        self.now = self.opened + 10_000
        high = replace(_BOOK, bid=D("1.006"), ask=D("1.007"), quote_expires_ms=self.now + 8000)
        after = replace(high, bid=D(bid), ask=D(bid) + D(".001"), bid_quantity=D(volume))
        self.worker._prices = AsyncMock(return_value={_FIRST: high})
        self.read.side_effect = [high, after, after]
        self.enable(patch.object(live_exchange.Credentials, "from_env", return_value=object()))
        self.enable(patch.object(native_stops.api, "supported", return_value=True))
        self.enable(patch.object(native_stops.api, "find_stop", side_effect=[
            live_exchange.OrderReport("123", status, D(0), D(0), fees_complete=True, details_confirmed=True)
            for status in ("new", "canceled")]))
        cancel = self.enable(patch.object(native_stops.api, "cancel_stop"))

        async def sell(*args, **order):
            order["before_post"]()
            qty = order["quantity"]
            return live_exchange.OrderReport("124", "filled", qty, qty * order["price"],
                                             fees_complete=True, details_confirmed=True)

        self.submit.side_effect = sell
        await self.worker.tick(None)
        cancel.assert_awaited_once()

    async def test_stop_loss_overrides_lost_profit_after_cancel(self):
        await self.after_stop_cancel(".95")
        self.submit.assert_awaited_once()
        self.assertEqual(self.submit.await_args.kwargs["price"], D(".95"))
        self.assertEqual(self.ledger.report(self.now)["orders"][0]["reason"], "Stop-loss posisi.")
        self.assertIsNone(self.ledger.snapshot().market)

    async def test_thin_bid_after_cancel_keeps_stop_loss_latched(self):
        await self.after_stop_cancel(".95", ".01")
        self.submit.assert_not_called()
        self.assertEqual(self.ledger.snapshot().exit_reason, "Stop-loss posisi.")

    async def test_fast_target_still_executable_after_cancel(self):
        await self.after_stop_cancel("1.006")
        self.submit.assert_awaited_once()
        self.assertIsNone(self.ledger.snapshot().market)

    async def test_exit_on_first_positive_net_and_only_one_window(self):
        await self.start()
        self.assertEqual((await self.quote(184, "1.003"))["started_today"], 1)
        result = await self.quote(188, "1.007", fail=True)
        self.assertFalse(result["active"])
        self.assertEqual(self.ledger.snapshot().exit_reason, turbo_exit.PROFIT)

    async def test_no_recovery_without_a_prior_fresh_bid(self):
        result = await self.quote(180, "1.002", fail=True)
        self.assertFalse(result["active"])
        self.assertEqual(self.ledger.snapshot().exit_reason, live_turbo.REVIEW_EXIT)

    async def test_downturn_ends_wait(self):
        await self.start()
        await self.quote(184, "1.001", fail=True)
        self.assertEqual(self.ledger.snapshot().exit_reason, turbo_exit.FAILED)

    async def test_order_book_volume_required(self):
        await self.start()
        await self.quote(184, "1.003", qty=1, fail=True)

    async def test_stop_must_remain_parked(self):
        await self.start()
        await self.quote(184, "1.003", mode="unknown", fail=True)

    async def test_restart_never_reopens_a_delay(self):
        await self.start()
        self.worker = MultiWorker(self.store, Settings.from_env())
        await self.quote(184, "1.003", fail=True)

    async def test_fixed_restart_keeps_turbo_deadline(self):
        await self.start()
        with patch.dict(os.environ, LIVE_MULTI_HOLD="fixed", LIVE_MULTI_COMBINED="off",
                        LIVE_TURBO="off", LIVE_TURBO_PAIRED="off", LIVE_TURBO_ADAPTIVE_EXIT="off"):
            self.worker = MultiWorker(self.store, Settings.from_env())
            status = self.worker.ledger.report(self.now)
            self.assertEqual(status["hold_deadline_ms"], self.opened + 300000)
            self.assertEqual(status["max_hold_minutes"], 5)
            await self.quote(301, "1.002", fail=True)
            self.assertIn("Turbo 5 menit", self.ledger.snapshot().exit_reason)
            self.read.assert_awaited_once()

    async def failed_mark(self, *, fail_activity=False):
        bad_time = self.opened + 184000
        with self.store._write() as db:
            db.execute(f"""CREATE TRIGGER failed_mark BEFORE UPDATE OF marked_ms ON multi_state
                           WHEN NEW.marked_ms={bad_time} BEGIN SELECT RAISE(ABORT, 'mark failed'); END""")
            if fail_activity:
                db.execute(f"""CREATE TRIGGER failed_activity BEFORE UPDATE OF heartbeat_ms ON live_state
                               WHEN NEW.heartbeat_ms={bad_time} BEGIN SELECT RAISE(ABORT, 'write failed'); END""")
        self.now = self.opened + 176000
        bids = iter(("1.001", "1.002", "1.007", "1.003"))
        stop = live_exchange.OrderReport("123", "new", D(0), D(0), details_confirmed=True)

        async def prices(worker, client, state):
            bid = D(next(bids))
            return {_FIRST: replace(_BOOK, bid=bid, ask=bid + D(".001"), price_tick=D(".0001"),
                                    quote_expires_ms=self.now + 8000)}

        async def next_tick(delay):
            if self.now > bad_time:
                raise StopAsyncIteration
            if self.now == bad_time:
                self.assertEqual(self.ledger.snapshot().marked_ms, self.opened + 180000)
                self.assertTrue(turbo_exit.report(self.store, self.now)["active"])
            self.read.assert_not_awaited()
            self.now += 4000

        with (patch.dict(os.environ, LIVE_SCALPING_PILOT="collect"),
              patch.object(live_worker.httpx, "AsyncClient", return_value=MagicMock()),
              patch.object(live_exchange.Credentials, "from_env", return_value=object()),
              patch.object(native_stops.api, "find_stop", return_value=stop),
              patch.object(native_stops.api, "cancel_stop", side_effect=AssertionError("stop still active")),
              patch.object(MultiWorker, "_prices", prices),
              patch.object(live_worker.asyncio, "sleep", next_tick),
              self.assertRaises(StopAsyncIteration)):
            await live_worker._execute_worker(self.store)
        self.assertEqual(self.ledger.snapshot().exit_reason, turbo_exit.FAILED)
        self.read.assert_awaited_once()
        self.submit.assert_not_called()

    async def test_failed_mark_ends_recovery_on_next_tick(self):
        await self.failed_mark()

    async def test_failed_mark_and_activity_write_still_retry_sell(self):
        await self.failed_mark(fail_activity=True)

    async def test_stale_quote_fails(self):
        await self.start()
        await self.quote(184, "1.003", stale=True, fail=True)

    async def test_signal_and_protections_take_priority(self):
        await self.start()
        await self.quote(184, ".94", fail=True)
        self.assertIn("Stop-loss", self.ledger.snapshot().exit_reason)

    async def test_deadline_does_not_move(self):
        await self.start()
        await self.quote(300, "1.004", fail=True)
        self.assertIn("5 menit", self.ledger.snapshot().exit_reason)

    async def test_disabled_keeps_original_rule(self):
        with patch.dict(os.environ, LIVE_TURBO_ADAPTIVE_EXIT="off"):
            await self.quote(176, "1.001")
            await self.quote(180, "1.002", fail=True)
            self.assertEqual(self.ledger.snapshot().exit_reason, live_turbo.REVIEW_EXIT)

    async def test_strict_loss_boundary_even_if_bid_improving(self):
        await self.quote(176, ".998")
        recovery = self.worker.turbo_recovery
        book = replace(_BOOK, bid=D(".999"), quote_expires_ms=self.now + 15000)
        args = self.ledger.snapshot(), self.revision, self.now+4000, book
        self.assertTrue(recovery.can_wait(*args, D("-.025"), D(5)))
        self.assertFalse(recovery.can_wait(*args, D("-.02501"), D(5)))
        await self.quote(180, ".999", fail=True)
        self.assertEqual(self.ledger.snapshot().exit_reason, live_turbo.REVIEW_EXIT)

    async def test_positive_at_three_minutes_cannot_start_late_recovery(self):
        await self.quote(176, "1.001")
        # Positive net below the existing 0.002 USDT Fast Profit target.
        await self.quote(180, "1.0052")
        await self.quote(184, "1.002", fail=True)

    async def test_no_hold_after_signal_sell(self):
        await self.start()
        self.worker.history_key = (_FIRST, self.opened + 10000)
        with (patch("bot.live_multi._expected_close", return_value=self.opened + 10000),
              patch("bot.live_multi.exit_reason", side_effect=[None, "Sinyal SELL SMA 9/21."])):
            await self.quote(184, "1.003", fail=True)
        self.assertEqual(self.ledger.snapshot().exit_reason, "Sinyal SELL SMA 9/21.")

    async def test_daily_halt_overrides_recovery(self):
        await self.start()
        with self.store._write() as db:
            db.execute("UPDATE multi_state SET halted=1 WHERE id=1")
        await self.quote(184, "1.003", fail=True)
        self.assertIn("rugi harian", self.ledger.snapshot().exit_reason)

    async def test_unverified_prediction(self):
        await self.quote(176, "1.001")
        with self.store._write() as db:
            db.execute("UPDATE multi_entry_predictions SET estimated_net_usdt=0")
        await self.quote(180, "1.002", fail=True)
        self.assertEqual(self.ledger.snapshot().exit_reason, live_turbo.REVIEW_EXIT)

    async def test_no_delay_after_missing_bid(self):
        await self.start()
        await self.worker._exit(None, None, self.ledger.snapshot(), self.control, {})
        self.assertEqual(self.ledger.snapshot().exit_reason, turbo_exit.FAILED)
