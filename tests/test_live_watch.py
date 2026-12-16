import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from bot import live_watch
from bot.config import Settings
from bot.live_store import LiveDecision, LiveStore
from tests.test_timed_exit_paper import _book


_SIGNAL = 1_800_000_000_000 - 1


class LiveWatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.live = LiveStore(self.root / "live.db")
        self.live.initialize()
        env = patch.dict(os.environ, LIVE_SCALPING_PILOT="collect", LIVE_DB_PATH=str(self.live.path),
                         RESEARCH_DIR=str(self.root))
        env.start()
        self.addCleanup(env.stop)
        self.settings = Settings.from_env()
        self.live.set_settings(True, Decimal(8), _SIGNAL - 10000, max_daily_buy_orders=15)
        self.live.update_activity("waiting", "Pilot", _SIGNAL)
        self.started = _SIGNAL - 10

    def tick(self, now, stamp=_SIGNAL, signal="HOLD", trend=True, block=None, book=None):
        with patch.object(self.live, "_write", side_effect=AssertionError):
            live_watch.observe(self.root, self.live, self.settings, now, book or _book(now, "45000"),
                               (stamp, signal), trend, block)
            return self.report(now)

    def report(self, now):
        return live_watch.read_watch_report(self.live, self.settings, self.root, now_ms=now)

    def test_forward_only_monitor_preserves_live_ledger_and_marks_missing_candle(self):
        before = self.live.path.read_bytes()
        self.assertEqual(self.report(_SIGNAL)["status"], "waiting")
        live_watch.initialize(self.root, self.live, self.started)
        r = self.tick(_SIGNAL + 1000, block="trend_down", trend=False)
        self.assertEqual(r["tracker"]["last_buy"]["action"], "SKIP")
        self.assertEqual(r["tracker"]["counts"]["trend_down"], 1)
        self.assertEqual(r["risk"]["max_daily_buy_orders"], 2)
        self.assertEqual(r["risk"]["configured_max_daily_buy_orders"], 15)
        self.assertEqual(r["exits"]["positions"], 0)
        self.tick(_SIGNAL + 2000, signal="BUY")
        self.assertEqual(live_watch.initialize(self.root, self.live, _SIGNAL + 30000), self.started)
        self.assertEqual(self.report(_SIGNAL + 65000)["status"], "stale")
        r = self.tick(_SIGNAL + 601000, stamp=_SIGNAL + 600000)
        self.assertEqual(r["tracker"]["counts"], {"candles": 3, "buy_signals": 1, "trend_down": 1, "missing": 1})
        self.assertEqual([e["action"] for e in r["tracker"]["rows"]], ["HOLD", "UNKNOWN", "SKIP"])
        self.assertEqual(self.live.path.read_bytes(), before)

    def test_worker_decision_replaces_inference_and_updates_after_fill(self):
        live_watch.initialize(self.root, self.live, self.started)
        r = self.tick(_SIGNAL + 1000, block="trend_unavailable", trend=None)
        self.assertEqual(r["tracker"]["last_buy"]["action"], "UNKNOWN")
        r = self.tick(_SIGNAL + 2000, signal="BUY")
        self.assertEqual(r["tracker"]["last_buy"]["action"], "WAIT")
        order = self.live.claim_order(
            side="BUY", candle_close=_SIGNAL, created_ms=_SIGNAL+3000, price=Decimal(45000),
            quantity=Decimal("0.00017"), expected_revision=self.live.snapshot().revision,
            decision=LiveDecision(_SIGNAL, "BUY", "BUY", "BUY pilot."),
        )
        r = self.report(_SIGNAL + 4000)
        row, = r["tracker"]["rows"]
        self.assertEqual((row["source"], row["reason"], row["order_status"]), ("worker", "BUY pilot.", "pending"))
        self.assertNotIn(order.client_id, json.dumps(r))
        self.live.settle_order(order.client_id, status="expired", order_id="private-id", executed_qty=Decimal(0),
                               executed_quote=Decimal(0), commission_base=Decimal(0), commission_quote=Decimal(0))
        r = self.report(_SIGNAL + 5000)
        self.assertEqual(r["tracker"]["last_buy"]["order_status"], "expired")
        self.assertNotIn("private-id", json.dumps(r))

    def test_context_is_deduplicated_and_never_starts_shadow(self):
        old = _SIGNAL - 300000
        with closing(sqlite3.connect(self.root / "exit-trial.db")) as db, db:
            db.execute("CREATE TABLE quotes(observed_ms,signal_ms,signal,trend_up,trend_block)")
            for ms in (old + 1000, old + 16000, old + 400000):
                db.execute("INSERT INTO quotes VALUES(?,?,'HOLD',0,'trend_down')", (ms, old))
        live_watch.initialize(self.root, self.live, self.started)
        r = self.tick(_SIGNAL + 500, book=replace(_book(_SIGNAL, "45000"), quote_expires_ms=_SIGNAL))
        self.assertIsNone(r["last_poll_ms"])
        self.assertEqual(r["tracker"]["counts"]["candles"], 1)
        self.assertTrue(r["tracker"]["last_buy"]["reason"].startswith("Arsip pasar"))
        self.assertEqual(r["exits"]["positions"], 0)
        self.live.record_decision(LiveDecision(old, "BUY", "SKIP", "Biaya terlalu tinggi."))
        updated = self.report(_SIGNAL + 500)
        self.assertEqual(updated["tracker"]["last_buy"]["reason"], "Biaya terlalu tinggi.")
        self.assertEqual(updated["tracker"]["counts"]["trend_down"], 0)

    def test_no_alias_with_live_database(self):
        with self.assertRaises(ValueError):
            live_watch.initialize(self.root, LiveStore(self.root / "live-watch.db"), self.started)
