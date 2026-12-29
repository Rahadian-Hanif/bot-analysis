"""Real multi-ledger and worker, with all market I/O replaced by synthetic fills."""

import os
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import AsyncMock, patch

from bot import live_exchange as venue, native_stops
from bot.config import Settings
from bot.live_multi import MultiWorker
from bot.live_store import LiveStore
from tests.test_live_multi import _BOOK, _NAME, _NOW, _PAIR, _report


class NativeStopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = LiveStore(Path(tmp.name) / "spot.db")
        self.store.initialize()
        self.store.set_settings(True, D(8), _NOW - 300_000)
        self.now = _NOW
        self.enable(patch.dict(os.environ, RESEARCH_DIR=tmp.name, LIVE_SCALPING_PILOT="collect",
                               LIVE_MULTI_PILOT="on", LIVE_MULTI_HOLD="fixed", LIVE_MULTI_COMBINED="off",
                               LIVE_MULTI_OPPORTUNITIES="off", LIVE_MULTI_NATIVE_STOP="on"))
        for name in ("live_multi", "live_worker", "native_stops"):
            self.enable(patch("bot." + name + ".now_ms", side_effect=lambda: self.now))
        self.enable(patch.object(venue.Credentials, "from_env", return_value=object()))
        self.enable(patch("bot.live_multi.read_full_report", return_value=_report()))
        self.enable(patch("bot.live_multi.directory", return_value={_NAME: _PAIR}))
        self.enable(patch("bot.live_multi.candles", return_value=[]))
        self.enable(patch("bot.live_multi.confirm", return_value=D("7.90")))
        self.market = self.enable(patch.object(venue, "read_market", return_value=_BOOK))
        self.orders = self.enable(patch.object(venue, "submit_order", side_effect=self.fill))
        self.normal_lookup = self.enable(patch.object(venue, "find_order"))
        self.supported = self.enable(patch.object(native_stops.api, "supported", return_value=True))
        self.submit = self.enable(patch.object(native_stops.api, "submit_stop", side_effect=self.park))
        self.find = self.enable(patch.object(native_stops.api, "find_stop", return_value=self.receipt("new")))
        self.cancel = self.enable(patch.object(native_stops.api, "cancel_stop", return_value=None))
        self.worker = self.make_worker()
        self.worker.start = _NOW - 300_000
        self.ledger = self.worker.ledger

    def enable(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def make_worker(self):
        worker = MultiWorker(self.store, Settings.from_env())
        worker._prices = AsyncMock(side_effect=lambda client, state: {_NAME: self.market.return_value}
                                   if state.holdings else {})
        return worker

    async def fill(self, client, auth, **kwargs):
        kwargs["before_post"]()
        qty = kwargs["quantity"]
        oid = "123" if kwargs["side"] == "BUY" else "125"
        return venue.OrderReport(oid, "filled", qty, qty * kwargs["price"], commission_quote=D(".031"),
                                 fees_complete=True, details_confirmed=True)

    async def park(self, client, auth, **kwargs):
        kwargs["authorize"]()
        return "124"

    def receipt(self, status, qty=D(0)):
        return venue.OrderReport("124", status, qty, qty * D(".98"), fees_complete=status != "new",
                                 details_confirmed=True)

    def drop(self):
        self.now += 2000
        self.market.return_value = replace(_BOOK, bid=D(".94"), ask=D(".941"), quote_expires_ms=self.now + 9000)

    async def test_stop_armed_at_buy_parks_without_latching_exit_then_settles_fill(self):
        await self.worker.tick(None)
        state = self.ledger.snapshot()
        self.assertEqual((state.market, state.pending.side, state.pending.order_id), (_NAME, "SELL", "124"))
        self.assertIsNone(state.exit_reason)
        args = self.submit.await_args.kwargs
        self.assertEqual((args["pair"], args["kind"]), (_NAME, 1))
        # 7.90 at 1 + .031 commission, reserve 1% for SELL. Trigger rounds up,
        # limit rounds down and the quantity respects the .01 step.
        self.assertEqual((args["stop_price"], args["price"], args["quantity"]), (D(".984"), D(".979"), D("7.82")))
        self.assertIsNone(native_stops.prices(state.holdings[_NAME], replace(_BOOK, free_base=D("7")), D(".03")))
        self.assertIsNone(native_stops.prices(state.holdings[_NAME], replace(_BOOK, bid=D(".984")), D(".03")))
        await self.worker.tick(None)
        self.assertIsNone(self.ledger.snapshot().exit_reason)
        self.assertEqual(self.ledger.snapshot().pending.client_id, state.pending.client_id)
        with self.assertRaises(ValueError):
            self.ledger.reserve(self.now, _NAME, 1, "SELL", D(7), D(".98"), "duplicate",
                                self.store.snapshot(multi=True).revision)
        self.find.return_value = self.receipt("filled", state.pending.quantity)
        await self.worker.tick(None)
        closed = self.ledger.snapshot()
        self.assertIsNone(closed.pending)
        self.assertIsNone(closed.market)
        self.assertLess(closed.realized, 0)
        self.assertEqual(self.orders.await_count, 1)
        self.submit.assert_awaited_once()
        self.cancel.assert_not_awaited()

    async def test_delayed_cancel_ack_does_not_unlock_backup_sell(self):
        await self.worker.tick(None)
        self.drop()
        await self.worker.tick(None)
        self.assertEqual(self.cancel.await_args.kwargs["order_id"], "124")
        self.assertEqual(self.ledger.snapshot().pending.order_id, "124")
        self.assertEqual(self.orders.await_count, 1)
        worker = self.make_worker()
        await worker.tick(None)
        self.assertEqual(self.orders.await_count, 1)
        self.cancel.assert_awaited_once()
        self.find.return_value = self.receipt("canceled")
        await worker.tick(None)
        if self.ledger.snapshot().market:
            await worker.tick(None)
        self.assertIsNone(self.ledger.snapshot().market)
        self.assertEqual([c.kwargs["side"] for c in self.orders.await_args_list], ["BUY", "SELL"])
        self.submit.assert_awaited_once()

    async def test_fill_racing_cancel_prevents_second_sell(self):
        await self.worker.tick(None)
        self.drop()
        qty = self.ledger.snapshot().pending.quantity
        self.find.side_effect = [self.receipt("new"), self.receipt("filled", qty)]
        self.cancel.side_effect = venue.VenueError("cancel status unknown")
        await self.worker.tick(None)
        self.assertIsNone(self.ledger.snapshot().market)
        self.assertEqual(self.orders.await_count, 1)
        self.assertEqual(self.find.await_count, 2)

    async def test_ambiguous_submission_survives_restart_and_cannot_be_resubmitted(self):
        async def timeout(client, auth, **kwargs):
            kwargs["authorize"]()
            raise venue.VenueError("timed out after POST")

        self.submit.side_effect = timeout
        with self.assertRaises(venue.VenueError):
            await self.worker.tick(None)
        stop = self.ledger.snapshot().pending
        self.assertIsNotNone(stop.submitted_ms)
        self.assertIsNone(stop.order_id)
        self.find.return_value = None
        worker = self.make_worker()
        with self.assertRaises(venue.VenueError):
            await worker.tick(None)
        self.assertEqual(self.find.await_args.kwargs["client_id"], stop.client_id)
        self.assertIsNone(self.find.await_args.kwargs["order_id"])
        self.find.return_value = self.receipt("new")
        await worker.tick(None)
        self.assertEqual(self.ledger.snapshot().pending.order_id, "124")
        self.normal_lookup.assert_not_awaited()
        self.submit.assert_awaited_once()
        self.assertEqual(self.orders.await_count, 1)

    async def test_release_requires_fresh_unlocked_balance_and_depth(self):
        await self.worker.tick(None)
        self.drop()
        book = self.market.return_value
        self.market.side_effect = [replace(book, free_base=D(0)), book]
        self.find.side_effect = [self.receipt("new"), self.receipt("canceled")]
        await self.worker.tick(None)
        self.assertIsNone(self.ledger.snapshot().market)
        self.assertEqual([call.kwargs["side"] for call in self.orders.await_args_list], ["BUY", "SELL"])

    async def test_partial_bid_keeps_open_stop_intact(self):
        await self.worker.tick(None)
        self.drop()
        self.market.return_value = replace(self.market.return_value, bid_quantity=D(3), min_notional=D(2))
        await self.worker.tick(None)
        self.cancel.assert_not_awaited()
        self.assertEqual(self.orders.await_count, 1)
        self.assertEqual(self.ledger.snapshot().pending.order_id, "124")
        self.assertEqual(self.ledger.snapshot().exit_reason, "Stop-loss posisi.")

    async def test_stop_release_requires_full_depth_and_rechecks_limit_after_cancel(self):
        self.worker.settings = replace(self.worker.settings, slippage=D(".001"))
        await self.worker.tick(None)
        self.drop()
        book = replace(self.market.return_value, price_tick=D(".0001"), bid_quantity=D(3),
                       deeper_bids=((D(".9398"), D(5)),))
        self.market.side_effect = [replace(book, free_base=D(0)),
                                   replace(book, deeper_bids=((D(".9395"), D(5)),))]
        self.find.side_effect = [self.receipt("new"), self.receipt("canceled")]
        await self.worker.tick(None)
        self.cancel.assert_awaited_once()
        sell = self.orders.await_args.kwargs
        self.assertEqual((sell["side"], sell["price"], sell["quantity"]), ("SELL", D(".9395"), D("7.82")))
        self.assertIsNone(self.ledger.snapshot().market)

    async def test_depth_lost_during_cancel_retries_latched_exit_next_tick(self):
        self.worker.settings = replace(self.worker.settings, slippage=D(".001"))
        await self.worker.tick(None)
        self.drop()
        thin = replace(self.market.return_value, price_tick=D(".0001"), bid_quantity=D(3), min_notional=D(2))
        self.market.side_effect = [replace(thin, deeper_bids=((D(".9398"), D(5)),)), thin, thin]
        self.find.side_effect = [self.receipt("new"), self.receipt("canceled")]
        await self.worker.tick(None)
        self.cancel.assert_awaited_once()
        self.assertEqual(self.orders.await_count, 1)
        self.assertIsNone(self.ledger.snapshot().pending)
        self.assertEqual(self.ledger.snapshot().exit_reason, "Stop-loss posisi.")
        self.assertLessEqual(self.worker.poll_delay(), 4)
        await self.worker.tick(None)
        sell = self.orders.await_args.kwargs
        self.assertEqual((sell["side"], sell["price"], sell["quantity"]), ("SELL", D(".94"), D(3)))

    async def test_partial_execution_reconciles_before_residual_sell(self):
        await self.worker.tick(None)
        self.find.side_effect = [self.receipt("partial", D("1.50")), self.receipt("canceled", D("1.50"))]
        await self.worker.tick(None)
        state = self.ledger.snapshot()
        self.assertIsNone(state.pending)
        self.assertEqual(state.holdings[_NAME].quantity, D("6.40"))
        self.assertTrue(state.exit_reason)
        self.assertEqual(self.orders.await_count, 1)
        self.drop()
        await self.worker.tick(None)
        self.assertLessEqual(self.orders.await_args.kwargs["quantity"] * D("1.01"), D("6.40"))
        self.assertEqual(self.orders.await_count, 2)
        self.assertIsNone(self.ledger.snapshot().market)

    async def test_unsupported_pair_keeps_worker_stop(self):
        self.supported.return_value = False
        await self.worker.tick(None)
        self.assertIsNone(self.ledger.snapshot().pending)
        self.drop()
        await self.worker.tick(None)
        self.submit.assert_not_awaited()
        self.assertIsNone(self.ledger.snapshot().market)
        self.assertEqual(self.orders.await_args.kwargs["side"], "SELL")
