"""End-to-end signal priority and read-only history, without an exchange connection."""

import json
import os
import tempfile
import unittest
from contextlib import closing
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from bot.buy_diagnostics import Observations
from bot.combined_scan import publish, read_report
from bot.surge_priority import SurgePriority
from bot.surge_report import report


_SIGNAL = 1_797_766_799_999
_NOW = _SIGNAL + 4000
_X = dict(trigger="SMA 9/21", momentum_5_pct=1.025, momentum_15_pct=2.189, accel_5_pp=2.15,
          volume_ratio=4.08, volume_3_ratio=13.74, spread_pct=.113)


def _row(name, passed=True):
    return dict(signal="BUY", trigger=_X["trigger"], market=name + "/USDT", status="ready",
                signal_ms=_SIGNAL, admitted=passed, bid="0.000887", ask="0.000888", order_limit_usdt="8",
                reason="OK" if passed else "Tren SMA 15 menit belum naik.")


class PriorityTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)
        self.diagnostics = self.directory / "observations.db"
        self.cfg = SimpleNamespace(started_ms=_NOW-86_400_000, ends_ms=_NOW+86_400_000,
                                   fee_rate=Decimal(".004"), slippage=Decimal(".001"))
        self.store = Observations(self.diagnostics)
        with closing(self.store.connect()) as db, db:
            db.execute("INSERT INTO monitor VALUES(1,?,?,?,?,?,?,?)", (
                self.cfg.started_ms, self.cfg.started_ms, self.cfg.ends_ms, ".004", ".001", _NOW, "[]"))
            for i in range(25):
                self.add_example(db, i+1, "P" + str(i) + "/USDT", _SIGNAL-1_500_000, .1 if i < 20 else -.04)
        self.engine = SurgePriority()
        self.rows = [_row("FOO"), _row("ZIL", False), _row("ALT")]
        for p in (patch.dict(os.environ, LIVE_SURGE_PRIORITY="on", DIAGNOSTICS_DIR=folder.name),
                  patch("bot.surge_model.signal_features", side_effect=lambda _, row:
                        {} if row["market"] == "FOO/USDT" else dict(_X))):
            p.start()
            self.addCleanup(p.stop)

    def add_example(self, db, key, market, signal, net):
        obs = signal + 4000
        candidate = json.dumps(dict(order_limit_usdt="8", reason="Tren SMA 15 menit belum naik."))
        db.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?)",
                   (key, self.cfg.started_ms, signal, market, 1, obs, candidate, "rejected"))
        db.execute("INSERT INTO momentum_cases VALUES(?,?,NULL,0,?)", (key, json.dumps(_X), obs + 65_000))
        db.execute("""INSERT INTO outcomes(observation,minutes,due,status,observed,net)
                   VALUES(?,15,?,'measured',?,?)""", (key, obs+900_000, obs+900_100, str(net)))

    def test_only_positions_of_existing_admissions_change(self):
        original = deepcopy(self.rows)
        rows, result = self.engine.prioritize(self.rows, {}, self.cfg, _NOW)
        self.assertEqual(self.rows, original)
        self.assertEqual(rows, [original[2], original[1], original[0]])
        self.assertIs(rows[0], self.rows[2])
        self.assertEqual(result["trained"], 25)
        self.assertEqual([(r["market"], r["promoted"]) for r in result["active"]],
                         [("ZIL/USDT", False), ("ALT/USDT", True)])
        self.assertTrue(result["active"][0]["qualified"])
        self.assertFalse(rows[1]["admitted"])

    def test_budget_and_confidence_must_be_valid_before_promotion(self):
        self.rows[-1]["order_limit_usdt"] = "6"
        _, result = self.engine.prioritize(self.rows, {}, self.cfg, _NOW)
        self.assertAlmostEqual(result["active"][1]["estimate_usdt"], result["active"][0]["estimate_usdt"] * .75)
        self.rows[-1]["order_limit_usdt"] = "NaN"
        self.assertEqual(self.engine.prioritize(self.rows, {}, self.cfg, _NOW)[0], self.rows)
        self.rows[-1]["order_limit_usdt"] = "8"
        with closing(self.store.connect()) as db, db:
            db.execute("UPDATE outcomes SET net='-0.03'")
        order, result = SurgePriority().prioritize(self.rows, {}, self.cfg, _NOW)
        self.assertEqual(order, self.rows)
        self.assertFalse(result["active"][1]["qualified"])

    def test_stale_mismatched_disabled_and_failed_reads_leave_order_unchanged(self):
        with patch.dict(os.environ, LIVE_SURGE_PRIORITY="off"):
            self.assertEqual(self.engine.prioritize(self.rows, {}, self.cfg, _NOW)[1]["mode"], "off")
        self.assertEqual(self.engine.prioritize(self.rows, {}, self.cfg, _NOW+46_000)[0], self.rows)
        with patch.object(self.cfg, "fee_rate", Decimal(".03")):
            self.assertEqual(self.engine.prioritize(self.rows, {}, self.cfg, _NOW)[0], self.rows)
        with patch.dict(os.environ, DIAGNOSTICS_DIR=str(self.directory / "absent")):
            self.assertEqual(self.engine.prioritize(self.rows, {}, self.cfg, _NOW)[0], self.rows)

    def test_forward_counts_exclude_history_and_late_outcomes(self):
        rows, state = self.engine.prioritize(self.rows, {}, self.cfg, _NOW)
        coverage = dict(shortlisted=3, ready=3, long_ready=3, exit_ready=3, surge=state)
        publish(self.directory, self.cfg, _NOW, rows, coverage)
        for _ in range(2):
            self.engine.record(self.directory, self.cfg.started_ms, _NOW, state)
        first = report(self.directory, self.diagnostics, _NOW)
        self.assertEqual(first["status"], "running")
        self.assertEqual(first["summary"]["detected"], 2)
        self.assertEqual(first["summary"]["promoted"], 1)
        self.assertEqual(first["summary"]["pending"], 1)
        self.assertEqual(len(first["active"]), 2)
        with closing(self.store.connect()) as db, db:
            self.add_example(db, 26, "ZIL/USDT", _SIGNAL, .85)
        view = report(self.directory, self.diagnostics, _NOW+910_000)
        self.assertFalse(view["active"])
        self.assertEqual(view["status"], "stale")
        self.assertEqual(view["summary"]["wins"], 1)
        self.assertEqual(view["summary"]["median_net_usdt"], .85)
        self.assertEqual(view["reference"]["net_usdt"], .85)
        self.assertEqual(view["trained"], 25)
        rows[1] = _row("ZIL")
        publish(self.directory, self.cfg, _NOW+1500, rows, coverage)
        later = report(self.directory, self.diagnostics, _NOW+910_000)
        self.assertEqual(later["summary"]["admitted"], 2)
        self.assertEqual(later["summary"]["measured"], 0)
