import tempfile
import unittest
from pathlib import Path

from bot import live_insights as insights, live_opportunity
from bot.live_store import LiveStore
from tests.test_live_opportunity import _NOW, _BOOK, _CANDLES, _SETTINGS, _bars


class LiveInsightsTests(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.root = Path(sandbox.name)
        self.live = LiveStore(self.root / "live.db")
        self.live.initialize()
        self.live.update_activity("waiting", "", _NOW)

    def test_read_only_report_and_expiry(self):
        self.assertEqual(insights.read_insights(self.root, now_ms=_NOW)["status"], "waiting")
        self.assertFalse((self.root / insights._FILE).exists())
        before = self.live.path.read_bytes()
        insights.initialize(self.root, self.live, _NOW - 1)
        cutoff = insights._midnight(_NOW)
        model = live_opportunity.train(_bars(end=cutoff), cutoff)
        insights.observe(self.root, self.live, _SETTINGS, _NOW, _BOOK, _CANDLES, model)
        insights.initialize(self.root, self.live, _NOW + 1)
        insights.observe(self.root, self.live, _SETTINGS, _NOW, _BOOK, [], None)
        report = insights.read_insights(self.root, now_ms=_NOW + 1)
        self.assertEqual(report["status"], "running")
        self.assertEqual(report["started_ms"], _NOW - 1)
        self.assertTrue(report["equity"]["fresh"])
        self.assertEqual(report["market"]["regime"], "sideways")
        self.assertEqual(report["opportunity"]["neighbors"], 25)
        expired = insights.read_insights(self.root, now_ms=_NOW + 46_000)
        self.assertEqual(expired["status"], "stale")
        self.assertIsNone(expired["market"])
        self.assertIsNone(expired["opportunity"])
        self.assertIsNone(expired["equity"]["change_usdt"])
        self.assertEqual(self.live.path.read_bytes(), before)

    def test_missing_history_or_feed_does_not_block_equity(self):
        insights.initialize(self.root, self.live, _NOW)
        insights.observe(self.root, self.live, _SETTINGS, _NOW, _BOOK, [], None)
        report = insights.read_insights(self.root, now_ms=_NOW)
        self.assertTrue(report["equity"]["fresh"])
        self.assertIsNone(report["market"])
        insights.observe(self.root, self.live, _SETTINGS, _NOW + 1, _BOOK, _CANDLES, None)
        report = insights.read_insights(self.root, now_ms=_NOW + 1)
        self.assertEqual(report["equity"]["snapshot_ms"], _NOW)
        self.assertIsNone(report["opportunity"]["probability"])
        self.assertEqual(report["market"]["signal"], "HOLD")
