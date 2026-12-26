"""Isolated observation and multi-coin settlement fixtures only."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from bot.buy_diagnostics import MINUTE, _SCHEMA
from bot.sell_evaluation import report


_PERIOD = 1_800_000_000_000
_SIGNAL = _PERIOD + 300_000 - 1
_SEEN = _SIGNAL + 3_000
_NOW = _SEEN + 121 * MINUTE


class SellEvaluationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "observations.db"
        self.live = Path(folder.name) / "live.db"
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript(_SCHEMA)
        self.db.execute("INSERT INTO monitor VALUES (1,?,?,?,?,?,?,?)",
                        (_PERIOD, _PERIOD, _NOW + 600_000, ".004044", ".001", _NOW, "{}"))

    def add(self, key, *, decision="rejected", trigger="Breakout 5m", period=_PERIOD, ahead=0,
            wins=5, estimate=-.06, net=".02", offset=1):
        market = f"M{key}/USDT"
        forecasts = [dict(minutes=m, wins=wins, confident=wins >= 15 and estimate > 0,
                          estimated_net_usdt=estimate, live_estimate_usdt=9, median_net_usdt=estimate)
                     for m in (15, 30, 60, 120)]
        candidate = dict(signal="BUY", market=market, trigger=trigger, signal_ms=_SIGNAL,
                         observed_ms=_SEEN + ahead, admitted=False, horizons=forecasts)
        self.db.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?)",
                        (key, period, _SIGNAL, market, 1, _SEEN, json.dumps(candidate), decision))
        for m in (15, 30, 60, 120):
            due = _SEEN + m * MINUTE
            self.db.execute("""INSERT INTO outcomes(observation,minutes,due,status,observed,bid,net)
                              VALUES(?,?,?,'measured',?,'100',?)""", (key, m, due, due + offset, net))

    def read(self, now=_NOW):
        self.db.commit()
        return report(self.path, self.live, now)

    def test_same_cohort_and_parallel_sell_forecasts_only(self):
        self.add(1)
        self.add(2, wins=17, estimate=.04, net="-.10")
        self.add(3, decision="excluded")
        self.add(4, trigger="SMA 9/21")
        self.add(5, ahead=1)
        self.add(6, period=_PERIOD - 1)
        data = self.read()
        self.assertEqual((data["status"], data["signals"], data["since_ms"]), ("running", 2, _SIGNAL + 1))
        self.assertFalse(self.live.exists())
        self.assertEqual(data["live"]["status"], "unavailable")
        self.assertEqual([row["minutes"] for row in data["horizons"]], [15, 30, 60, 120])
        for row in data["horizons"]:
            self.assertEqual((row["matched"], row["wins"], row["passed"], row["max_wins"],
                              row["missed_wins"]), (2, 1, 1, 17, 1))
            self.assertAlmostEqual(row["mean_estimated_usdt"], -.01)
            self.assertAlmostEqual(row["mean_net_usdt"], -.04)
            self.assertAlmostEqual(row["mae_usdt"], .11)
            self.assertAlmostEqual(row["net_usdt"], -.08)

    def test_incomplete_quotes_and_invalid_scores_are_not_losses(self):
        self.add(1, offset=60_001)
        self.add(2, net="NaN")
        self.add(3, estimate=None)
        self.add(4)
        self.db.execute("UPDATE outcomes SET status='pending' WHERE observation=4")
        data = self.read()
        for row in data["horizons"]:
            self.assertEqual((row["missing"], row["unscored"], row["pending"]), (2, 1, 1))
            self.assertEqual((row["matched"], row["wins"]), (0, 0))
            self.assertIsNone(row["net_usdt"])
            self.assertIsNone(row["mean_estimated_usdt"])
        json.dumps(data, allow_nan=False)

    def test_cache_is_bounded_and_does_not_mask_stale_or_different_period(self):
        self.add(1)
        data = self.read()
        data["horizons"].clear()
        self.add(2)
        later = self.read(_NOW + 46_000)
        self.assertEqual((later["signals"], len(later["horizons"]), later["status"]), (1, 4, "stale"))
        self.assertEqual(self.read(_NOW + MINUTE)["signals"], 2)
        self.db.execute("UPDATE monitor SET period=period+1")
        self.assertEqual(self.read(_NOW + MINUTE + 1)["signals"], 0)
        self.assertEqual(self.read(_NOW + 600_000)["status"], "finished")

    def test_live_is_separate_and_uses_only_settled_forecast_pairs(self):
        with closing(sqlite3.connect(self.live)) as db, db:
            db.executescript("""
                CREATE TABLE multi_state(id,market,marked_ms,equity);
                INSERT INTO multi_state VALUES(1,NULL,180000,'0.08');
                CREATE TABLE multi_orders(
                    client_id,market,kind,side,created_ms,submitted_ms,signal_ms,status,
                    quantity,executed_qty,executed_quote,commission_quote,filled_day,realized_usdt);
                INSERT INTO multi_orders VALUES('b','FOO/USDT',1,'BUY',60005,60005,59999,'filled',
                    '8','8','7.99','0.001','2026-12-18',NULL);
                INSERT INTO multi_orders VALUES('s','FOO/USDT',1,'SELL',120003,120004,NULL,'filled',
                    '7.9','7.9','8.1','0.01','2026-12-18','0.08');
                CREATE TABLE multi_deferred(client_id,active);
                INSERT INTO multi_deferred VALUES('b',1);
                CREATE TABLE multi_entry_predictions(signal_ms,horizon_minutes,wins,estimated_net_usdt,observed_ms);
                INSERT INTO multi_entry_predictions VALUES(59999,30,18,0.03,60003);
                CREATE TABLE multi_sell_confirmations(client_id,confirmed_ms);
                INSERT INTO multi_sell_confirmations VALUES('s',120005);
            """)
        self.assertEqual(self.read()["live"]["matched"], 0)
        with closing(sqlite3.connect(self.live)) as db, db:
            db.execute("UPDATE multi_deferred SET active=0")
        original = self.live.read_bytes()
        live = self.read(_NOW + MINUTE)["live"]
        self.assertEqual((live["status"], live["matched"], live["wins"]), ("ok", 1, 1))
        self.assertEqual((live["latest"]["market"], live["estimated_usdt"], live["net_usdt"]),
                         ("FOO/USDT", .03, .08))
        self.assertAlmostEqual(live["mae_usdt"], .05)
        self.assertEqual(original, self.live.read_bytes())
