"""A worker dies after SELL authorization, before the exchange receives a request."""

import os
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

import httpx

from bot import live_exchange as venue, native_stops
from bot.config import Settings
from bot.live_multi import MultiWorker
from bot.live_store import LiveStore
from tests.test_multi_ledger import _NOW


class MultiSellRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, clear=True, RESEARCH_DIR=tmp,
                                     TOKOCRYPTO_TRADE_API_KEY="test", TOKOCRYPTO_TRADE_API_SECRET="test",
                                     LIVE_MULTI_PILOT="on", LIVE_MULTI_NATIVE_STOP="on"))
        self.now = _NOW
        for module in ("live_worker", "live_multi", "native_stops"):
            self.enterContext(patch(f"bot.{module}.now_ms", side_effect=lambda: self.now))
        self.store = LiveStore(Path(tmp) / "spot.db")
        self.store.initialize()
        control = self.store.set_settings(True, D(8), _NOW - 300_000)
        self.ledger = self.worker().ledger
        self.ledger.mark(_NOW, {}, D(1))
        self.buy = self.ledger.reserve(_NOW, "DOGE/USDT", 3, "BUY", D(7), D(1), "Enter", control.revision,
                                       signal_ms=_NOW - 2001, bid=D(".999"))
        self.assertEqual(self.ledger.authorize(self.buy.client_id, _NOW), "allowed")
        self.ledger.settle(self.buy.client_id, venue.OrderReport("10", "filled", D(7), D(7),
                                                               fees_complete=True, details_confirmed=True), _NOW)
        self.control = self.store.set_settings(True, D(8), _NOW + 100, buy_paused=True)
        self.now += 1000
        self.views = {}
        self.reads = []
        self.base = {"asset": "DOGE", "free": "7", "locked": "0"}
        self.account = {"canTrade": True, "accountAssets": [self.base, {"asset": "USDT", "free": "1", "locked": "0"}]}
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.respond))
        self.addAsyncCleanup(self.client.aclose)

    def worker(self):
        return MultiWorker(self.store, Settings.from_env())

    def respond(self, request):
        self.assertEqual(request.method, "GET")
        if request.url.path.endswith("/time"):
            return httpx.Response(200, json={"code": 0, "timestamp": self.now})
        view = request.url.path.rsplit("/", 1)[-1]
        if view in ("orders", "trades"):
            self.assertEqual(request.url.params["symbol"], "DOGE_USDT")
        if view == "orders":
            view = request.url.params["type"]
        self.reads.append(view)
        data = self.account if view == "spot" else self.views.get(view, {"list": []})
        return httpx.Response(200, json={"code": 0, "data": data})

    def reserve(self, native, *, authorize=True):
        order = self.ledger.reserve(self.now, self.buy.market, self.buy.kind, "SELL", D("6.9"), D(".95"),
                                    native_stops.REASON if native else "Exit", self.control.revision,
                                    stop_price=D(".96") if native else None)
        if authorize:
            self.assertEqual(self.ledger.authorize(order.client_id, self.now), "allowed")
        return self.ledger.snapshot().pending

    async def poll(self, elapsed):
        self.now += elapsed
        await self.worker().tick(self.client)
        return self.ledger.snapshot()

    async def recover(self, native):
        order = self.reserve(native)
        before = self.ledger.snapshot()
        self.assertEqual((await self.poll(86_400_000)).pending, order)
        self.assertEqual((await self.poll(29_999)).pending, order)
        after = await self.poll(1)
        self.assertIsNone(after.pending)
        self.assertEqual((after.market, after.holdings, after.exit_reason, after.realized),
                         (before.market, before.holdings, before.exit_reason, before.realized))
        self.assertTrue(self.store.snapshot(multi=True).buy_paused)
        self.assertEqual(self.ledger.authorize(order.client_id, self.now), "in_flight")
        for view in ("1", "2", "-1", "trades", "spot"):
            self.assertGreaterEqual(self.reads.count(view), 2)
        replacement = self.reserve(native)
        self.assertNotEqual(replacement.client_id, order.client_id)

    async def test_orphaned_ioc_resumes_protective_exit_after_two_checks(self):
        await self.recover(False)

    async def test_orphaned_native_stop_resumes_protection_after_two_checks(self):
        await self.recover(True)

    async def test_verified_entry_overlapping_stop_is_not_an_unknown_sale(self):
        buy = dict(symbol="DOGE_USDT", symbolType=3, orderId="10", clientId=self.buy.client_id,
                   side=0, status=2, executedQty="7", executedQuoteQty="7", createTime=_NOW)
        self.views["-1"] = self.views["2"] = {"list": [buy]}
        self.views["trades"] = {"list": [dict(symbol="DOGE_USDT", symbolType=3, orderId="10",
                                              tradeId="100", qty="7", quoteQty="7")]}
        await self.recover(True)

    async def test_trade_without_symbol_is_bound_to_a_verified_market_order(self):
        buy = dict(symbol="DOGE_USDT", symbolType=3, orderId="10", clientId=self.buy.client_id,
                   side=0, status=2, executedQty="7", executedQuoteQty="7", createTime=_NOW)
        self.views["-1"] = self.views["2"] = {"list": [buy]}
        self.views["trades"] = {"list": [dict(orderId="10", tradeId="100", qty="7", quoteQty="7")]}
        await self.recover(True)

    async def test_unbound_trade_without_symbol_prevents_recovery(self):
        order = self.reserve(False)
        self.views["trades"] = {"list": [dict(orderId="10", tradeId="100", qty="7", quoteQty="7")]}
        for delay in (610_000, 30_000):
            self.assertEqual((await self.poll(delay)).pending, order)

    async def test_grace_balance_and_continuous_evidence_are_required(self):
        order = self.reserve(False)
        self.assertEqual((await self.poll(599_999)).pending, order)
        self.assertNotIn("spot", self.reads)
        self.assertEqual((await self.poll(2)).pending, order)
        self.base["free"] = "6.99"  # Covers the order, but not the managed position.
        self.assertEqual((await self.poll(30_000)).pending, order)
        self.assertIn("manual", self.store.snapshot().activity_message)
        self.base.update(free="7", locked=".01")
        self.assertEqual((await self.poll(30_000)).pending, order)
        self.base["locked"] = "0"
        self.assertEqual((await self.poll(30_000)).pending, order)
        self.views["2"] = {"list": [], "hasMore": True}
        self.assertEqual((await self.poll(30_000)).pending, order)
        self.views.clear()
        self.assertEqual((await self.poll(30_000)).pending, order)
        self.assertIsNone((await self.poll(30_000)).pending)

    async def test_open_stop_blocks_absence(self):
        order = self.reserve(True)
        self.views["1"] = {"list": [{"symbol": "DOGE_USDT", "type": 4, "side": 1}]}
        for delta in (610_000, 30_000):
            self.assertEqual((await self.poll(delta)).pending, order)

    async def test_stop_with_partial_execution_never_uses_empty_history_to_unlock(self):
        order = self.reserve(True)
        with self.store._write() as db:
            db.execute("UPDATE multi_native_stops SET mode='partial',executed='.1' WHERE client_id=?",
                       (order.client_id,))
        for delta in (610_000, 30_000):
            self.assertEqual((await self.poll(delta)).pending, order)

    async def test_recheck_interval_starts_when_the_first_balance_is_verified(self):
        order = self.reserve(False)

        def delayed(request):
            if request.url.path.endswith("/spot") and "spot" not in self.reads:
                self.now += 5000
            return self.respond(request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(delayed)) as self.client:
            self.assertEqual((await self.poll(610_000)).pending, order)
            self.assertEqual((await self.poll(25_000)).pending, order)
            self.assertIsNone((await self.poll(5000)).pending)

    async def test_an_unexplained_trade_cannot_be_erased_by_later_empty_history(self):
        order = self.reserve(False)
        self.views["trades"] = {"list": [dict(orderId="99", tradeId=2, qty=".1", quoteQty=".1",
                                              symbol="DOGE_USDT", symbolType=3)]}
        self.assertEqual((await self.poll(610_000)).pending, order)
        self.views.clear()
        for _ in range(2):
            self.assertEqual((await self.poll(30_000)).pending, order)

    async def test_duplicate_ids_preclude_absence_but_exact_receipt_still_reconciles(self):
        order = self.reserve(True)
        row = dict(symbol="DOGE_USDT", symbolType=3, clientId=order.client_id, orderId="22", status=0,
                   side=1, type=4, timeInForce=1, origQty="6.9", price=".95", stopPrice=".96",
                   executedQty="0", executedQuoteQty="0", createTime=self.now)
        self.views["-1"] = {"list": [row, dict(row, orderId="23")]}
        self.assertEqual((await self.poll(610_000)).pending, order)
        self.views.clear()
        for _ in range(2):
            self.assertEqual((await self.poll(30_000)).pending, order)
        self.views.update({"-1": {"list": [row]}, "detail": dict(row, status=3)})
        self.assertIsNone((await self.poll(30_000)).pending)
        self.assertEqual(self.ledger.report(self.now)["orders"][0]["order_id"], "22")

    async def test_post_timeout_cannot_be_reclassified_as_a_crash_before_send(self):
        order = self.reserve(False, authorize=False)

        async def timeout(*args, **kwargs):
            kwargs["before_post"]()
            raise venue.VenueError("Timeout")

        with patch.object(venue, "submit_order", side_effect=timeout) as send:
            with self.assertRaises(venue.VenueError):
                await self.worker()._send(self.client, None, order, self.now + 5000)
            for delta in (610_000, 30_000):
                self.assertEqual((await self.poll(delta)).pending.client_id, order.client_id)
            send.assert_awaited_once()

    async def test_order_id_arriving_during_last_balance_check_wins(self):
        order = self.reserve(False)
        self.assertEqual((await self.poll(610_000)).pending, order)

        def accepted(request):
            if request.url.path.endswith("/spot"):
                self.ledger.remember(order.client_id, "44")
            return self.respond(request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(accepted)) as self.client:
            self.assertEqual((await self.poll(30_000)).pending.order_id, "44")
