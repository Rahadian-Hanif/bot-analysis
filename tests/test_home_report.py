"""WIB dashboard over isolated decision records and measured quote fixtures."""

import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from bot import buy_selection, home_live, home_quotes, home_report, profit_evaluation
from bot.live_store import LiveStore

MIDNIGHT = int(datetime(2026, 12, 28, 17, tzinfo=timezone.utc).timestamp()) * 1000
NOW = MIDNIGHT + 600000


class HomeReportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        flags = patch.dict(os.environ, PROFIT_DIR=tmp.name, LIVE_HOME_CONTINUATION="additional",
                           LIVE_HOME_EXIT="tighten")
        flags.start()
        self.addCleanup(flags.stop)
        self.store = LiveStore(root / "live.db")
        self.db = sqlite3.connect(self.store.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.execute(buy_selection.SCHEMA)
        self.db.execute(home_live.SCHEMA)
        self.db.execute("""CREATE TABLE multi_orders(
            signal_ms INTEGER, side TEXT, filled_day TEXT, executed_qty TEXT, created_ms INTEGER)""")
        self.prices = sqlite3.connect(root / "performance.db", isolation_level=None)
        self.addCleanup(self.prices.close)
        self.prices.executescript(profit_evaluation.SCHEMA)
        self.prices.execute("INSERT INTO run VALUES(1,?,'.004044','.001')", (MIDNIGHT,))

    def save(self, minute, *, aligned=30, **changes):
        signal = MIDNIGHT + minute * 60000 - 1
        observed = signal + 8001
        market = f"T{minute+10}/USDT"
        f = dict(close_ms=(signal+1)//300000*300000-1, phase="continuation", change=.7, volume=4.,
                 momentum=1., acceleration=.8, growth=2., volatility=1., momentum15=2.,
                 high_gap=.1, volume_accel=.1, persistence=2)
        q = dict(market=market, kind=1, signal=signal, observed_ms=observed, expires_ms=observed+5000,
                 ask="1.01", bid="1.009", quantity="7.842", ask_volume_usdt="90", order_limit_usdt="8",
                 fee="0.004044", slip="0.001", cost_bps=114., extra=False, features=f,
                 training=dict(cutoff=signal, trained=800, aligned=aligned, markets=60),
                 prediction=dict(n=22, aligned=13, local=3, recovery_n=0, probability=.04, ready=False,
                                 unsafe="private"))
        q.update(changes)
        self.db.execute("INSERT INTO multi_buy_checks VALUES(?,?,?,?,?,?,?,?,?)", (
            signal, market, 1, signal+500, "Early Breakout", "rejected", "AI", "x", json.dumps(dict(home=q))))
        return q

    def label(self, q, source, net, *, kind=1, offset=0, cap="8", late=0):
        observed = q["observed_ms"]+offset
        due = observed + (180000 if source in ("3m", "decision3") else 300000)
        raw = json.dumps(dict(q, order_limit_usdt=cap, observed_ms=observed))
        self.prices.execute("""INSERT INTO samples
            (source,signal,market,kind,observed,due,entry,cell,cost,measured,net,state)
            VALUES(?,?,?,?,?,?,?,'1.1.1',114,?,?,'measured')""",
            (source, q["signal"], q["market"], kind, observed, due, raw, due+late, net))

    def read(self, now=NOW):
        return home_report.report(self.store, now)

    def test_snapshot_cannot_extend_lifetime_of_home_evidence(self):
        self.save(9, training=dict(trained=90, aligned=40, markets=12,
                                   cutoff=NOW-60001, latest=NOW-721000))
        self.assertEqual(self.read()["status"], "unavailable")

    def test_different_entry_size_cannot_count_as_a_win(self):
        q = self.save(0)
        self.label(dict(q, quantity="6"), "decision3", .12)
        self.assertEqual(self.read()["results"][0]["wins"], 0)

    def test_scanner_comparison_excludes_legacy_quantity_and_changed_cost(self):
        q = self.save(0)
        self.label(q, "decision3", .12)
        self.label(q, "decision5", .12)
        legacy = q.copy()
        del legacy["quantity"]
        self.label(legacy, "3m", .1)
        self.label(dict(q, fee=".0001"), "1m", .2)
        self.assertEqual([r["scanner_count"] for r in self.read()["results"]], [0, 0])

    def test_qualifying_does_not_imply_fill(self):
        first = self.save(0, extra=True)
        self.save(1, extra=True)
        self.save(2, prediction=dict(n=30, aligned=30, markets=9, hours=6, latest=MIDNIGHT+60000,
                                     local=3, ready=True, unsafe="private"))
        self.db.execute("INSERT INTO multi_home_entries VALUES (?,1,1,32,.12,?)", (first["signal"], NOW-500))
        self.db.execute("INSERT INTO multi_orders VALUES (?,'BUY','2026-12-29','7',?)", (first["signal"], NOW-10000))
        data = self.read()
        self.assertEqual((data["day"], data["mode"], data["exit_mode"]), ("2026-12-29", "additional", "tighten"))
        self.assertEqual((data["extra"], data["filled"], data["shortened"]), (2, 1, 1))
        self.assertEqual((data["trained"], data["aligned"], data["markets"]), (800, 30, 60))
        self.assertEqual((data["recorded"], data["phases"]["continuation"]), (3, 3))
        self.assertEqual(data["latest"]["local"], 3)
        self.assertEqual(data["latest"]["latency_ms"], 8000)
        self.assertNotIn("private", json.dumps(data, allow_nan=False))
        self.assertEqual(data["status"], "running")

    def test_four_hours_and_legacy_records_do_not_claim_readiness(self):
        self.save(8, aligned=150, prediction=dict(n=32, aligned=32, markets=9, hours=4,
                                                 latest=NOW-180000, ready=False))
        data = self.read()
        self.assertEqual(data["status"], "warming")
        self.assertEqual((data["latest"]["markets"], data["latest"]["hours"]), (9, 4))
        self.assertTrue(data["latest"]["fresh"])
        self.save(9, aligned=150)
        self.assertEqual(self.read(NOW+10000)["status"], "warming")

    def test_cache_cannot_renew_expiring_local_evidence(self):
        self.save(9, aligned=150, prediction=dict(n=32, aligned=32, markets=9, hours=6,
                                                 latest=NOW-720000, ready=True))
        self.assertEqual(self.read()["status"], "running")
        data = self.read(NOW+1)
        self.assertEqual(data["status"], "warming")
        self.assertFalse(data["latest"]["fresh"])
        self.assertFalse(data["latest"]["ready"])

    def test_paired_subset_same_kind_and_time_of_decision(self):
        a, b, c = self.save(0), self.save(1), self.save(2)
        self.label(a, "3m", .2, offset=-6000)
        self.label(a, "decision3", -.1)
        self.label(a, "decision5", -.2, offset=-999)
        self.label(b, "3m", -.3, kind=3)
        self.label(b, "decision3", .3)
        self.label(b, "decision5", .9, late=30001)
        self.label(c, "decision3", -.9, cap="6")
        self.label(c, "decision5", -.1)
        self.label(c, "1m", -.1, cap="6")
        short, long = self.read()["results"]
        self.assertEqual((short["count"], short["wins"], short["missing"]), (2, 1, 1))
        self.assertAlmostEqual(short["net"], .2)
        self.assertEqual((short["scanner_count"], short["scanner_net"], short["matched_net"]), (1, .2, -.1))
        self.assertEqual((long["count"], long["wins"], long["missing"]), (1, 0, 2))
        self.assertIsNone(long["scanner_net"])

    def test_pending_missing_without_backfill_or_lookahead(self):
        self.save(0)
        q = self.save(6)
        self.label(q, "decision3", .03)
        self.label(q, "decision5", .05)
        home_quotes.capture(self.prices, [self.save(9, aligned=2)])
        data = self.read()
        self.assertEqual(data["status"], "warming")
        short, long = data["results"]
        self.assertEqual((short["count"], short["pending"], short["missing"]), (1, 1, 1))
        self.assertEqual((long["count"], long["pending"], long["missing"]), (0, 2, 1))
        self.assertIsNone(long["net"])

    def test_cache_cutoff_midnight_flags_and_unavailable_volume(self):
        self.save(-1)
        self.save(0)
        self.save(1, expires_ms=MIDNIGHT+68000)
        self.save(10)
        self.assertEqual(self.read()["recorded"], 1)
        self.assertEqual(self.read(NOW+12000)["recorded"], 2)
        self.assertEqual(self.read()["recorded"], 1)
        self.assertEqual(self.read(NOW+900000)["status"], "unavailable")
        self.assertEqual(self.read(MIDNIGHT+86400000)["recorded"], 0)
        with patch.dict(os.environ, LIVE_HOME_CONTINUATION="off"):
            self.assertIsNone(self.read())
        absent = self.store.path.parent/"absent"
        with patch.dict(os.environ, PROFIT_DIR=str(absent), LIVE_HOME_EXIT="off"):
            data = self.read()
            self.assertEqual((data["status"], data["exit_mode"], data["recorded"]), ("unavailable", "observe", 1))
            self.assertFalse(absent.exists())
