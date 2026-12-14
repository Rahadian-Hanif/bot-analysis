import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx

from bot.aggressive_paper import (
    _SignalFeed, _Frame, _config, _filters, _freeze_trial, _observe_market, _observe_pairs,
    read_aggressive_paper_report,
)
from bot.aggressive_paper_market import _quote_expiry
from bot.live_exchange import VenueError
from bot.live_worker import JAKARTA
from bot.strategy import Analysis
from tests.test_quote_paper import _quote


_START = 1_800_000_000_000
_CLOSE = _START + 900_000 - 1
_UP = Analysis("HOLD", Decimal(101), Decimal(100))
_BUY = Analysis("BUY", Decimal(101), Decimal(100))


class AggressivePaperTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.directory = Path(storage.name)
        with patch("bot.aggressive_paper._now_ms", return_value=_START - 1):
            self.trial = _freeze_trial(self.directory)
        starts, ends = self.trial["bounds_ms"][:2]
        self.config = _config(self.trial, starts, ends)

    def test_dashboard_contains_all_pairs_and_reports_cold_start_without_pnl(self):
        with patch("bot.aggressive_paper.freeze_filter_specs", return_value={
            "live-learning": {"status": "insufficient_samples"},
        }):
            _filters(self.directory, _START)
        report = read_aggressive_paper_report(self.directory, now_ms=_START)
        self.assertEqual(len(report["periods"]), 3)
        for boundary in self.trial["bounds_ms"][1:]:
            local = datetime.fromtimestamp(boundary / 1000, JAKARTA)
            self.assertEqual((local.hour, local.minute), (0, 0))
        pairs = {row["id"]: row for row in report["periods"][0]["experiments"]}
        self.assertEqual(len(pairs), 13)
        self.assertEqual(pairs["live-learning"]["status"], "insufficient_samples")
        self.assertTrue(all(row["arms"] is None for row in pairs.values()))
        self.assertEqual((report["order_limit_usdt"], report["max_daily_loss_usdt"]), ("8", "1"))

    def test_scalping_shorter_sma_keeps_same_trend_and_hold_limit(self):
        feed = _SignalFeed({"15m": _Frame(_CLOSE, _UP, _UP), "5m": _Frame(_CLOSE, _UP, _BUY)})
        pairs = _observe_pairs("BTC/USDT", feed, {}, _CLOSE + 1000, _START)
        current, aggressive = pairs["scalping"]
        self.assertEqual((current.signal, aggressive.signal, aggressive.admitted), ("HOLD", "BUY", True))
        self.assertEqual((current.hold_minutes, aggressive.hold_minutes), (15, 15))
        feed.confirmed.pop("15m")
        _, unconfirmed = _observe_pairs("BTC/USDT", feed, {}, _CLOSE + 1000, _START)["scalping"]
        self.assertEqual(unconfirmed.signal, "HOLD")

    async def test_same_meme_quote_covers_both_horizons(self):
        now = _CLOSE + 1000
        store = Mock()
        quote = _quote("0.1250", "0.1251", now)
        books = Mock(quote=AsyncMock(return_value=quote))
        feed = _SignalFeed({"15m": _Frame(_CLOSE, _BUY, _BUY), "5m": _Frame(_CLOSE, _BUY, _BUY)})
        with (
            patch("bot.aggressive_paper._now_ms", return_value=now),
            patch.object(_SignalFeed, "refresh", AsyncMock()),
        ):
            await _observe_market(None, "DOGE/USDT", feed, books, {}, store, self.config)
        books.quote.assert_awaited_once()
        _, shared_book, recorded, pairs = store.observe.call_args.args
        self.assertIs(shared_book, quote)
        self.assertEqual(recorded, now)
        self.assertEqual(set(pairs), {"doge-15", "doge-45"})
        self.assertEqual([arm.hold_minutes for arm in pairs["doge-45"]], [45, 45])

    def test_book_rejects_cached_prices_and_unverifiable_time(self):
        local_stamp = datetime.fromtimestamp(_START / 1000, tz=JAKARTA)
        invalid = httpx.Response(200, headers={"Date": format_datetime(local_stamp)})
        with self.assertRaises(VenueError):
            _quote_expiry(invalid, _START)
        utc_stamp = datetime.fromtimestamp(_START / 1000, tz=timezone.utc)
        stale = httpx.Response(200, headers={"Date": format_datetime(utc_stamp, usegmt=True), "Age": "15"})
        with self.assertRaises(VenueError):
            _quote_expiry(stale, _START)
        fresh = httpx.Response(200, headers={"Date": format_datetime(utc_stamp, usegmt=True), "Age": "0"})
        self.assertEqual(_quote_expiry(fresh, _START), _START + 10_000)
