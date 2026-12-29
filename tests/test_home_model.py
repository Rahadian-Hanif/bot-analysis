"""Synthetic market windows and settled outcomes only."""

import json
import unittest
from dataclasses import replace
from decimal import Decimal
from math import log1p

from bot import home_model as model
from bot.scanner_activity import ActivityCandle


END = 1_800_000_600_000
SIGNAL = END - 1
PAIR = "HOME/USDT"


def candles(last=(100, 100, 101)):
    prices = [100] * 97 + list(last)
    return [ActivityCandle(END-(100-i)*300000, END-(99-i)*300000-1, Decimal(px),
                           Decimal(px+1), Decimal(px-1), Decimal(300 if i == 99 else 100))
            for i, px in enumerate(prices)]


def vector():
    return model.features(candles(), .5, 4.)


def old():
    return model.legacy([.5, log1p(4.), 1., 1., log1p(3.), .28])


def label(i, *, market=None, net3=.07, net5=.1, aligned=True, vec=None):
    t = SIGNAL - (i + 1) * 600000
    return dict(market=market or f"TEST{i%20}/USDT", signal=t, observed=t+1000,
                measured=t+305000, cost_bps=110., net3=net3, net5=net5, aligned=aligned,
                features=dict(vec or vector(), close_ms=t) if aligned else old())


