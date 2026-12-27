"""Synthetic observations and a disposable private ledger, never a live DB."""

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from unittest.mock import patch

from bot import adaptive_aggressive_store as store
from bot.adaptive_aggressive import advance
from bot.adaptive_aggressive_model import setup, train
from bot.buy_diagnostics import _SCHEMA
from tests.test_adaptive_aggressive_model import _SIGNAL, _bars, _BOOK, _PERIOD
from tests.test_adaptive_aggressive_portfolio import _book

NOW = _SIGNAL + 1_000
MARKET = "COIN/USDT"


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        flags = patch.dict(os.environ, ADAPTIVE_PAPER_DIR=folder.name,
                           LIVE_MULTI_COMBINED="on", LIVE_MULTI_AI_RISK="tiered")
        flags.start()
        self.addCleanup(flags.stop)
        self.config, self.state = store.initialize(NOW - 100_000)
        bars = _bars()
        features = setup(bars, _SIGNAL)
        raw = json.dumps(dict(features, trigger="Volume Spike", spread_pct=.05))
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(_SCHEMA)
            stamp = _SIGNAL - 9_000_000
            for i in range(15):
                db.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?)",
                           (i, _PERIOD, stamp, f"C{i}/USDT", 1, stamp + 1000,
                            '{"order_limit_usdt":"8"}', "rejected"))
                db.execute("INSERT INTO momentum_cases VALUES(?,?,NULL,0,?)", (i, raw, stamp + 61_000))
                db.execute("INSERT INTO outcomes VALUES(?,60,?,'measured',?,'1.02','0.1',NULL,NULL)",
                           (i, stamp + 3_601_000, stamp + 3_602_000))
            model = train(db, _PERIOD, _SIGNAL)
        self.report = dict(mode="combined", started_ms=_PERIOD, ends_ms=NOW + 86_400_000,
                           status="running", coverage=dict(ready=1, ticker_ms=NOW), markets=[],
                           last_observed_ms=NOW)
        self.packet = dict(now=NOW, signal=_SIGNAL, total=516, ready=516, patterns={MARKET: features},
                           candles={MARKET: bars}, model=model, report=self.report,
                           books={MARKET: replace(_BOOK, quote_expires_ms=NOW+10_000)}, feed_issue=None)

    def test_paired_ledger_restarts_no_duplicate_entry_and_no_replayed_close(self):
        state, decisions = advance(self.state, self.config, **self.packet)
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0]["budget"], "6")
        self.assertEqual((state["aggressive"]["buys"], state["baseline"]["buys"]), (1, 0))
        store.save(self.state, state, decisions)
        cfg, restored = store.initialize(NOW + 2_000)
        self.assertEqual((cfg, restored), (self.config, state))
        self.assertEqual(store.read_report(NOW + 2_000)["status"], "running")
        self.assertEqual(store.read_report(NOW + 46_000)["status"], "stale")
        second, again = advance(restored, cfg, **dict(self.packet, now=NOW + 2000))
        self.assertFalse(again)
        self.assertEqual(second["patterns"], 1)
        self.assertEqual(second["paired"], 1)
        with self.assertRaises(RuntimeError):
            store.save(self.state, state, decisions)
        with closing(sqlite3.connect(store.path())) as db:
            self.assertEqual(db.execute("select count(*) from fills").fetchone()[0], 1)

    def test_control_uses_admitted_current_scanner_and_same_ask(self):
        self.report["markets"] = [dict(market=MARKET, signal_ms=_SIGNAL, kind=1, signal="BUY",
            status="ready", trigger="SMA 5/13", exit_trained=True, admitted=True, horizon_minutes=30,
            trend_up=True, regime="bullish", volatility_ok=True, neighbors=25, probability=.8, wins=20,
            median_net_usdt=.1, estimated_net_usdt=.05, order_limit_usdt="8", reason="Uji")]
        state, _ = advance(self.state, self.config, **dict(self.packet, patterns={}, books={MARKET: _book(NOW)}))
        self.assertEqual(state["baseline"]["buys"], 1)
        self.assertEqual(state["baseline"], state["aggressive"])

    def test_no_one_sided_test_on_missing_data_or_old_signals(self):
        for override in (dict(model=None), dict(report=None), dict(books={}), dict(books={MARKET: _BOOK}),
                         dict(feed_issue="Offline"),
                         dict(now=NOW+61000), dict(report=dict(self.report, last_observed_ms=_SIGNAL))):
            state, decisions = advance(self.state, self.config, **dict(self.packet, **override))
            self.assertFalse(decisions)
            self.assertEqual(state["aggressive"]["buys"] + state["baseline"]["buys"], 0)

    def test_three_recent_losses_block_new_path(self):
        self.state["history"]["aggressive"] = [dict(market=MARKET, closed_ms=NOW-i,
            return_pct=-1., net_usdt=-.1) for i in range(1, 4)]
        state, decisions = advance(self.state, self.config, **self.packet)
        self.assertEqual(decisions[0]["risk"], "high")
        self.assertEqual(state["qualified"], 0)
        self.assertEqual(state["aggressive"]["buys"], 0)
