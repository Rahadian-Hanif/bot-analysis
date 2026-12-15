import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

from bot.adaptive_model import train
from bot.adaptive_paper import AdaptiveFeed, _observe_once, _prepare, read_adaptive_replay, read_adaptive_report
from bot.adaptive_store import AdaptiveStore
from bot.live_worker import JAKARTA
from bot.market import Candle
from tests.test_adaptive_model import _CONFIG, _SIGNAL, _START, _history
from tests.test_quote_paper import _quote


_MINUTE = 60_000


class AdaptiveTrialTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.store = AdaptiveStore(self.directory)
        self.store.initialize()
        self.config = replace(_CONFIG, ends_ms=_START + 10 * 86_400_000)
        self.store.freeze(self.config, train([], _START - 1))

    def observe(self, minute, signal="HOLD", *, bid="49000", admitted=True, depth="1", momentum=5, block=None):
        now = _START + minute * _MINUTE
        price = Decimal(bid)
        market = replace(_quote(bid, str(price + Decimal("0.01")), now), bid_quantity=Decimal(depth))
        score = {
            "signal_ms": now, "regime": "bullish", "momentum_bps": momentum, "admitted": admitted,
            "probability": 0.64, "neighbors": 25, "estimated_net_usdt": 0.02, "reason": "Model",
        }
        self.store.observe(self.config, market, now, (now, signal), block, score)
        return read_adaptive_report(self.directory, now_ms=now)

    def test_ai_veto_and_hypothetical_exit_do_not_affect_pilot_cash(self):
        report = self.observe(1, "BUY", admitted=False)
        self.assertEqual(report["arms"]["current"]["buys"], 1)
        self.assertEqual(report["arms"]["adaptive"]["buys"], 0)
        self.assertEqual(report["decisions"][0]["assessment"]["neighbors"], 25)
        self.assertNotIn("estimator", report["model"])
        self.observe(6, bid="48800", momentum=-30)
        report = self.observe(16, bid="49100")
        trade, = report["trades"]
        self.assertEqual(trade["comparison_ms"], _START + 6 * _MINUTE)
        self.assertEqual(Decimal(trade["sell_price"]), 49100)
        self.assertLess(Decimal(trade["comparison_net_usdt"]), Decimal(trade["realized_usdt"]))
        self.assertEqual(trade["realized_usdt"], report["arms"]["current"]["realized_usdt"])
        self.assertEqual(Decimal(report["arms"]["adaptive"]["net_usdt"]), 0)

    def test_trailing_exit_requires_executable_peak_and_survives_restart(self):
        self.observe(1, "BUY")
        self.observe(2, bid="50000", depth="0")
        report = self.observe(3, bid="49750")
        self.assertEqual(report["arms"]["adaptive"]["sells"], 0)
        self.store = AdaptiveStore(self.directory)
        self.assertEqual(self.store.initialize()[0], self.config)
        report = self.observe(4, bid="49650")
        self.assertEqual(report["arms"]["current"]["sells"], 0)
        self.assertEqual(report["arms"]["adaptive"]["sells"], 1)
        trade = next(t for t in report["trades"] if t["arm"] == "adaptive")
        replay = read_adaptive_replay(trade["trade_id"], self.directory)
        self.assertEqual(len(replay), 4)
        self.assertIsNone(replay[1]["net_usdt"])
        self.assertEqual(trade["peak_net_usdt"], replay[2]["net_usdt"])
        self.assertEqual(Decimal(trade["realized_usdt"]), Decimal(replay[-1]["net_usdt"]))
        self.assertGreater(Decimal(trade["realized_usdt"]), 0)

    def test_risk_and_order_caps_are_independent_and_persist_until_midnight(self):
        first = self.observe(1, "BUY")
        fill = first["decisions"][0]
        self.assertLessEqual(Decimal(fill["quantity"]) * Decimal(fill["price"]), 8)
        self.observe(2, "SELL")
        self.observe(5, "BUY")
        self.observe(6, "SELL")
        summary = self.observe(10, "BUY")
        for arm in summary["arms"].values():
            self.assertEqual((arm["daily_buys"], arm["buys"]), (2, 2))
        start = datetime.fromtimestamp(_START / 1000, JAKARTA)
        midnight = 1440 - start.hour * 60 - start.minute
        summary = self.observe(midnight, "BUY")
        for arm in summary["arms"].values():
            self.assertEqual((arm["daily_buys"], arm["buys"]), (1, 3))

    def test_daily_loss_blocks_reentry_after_a_gap_without_a_fresh_candle(self):
        self.observe(1, "BUY")
        now = _START + 2 * _MINUTE
        self.store.observe(self.config, _quote("40999", "41000", now), now, (None, "HOLD"), None, None)
        report = self.observe(3, "BUY")
        for arm in report["arms"].values():
            self.assertEqual((arm["buys"], arm["sells"], arm["daily_loss_halts"]), (1, 1, 1))
        self.assertEqual(report["missing_context_samples"], 1)

    def test_trend_filter_duplicates_stale_book_and_blocked_timed_exit(self):
        self.observe(1, block="trend_down")
        self.observe(1, "BUY")
        now = _START + 2 * _MINUTE
        self.store.observe(self.config, _quote("49000", "49001", now - 20000), now, (now, "BUY"), None, None)
        self.observe(3, "BUY")
        waiting = self.observe(18, depth="0")
        self.assertEqual(waiting["quote_samples"], 3)
        self.assertTrue(waiting["arms"]["current"]["pending_exit"])
        report = self.observe(19)
        for arm in report["arms"].values():
            self.assertEqual((arm["buys"], arm["sells"], arm["skipped_buys"]), (1, 1, 1))
            self.assertIsNone(arm["open_position_ms"])
        self.assertEqual(self.store.report(self.config.ends_ms)["status"], "incomplete")

    async def test_real_entry_path_uses_final_bars_and_one_book_for_both_arms(self):
        directory = self.directory / "worker"
        store = AdaptiveStore(directory)
        with (
            patch("bot.adaptive_paper.load_training_bars", AsyncMock(return_value=_history(112))) as history,
            patch("bot.adaptive_paper._now_ms", return_value=_START),
        ):
            config, model = await _prepare(None, directory, store)
            self.assertEqual((config.order_limit, config.max_daily_loss), (8, 1))
            self.assertEqual(config.ends_ms - config.started_ms, 10 * 86_400_000)
            self.assertEqual((config, model), await _prepare(None, directory, store))
            history.assert_awaited_once()
        now = _START + 5 * _MINUTE
        bars = [
            Candle(now + (i - 100) * 300000, now + (i - 99) * 300000 - 1, Decimal(price))
            for i, price in enumerate([90] * 35 + _SIGNAL)
        ]
        books = AsyncMock()
        books.quote.return_value = _quote("109.99", "110", now)
        with (
            patch("bot.adaptive_paper.fetch_candles", AsyncMock(return_value=bars)),
            patch("bot.adaptive_paper._now_ms", return_value=now),
        ):
            await _observe_once(None, AdaptiveFeed(), books, store, config, model)
        books.quote.assert_awaited_once()
        report = store.report(now)
        self.assertEqual(report["status"], "running")
        self.assertEqual([d["action"] for d in report["decisions"]], ["BUY", "BUY"])
        self.assertEqual(len(report["trades"]), 2)
