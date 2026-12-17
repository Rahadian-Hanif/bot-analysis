"""Combined live policies on temporary ledgers and simulated quotes only."""

import os
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import AsyncMock, patch

from bot.config import Settings
from bot.full_universe import Pair
from bot.live_exchange import OrderReport
from bot.live_multi import MultiWorker
from bot.live_store import LiveStore
from bot.market import Candle
from bot.monitor_store import initialize_monitor, observation_transaction
from bot.multi_alerts import multi_alerts
from bot.multi_hold import FAST_EXIT
from tests.test_multi_recovery import _BAR, _BOOK, _MIN, _OPEN, _PAIR


class CombinedExitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.now = _OPEN
        self.path = Path(temp.name)
        self.store = LiveStore(self.path / "live.db")
        self.store.initialize()
        self.control = self.store.set_settings(True, D(8), _OPEN - _BAR)
        self.enable(patch.dict(os.environ, {
            "LIVE_MULTI_PILOT": "on", "LIVE_SCALPING_PILOT": "collect", "RESEARCH_DIR": temp.name,
            "LIVE_MULTI_HOLD": "adaptive", "LIVE_MULTI_OPPORTUNITIES": "on", "LIVE_MULTI_COMBINED": "on",
        }, clear=True))
        for name in ("bot.live_worker.now_ms", "bot.live_multi.now_ms"):
            self.enable(patch(name, side_effect=lambda: self.now))
        self.book = self.enable(patch("bot.live_multi.venue.read_market"))
        self.history = self.enable(patch("bot.live_multi.candles"))
        self.restart()

    def enable(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def restart(self):
        self.worker = MultiWorker(self.store, Settings.from_env())
        self.worker._send = AsyncMock()
        self.worker.rules[_PAIR] = Pair(_PAIR, 1, _BOOK)
        self.ledger = self.worker.ledger

    def enter(self, trigger="SMA 9/21", *, minutes=300, provisional=False):
        self.ledger.mark(_OPEN, {}, D(1))
        order = self.ledger.reserve(
            _OPEN, _PAIR, 1, "BUY", D(7), D(1), f"BUY Gabungan · {trigger}", self.control.revision,
            signal_ms=_OPEN - 2001, bid=_BOOK.bid, pilot_end_ms=_OPEN + minutes * _MIN, trigger=trigger,
        )
        if provisional:
            self.ledger.defer_buy(order.client_id, OrderReport("1", "filled", D(7), D(7),
                                                              details_confirmed=True), _OPEN)
        else:
            self.ledger.settle(order.client_id, OrderReport("1", "filled", D(7), D(7), D(0),
                                                           D(".028308"), True, True), _OPEN)

    async def quote(self, minute, price="1.011", *, verified=None, depth="50", stale=False):
        self.now = _OPEN + minute * _MIN
        bid = D(price)
        book = replace(_BOOK, bid=bid, ask=bid + D(".001"), bid_quantity=D(depth),
                       quote_expires_ms=self.now + 9000)
        self.book.return_value = replace(book, bid=D(verified or price))
        close = self.now // _BAR * _BAR - 1
        self.history.return_value = [] if stale else [
            Candle(close - (i + 1) * _BAR + 1, close - i * _BAR, bid - D(".001") * i)
            for i in reversed(range(100))
        ]
        state = self.ledger.mark(self.now, {_PAIR: bid}, D(1))
        await self.worker._exit(None, None, state, self.control, {_PAIR: book})
        return self.ledger.report(self.now)

    async def test_restored_long_position_and_alert_cursor_keep_original_deadlines(self):
        self.assertEqual(self.ledger.report(self.now)["max_hold_minutes"], 240)
        self.enter()
        monitor = str(self.path / "monitor.db")
        initialize_monitor(monitor)

        def alerts():
            with observation_transaction(monitor) as db:
                return [a.message for a in multi_alerts(db, str(self.store.path), self.now)]

        for minute, following in [(15, 30), (30, 60), (60, 120), (120, 180), (180, 240)]:
            self.restart()
            report = await self.quote(minute)
            self.assertEqual(report["hold_minutes"], following)
            self.assertEqual(report["hold_deadline_ms"], _OPEN + following * _MIN)
            self.assertEqual(report["exit_policy"], "adaptive")
            self.assertIn(f"{minute} → {following}", alerts()[-1])
            self.assertFalse(alerts())
        self.restart()
        self.assertIn("Batas pegang 240", (await self.quote(240))["exit_reason"])

    async def test_legacy_position_does_not_gain_a_new_strategy(self):
        with patch.dict(os.environ, LIVE_MULTI_COMBINED="off"):
            self.enter(None)
        self.restart()
        report = await self.quote(5)
        self.assertFalse(report["combined"])
        self.assertEqual(report["max_hold_minutes"], 120)
        self.assertIsNone(report["exit_policy"])

    async def test_frozen_end_limits_available_stages(self):
        self.enter(minutes=200)
        self.assertEqual(self.ledger.report(_OPEN)["max_hold_minutes"], 180)
        for minute in [15, 30, 60, 120]:
            await self.quote(minute)
        self.assertIn("Batas pegang 180", (await self.quote(180))["exit_reason"])

    async def test_fast_exit_requires_verified_target_and_rechecks_after_zero_fill(self):
        self.enter("Volume Spike")
        self.assertEqual((await self.quote(1, verified="1.0100"))["exit_policy"], "fast")
        order = self.ledger.snapshot().pending
        self.assertEqual(order.reason, FAST_EXIT)
        self.ledger.settle(order.client_id, OrderReport("2", "expired", D(0), D(0), fees_complete=True), self.now)
        self.restart()
        result = await self.quote(2, verified="1.009")
        self.assertFalse(result["pending"])
        self.assertIsNone(result["exit_reason"])
        self.worker._send.assert_not_awaited()

    async def test_fast_partial_sale_latches_completion(self):
        self.enter("SMA 5/13")
        await self.quote(1)
        order = self.ledger.snapshot().pending
        self.ledger.settle(order.client_id, OrderReport("2", "expired", D(1), D("1.011"), D(0),
                                                       D(".004"), True, True), self.now)
        self.assertIn("sebagian", self.ledger.snapshot().exit_reason)

    async def test_provisional_fees_block_profit_but_not_stop(self):
        self.enter("SMA 5/13", provisional=True)
        self.assertFalse((await self.quote(1, "1.03"))["pending"])
        self.assertEqual((await self.quote(2, ".94"))["exit_reason"], "Stop-loss posisi.")

    async def test_thin_bid_does_not_arm_fast_sale(self):
        self.enter("Volume Spike")
        self.assertFalse((await self.quote(1, depth=".01"))["pending"])
        self.worker._send.assert_not_awaited()

    async def test_adaptive_small_net_peak_survives_restart(self):
        self.enter()
        self.assertFalse((await self.quote(1, "1.010"))["pending"])
        self.restart()
        self.assertIn("puncak", (await self.quote(2, "1.008"))["exit_reason"])

    async def start_deferral(self):
        self.enter()
        def sma(state, book, settings, now, history, **kwargs):
            return "Sinyal SELL SMA 9/21." if history else None
        with patch("bot.live_multi.exit_reason", side_effect=sma):
            result = await self.quote(5, "1.006")
        self.assertFalse(result["pending"])
        self.assertEqual(result["sell_defer_until_ms"], _OPEN + 15 * _MIN)
        self.restart()

    async def test_deferral_cannot_be_stacked_with_recovery(self):
        await self.start_deferral()
        self.assertIn("Batas tunda", (await self.quote(15, "1.006"))["exit_reason"])

    async def test_deferral_never_suppresses_a_stop(self):
        await self.start_deferral()
        self.assertEqual((await self.quote(6, ".94"))["exit_reason"], "Stop-loss posisi.")

    async def test_deferral_exits_on_missing_trend(self):
        await self.start_deferral()
        self.assertIn("Adaptive SELL berakhir", (await self.quote(10, "1.006", stale=True))["exit_reason"])
