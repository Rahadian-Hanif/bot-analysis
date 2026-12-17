"""Exercise adaptive deadlines with a disposable ledger and simulated exchange only."""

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


_OPEN = int(datetime(2026, 12, 17, 10, 0, 2, tzinfo=JAKARTA).timestamp() * 1000)
_MINUTE = 60_000
_BAR = 5 * _MINUTE
_MARKET = "DOGE/USDT"
_BOOK = MarketSnapshot(D(".9999"), D(1), D(20), D(10), D(".0001"), D(".01"), None, D(".01"),
                       D(5), None, quote_expires_ms=_OPEN + 9000, bid_quantity=D(50), ask_quantity=D(50))
_PAIR = Pair(_MARKET, 1, _BOOK)


def _admission():
    return dict(
        mode="paper", status="partial", last_observed_ms=_OPEN,
        started_ms=_OPEN - _BAR, ends_ms=_OPEN + 86_400_000,
        coverage=dict(ready=1, shortlisted=20, ticker_ms=_OPEN - 50, reason=None, cutoff_ms=_OPEN - 100 * _BAR),
        markets=[dict(market=_MARKET, status="ready", trend_up=True, volatility_ok=True, neighbors=25,
                      regime="bullish", signal="BUY", signal_ms=_OPEN - 2001, probability=.6,
                      estimated_net_usdt=.02, admitted=True)],
    )


def _history(close_ms, bid):
    return [
        Candle(close_ms - n * _BAR + 1 - _BAR, close_ms - n * _BAR, bid - D(".001") * n)
        for n in reversed(range(100))
    ]


class AdaptiveHoldTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = LiveStore(Path(tmp.name) / "live.db")
        self.store.initialize()
        self.store.set_settings(True, D(8), _OPEN - _BAR)
        self.now = _OPEN
        self.enable(patch.dict(os.environ, {
            "TOKOCRYPTO_TRADE_API_KEY": "test", "TOKOCRYPTO_TRADE_API_SECRET": "test",
            "RESEARCH_DIR": tmp.name, "LIVE_SCALPING_PILOT": "collect", "LIVE_MULTI_PILOT": "on",
            "LIVE_MULTI_HOLD": "adaptive",
        }))
        for name in ("bot.live_worker.now_ms", "bot.live_multi.now_ms"):
            self.enable(patch(name, side_effect=lambda: self.now))
        self.scanner = self.enable(patch("bot.live_multi.read_full_report", return_value=_admission()))
        self.enable(patch("bot.live_multi.directory", return_value={_MARKET: _PAIR}))
        self.history = self.enable(patch("bot.live_multi.candles", return_value=[]))
        self.enable(patch("bot.live_multi.confirm", return_value=D("7.90")))
        self.account = self.enable(patch("bot.live_multi.venue.read_market", return_value=_BOOK))
        self.post = self.enable(patch("bot.live_multi.venue.submit_order", side_effect=self.fill))
        self.enable(patch("bot.live_multi.venue.find_order", return_value=None))
        self.fees = True
        self.restart()
        self.worker.start = _OPEN - _BAR

    def enable(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def restart(self):
        self.worker = MultiWorker(self.store, Settings.from_env())
        self.worker._prices = AsyncMock(return_value={})
        self.worker.rules[_MARKET] = _PAIR

    async def fill(self, client, credentials, **order):
        order["before_post"]()
        self.assertEqual(order["pair"], _MARKET)
        buy = order["side"] == "BUY"
        self.assertEqual(order["fill_or_kill"], buy)
        qty = order["quantity"]
        complete = not buy or self.fees
        return OrderReport("101" if buy else "102", "filled", qty, qty * order["price"],
                           D(0), D(".031") if complete else D(0), complete, True)

    async def enter(self):
        await self.worker.tick(None)
        self.assertEqual(self.post.await_count, 1)
        self.assertEqual(self.post.call_args.kwargs["side"], "BUY")
        self.scanner.return_value = None
        self.history.reset_mock()
        self.assert_hold(15)

    def assert_hold(self, minutes):
        data = self.worker.ledger.report(self.now)
        self.assertEqual(data["market"], _MARKET)
        self.assertTrue(data["adaptive_hold"])
        self.assertEqual(data["opened_ms"], _OPEN)
        self.assertEqual(data["hold_minutes"], minutes)
        self.assertEqual(data["max_hold_minutes"], 120)
        self.assertEqual(data["hold_deadline_ms"], _OPEN + minutes * _MINUTE)
        self.assertIsNone(data["exit_reason"])
        self.assertEqual(self.post.await_count, 1)

    def assert_sold(self):
        self.assertEqual(self.post.await_count, 2)
        self.assertEqual(self.post.call_args.kwargs["side"], "SELL")
        state = self.worker.ledger.snapshot(self.now)
        self.assertIsNone(state.market)
        self.assertIsNone(state.pending)

    def quote(self, minute, price="1.04", *, delay=0, depth="50"):
        self.now = _OPEN + minute * _MINUTE + delay
        bid = D(price)
        book = replace(_BOOK, bid=bid, ask=bid + _BOOK.price_tick, bid_quantity=D(depth),
                       quote_expires_ms=self.now + 9000)
        self.worker._prices.return_value = {_MARKET: book}
        self.account.return_value = book
        self.history.return_value = _history(self.now // _BAR * _BAR - 1, bid)

    async def test_rising_position_extends_only_at_checkpoints_and_sells_at_120(self):
        await self.enter()
        for minute, price, target in [(15, "1.04", 30), (30, "1.05", 60), (60, "1.06", 120)]:
            self.quote(minute, price, delay=4000)
            await self.worker.tick(None)
            self.assert_hold(target)
            self.assertTrue(self.worker.ledger.report(self.now)["hold_note"])
            self.restart()
            self.assert_hold(target)
            self.quote(minute, price, delay=8000)
            # Rechecking the same quote after restart cannot grant a second extension.
            await self.worker.tick(None)
            self.assert_hold(target)
        self.quote(120, "1.08")
        await self.worker.tick(None)
        self.assert_sold()
        self.assertIn("120", self.worker.ledger.report(self.now)["orders"][0]["reason"])

    async def test_missed_checkpoint_cannot_be_skipped_on_restart(self):
        await self.enter()
        self.restart()
        self.quote(15, delay=31_000)
        await self.worker.tick(None)
        self.assert_sold()

    async def test_stop_still_has_priority_while_extended(self):
        await self.enter()
        self.quote(15)
        await self.worker.tick(None)
        self.assert_hold(30)
        self.quote(16, ".95")
        await self.worker.tick(None)
        self.assert_sold()
        self.assertIn("Stop-loss", self.worker.ledger.report(self.now)["orders"][0]["reason"])

    async def test_trailing_exit_beats_another_extension(self):
        await self.enter()
        self.quote(15)
        await self.worker.tick(None)
        self.assert_hold(30)
        self.quote(30, "1.035")
        await self.worker.tick(None)
        self.assert_sold()
        self.assertIn("0,15%", self.worker.ledger.report(self.now)["orders"][0]["reason"])

    async def test_daily_halt_at_checkpoint_cannot_extend(self):
        await self.enter()
        self.quote(15, ".81")
        await self.worker.tick(None)
        self.assert_sold()
        self.assertTrue(self.worker.ledger.snapshot(self.now).halted)
        self.assertIn("rugi harian", self.worker.ledger.report(self.now)["orders"][0]["reason"])

    async def test_with_unconfirmed_fees_protective_sale_stays_available(self):
        self.fees = False
        await self.enter()
        self.assertIsNotNone(self.worker.ledger.deferred())
        self.quote(15)
        await self.worker.tick(None)
        self.assert_sold()

    async def test_thin_volume_latches_exit_instead_of_postponing(self):
        await self.enter()
        self.quote(15, depth="0.01")
        await self.worker.tick(None)
        self.assertEqual(self.post.await_count, 1)
        state = self.worker.ledger.report(self.now)
        self.assertEqual(state["hold_minutes"], 15)
        self.assertTrue(state["exit_reason"])
        self.restart()
        self.quote(15, delay=5000)
        await self.worker.tick(None)
        self.assert_sold()

    async def test_no_extension_for_stale_candles(self):
        await self.enter()
        self.quote(15)
        self.history.return_value = _history(self.now // _BAR * _BAR - 1 - _BAR, D("1.04"))
        await self.worker.tick(None)
        self.assert_sold()

    async def test_no_extension_when_market_history_fails(self):
        await self.enter()
        self.quote(15)
        self.history.side_effect = VenueError("No candles")
        await self.worker.tick(None)
        self.assert_sold()

    async def test_below_break_even_even_with_upward_trend(self):
        await self.enter()
        self.quote(15, "1.001")
        await self.worker.tick(None)
        self.assert_sold()
