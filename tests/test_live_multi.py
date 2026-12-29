import asyncio
import os
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import datetime
from decimal import Decimal as D
from email.utils import formatdate
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from bot.api import _public_live_status
from bot.config import Settings
from bot.full_universe import Pair
from bot.live_exchange import MarketSnapshot, OrderReport, VenueError, read_residual_depth
from bot.live_multi import MultiWorker
from bot.live_store import LiveStore
from bot.live_worker import JAKARTA, _multi_unsettled
from bot.multi_ledger import Lot


_NOW = int(datetime(2026, 12, 17, 10, 0, 2, tzinfo=JAKARTA).timestamp() * 1000)
_NAME = "DOGE/USDT"
_BOOK = MarketSnapshot(D(".999"), D(1), D(20), D(10), D(".001"), D(".01"), None, D(".01"),
                       D(5), None, quote_expires_ms=_NOW + 9000, bid_quantity=D(50), ask_quantity=D(50))
_PAIR = Pair(_NAME, 1, _BOOK)


def _report():
    return dict(mode="paper", status="partial", last_observed_ms=_NOW,
                started_ms=_NOW - 300_000, ends_ms=_NOW + 86_400_000,
                coverage=dict(ready=1, shortlisted=20, ticker_ms=_NOW - 50, reason=None, cutoff_ms=_NOW - 30_000_000),
                markets=[dict(market=_NAME, status="ready", trend_up=True, volatility_ok=True, neighbors=25,
                              regime="bullish", signal="BUY", signal_ms=_NOW - 2001, probability=0.6,
                              estimated_net_usdt=.02, admitted=True)])


class MultiWorkerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = LiveStore(Path(temp.name) / "live.db")
        self.store.initialize()
        self.store.set_settings(True, D(8), _NOW - 300_000)
        self.now = _NOW
        self.enable(patch.dict(os.environ, {"TOKOCRYPTO_TRADE_API_KEY": "test", "TOKOCRYPTO_TRADE_API_SECRET": "test",
                                          "RESEARCH_DIR": temp.name, "LIVE_SCALPING_PILOT": "collect",
                                          "LIVE_MULTI_PILOT": "on"}))
        for path in ("bot.live_worker.now_ms", "bot.live_multi.now_ms"):
            self.enable(patch(path, side_effect=lambda: self.now))
        self.worker = MultiWorker(self.store, Settings.from_env())
        self.worker.start = _NOW - 300_000
        self.ledger = self.worker.ledger
        self.report = self.enable(patch("bot.live_multi.read_full_report", return_value=_report()))
        self.enable(patch("bot.live_multi.directory", return_value={_NAME: _PAIR}))
        self.enable(patch("bot.live_multi.candles", return_value=[]))
        self.enable(patch("bot.live_multi.confirm", return_value=D("7.90")))
        self.book = self.enable(patch("bot.live_multi.venue.read_market", return_value=_BOOK))
        self.post = self.enable(patch("bot.live_multi.venue.submit_order", side_effect=self.fill))
        self.find = self.enable(patch("bot.live_multi.venue.find_order", return_value=None))

    def enable(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    async def fill(self, client, key, **order):
        order["before_post"]()
        self.assertEqual((order["pair"], order["kind"]), (_NAME, 1))
        buy = order["side"] == "BUY"
        self.assertEqual(order["fill_or_kill"], buy)
        qty = order["quantity"]
        return OrderReport("123" if buy else "124", "filled", qty, qty * order["price"],
                           D(0), D(".031"), True, True)

    async def low_bid(self):
        price = replace(_BOOK, bid=D(".940"), ask=D(".941"), quote_expires_ms=self.now + 9000)
        self.worker._prices = AsyncMock(return_value={_NAME: price})
        self.book.return_value = price
        await self.worker.tick(None)

    def residual_state(self):
        self.enable(patch.object(self.worker.stream, "run", new=AsyncMock()))
        self.addAsyncCleanup(self.worker.close)
        lots = {n: Lot(D(".01"), D(".01"), 1) for n in ("SHELL/USDT", "WOO/USDT")}
        return replace(self.ledger.snapshot(self.now), holdings=lots)

    async def test_quiet_residuals_refresh_in_parallel_before_expiry_without_30s_gap(self):
        state = self.residual_state()
        waiting = set()
        ready = asyncio.Event()

        async def read(client, *, pair, kind):
            waiting.add(pair)
            if len(waiting) == 2:
                ready.set()
            await asyncio.wait_for(ready.wait(), timeout=1)
            return replace(_BOOK, quote_expires_ms=self.now + 9500)

        initial = self.enable(patch("bot.live_multi.venue.read_public_market", side_effect=read))
        depth = self.enable(patch("bot.live_multi.venue.read_residual_depth"))
        for i in range(7):
            self.now = _NOW + i * 6000
            depth.return_value = replace(_BOOK, quote_expires_ms=self.now + 9500)
            books = await self.worker._prices(None, state)
            self.assertEqual(set(books), set(state.holdings))
            self.assertTrue(all(b.quote_expires_ms == self.now + 9500 for b in books.values()))
            await self.worker._prices(None, state)  # Re-check after an API review.
        self.assertEqual(initial.await_count, 2)
        self.assertEqual(depth.await_count, 12)
        self.now = _NOW + 300_001
        await self.worker._prices(None, state)
        self.assertEqual(initial.await_count, 4)

    async def test_missing_quote_is_retried_next_tick_and_never_licenses_buy(self):
        state = self.residual_state()
        self.enable(patch.object(self.worker.stream, "books", side_effect=lambda names, now: {
            "SHELL/USDT": replace(_BOOK, quote_expires_ms=now + 9000)}))
        read = self.enable(patch("bot.live_multi.venue.read_public_market", side_effect=[
            VenueError("stale"), replace(_BOOK, quote_expires_ms=_NOW + 15000)]))
        books = await self.worker._prices(None, state)
        self.assertEqual(set(books), {"SHELL/USDT"})
        await self.worker._entry(None, None, state, self.store.snapshot(multi=True), books)
        self.assertIn("WOO/USDT", self.store.snapshot(multi=True).activity_message)
        self.assertIsNone(self.worker.checked)
        self.report.assert_not_called()
        self.post.assert_not_awaited()
        self.now += 6000
        self.assertEqual(set(await self.worker._prices(None, state)), set(state.holdings))
        self.assertEqual(read.await_count, 2)
        self.assertEqual([call.kwargs["pair"] for call in read.await_args_list], ["WOO/USDT"] * 2)

    async def test_residual_timeout_retains_only_current_prices_and_rechecks_stream(self):
        state = self.residual_state()
        self.enable(patch("bot.live_multi._RESIDUAL_TIMEOUT", .1))
        self.enable(patch.object(self.worker.stream, "books", side_effect=[
            {"WOO/USDT": replace(_BOOK, quote_expires_ms=_NOW + 10)}, {"SHELL/USDT": _BOOK}]))

        async def slow(*args, **kwargs):
            self.now = _NOW + 1000
            await asyncio.Event().wait()

        self.enable(patch("bot.live_multi.venue.read_public_market", side_effect=slow))
        self.assertEqual(set(await self.worker._prices(None, state)), {"SHELL/USDT"})
        self.post.assert_not_awaited()

    async def test_residual_backoff_and_cache_cannot_delay_active_market(self):
        state = self.residual_state()
        read = self.enable(patch("bot.live_multi.venue.read_public_market", side_effect=[
            _BOOK, VenueError("limited", retry_after=60)]))
        await self.worker._prices(None, state)
        read.side_effect = None
        read.return_value = replace(_BOOK, bid=D(".95"), quote_expires_ms=self.now + 10000)
        self.now += 6000
        await self.worker._prices(None, state)
        self.assertEqual(read.await_count, 2)
        books = await self.worker._prices(None, replace(state, market="SHELL/USDT"))
        self.assertEqual(read.await_count, 3)
        read.assert_awaited_with(None, pair="SHELL/USDT", kind=1)
        self.assertEqual(books, {"SHELL/USDT": read.return_value})

    async def test_residual_kind_switch_cannot_reuse_public_quote(self):
        state = self.residual_state()
        read = self.enable(patch("bot.live_multi.venue.read_public_market", return_value=_BOOK))
        await self.worker._prices(None, state)
        name = "WOO/USDT"
        read.side_effect = VenueError("other venue")
        switched = replace(state, holdings={name: replace(state.holdings[name], kind=3)})
        self.assertEqual(await self.worker._prices(None, switched), {})
        read.assert_awaited_with(None, pair=name, kind=3)

    async def test_residual_depth_validates_time_symbol_volume_and_spread(self):
        stamp = int(time.time())
        data = dict(symbol="DOGEUSDT", bids=[[".95","12"]], asks=[[".96","8"]])
        def serve(request):
            self.assertEqual(request.method, "GET")
            self.assertTrue(request.url.path.endswith("/depth"))
            self.assertEqual(request.url.params["symbol"], "DOGEUSDT")
            self.assertNotIn("X-MBX-APIKEY", request.headers)
            return httpx.Response(200, headers={"Date": formatdate(stamp, usegmt=True)}, json=data)

        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
            fresh = await read_residual_depth(client, _PAIR)
            self.assertEqual((fresh.bid, fresh.ask, fresh.bid_quantity), (D(".95"), D(".96"), D(12)))
            self.assertEqual(fresh.quote_expires_ms, stamp * 1000 + 10000)
            for change in (dict(symbol="WOOUSDT"), dict(bids=[[".95","0"]]),
                           dict(asks=[[".94","10"]]), dict(E=stamp*1000-11000)):
                with self.subTest(change=change), patch.dict(data, change), self.assertRaises(VenueError):
                    await read_residual_depth(client, _PAIR)

    async def test_buy_protective_sell_while_buy_paused_and_no_btc_ledger_orders(self):
        await self.worker.tick(None)
        self.assertTrue(_multi_unsettled(self.store))
        self.assertEqual(self.ledger.snapshot().market, _NAME)
        self.assertEqual(self.ledger.snapshot().daily_buys, 1)
        self.assertLessEqual(self.post.call_args.kwargs["quantity"] * D("1.01"), 8)
        self.now += 5000
        self.store.set_settings(True, D(8), self.now, buy_paused=True)
        await self.low_bid()
        self.assertEqual(self.post.await_count, 2)
        self.assertEqual(self.post.call_args.kwargs["side"], "SELL")
        self.assertLessEqual(self.post.call_args.kwargs["quantity"] * D("1.01"), D("7.9"))
        self.assertFalse(_multi_unsettled(self.store))
        self.assertFalse(self.store.recent_orders())
        data = _public_live_status(self.store, self.worker.settings)
        self.assertEqual(data["multi"]["orders"][0]["reason"], "Stop-loss posisi.")
        self.assertLess(D(data["multi"]["realized_usdt"]), 0)
        self.assertFalse(data["pending"])

    async def test_residual_bid_expires_during_signing(self):
        with self.store._write() as db:
            db.execute("INSERT INTO multi_lots VALUES('LTC/USDT',1,'0.01','0.01')")
        residual = replace(_BOOK, quote_expires_ms=self.now + 250)
        self.worker._prices = AsyncMock(return_value={"LTC/USDT": residual})

        async def sign(*args, **order):
            self.now += 1000
            return await self.fill(*args, **order)

        self.post.side_effect = sign
        await self.worker.tick(None)
        self.post.assert_awaited_once()
        self.assertIsNone(self.ledger.snapshot().market)
        self.assertIsNone(self.ledger.snapshot().pending)
        self.assertEqual(self.ledger.report(self.now)["orders"][0]["status"], "rejected")

    async def test_unknown_post_then_restart_only_finds_and_never_resends(self):
        async def timeout(*args, **kwargs):
            kwargs["before_post"]()
            raise VenueError("Timeout")

        self.post.side_effect = timeout
        with self.assertRaises(VenueError):
            await self.worker.tick(None)
        worker = MultiWorker(self.store, self.worker.settings)
        await worker.tick(None)
        self.assertTrue(worker.ledger.snapshot().pending)
        self.assertEqual(self.find.call_args.kwargs["pair"], _NAME)
        self.find.return_value = OrderReport("1", "filled", D("7.9"), D("7.9"), fees_complete=True,
                                             details_confirmed=True)
        await worker.tick(None)
        self.assertIsNone(worker.ledger.snapshot().pending)
        self.assertEqual(worker.ledger.snapshot().market, _NAME)
        self.assertEqual(self.post.await_count, 1)

    async def test_unsubmitted_reservation_expires_without_using_exchange(self):
        self.ledger.mark(_NOW, {}, D(1))
        self.ledger.reserve(_NOW, _NAME, 1, "BUY", D(7), D(1), "BUY", self.store.snapshot().revision,
                            signal_ms=_NOW - 2001, bid=D(".999"))
        self.now += 10_001
        await self.worker.tick(None)
        await self.worker.tick(None)
        self.assertIsNone(self.ledger.snapshot().pending)
        self.post.assert_not_called()
        self.find.assert_not_called()

    async def test_confirmed_fill_delayed_fees_keeps_protection_and_blocks_next_buy(self):
        async def delayed(*args, **kwargs):
            return replace(await self.fill(*args, **kwargs), fees_complete=False, commission_quote=D(0))

        self.post.side_effect = delayed
        await self.worker.tick(None)
        self.assertTrue(self.ledger.deferred())
        self.post.side_effect = self.fill
        self.now += 5000
        await self.low_bid()
        self.assertEqual(self.post.call_args.kwargs["side"], "SELL")
        self.assertTrue(_multi_unsettled(self.store))
        self.worker.fee_check = 0
        self.find.return_value = OrderReport("123", "filled", D("7.90"), D("7.90"), D(0), D(".031"), True, True)
        await self.worker.tick(None)
        self.assertFalse(_multi_unsettled(self.store))
        self.assertEqual(self.post.await_count, 2)

    async def test_only_new_admissions_and_current_book_can_trigger_buy(self):
        self.worker.start = _NOW
        await self.worker.tick(None)
        self.book.assert_not_called()
        self.worker.start = _NOW - 300_000
        self.report.return_value["markets"][0]["admitted"] = False
        await self.worker.tick(None)
        self.book.assert_not_called()
        self.report.return_value = _report()
        self.book.return_value = replace(_BOOK, quote_expires_ms=_NOW - 1)
        await self.worker.tick(None)
        self.post.assert_not_called()

    async def test_pause_at_final_authorization_prevents_sending(self):
        async def pause(*args, **kwargs):
            self.store.set_settings(True, D(8), self.now, buy_paused=True)
            kwargs["before_post"]()
            self.fail("Authorization must abort POST")
        self.post.side_effect = pause
        await self.worker.tick(None)
        self.assertFalse(_multi_unsettled(self.store))
        self.assertEqual(self.ledger.snapshot().daily_buys, 0)

    async def test_no_count_cap_three_cycles_then_zero_stops_only_buy(self):
        self.store.set_settings(True, D(8), self.now, max_daily_buy_orders=None, multi=True)
        async def fill(*args, **kwargs):
            return replace(await self.fill(*args, **kwargs), order_id=str(100 + self.post.await_count))

        self.post.side_effect = fill
        for i in range(3):
            self.now = _NOW + 1_200_000 * i
            report = _report()
            report["last_observed_ms"] = self.now
            report["coverage"]["ticker_ms"] = self.now - 50
            report["markets"][0]["signal_ms"] = self.now - 2001
            self.report.return_value = report
            book = replace(_BOOK, quote_expires_ms=self.now + 9000)
            self.book.return_value = book
            self.worker._prices = AsyncMock(return_value={_NAME: book} if i else {})
            await self.worker.tick(None)
            self.assertEqual(self.post.await_count, 2 * i + 1)
            self.assertEqual(self.ledger.snapshot(self.now).daily_buys, i + 1)
            self.assertEqual(self.ledger.snapshot().market, _NAME)
            if i == 2:
                status = _public_live_status(self.store, self.worker.settings)
                self.assertIsNone(status["max_daily_buy_orders"])
                self.assertIsNone(status["effective_limits"]["max_daily_buy_orders"])
                self.assertEqual(status["effective_limits"]["max_daily_loss_usdt"], "1")
                self.store.set_settings(True, D(8), self.now, max_daily_buy_orders=0, multi=True)
            self.now += 900_000
            book = replace(book, quote_expires_ms=self.now + 9000)
            self.book.return_value = book
            self.worker._prices.return_value = {_NAME: book}
            await self.worker.tick(None)
            self.assertEqual(self.post.call_args.kwargs["side"], "SELL")
            self.assertIsNone(self.ledger.snapshot().market)
        self.report.reset_mock()
        await self.worker.tick(None)
        self.report.assert_not_called()
        self.assertEqual(self.post.await_count, 6)
        self.assertEqual(_public_live_status(self.store, self.worker.settings)["effective_limits"]["max_daily_buy_orders"], 0)

    async def test_fifteen_minute_exit_due_even_if_scanner_unavailable(self):
        await self.worker.tick(None)
        self.now += 900_000
        self.report.return_value = None
        book = replace(_BOOK, quote_expires_ms=self.now + 10_000)
        self.worker._prices = AsyncMock(return_value={_NAME: book})
        self.book.return_value = book
        await self.worker.tick(None)
        self.assertEqual(self.post.call_args.kwargs["side"], "SELL")
        self.assertEqual(self.ledger.report(self.now)["orders"][0]["reason"], "Batas pegang 15 menit.")
