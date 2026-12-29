"""Paired observations and causal forecasts, no exchange access."""

import json
import os
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from bot import buy_selection, live_turbo, profit_evaluation, turbo_pair as tp
from bot.live_store import LiveStore


T = 30_000_000 * 60_000 - 1
MIN = 60_000
FEATURES = (1., 1., .5, .4, 1., .5)


def sample(i, a=.12, b=.14):
    stamp = T-(10+i)*MIN
    return tp.Sample(f"T{i}/USDT", stamp, live_turbo.BREAKOUT, "2.1.1", 110., a, b, True,
                     observed=stamp+1000, measured=stamp+301000)


def predict(rows, cap=8):
    return tp.PairModel(T, tuple(rows)).predict("NEW/USDT", live_turbo.BREAKOUT, "2.1.1", 110., FEATURES, cap)


class ForecastTests(unittest.TestCase):
    def test_fresh_unrelated_label_does_not_renew_selected_momentum(self):
        rows = [replace(sample(2880+i), trigger=live_turbo.MOMENTUM) for i in range(15)]
        model = tp.PairModel(T, (sample(0), *rows))
        result = model.predict("NEW/USDT", live_turbo.MOMENTUM, "2.1.1", 110., FEATURES, 8)
        self.assertEqual(result["n"], 15)
        self.assertFalse(result["passed"])
        self.assertEqual(result["latest"], rows[0].measured)

    def test_path_must_be_positive_even_if_two_averages_look_good(self):
        # Timing matters: early losers would have been sold before a late recovery.
        rows = [sample(i, .16, -.05) if i < 7 else sample(i, -.05, .16) for i in range(15)]
        result = predict(rows)
        self.assertGreater(min(result["net3"], result["net5"]), 0)
        self.assertLess(result["path_net"], 0)
        self.assertFalse(result["passed"])
        self.assertEqual((result["continued"], result["faded"]), (0, 7))

    def test_nonmatched_triggers_and_single_market_cannot_supply_evidence(self):
        rows = [replace(sample(i), market="HOME/USDT") for i in range(20)]
        rows += [replace(sample(i), trigger=live_turbo.MOMENTUM) for i in range(20)]
        rows += [replace(sample(i), cell="1.1.1") for i in range(20)]
        result = predict(rows)
        self.assertEqual(result["n"], 3)
        self.assertFalse(result["passed"])
        self.assertIsNone(result["net3"])

    def test_one_jump_cannot_pay_for_losses(self):
        rows = [sample(i, -.05, -.05) for i in range(12)]
        rows += [sample(12, 2., 3.), sample(13, .01, .01), sample(14, .01, .01)]
        result = predict(rows)
        self.assertFalse(result["passed"])
        self.assertLess(result["net5"], 0)

    def test_volatility_tail_and_changed_friction(self):
        rows = [sample(i) for i in range(15)]
        self.assertTrue(predict(rows)["passed"])
        self.assertEqual(predict(rows)["budget"], 8)
        self.assertAlmostEqual(predict(rows, 6)["net3"], .09)
        self.assertFalse(predict([replace(s, cost=101., net3=.001) for s in rows])["passed"])
        rows[:3] = [sample(i, -.25, .1) for i in range(3)]
        self.assertGreater(predict(rows)["edge"], 0)
        self.assertFalse(predict(rows)["passed"])

    def test_refined_signals_rank_matching_acceleration_first(self):
        rows = [replace(sample(i, -.01, -.01), features=(9.,)*6) for i in range(15, 30)]
        rows += [replace(sample(i), features=FEATURES) for i in range(15)]
        self.assertTrue(predict(rows)["passed"])


class HistoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        flags = patch.dict(os.environ, PROFIT_DIR=str(root), LIVE_TURBO_PAIRED="on")
        flags.start()
        self.addCleanup(flags.stop)
        self.store = LiveStore(root/"live.db")
        self.prices = sqlite3.connect(root/"performance.db")
        self.addCleanup(self.prices.close)
        self.prices.executescript(profit_evaluation.SCHEMA)
        self.prices.execute("INSERT INTO run VALUES (1,1,'0.004044','0.001')")
        self.cfg = SimpleNamespace(live_fee_rate=Decimal(".004044"), slippage=Decimal(".001"))
        self.checks = sqlite3.connect(self.store.path)
        self.addCleanup(self.checks.close)
        self.checks.execute(buy_selection.SCHEMA)
        self.add("HOME", T-8*MIN)

    def add(self, base, t, **overrides):
        name = base + "/USDT"
        observed = t + 15000
        self.checks.execute("INSERT INTO multi_buy_checks VALUES(?,?,?,?,?,?,?,?,?)",
                            (t, name, 1, observed+1000, live_turbo.BREAKOUT, "rejected", "AI lokal",
                             "rejected", json.dumps(dict(pair_features=FEATURES))))
        for k, h in (("3m", 3), ("1m", 5)):
            due = observed + h*MIN
            row = dict(source=k, signal=t, market=name, kind=1, observed=observed, due=due,
                       entry=json.dumps(dict(ask=".1", ask_volume_usdt="100", order_limit_usdt="8",
                                             quantity="79", fee=".004044", slip=".001")),
                       cell="2.1.1", cost=110., net=.1, measured=due+5000, state="measured")
            if h == 5:
                row.update(overrides)
            self.prices.execute("""INSERT INTO samples
               (source,signal,market,kind,observed,due,entry,cell,cost,net,measured,state)
               VALUES (:source,:signal,:market,:kind,:observed,:due,:entry,:cell,:cost,:net,:measured,:state)""", row)
        self.prices.commit()
        self.checks.commit()

    def test_unverified_listing_and_contradictory_candles_excluded(self):
        self.checks.execute("UPDATE multi_buy_checks SET stage='Pasar',forecasts=NULL")
        self.checks.commit()
        self.assertFalse(tp.fit(self.store, self.cfg, T).samples)
        for cell, expected in (("1.1.1", 0), ("2.1.2", 1)):
            raw = json.dumps(dict(paired=dict(cell=cell), pair_features=FEATURES))
            self.checks.execute("UPDATE multi_buy_checks SET forecasts=?", (raw,))
            self.checks.commit()
            self.assertEqual(len(tp.fit(self.store, self.cfg, T).samples), expected)

    def test_scanner_entries_without_timed_quantity_cannot_train(self):
        legacy = json.dumps(dict(ask=".1", ask_volume_usdt="100", order_limit_usdt="8"))
        self.checks.commit()
        self.prices.execute("UPDATE samples SET entry=?", (legacy,))
        self.prices.commit()
        self.assertFalse(tp.fit(self.store, self.cfg, T).samples)

    def test_fresh_measured_outcome_does_not_extend_stale_scanner_feed(self):
        self.assertIsNone(tp.fit(self.store, self.cfg, T+5*MIN))

    def test_only_complete_aligned_exits_without_lookahead_or_duplicate_rally(self):
        self.add("HOME", T-10*MIN)
        self.add("LATE", T-11*MIN, measured=T)
        self.add("FUTURE", T-5*MIN)
        self.add("MISSING", T-12*MIN, state="missing")
        self.add("SPLIT", T-13*MIN, entry="{}")
        self.add("BAD", T-14*MIN, net=None)
        self.add("VENUE", T-15*MIN, kind=3)
        self.add("OFF", T-16*MIN, observed=T-16*MIN+1)
        fit = tp.fit(self.store, self.cfg, T)
        self.assertEqual(fit.summary["trained"], 1)
        self.assertEqual(fit.samples[0].features, FEATURES)
        self.assertEqual(fit.summary["continued"], 1)
        self.assertEqual(fit.summary["examples"][0]["market"], "HOME/USDT")
        self.assertIsNone(tp.fit(self.store, self.cfg, T+15*MIN))
        self.cfg.live_fee_rate = Decimal(".002")
        self.assertIsNone(tp.fit(self.store, self.cfg, T))

    def test_unverified_trigger_cannot_refresh_expired_worker_evidence(self):
        self.add("LATE", T-20*MIN)
        self.checks.execute("UPDATE multi_buy_checks SET stage='Turbo' WHERE market='HOME/USDT'")
        self.checks.commit()
        self.assertFalse(tp.fit(self.store, self.cfg, T).samples)

    def test_pair_summary_counts_model_decisions_separately_from_orders(self):
        model = tp.PairModel(T, tuple(sample(i) for i in range(15)))
        evidence = predict(model.samples)
        raw = json.dumps(dict(paired=evidence, pair_training=model.summary))
        self.checks.execute("INSERT INTO multi_buy_checks VALUES(?,?,?,?,?,?,?,?,?)",
                            (T, "NEW/USDT", 1, T+1000, live_turbo.BREAKOUT, "rejected",
                             "DeepSeek", "Veto DeepSeek", raw))
        panel = tp.report(self.checks, T+1, T+2000)
        self.assertEqual((panel["status"], panel["evaluated"], panel["qualified"]), ("running", 1, 1))
        self.assertEqual(panel["latest"]["net3"], evidence["net3"])
        self.assertEqual(tp.report(self.checks, T+1, T+8*MIN)["status"], "stale")
        self.assertEqual(tp.report(self.checks, T+1, T+13*MIN)["status"], "stale")