class SurgeModelTests(unittest.TestCase):
    def test_phases_use_closed_activity_only(self):
        f = vector()
        self.assertEqual(f["phase"], "continuation")
        self.assertEqual((f["momentum"], f["growth"], f["persistence"]), (1., 3., 1))
        self.assertEqual(f["close_ms"], SIGNAL)
        self.assertEqual(model.features(candles((101, 100, 100)), .5, 4)["phase"], "early")
        self.assertEqual(model.features(candles((100, 100, 99)), .5, 4)["phase"], "exhaustion")
        self.assertEqual(model.features(candles((100, 100, 100)), .5, 2)["phase"], "neutral")
        self.assertAlmostEqual(old()["volume"], 4.)
        self.assertIsNone(model.legacy([1., 2., 3.]))
        self.assertIsNone(model.legacy([1., 2000., 1., 1., 1., 1.]))
        bars = candles()
        self.assertIsNone(model.features(bars[1:], .5, 3))
        self.assertIsNone(model.features(bars[:-1] + [replace(bars[-1], close_time=END)], .5, 3))
        self.assertIsNone(model.features(bars, float("nan"), 3))

    def test_cutoff_late_missing_and_overlapping_labels(self):
        good = label(0)
        overlap = dict(good, net5=5., observed=good["observed"]+1)
        invalid = [
            dict(label(1), measured=SIGNAL), dict(label(2), measured=label(2)["observed"]+330001),
            dict(label(3), net3=float("nan")), dict(label(4), observed=label(4)["signal"]),
            dict(label(5), features=old()), dict(label(6), cost_bps=121),
            dict(label(7), market="TEST/IDR"), dict(label(8), features=vector()),
            dict(label(9), aligned=1), label(1500)
        ]
        trained = model.fit([overlap, *invalid, good], SIGNAL)
        self.assertEqual((trained.trained, trained.aligned, trained.markets), (1, 1, 1))
        self.assertEqual(trained.evidence(PAIR, vector(), 110), [good])
        self.assertIsNone(trained.predict(PAIR, vector(), 110)["probability"])
        self.assertEqual(trained.evidence(PAIR, dict(vector(), close_ms=SIGNAL+300000), 110), [])
        self.assertEqual(trained.evidence(PAIR, vector(), float("inf")), [])
        self.assertEqual(trained.priority(PAIR, .5, 4), 0)

    def test_continuation_evidence_is_aligned_and_diversified(self):
        exhausted = model.features(candles((100, 100, 99)), .5, 4)
        rows = ([label(i) for i in range(90)]
                + [label(i, market=PAIR) for i in range(90, 106)]
                + [label(106, aligned=False), label(107, vec=exhausted)])
        trained = model.fit(rows, SIGNAL)
        result = trained.evidence(PAIR, vector(), 110)
        self.assertEqual(len(result), 60)
        self.assertTrue(all(r["aligned"] and r["features"]["phase"] == "continuation" for r in result))
        self.assertLessEqual(sum(r["market"] == PAIR for r in result), 6)
        self.assertEqual(trained.evidence(PAIR, exhausted, 110), [])
        guess = trained.predict(PAIR, vector(), 110)
        self.assertTrue(guess["ready"])
        self.assertEqual(guess["aligned"], guess["n"])
        self.assertGreater(guess["rank"], 0)
        self.assertEqual(guess["recovery_n"], 0)
        self.assertIsNone(guess["recovery"])
        self.assertFalse(guess["adverse"])
        json.dumps(guess, allow_nan=False)
        result[0]["features"]["momentum"] = 55.
        self.assertEqual(trained.predict(PAIR, vector(), 110), guess)

    def test_legacy_never_authorizes_a_buy_or_exit(self):
        rows = [label(i, aligned=False) for i in range(80)]
        trained = model.fit(rows, SIGNAL)
        score = trained.predict(PAIR, vector(), 110)
        self.assertEqual(trained.evidence(PAIR, vector(), 110), [])
        self.assertEqual(score["legacy"], score["n"])
        self.assertFalse(score["ready"])
        self.assertGreater(trained.priority(PAIR, .5, 4), 0)
        self.assertLessEqual(trained.priority(PAIR, .5, 4), .05)
        weak = model.fit([dict(r, net3=-.01, net5=-.12) for r in rows], SIGNAL)
        self.assertEqual(weak.priority(PAIR, .5, 4), 0)
        self.assertFalse(weak.predict(PAIR, vector(), 110)["adverse"])

    def test_fresh_other_phase_does_not_renew_old_continuation(self):
        exhausted = model.features(candles((100, 100, 99)), .5, 4)
        rows = [label(288+i, net3=-.01, net5=-.1) for i in range(32)]
        trained = model.fit([label(0, vec=exhausted), *rows], SIGNAL)
        score = trained.predict(PAIR, vector(), 110)
        self.assertFalse(score["ready"])
        self.assertFalse(score["adverse"])
        self.assertEqual(score["rank"], 0.)
        self.assertEqual((score["aligned"], score["markets"], score["hours"]), (32, 20, 7))
        self.assertEqual(score["latest"], rows[0]["measured"])

    def test_recovery_requires_fresh_small_losses_among_matches(self):
        rows = [label(288+i, net3=-.01, net5=-.1) for i in range(32)]
        score = model.fit([label(0), *rows], SIGNAL).predict(PAIR, vector(), 110)
        self.assertTrue(score["ready"])
        self.assertFalse(score["adverse"])
        self.assertEqual(score["recovery_latest"], rows[0]["measured"])

    def test_per_coin_estimate_shrinks_toward_peers_and_charges_only_added_cost(self):
        rows = [label(i) for i in range(40)]
        rows.extend(label(i, market=PAIR, net5=-.1) for i in range(40, 45))
        trained = model.fit(rows, SIGNAL)
        score = trained.predict(PAIR, vector(), 110)
        self.assertEqual(score["local"], 5)
        self.assertGreater(score["net5"], 0)
        self.assertLess(score["net5"], .1)
        self.assertAlmostEqual(score["probability"], 18/23)
        self.assertAlmostEqual(trained.predict(PAIR, vector(), 120)["net5"], score["net5"]-.008)
        self.assertAlmostEqual(trained.predict(PAIR, vector(), 105)["net5"], score["net5"])

    def test_recovery_only_from_aligned_small_losses_with_valid_follow_up(self):
        rows = [label(i, net3=-.04, net5=-.1) for i in range(40)]
        extra = [label(40, net3=-.041), label(41, net3=.001), label(42, aligned=False, net3=-.01)]
        score = model.fit(rows+extra, SIGNAL).predict(PAIR, vector(), 110)
        self.assertEqual((score["recovery_n"], score["recovery"]), (40, 0.))
        self.assertTrue(score["adverse"])
        smaller = model.fit(rows[:29], SIGNAL).predict(PAIR, vector(), 110)
        self.assertFalse(smaller["adverse"])
        rows.append(label(43, market=PAIR, net3=-.01, net5=.1))
        safer = model.fit(rows, SIGNAL).predict(PAIR, vector(), 110)
        self.assertAlmostEqual(safer["recovery"], 1/41)
        self.assertFalse(safer["adverse"])
