import json
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

from bot.adaptive_paper import AdaptiveFeed
from bot.aggressive_paper_market import PaperMarkets
from bot.hold_model import train
from bot.hold_store import HoldStore
from bot.hold_trial import _observe_once, _prepare, read_hold_report
from tests.test_hold_arms import _assessment
from tests.test_hold_model import _CONFIG, _START, _candles, _history
from tests.test_quote_paper import _quote


_NOW = _START + 300_000
_MODEL = {"status": "ready", "samples": 99, "cutoff_ms": _START - 1}


def _arm(report, minutes, trend="strict", ai=False):
    return next(a for a in report["arms"] if (a["hold_minutes"], a["trend"], a["ai"]) == (minutes, trend, ai))


class HoldTrialTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = HoldStore(self.root)
        self.store.initialize()

    def tick(self, now, signal="HOLD", *, blocked=None, forecast=None, context=True, price="49000", book=None):
        return self.store.observe(
            _CONFIG, book or _quote(price, price, now), now,
            (now - 1, signal), blocked, forecast, has_context=context,
        )

    def test_new_trial_and_immutable_restart(self):
        self.assertIsNone(read_hold_report(self.root, now_ms=_NOW))
        with self.assertRaises(ValueError):
            self.store.freeze(_CONFIG, dict(_MODEL, cutoff_ms=_NOW))
        self.store.freeze(_CONFIG, _MODEL)
        self.assertEqual(self.store.report(_START)["status"], "waiting")
        self.tick(_NOW, blocked="trend_down", forecast=_assessment(_NOW - 1))
        restarted = HoldStore(self.root)
        self.assertEqual(restarted.initialize(), (_CONFIG, _MODEL))
        self.assertEqual(restarted.freeze(replace(_CONFIG, order_limit=Decimal(5)), _MODEL), (_CONFIG, _MODEL))
        self.tick(_NOW, "BUY")
        self.tick(_NOW - 10, "BUY")
        self.tick(_NOW + 20000, "BUY", book=_quote("49000", "49000", _NOW))
        report = restarted.report(_NOW + 10000)
        self.assertEqual((len(report["arms"]), report["quote_samples"], report["buy_signals"]), (16, 1, 1))
        decision, = report["decisions"]
        self.assertEqual((decision["bought"], decision["blocked_trend"], decision["blocked_ai"]), (6, 8, 2))
        self.assertIsNone(_arm(report, 15)["net_usdt"])
        self.assertLess(Decimal(_arm(report, 30, "dynamic", True)["delta_net_usdt"]), 0)
        self.assertEqual(_arm(report, 15, "dynamic", True)["blocked_ai"], 1)
        self.assertEqual(restarted.report(_NOW + 100000)["status"], "stale")

    def test_shared_book_and_net_delta_at_different_exits(self):
        self.store.freeze(_CONFIG, _MODEL)
        self.assertEqual(self.tick(_NOW, "BUY"), _NOW + 900000)
        third = _NOW + 900000
        # Without current candles, existing positions must still exit on time.
        self.tick(third, price="50000", context=False)
        report = self.store.report(third)
        self.assertEqual(report["missing_context_samples"], 1)
        baseline = _arm(report, 15)
        self.assertTrue(baseline["baseline"])
        self.assertEqual((baseline["completed_trades"], baseline["wins"]), (1, 1))
        self.assertGreater(Decimal(baseline["fees_usdt"]), 0)
        self.assertEqual(_arm(report, 120)["open_position_ms"], _NOW)
        self.assertIsNone(_arm(report, 120)["realized_usdt"])
        self.tick(third + 300000, "SELL", price="49100")
        report = read_hold_report(self.root, now_ms=third + 300000)
        long = _arm(report, 120)
        # Remaining BTC dust is marked again on the shared ending quote.
        current = _arm(report, 15)
        self.assertEqual(current["realized_usdt"], baseline["realized_usdt"])
        self.assertNotEqual(current["net_usdt"], baseline["net_usdt"])
        self.assertEqual((long["wins"], long["completed_trades"]), (0, 1))
        self.assertEqual(Decimal(long["delta_net_usdt"]), Decimal(long["net_usdt"]) - Decimal(current["net_usdt"]))
        self.assertEqual(Decimal(_arm(report, 15, ai=True)["delta_net_usdt"]), -Decimal(current["net_usdt"]))
        self.assertEqual(self.store.report(_CONFIG.ends_ms)["status"], "incomplete")

    def test_every_arm_stops_opening_in_final_two_hours(self):
        self.store.freeze(_CONFIG, _MODEL)
        at = _CONFIG.ends_ms - 3600000
        self.tick(at, "BUY", forecast=_assessment(at - 1))
        report = self.store.report(at)
        self.assertEqual(report["decisions"][0]["blocked_risk"], 16)
        self.assertTrue(all(a["buys"] == 0 for a in report["arms"]))

    async def test_real_model_on_fresh_crossover_and_single_result_after_refresh(self):
        model = json.loads(json.dumps(train(_history(), _START)))
        self.store.freeze(_CONFIG, model)
        self.assertEqual(await _prepare(None, self.root, self.store), (_CONFIG, model))
        bars = _candles([100] * 99 + [105])
        at = bars[-1].close_time + 1
        feed = AdaptiveFeed()
        await feed.refresh(None, at, fetch=AsyncMock(return_value=bars))
        books = AsyncMock(spec=PaperMarkets)
        books.quote.return_value = _quote("104.99", "105", at)
        with patch("bot.hold_trial._now_ms", return_value=at):
            await _observe_once(None, feed, books, self.store, _CONFIG, model)
        self.store.observe(_CONFIG, _quote("105", "105", at + 15000), at + 15000,
                           (at - 1, "BUY"), None, None, has_context=True)
        report = self.store.report(at + 15000)
        self.assertEqual((report["quote_samples"], report["buy_signals"]), (2, 1))
        decision, = report["decisions"]
        self.assertEqual(set(decision["horizons"]), {"15", "30", "60", "120"})
        self.assertEqual(decision["horizons"]["15"]["neighbors"], 25)
        self.assertNotIn("normalized_examples", json.dumps(report, allow_nan=False))
