"""Isolated USDT scanner renewal, paired research and pending diagnostic receipts."""

import os
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from bot.buy_diagnostics import Observations
from bot.combined_scan import publish
from bot.diagnostic_monitor import _ingest, _next_snapshot
from bot.full_scanner import _observe
from bot.full_scanner_store import FullScannerStore
from bot.horizon_paper import HorizonPaper
from bot.paper180 import Paper180
from bot.scanner_lifecycle import renewal_at
from bot.scanner_strategy import Scanner
from tests.test_buy_diagnostics import _BUY, _OPEN, _START, _bid


DAY = 86_400_000


class ScannerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.store = FullScannerStore(self.directory)
        self.cfg = self.store.initialize(_START)
        mode = patch.dict(os.environ, LIVE_CONTINUOUS_SCAN="on")
        mode.start()
        self.addCleanup(mode.stop)

    def test_renew_only_once_and_catch_up_on_restart(self):
        due = self.cfg.ends_ms - DAY
        self.assertEqual(renewal_at(self.cfg), due)
        self.assertEqual(self.store.initialize(due - 1), self.cfg)
        self.store.observe(self.cfg, _OPEN, {}, [], [], {})
        old = self.store.report(_OPEN)
        updated = self.store.renew(self.cfg, due)
        self.assertEqual(updated, replace(self.cfg, ends_ms=self.cfg.ends_ms + 10 * DAY))
        self.assertEqual(self.store.renew(self.cfg, due), updated)
        self.assertEqual(self.store.initialize(due), updated)
        self.assertEqual(self.store.report(_OPEN), dict(old, ends_ms=updated.ends_ms))
        self.assertEqual(self.store.report(due)["status"], "stale")
        after_gap = FullScannerStore(self.directory).initialize(due + 21 * DAY)
        self.assertEqual(after_gap, replace(self.cfg, ends_ms=self.cfg.ends_ms + 30 * DAY))
        self.assertEqual(self.store.report(due)["quote_samples"], 1)
        with self.assertRaises(ValueError):
            self.store.renew(replace(after_gap, order_limit=Decimal("8.01")), after_gap.ends_ms)

    def test_fixed_mode_stays_finished(self):
        with patch.dict(os.environ, LIVE_CONTINUOUS_SCAN="off"):
            self.assertIsNone(renewal_at(self.cfg))
            self.assertEqual(self.store.initialize(self.cfg.ends_ms + DAY), self.cfg)
            self.assertEqual(self.store.report(self.cfg.ends_ms)["status"], "finished")

    async def test_running_loop_renews_before_it_scores_and_publishes(self):
        now = self.cfg.ends_ms - DAY
        feed = SimpleNamespace(config=self.cfg, pairs={}, tickers={}, selected=[], standby=[],
                               snapshot=AsyncMock(return_value=({}, {}, {"reason": None})))
        bank = SimpleNamespace(scanner=Scanner(self.cfg, {}), sync=Mock(), cutoff=_START, pending={})
        with patch("bot.full_scanner._now_ms", return_value=now):
            await _observe(feed, bank, self.store)
        self.assertEqual(feed.config, bank.scanner.config)
        self.assertEqual(feed.config.ends_ms, self.cfg.ends_ms + 10 * DAY)
        report = self.store.report(now)
        self.assertTrue(report["coverage"]["continuous_scan"])
        self.assertEqual(report["coverage"]["renew_at_ms"], now + 10 * DAY)
        self.assertEqual(report["coverage"]["cutoff_ms"], _START)

    def test_paired_stores_retain_original_start_settings_and_samples(self):
        t = self.cfg.ends_ms - DAY
        new = self.store.renew(self.cfg, t)
        for paired in (HorizonPaper(self.directory), Paper180(self.directory)):
            paired.observe(self.cfg, _OPEN, {}, {}, [], [], {})
            with self.assertRaises(ValueError):
                paired.observe(replace(new, fee_rate=Decimal(".01")), t, {}, {}, [], [], {})
            with self.assertRaises(ValueError):
                paired.observe(replace(new, ends_ms=new.ends_ms + 1), t, {}, {}, [], [], {})
            paired.observe(new, t, {}, {}, [], [], {})
            view = paired.report(t)
            self.assertEqual((view["started_ms"], view["ends_ms"]), (_OPEN, new.ends_ms))
            self.assertEqual((view["quote_samples"], view["fee_bps"]), (2, str(new.fee_rate * 10_000)))
            with self.assertRaises(ValueError):
                paired.observe(self.cfg, t + 1, {}, {}, [], [], {})

    def test_diagnostic_monitor_keeps_identity_and_settles_pending_labels(self):
        store = Observations(self.directory / "observations.db")
        due = self.cfg.ends_ms - DAY
        stamp = due // 300_000 * 300_000 - 290_000
        row = dict(_BUY, signal_ms=stamp - 10_001, observed_ms=stamp)
        publish(self.directory, self.cfg, stamp, [row], {})
        store.record(self.cfg, stamp, [row], self.directory)
        store.record(self.cfg, stamp + 60_000, [], self.directory)
        updated = self.store.renew(self.cfg, due)
        publish(self.directory, self.cfg, due, [], {})
        self.assertIsNone(_next_snapshot(self.directory, stamp, due))
        publish(self.directory, updated, due + 1, [], {"cutoff_ms": _START})
        self.assertEqual(_ingest(store, self.directory, stamp, due + 1), (due + 1, []))
        ready = stamp + 15 * 60_000
        store.mark(ready, _bid(ready))
        with closing(store.connect()) as db:
            period, started, end = db.execute("SELECT period,started,ends FROM monitor").fetchone()
            self.assertEqual((period, started, end), (self.cfg.started_ms, stamp, updated.ends_ms))
            self.assertEqual(db.execute("SELECT status FROM outcomes WHERE minutes=15").fetchone()[0], "measured")
