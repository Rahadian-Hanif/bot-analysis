"""Exercise the combined real-order exit path with simulated books and a temporary database."""

import os
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import AsyncMock, patch

from bot.combined_exit import MOMENTUM_EXIT, defer_momentum, momentum_exit
from bot.config import Settings
from bot.full_universe import Pair
from bot.live_exchange import OrderReport
from bot.live_multi import MultiWorker
from bot.live_store import LiveStore
from bot.market import Candle
from bot.multi_hold import FAST_EXIT
from tests.test_multi_recovery import _BAR, _BOOK, _MIN, _OPEN, _PAIR


def closes(*tail):
    return [D("1.002") - i * D(".001") for i in reversed(range(100 - len(tail)))] + list(map(D, tail))


class HorizonRulesTests(unittest.TestCase):
    def test_confirmation_requires_an_isolated_drop_and_bounded_net_loss(self):
        prices = closes(".999")
        self.assertTrue(momentum_exit(prices))
        self.assertFalse(defer_momentum(prices, 15, D("-.08"), D(8)))
        self.assertTrue(defer_momentum(prices, 60, D("-.10"), D(8)))
        self.assertFalse(defer_momentum(prices, 60, D("-.11"), D(8)))
        self.assertTrue(defer_momentum(prices, 180, D("-.12"), D(8)))
        self.assertFalse(defer_momentum(prices, 240, D("-.1201"), D(8)))
        for loss in (None, D("0"), D(".002"), D("NaN")):
            self.assertFalse(defer_momentum(prices, 180, loss, D(8)))
        for rejected in (closes(".999", ".996"), closes(".989"), [D("1.01")] * 99 + [D(1)]):
            self.assertFalse(defer_momentum(rejected, 240, D("-.09"), D(8)))


class HorizonExitTests(unittest.IsolatedAsyncioTestCase):
    def _patch(self, patcher):
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock

    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.now = _OPEN
        self.store = LiveStore(Path(root.name) / "live.db")
        self.store.initialize()
        self.control = self.store.set_settings(True, D(8), _OPEN - _BAR)
        self._patch(patch.dict(os.environ, {
            "LIVE_MULTI_PILOT": "on", "LIVE_SCALPING_PILOT": "collect", "RESEARCH_DIR": root.name,
            "LIVE_MULTI_HOLD": "adaptive", "LIVE_MULTI_OPPORTUNITIES": "on", "LIVE_MULTI_COMBINED": "on",
        }, clear=True))
        for target in ("bot.live_worker.now_ms", "bot.live_multi.now_ms"):
            self._patch(patch(target, side_effect=lambda: self.now))
        self.verify = self._patch(patch("bot.live_multi.venue.read_market"))
        self.candles = self._patch(patch("bot.live_multi.candles"))
        self.restart()

    def restart(self):
        self.worker = MultiWorker(self.store, Settings.from_env())
        self.worker.rules[_PAIR] = Pair(_PAIR, 1, _BOOK)
        self.worker._send = AsyncMock()
        self.ledger = self.worker.ledger

    def buy(self, trigger="SMA 9/21", horizon=180):
        self.ledger.mark(_OPEN, {}, D(1))
        prediction = dict(horizon_minutes=horizon, wins=16, median_net_usdt=.01,
                          estimated_net_usdt=.02, observed_ms=_OPEN - 1000) if horizon else None
        order = self.ledger.reserve(
            _OPEN, _PAIR, 1, "BUY", D(7), D(1), "BUY", self.control.revision, signal_ms=_OPEN - 2001,
            bid=_BOOK.bid, pilot_end_ms=_OPEN + 300 * _MIN, trigger=trigger, prediction=prediction,
        )
        self.ledger.settle(order.client_id, OrderReport("1", "filled", D(7), D(7),
                                                       D(0), D(".028308"), True, True), _OPEN)

    async def poll(self, minute, price=".999", *, verified=None, prices=None, depth="50"):
        self.now = _OPEN + minute * _MIN
        book = replace(_BOOK, bid=D(price), ask=D(price) + D(".001"),
                       bid_quantity=D(depth), quote_expires_ms=self.now + 9000)
        self.verify.return_value = replace(book, bid=D(verified or price))
        close = self.now // _BAR * _BAR - 1
        values = closes(".999") if prices is None else prices
        self.candles.return_value = [
            Candle(close - (i + 1) * _BAR + 1, close - i * _BAR, p)
            for i, p in reversed(list(enumerate(reversed(values))))
        ]
        state = self.ledger.mark(self.now, {_PAIR: book.bid}, D(1))
        await self.worker._exit(None, None, state, self.control, {_PAIR: book})
        return self.ledger.report(self.now)

    async def test_second_fall_sells_even_after_restart(self):
        self.buy("Volume Spike")
        result = await self.poll(5)
        self.assertEqual(result["entry_horizon_minutes"], 180)
        self.assertEqual(result["hold_deadline_ms"], _OPEN + 15 * _MIN)
        self.assertFalse(result["pending"])
        self.restart()
        self.assertEqual((await self.poll(10, ".996", prices=closes(".999", ".996")))["exit_reason"],
                         MOMENTUM_EXIT)

    async def test_worsening_bid_cancels_wait_on_same_candle(self):
        self.buy()
        self.assertFalse((await self.poll(5))["pending"])
        self.assertEqual((await self.poll(6, ".993"))["exit_reason"], MOMENTUM_EXIT)

    async def test_stop_has_priority_while_waiting(self):
        self.buy()
        await self.poll(5)
        self.assertEqual((await self.poll(6, ".94"))["exit_reason"], "Stop-loss posisi.")

    async def test_no_confirmation_on_missing_history(self):
        self.buy()
        await self.poll(5)
        self.assertIn("Konfirmasi momentum", (await self.poll(10, prices=[]))["exit_reason"])

    async def test_deadline_unchanged_by_confirmation(self):
        self.buy()
        self.assertFalse((await self.poll(10))["pending"])
        self.assertIn("Batas pegang 15", (await self.poll(15))["exit_reason"])

    async def test_legacy_combined_entry_keeps_original_momentum_exit(self):
        self.buy(horizon=None)
        self.assertEqual((await self.poll(5))["exit_reason"], MOMENTUM_EXIT)

    async def test_profit_lock_checks_depth_and_verified_bid_and_expires_after_zero_fill(self):
        self.buy()
        self.restart()
        self.assertFalse((await self.poll(1, "1.010", depth=".01"))["pending"])
        self.assertFalse((await self.poll(2, "1.010", verified="1.009"))["pending"])
        self.assertTrue((await self.poll(3, "1.010"))["pending"])
        order = self.ledger.snapshot().pending
        self.assertEqual(order.reason, FAST_EXIT)
        self.ledger.settle(order.client_id, OrderReport("2", "expired", D(0), D(0), fees_complete=True), self.now)
        result = await self.poll(4, "1.009")
        self.assertFalse(result["pending"])
        self.assertIsNone(result["exit_reason"])
