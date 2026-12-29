"""Isolated fixtures for the dashboard-only Turbo veto comparison."""

import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from bot import buy_selection, profit_evaluation, turbo_veto
from bot.live_store import LiveStore


MIDNIGHT = int(datetime(2026, 12, 27, 17, tzinfo=timezone.utc).timestamp() * 1000)
NOW = MIDNIGHT + 3600000


class VetoReportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        env = patch.dict(os.environ, PROFIT_DIR=str(root))
        env.start()
        self.addCleanup(env.stop)
        self.store = LiveStore(root/"live.db")
        self.db = sqlite3.connect(self.store.path, isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.execute(buy_selection.SCHEMA)
        self.prices = sqlite3.connect(root/"performance.db", isolation_level=None)
        self.addCleanup(self.prices.close)
        self.prices.executescript(profit_evaluation.SCHEMA)
        self.prices.execute("INSERT INTO run VALUES(1,?,'0.004044','0.001')", (MIDNIGHT,))

    def check(self, index, passed, short=False, long=False, *, signal=None):
        if signal is None:
            signal = MIDNIGHT - 1 + index * 60000
        market = f"PAIR{index}/USDT"
        payload = dict(paired=dict(passed=passed))
        for key, veto in (("m3", short), ("m5", long)):
            if veto is not None:
                payload[key] = dict(veto=veto)
        self.db.execute("INSERT INTO multi_buy_checks VALUES (?,?,?,?,?,?,?,?,?)",
                        (signal, market, 1, signal+1000, "Early Breakout", "rejected",
                         "AI Turbo 3/5", "example", json.dumps(payload)))
        return signal, market

    def label(self, key, minutes, net, *, delay=0, state="measured", observed_offset=500):
        signal, market = key
        observed = signal + observed_offset
        due = observed + minutes * 60000
        source = {3: "3m", 5: "1m", 15: "5m"}[minutes]
        entry = json.dumps(dict(ask="1", order_limit_usdt="8", ask_volume_usdt="100",
                                quantity="7.92", fee="0.004044", slip="0.001"))
        self.prices.execute("""INSERT INTO samples
            (source,signal,market,kind,observed,due,entry,cell,cost,measured,net,state)
            VALUES(?,?,?,1,?,?,?,'2.1.1',110,?,?,?)""",
                            (source, signal, market, observed, due, entry, due+delay, net, state))

    def groups(self, now=NOW):
        data = turbo_veto.report(self.store, now)
        return data, {g["id"]: g for g in data["groups"]}

    def test_veto_overlap_and_legacy_exit_are_distinct_from_approval(self):
        for key, early, late in (
            (self.check(0, False), -.10, .21),
            (self.check(1, True, True, None), .10, -.04),
            (self.check(2, False, False, True), .03, .08),
            (self.check(3, True), 0, .02),
            (self.check(4, False, None, False), .01, .01),
            (self.check(5, True, False, None), .02, .03),
        ):
            self.label(key, 3, early)
            self.label(key, 5, late)
        data, groups = self.groups()
        self.assertEqual((data["status"], data["day"], data["total"]), ("running", "2026-12-28", 6))
        self.assertEqual((data["unknown"], data["blocked_after_pass"]), (2, 1))
        self.assertEqual(groups["paired"]["wins5"], 1)
        self.assertEqual(groups["paired"]["net"], -.10)
        self.assertEqual(groups["additional"]["net"], -.04)
        self.assertEqual(groups["both"]["wins"], 1)
        self.assertEqual(groups["neither"]["flat"], 1)
        self.assertEqual(groups["unknown"]["complete"], 2)

    def test_partial_late_and_mismatched_observations_do_not_imply_losses(self):
        one = self.check(1, False)
        self.label(one, 3, -.1)
        self.label(one, 5, -.1, state="missing")
        self.label(one, 15, .3)
        two = self.check(2, False)
        self.label(two, 3, .1, delay=30001)
        self.label(two, 5, -.1)
        three = self.check(3, False)
        self.label(three, 3, .04)
        self.label(three, 5, .10, observed_offset=501)
        four = self.check(58, False)
        self.label(four, 3, -.1)
        self.label(four, 5, -.2)
        _, groups = self.groups()
        g = groups["paired"]
        self.assertEqual((g["count"], g["count3"], g["count5"]), (4, 1, 1))
        self.assertEqual((g["complete"], g["losses"], g["net"]), (0, 0, None))

    def test_midnight_boundary_future_checks_and_cache(self):
        self.check(0, True, signal=MIDNIGHT-60001)
        self.check(1, True, signal=MIDNIGHT-1)
        self.check(2, True, signal=NOW-1)
        data, _ = self.groups()
        self.assertEqual(data["total"], 1)
        data["groups"][0]["count"] = 123
        self.assertEqual(self.groups()[1]["paired"]["count"], 0)
        self.assertEqual(self.groups(NOW+11000)[0]["total"], 2)
        self.assertEqual(self.groups(NOW)[0]["total"], 1)
        self.assertEqual(self.groups(MIDNIGHT+86400000)[0]["status"], "waiting")

    def test_no_paired_forecast_does_not_enter_the_report(self):
        self.check(1, False)
        self.db.execute("UPDATE multi_buy_checks SET forecasts=?", (json.dumps(dict(m3=dict(veto=True))),))
        data, _ = self.groups()
        self.assertEqual((data["total"], data["status"]), (0, "waiting"))

    def test_missing_entry_quantity_excludes_labels_but_preserves_veto_counts(self):
        key = self.check(1, False)
        self.label(key, 3, .1)
        self.label(key, 5, .1)
        self.prices.execute("UPDATE samples SET entry=json_remove(entry,'$.quantity')")
        _, groups = self.groups()
        self.assertEqual((groups["paired"]["count"], groups["paired"]["complete"]), (1, 0))

    def test_unavailable_prices_preserve_check_counts_without_creating_a_database(self):
        self.check(1, False, True)
        missing = self.store.path.parent/"absent"
        with patch.dict(os.environ, PROFIT_DIR=str(missing)):
            data, groups = self.groups()
        self.assertEqual(data["status"], "unavailable")
        self.assertEqual(groups["both"]["count"], 1)
        self.assertIsNone(groups["both"]["net"])
        self.assertFalse(missing.exists())
