"""Isolated diagnostic ledger and combined scanner. No exchange calls."""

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

from bot.buy_diagnostics import Observations, MINUTE, read_report
from bot.momentum_learning import refresh_momentum
from bot.momentum_priority import prioritize
from bot.multi_signals import pick
from bot.scanner_activity import ActivityCandle
from bot.training_strategy import BAR_MS

_SIGNAL = 1797567299999
_NOW = _SIGNAL + 5000
_START = _SIGNAL - 80 * MINUTE
_END = _SIGNAL + 500 * MINUTE
_CFG = SimpleNamespace(started_ms=_START, ends_ms=_END, fee_rate=Decimal(".004044"), slippage=Decimal(".001"))


def _window(i):
    return dict(momentum_5_pct=i, momentum_15_pct=i / 3, momentum_60_pct=i,
                accel_5_pp=i, volume_ratio=i, volume_growth_ratio=i, volume_accel=i, volume_3_ratio=i,
                volatility_pct=i / 8, sma_gap_pct=i / 15)


def _candles():
    return [ActivityCandle(t, t + BAR_MS - 1, Decimal(100), Decimal(110), Decimal(90), Decimal(100))
            for t in range(_SIGNAL + 1 - 21 * BAR_MS, _SIGNAL + 1, BAR_MS)]


def _row(name, admitted=True):
    return dict(market=name, kind=1, signal="BUY", trigger="SMA 9/21", admitted=admitted, status="ready",
                trend_up=True, regime="bullish", volatility_ok=True, exit_trained=True, signal_ms=_SIGNAL,
                neighbors=25, wins=20, probability=.8, estimated_net_usdt=.13, median_net_usdt=.11,
                horizon_minutes=15, ask="100", bid="99.9")


class MomentumLearningTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Observations(self.root / "observations.db")
        env = patch.dict(os.environ, DIAGNOSTICS_DIR=str(self.root), LIVE_MOMENTUM_PRIORITY="on",
                         LIVE_MULTI_COMBINED="on")
        env.start()
        self.addCleanup(env.stop)
        with closing(self.store.connect()) as db, db:
            db.execute("INSERT INTO monitor VALUES(1,?,?,?,'.004044','.001',?,'[]')", (_START, _START, _END, _NOW))
            db.execute("INSERT INTO missed_reports VALUES(?,?,?)", (_START, "a", "{}"))
            for i in range(1, 22):
                self.add(db, i, _SIGNAL - (45 if i <= 20 else 25) * MINUTE, .025 if i == 1 else -.045)
        candles = patch("bot.momentum_learning.candle_features",
                        side_effect=lambda _, new, **kw: {r["id"]: _window(r["id"]) for r in new})
        self.lookup = candles.start()
        self.addCleanup(candles.stop)
        refresh_momentum(self.store, self.root, _NOW)

    def add(self, db, i, signal, net):
        name = "FLOKI/USDT" if i == 1 else f"T{i}/USDT"
        db.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?)",
                   (i, _START, signal, name, 1, signal + 1500, "{}", "rejected"))
        due = signal + 1500 + 15 * MINUTE
        db.execute("INSERT INTO outcomes VALUES(?,?,?,?,?,?,?,NULL,NULL)",
                   (i, 15, due, "pending" if net is None else "measured",
                    None if net is None else due, None, net))
        old = json.dumps({"estimate_usdt": -.07}) if i > 20 else None
        db.execute("INSERT INTO missed_samples VALUES(?,?,?)",
                   (i, json.dumps(dict(trigger="SMA 9/21", spread_pct=.1)), old))

    def test_replay_is_separate_and_forward_scores_stay_frozen(self):
        report = read_report(self.store.path, _NOW)["momentum"]
        self.assertEqual(report["reference"]["market"], "FLOKI/USDT")
        self.assertEqual(report["replay"]["count"], 1)
        self.assertEqual(report["forward"]["count"], 0)
        self.assertEqual(report["recent"][0]["train_size"], 20)
        with closing(self.store.connect()) as db, db:
            self.add(db, 22, _SIGNAL + BAR_MS, None)
            self.add(db, 23, _SIGNAL + BAR_MS, None)
            db.execute("UPDATE missed_reports SET revision='b'")
        stamp = _NOW + BAR_MS + MINUTE
        refresh_momentum(self.store, self.root, stamp)
        before = read_report(self.store.path, stamp)["momentum"]
        self.assertEqual(before["forward"]["pending"], 2)
        self.assertFalse(before["recent"][0]["replay"])
        with closing(self.store.connect()) as db, db:
            db.execute("UPDATE outcomes SET net='.01',status='measured',observed=due WHERE observation=22")
            db.execute("UPDATE outcomes SET status='missing' WHERE observation=23")
            db.execute("UPDATE missed_reports SET revision='c'")
        stamp += 16 * MINUTE
        refresh_momentum(self.store, self.root, stamp)
        refresh_momentum(self.store, self.root, stamp + 1000)
        after = read_report(self.store.path, stamp)["momentum"]
        self.assertEqual(after["replay"], before["replay"])
        self.assertEqual(self.lookup.call_count, 2)
        stats = after["forward"]
        self.assertEqual((stats["count"], stats["missing"], stats["actual_positive"]), (1, 1, 1))
        self.assertAlmostEqual(stats["old_mae_usdt"], .08)
        self.assertAlmostEqual(stats["mae_usdt"], abs(.01 - before["recent"][1]["estimate_usdt"]))
        self.assertEqual(after["recent"][1]["estimate_usdt"], before["recent"][1]["estimate_usdt"])

    def test_only_admitted_slots_reordered_original_worker_still_enforces_cooldown(self):
        rows = [_row("A/USDT"), _row("X/USDT", False), _row("B/USDT")]
        original = deepcopy(rows)
        scores = [dict(estimate_usdt=v) for v in (.01, .99, .03)]
        with patch("bot.momentum_priority._score", side_effect=scores):
            ranked, meta = prioritize(rows, {}, _CFG, _NOW)
        self.assertEqual(rows, original)
        self.assertEqual(ranked, [original[2], original[1], original[0]])
        self.assertTrue(meta["active"][0]["promoted"])
        self.assertFalse(meta["active"][1]["admitted"])
        report = dict(mode="combined", status="running", last_observed_ms=_NOW, started_ms=_START,
                      ends_ms=_END, coverage=dict(ready=3, ticker_ms=_NOW), markets=ranked)
        self.assertEqual(pick(report, _NOW)["market"], "B/USDT")
        self.assertEqual(pick(report, _NOW, cooldowns={"B/USDT": _END})["market"], "A/USDT")
        self.assertIsNone(pick(report, _NOW, cooldowns={"B/USDT": _END, "A/USDT": _END}))
        self.store.record(_CFG, _NOW + 1, [], self.root, momentum=meta)
        live = read_report(self.store.path, _NOW + 2)["momentum"]
        self.assertEqual(live["active"][0]["market"], "B/USDT")
        self.assertFalse(read_report(self.store.path, _NOW + MINUTE)["momentum"]["active"])

    def test_real_scoring_and_fallback_without_coverage_or_ready_bank(self):
        rows = [_row("A/USDT"), _row("B/USDT")]
        bars = {r["market"]: _candles() for r in rows}
        before = self.store.path.read_bytes()
        ranked, meta = prioritize(rows, bars, _CFG, _NOW)
        self.assertEqual(meta["state"], "ready")
        self.assertEqual(len(meta["active"]), 2)
        self.assertEqual(meta["active"][0]["train_size"], 21)
        self.assertEqual(ranked, rows)  # stable tie
        self.assertEqual(before, self.store.path.read_bytes())
        bars["A/USDT"] = []
        self.assertEqual(prioritize(rows, bars, _CFG, _NOW)[1]["state"], "fallback")
        self.assertEqual(prioritize(rows, bars, _CFG, _NOW + 46000)[1]["state"], "fallback")
        self.assertEqual(prioritize(rows, bars, _CFG, _NOW + MINUTE)[1]["state"], "standby")
        with patch.dict(os.environ, LIVE_MOMENTUM_PRIORITY="off"):
            self.assertEqual(prioritize(rows, bars, _CFG, _NOW)[1]["state"], "off")
        with patch.dict(os.environ, DIAGNOSTICS_DIR=str(self.root / "absent")):
            self.assertEqual(prioritize(rows, bars, _CFG, _NOW), (rows, dict(state="fallback", active=[])))
        with closing(self.store.connect()) as db, db:
            db.execute("UPDATE momentum_reports SET training='broken'")
        with self.assertLogs("bot.momentum_priority", level="WARNING"):
            self.assertEqual(prioritize(rows, bars, _CFG, _NOW)[0], rows)
