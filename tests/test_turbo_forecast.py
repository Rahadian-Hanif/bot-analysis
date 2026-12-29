import json
import os
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import test_live_aggressive as base
from bot import profit_evaluation as evaluation, turbo_forecast as turbo
from bot.config import Settings
from bot.profit_model import MINUTE, bucket
from bot.profit_observer import observe


class TurboForecastTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        for change in (patch.dict(os.environ, PROFIT_DIR=tmp.name),
                       patch("bot.home_quotes.decisions", return_value=[]),
                       patch.object(evaluation, "history", return_value=[]),
                       patch.object(evaluation, "reviews", return_value=[])):
            change.start()
            self.addCleanup(change.stop)
        self.settings = Settings.from_env()
        self.start = evaluation.initialize(base.NOW - 500 * MINUTE, self.settings)

    def test_same_entry_distinct_exits_and_no_late_backfill(self):
        models = evaluation.train(base.NOW, self.settings)
        groups = {"1m": [(base.NAME, .4, 3., 120)], "5m": []}
        key = base.NAME, 1
        for delay in (0, 200):
            observe(self.start, models, groups, {key: (base.NOW, base.BOOK)}, self.settings, base.NOW+delay)
        with closing(evaluation.connect()) as db, db:
            rows = db.execute("SELECT * FROM samples ORDER BY due").fetchall()
            self.assertEqual([r["source"] for r in rows], ["3m", "1m"])
            self.assertEqual(rows[0]["entry"], rows[1]["entry"])
            self.assertEqual([r["due"] for r in rows], [base.NOW + t * MINUTE for t in (3, 5)])
            due = rows[0]["due"]
            book = replace(base.BOOK, quote_expires_ms=due + 9000)
            evaluation.settle(db, {key: (due-1, book)}, due, self.settings)
            evaluation.settle(db, {key: (due, replace(book, bid_quantity=Decimal(0)))}, due+1, self.settings)
            self.assertEqual(db.execute("SELECT count(*) FROM samples WHERE state='pending'").fetchone()[0], 2)
            evaluation.settle(db, {key: (due, book)}, due+2, self.settings)
            due = rows[1]["due"]
            book = replace(base.BOOK, bid=Decimal("1.03"), ask=Decimal("1.031"), quote_expires_ms=due+9000)
            evaluation.settle(db, {key: (due, book)}, due, self.settings)
            nets = [r[0] for r in db.execute("SELECT net FROM samples ORDER BY due")]
            self.assertLess(nets[0], 0)
            self.assertGreater(nets[1], 0)
        report = evaluation.summary(self.start, due+100, models)
        self.assertEqual(report["3m"]["paired"]["chosen"]["wins"], 0)
        self.assertEqual(report["1m"]["paired"]["chosen"]["wins"], 1)
        combined = report["turbo_exit"]
        self.assertEqual((combined["count"], combined["different"]), (1, 0))
        self.assertEqual(combined["chosen"]["net"], nets[0])
        self.assertFalse(report["3m"]["ready"])
        self.assertFalse(report["3m"]["validation"]["validated"])

    def test_expired_three_minute_quote_is_missing_even_if_five_minutes_measured(self):
        groups = {"1m": [(base.NAME, .4, 3., 120)], "5m": []}
        key = base.NAME, 1
        observe(self.start, evaluation.train(base.NOW, self.settings), groups,
                {key: (base.NOW, base.BOOK)}, self.settings, base.NOW)
        due = base.NOW+5*MINUTE
        with closing(evaluation.connect()) as db, db:
            evaluation.settle(db, {key: (due, replace(base.BOOK, quote_expires_ms=due+9000))}, due, self.settings)
            self.assertEqual([r[0] for r in db.execute("SELECT state FROM samples ORDER BY due")],
                             ["missing", "measured"])
        models = evaluation.train(due+MINUTE, self.settings)
        self.assertEqual(models["1m"]["count"], 1)
        self.assertEqual(models["3m"]["count"], 0)
        self.assertEqual(models["3m"]["exit_training"], 0)
        combined = evaluation.summary(self.start, due, models)["turbo_exit"]
        self.assertEqual((combined["count"], combined["unmatched"]), (0, 1))

    def test_paired_exit_requires_two_matching_timely_labels_and_nonoverlapping_windows(self):
        entry = dict(ask="1", quantity="7.92", order_limit_usdt="8", ask_volume_usdt="20",
                     fee=str(self.settings.live_fee_rate), slip=str(self.settings.slippage))
        row = dict(kind=1, entry=entry, key="cell", tick=.1, cap=120, feasible=True, score=None)
        picks = [dict(row, market="A", cost=118.), dict(row, market="B", cost=105.)]
        with closing(evaluation.connect()) as db, db:
            for index in (0, 4, 6, 12, 18, 24):
                signal = base.SIGNAL + index*MINUTE
                evaluation.capture(db, "1m", signal, signal+2001, picks)
                db.execute("""UPDATE samples SET state='measured',measured=due,
                           net=CASE WHEN source='1m' THEN .2 WHEN market='A' THEN 0 ELSE .1 END
                           WHERE signal=?""", (signal,))
                if index == 6:
                    db.execute("UPDATE samples SET measured=due+30001 WHERE source='3m' AND signal=?", (signal,))
                if index == 12:
                    db.execute("UPDATE samples SET entry=? WHERE source='3m' AND signal=? AND chosen=1",
                               (json.dumps(dict(entry, quantity="7")), signal))
                if index == 18:
                    db.execute("UPDATE samples SET due=due+1, measured=due+1 WHERE source='1m' AND signal=?", (signal,))
        now = base.NOW+29*MINUTE-1
        models = evaluation.train(now, self.settings)
        p = evaluation.summary(self.start, now, models)["turbo_exit"]
        self.assertEqual((p["count"], p["different"], p["overlap"], p["unmatched"]), (1, 1, 1, 4))
        self.assertEqual((p["original"]["net"], p["chosen"]["net"]), (0., .2))

    def populate(self, *, frozen):
        entry = json.dumps(dict(ask="1", quantity="7.92", order_limit_usdt="8", ask_volume_usdt="20",
                                fee=str(self.settings.live_fee_rate), slip=str(self.settings.slippage)))
        with closing(evaluation.connect()) as db, db:
            for i in range(350):
                win = i >= 300
                key = bucket(1.0 if win else .4, 3., 5.1)
                signal = base.SIGNAL-(360-i)*MINUTE
                for name, delay in (("1m", 5), ("3m", 3)):
                    due = signal + 1000 + delay * MINUTE
                    net = .08 if win or delay == 5 else -.08
                    p = (.9 if net > 0 else .1) if frozen else None
                    db.execute("""INSERT INTO samples
                        (source,market,kind,signal,observed,due,measured,entry,cell,state,net,p,prior)
                        VALUES (?,?,1,?,?,?,?,?,?,'measured',?,?,?)""",
                               (name, f"X{i%15}/USDT", signal, signal+1000, due, due+2, entry, key,
                                net, p, .5 if frozen else None))
        return evaluation.train(base.NOW, self.settings)

    def test_validation_requires_frozen_forecasts_and_no_future_or_stale_inputs(self):
        models = self.populate(frozen=False)
        frame = dict(models=models, observed=base.NOW)
        def read():
            return turbo.score(frame, base.SIGNAL, base.NOW, .4, 3., 5.1)
        self.assertEqual(models["3m"]["test"]["count"], 0)
        self.assertFalse(read()["m3"]["veto"])
        self.assertEqual(read()["m3"]["median"], -.01)
        models["3m"]["cutoff"] = base.SIGNAL+1
        self.assertIsNone(read()["m3"])
        models["1m"]["cutoff"] = base.NOW-12*MINUTE
        self.assertIsNone(read())
        models["1m"]["cutoff"] = base.SIGNAL
        frame["observed"] -= 15001
        self.assertIsNone(read())

    def test_three_minute_losses_exit_before_the_later_recovery(self):
        models = self.populate(frozen=True)
        self.assertEqual(models["3m"]["exit_training"], 350)
        groups = {"1m": [(base.NAME, .4, 3., 120)], "5m": []}
        observe(self.start, models, groups, {(base.NAME, 1): (base.NOW, base.BOOK)}, self.settings, base.NOW)
        frame = json.loads((self.directory / "scores.json").read_text())
        mark = frame["quotes"]["1m"][base.NAME]
        self.assertTrue(mark["m3"]["validated"])
        self.assertTrue(mark["m3"]["veto"])
        self.assertGreater(mark["score"]["net"], 0)
        self.assertLess(turbo.rank(mark), 0)
        self.assertEqual(turbo.rank(dict(score=mark["score"])), mark["score"]["net"])
        self.assertIsNone(turbo.rank(dict(score=None)))
