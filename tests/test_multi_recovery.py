"""Live hold reviews against temporary ledgers and mock order books only."""

import os
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import AsyncMock, patch

from bot.config import Settings
from bot.full_universe import Pair
from bot.live_exchange import MarketSnapshot, OrderReport, VenueError
from bot.live_multi import MultiWorker
from bot.live_store import LiveStore
from bot.live_worker import JAKARTA
from bot.market import Candle
from bot.multi_hold import estimated_exit


_OPEN = int(datetime(2026, 12, 17, 10, 0, 2, tzinfo=JAKARTA).timestamp()) * 1000
_MIN = 60_000
_BAR = 5 * _MIN
_PAIR = "ENA/USDT"
_BOOK = MarketSnapshot(D(".999"), D(1), D(20), D(10), D(".001"), D(".01"), None, D(".01"),
                       D(5), None, quote_expires_ms=_OPEN + 9000, bid_quantity=D(50), ask_quantity=D(50))


class MultiRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.now = _OPEN
        self.store = LiveStore(Path(tmp.name) / "live.db")
        self.store.initialize()
        self.control = self.store.set_settings(True, D(8), _OPEN - _BAR)
        self.enable(patch.dict(os.environ, {
            "LIVE_MULTI_PILOT": "on", "LIVE_SCALPING_PILOT": "collect", "RESEARCH_DIR": tmp.name,
            "LIVE_MULTI_HOLD": "adaptive", "LIVE_MULTI_OPPORTUNITIES": "on",
        }, clear=True))
        for target in ("bot.live_worker.now_ms", "bot.live_multi.now_ms"):
            self.enable(patch(target, side_effect=lambda: self.now))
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

    def enter(self, *, defer=False, pilot_minutes=120):
        self.ledger.mark(_OPEN, {}, D(1))
        buy = self.ledger.reserve(_OPEN, _PAIR, 1, "BUY", D(7), D(1), "BUY", self.control.revision,
                                  bid=D(".999"), signal_ms=_OPEN - 2001, pilot_end_ms=_OPEN + pilot_minutes * _MIN)
        if defer:
            pending = OrderReport("1", "filled", D(7), D(7), details_confirmed=True)
            self.ledger.defer_buy(buy.client_id, pending, _OPEN)
        else:
            self.ledger.settle(buy.client_id, OrderReport("1", "filled", D(7), D(7), D(0), D(".028308"),
                                                         True, True), _OPEN)

    async def review(self, minute, price="1.006", *, delay=0, depth="50", stale=False, flat=False):
        self.now = _OPEN + minute * _MIN + delay
        bid = D(price)
        book = replace(_BOOK, bid=bid, ask=bid + D(".001"), quote_expires_ms=self.now + 9000,
                       bid_quantity=D(depth))
        self.book.return_value = book
        close = self.now // _BAR * _BAR - 1 - (_BAR if stale else 0)
        self.history.return_value = [Candle(close - (i + 1) * _BAR + 1, close - i * _BAR,
                                            bid if flat else bid - D(".001") * i) for i in reversed(range(100))]
        state = self.ledger.mark(self.now, {_PAIR: bid}, D(1))
        await self.worker._exit(None, None, state, self.control, {_PAIR: book})
        return self.ledger.report(self.now)

    async def test_recovery_once_then_only_positive_extensions_after_restart(self):
        self.enter()
        first = await self.review(15)
        self.assertTrue(first["recovery_enabled"] and first["recovery_active"])
        self.assertIn("Adaptive Recovery", first["hold_note"])
        self.assertEqual(first["hold_deadline_ms"], _OPEN + 30 * _MIN)
        lot = self.ledger.snapshot().holdings[_PAIR]
        net, basis = estimated_exit(lot, self.book.return_value, self.worker.settings)
        self.assertTrue(-basis * D(".005") <= net < 0)
        self.assertEqual(basis, D("6.93") * D("1.004044"))
        self.restart()
        self.assertTrue((await self.review(20))["recovery_active"])
        continued = await self.review(30, "1.011")
        self.assertFalse(continued["recovery_active"])
        self.assertEqual(continued["hold_minutes"], 60)
        self.assertTrue((await self.review(31))["exit_reason"])
        self.worker._send.assert_awaited_once()

    async def test_no_second_recovery_at_thirty(self):
        self.enter()
        await self.review(15)
        result = await self.review(30)
        self.assertIn("Batas pegang 30", result["exit_reason"])
        self.assertEqual(result["hold_minutes"], 30)

    async def test_older_adaptive_entry_never_inherits_recovery(self):
        with patch.dict(os.environ, LIVE_MULTI_OPPORTUNITIES="off"):
            self.enter()
        self.restart()
        result = await self.review(15)
        self.assertFalse(result["recovery_enabled"])
        self.assertIn("Batas pegang 15", result["exit_reason"])

    async def test_first_positive_extension_does_not_get_recovery_later(self):
        self.enter()
        first = await self.review(15, "1.011")
        self.assertFalse(first["recovery_active"])
        self.assertIn("Perpanjangan berakhir", (await self.review(16))["exit_reason"])

    async def test_outside_recovery_range_exits_immediately(self):
        self.enter()
        await self.review(15)
        self.assertIn("0,5%", (await self.review(16, "1.004"))["exit_reason"])

    async def test_stop_loss_beats_recovery(self):
        self.enter()
        await self.review(15)
        self.assertIn("Stop-loss", (await self.review(16, ".94"))["exit_reason"])

    async def test_quote_read_failure_latches_exit_until_reconciliation(self):
        self.enter()
        await self.review(15)
        self.worker._prices = AsyncMock(side_effect=VenueError("missing bid"))
        with patch("bot.live_multi.venue.Credentials.from_env", return_value=None), self.assertRaises(VenueError):
            await self.worker.tick(None)
        self.assertIn("Bid belum tersedia", self.ledger.snapshot().exit_reason)
        self.assertFalse(self.ledger.report(self.now)["recovery_active"])

    async def test_missing_trend_before_thirty_exits(self):
        self.enter()
        await self.review(15)
        self.history.side_effect = VenueError("no data")
        self.assertIn("Riwayat", (await self.review(20))["exit_reason"])

    async def test_thin_exit_book_latches_during_recovery(self):
        self.enter()
        await self.review(15)
        halted = await self.review(17, depth=".01")
        self.assertTrue(halted["exit_reason"])
        self.assertFalse(halted["recovery_active"])
        self.worker._send.assert_not_awaited()

    async def test_unconfirmed_costs_block_recovery(self):
        self.enter(defer=True)
        self.assertIn("Batas pegang 15", (await self.review(15, "1.012"))["exit_reason"])

    async def test_stale_trend_cannot_trigger_recovery(self):
        self.enter()
        self.assertIn("Batas pegang 15", (await self.review(15, stale=True))["exit_reason"])

    async def test_flat_trend_cannot_trigger_recovery(self):
        self.enter()
        self.assertIn("Batas pegang 15", (await self.review(15, flat=True))["exit_reason"])

    async def test_missed_review_cannot_trigger_recovery(self):
        self.enter()
        self.assertIn("Batas pegang 15", (await self.review(15, delay=31_000))["exit_reason"])

    async def test_pilot_end_blocks_recovery(self):
        self.enter(pilot_minutes=25)
        self.assertIn("Batas pegang 15", (await self.review(15))["exit_reason"])
