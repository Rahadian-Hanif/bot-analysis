"""Focused private-ledger fixtures. No exchange or live worker calls."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from bot.buy_diagnostics import MINUTE, Observations, read_report
from bot.missed_learning import refresh
from bot.missed_model import features, forecast

_SIGNAL = 1797567299999
_NEXT = _SIGNAL + 20 * MINUTE
_PERIOD = _SIGNAL - 100 * MINUTE


def _bars(directory, rows):
    return {r["id"]: dict(momentum_5_pct=r["id"] / 10, volume_ratio=r["id"] / 3,
                          sma_gap_pct=r["id"], volatility_pct=r["id"] / 4) for r in rows}


class MissedLearningTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Observations(self.root / "test.db")
        with closing(self.store.connect()) as db, db:
            db.execute("INSERT INTO monitor VALUES(1,?,?,?,'.004','.001',?,'[]')",
                       (_PERIOD, _SIGNAL, _NEXT + 9000000, _SIGNAL + 1))
        candles = patch("bot.missed_learning.candle_features", side_effect=_bars)
        self.lookup = candles.start()
        self.addCleanup(candles.stop)

    def add(self, i, net=None, signal=_SIGNAL, decision="rejected", minutes=15, missing=False):
        market = "STRK/USDT" if i == 1 else f"T{i}/USDT"
        candidate = dict(bid=98, ask=100, trigger="SMA 5/13" if i < 4 else "Volume Spike",
                         ask_volume_usdt=i, bid_volume_usdt=10,
                         horizons=[dict(minutes=15, wins=0, estimated_net_usdt=-.03)])
        with closing(self.store.connect()) as db, db:
            db.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?)",
                       (i, _PERIOD, signal, market, 1, signal + 2000, json.dumps(candidate), decision))
            due = signal + 2000 + minutes * MINUTE
            status = "missing" if missing else "measured" if net is not None else "pending"
            db.execute("INSERT INTO outcomes VALUES(?,?,?,?,?,?,?,NULL,NULL)",
                       (i, minutes, due, status, due if net is not None else None, None, net))

    def learn(self, now=_NEXT + 70000):
        refresh(self.store, self.root, now)
        return read_report(self.store.path, now)["learning"]

    def seed(self):
        self.add(1, .03)
        for i in range(2, 36):
            self.add(i, -i / 1000)

    def test_new_outcome_can_commit_during_load_but_only_enters_next_report(self):
        with closing(self.store.connect()) as db, db:
            db.executemany("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?)",
                           [(i, _PERIOD, _SIGNAL, f"T{i}/USDT", 1, _SIGNAL + 1, "{}", "rejected")
                            for i in range(1, 260)])
            db.execute("""INSERT INTO outcomes(observation,minutes,due)
                          SELECT id,15,observed+900000 FROM observations""")
        connect = self.store.connect
        writes = []

        def during_features(sql):
            if writes or "missed_samples" not in sql or "SELECT" not in sql:
                return
            with closing(sqlite3.connect(self.store.path, timeout=.05)) as writer:
                try:
                    with writer:
                        writer.execute("""UPDATE outcomes SET status='measured', observed=due, net='0.03'
                                          WHERE observation=259""")
                except sqlite3.OperationalError as exc:
                    writes.append(exc.sqlite_errorname)
                else:
                    writes.append("committed")

        def observe():
            db = connect()
            db.set_trace_callback(during_features)
            return db

        with patch.object(self.store, "connect", side_effect=observe):
            before = self.learn()
        self.assertEqual(writes, ["committed"])
        self.assertEqual(before["measured"], 0)
        self.assertEqual(self.learn()["measured"], 1)

    def test_older_report_revision_is_refreshed_from_unchanged_history(self):
        self.add(1, .03)
        self.learn()
        with closing(self.store.connect()) as db, db:
            db.execute("UPDATE missed_reports SET revision='legacy'")
        self.assertEqual(self.learn()["measured"], 1)
        self.lookup.assert_called_once()

    def test_original_cohort_and_coverage_are_separate_from_growing_sample(self):
        self.seed()
        self.add(36, 1, decision="excluded")
        self.add(37, 1, minutes=30)
        self.add(38, 0)
        self.add(39, missing=True)
        result = self.learn()
        self.assertEqual([result[k] for k in ("measured", "wins", "losses", "flat", "missing")], [36, 1, 34, 1, 1])
        self.assertEqual(result["recent"], [])
        group = result["cohort"]
        self.assertEqual((group["market"], group["same_trigger"], group["losses"]), ("STRK/USDT", 2, 34))
        self.assertAlmostEqual(group["loss_median_usdt"], -.0185)
        self.assertEqual(group["metrics"][0]["count"], 34)
        self.assertAlmostEqual(group["metrics"][0]["median"], 1.85)
        self.add(40, 2, _NEXT)
        self.add(41, -2, _NEXT)
        after = self.learn(_NEXT + 16 * MINUTE)
        self.assertEqual(after["cohort"], group)
        self.assertEqual(after["wins"], 2)
        self.assertEqual(after["evaluation"]["count"], 0)
        self.assertEqual(len(self.lookup.call_args.args[1]), 2)
        with closing(self.store.connect()) as db, db:
            db.execute("UPDATE monitor SET period=period+1")
        rollover = self.learn(_NEXT + 17 * MINUTE)
        self.assertEqual(rollover["cohort"], group)
        self.assertEqual((rollover["measured"], rollover["recent"]), (0, []))

    def test_forward_estimate_is_frozen_and_paired_only_when_measured(self):
        self.seed()
        self.add(36, signal=_NEXT)
        self.add(37, 5, _NEXT - 15 * MINUTE)  # exit arrived after the new signal
        before = self.learn()
        first = before["recent"][0]
        self.assertEqual((first["neighbors"], first["train_size"], first["status"]), (7, 35, "pending"))
        self.assertLess(first["estimate_usdt"], 0)
        self.assertEqual(before["evaluation"]["count"], 0)
        self.store = Observations(self.store.path)
        self.assertEqual(before, self.learn(_NEXT + 80000))
        self.lookup.assert_called_once()
        with closing(self.store.connect()) as db, db:
            db.execute("UPDATE outcomes SET status='measured',net='0.18',observed=due WHERE observation=36")
        after = self.learn(_NEXT + 16 * MINUTE)
        second = after["recent"][0]
        self.assertEqual(first["estimate_usdt"], second["estimate_usdt"])
        self.assertEqual(after["evaluation"]["count"], 1)
        for key, value in (("mae_usdt", "estimate_usdt"), ("baseline_mae_usdt", "baseline_usdt")):
            self.assertAlmostEqual(after["evaluation"][key], abs(first[value] - .18))

    def test_partial_features_and_new_period(self):
        self.lookup.side_effect = lambda *args: {}
        self.add(1, .04)
        result = self.learn()
        self.assertEqual(result["with_candles"], 0)
        self.assertIsNone(result["cohort"])
        self.assertIsNone(result["evaluation"]["mae_usdt"])
        with closing(self.store.connect()) as db, db:
            db.execute("UPDATE monitor SET period=period+1")
        self.assertEqual(self.learn()["measured"], 0)
        self.assertEqual(features(dict(bid=-1, ask=2, ask_volume_usdt="NaN"), {}), dict(trigger=None))

    def test_neighbors_are_selected_by_similarity_not_profit_or_market(self):
        def point(i):
            return dict(trigger="SMA", momentum_5_pct=i, momentum_15_pct=i, spread_pct=i, volume_ratio=i)
        train = [dict(x=point(i), checked=i, net=1 if i < 7 else -1) for i in range(15)]
        query = dict(x=point(0), signal=15)
        self.assertIsNone(forecast(query, train[:14]))
        self.assertEqual(forecast(query, train)["wins"], 7)
        self.assertEqual(forecast(dict(query, x=point(18)), train)["wins"], 0)
        self.assertIsNone(forecast(dict(query, signal=14), train))
        self.assertIsNone(forecast(dict(query, x={"trigger": "SMA"}), train))
