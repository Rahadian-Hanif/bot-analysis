"""Synthetic realized outcomes, no worker or exchange calls."""

import os
import unittest
from decimal import Decimal as D
from unittest.mock import patch

from bot.settled_risk import assess, mode, summary


_DAY = 86_400_000
_NOW = 20 * _DAY
_ROW = dict(market="SHELL/USDT", trigger="SMA 9/21", horizon_minutes=30,
            wins=18, spread_bps=10, volatility_bps=100)


def _sample(age, net, **fields):
    return dict(dict(market=_ROW["market"], signal_ms=_NOW - age - 900_000, closed_ms=_NOW - age,
                     net_usdt=net, return_pct=net * 12.5, trigger=None, horizon_minutes=None), **fields)


class SettledRiskTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, LIVE_MULTI_AI_RISK="tiered")
        env.start()
        self.addCleanup(env.stop)

    def test_sparse_and_unknown_evidence_is_medium_and_preserves_smaller_limit(self):
        for samples in ([], [_sample(500, .03)], [_sample(i, -.1, market="WOO/USDT") for i in range(3)]):
            result = assess(samples, _ROW, D(8), _NOW)
            self.assertEqual((result["level"], result["cap_usdt"]), ("medium", "6"))
            self.assertEqual(assess(samples, _ROW, D("5.5"), _NOW)["cap_usdt"], "5.5")
        self.assertIsNone(assess([], _ROW, D(8), _NOW)["mean_pct"])

    def test_three_recent_pair_losses_block_even_with_an_outlier_gain_then_expire(self):
        samples = [_sample(i * 1000, -.02) for i in (1, 2, 3)] + [_sample(4000, .9)]
        result = assess(samples, _ROW, D(8), _NOW)
        self.assertGreater(result["mean_pct"], 0)
        self.assertEqual((result["level"], result["losses"], result["cap_usdt"]), ("high", 3, "0"))
        self.assertEqual(assess(samples, _ROW, D(8), _NOW + _DAY - 3000)["level"], "medium")
        self.assertEqual(assess(samples, _ROW, D(8), _NOW + 7 * _DAY)["neighbors"], 0)
        samples.insert(0, _sample(100, .03))
        samples.insert(0, _sample(200, .03))
        self.assertEqual(assess(samples, _ROW, D(8), _NOW)["level"], "medium")

    def test_favorable_pair_needs_strong_scanner_and_never_increases_cap(self):
        samples = [_sample(i, .01) for i in range(10)]
        result = assess(samples, _ROW, D(20), _NOW)
        self.assertEqual((result["level"], result["neighbors"], result["cap_usdt"]), ("low", 8, "8"))
        self.assertEqual(assess(samples, _ROW, D("5.7"), _NOW)["cap_usdt"], "5.7")
        for changes in (dict(wins=17), dict(spread_bps=25), dict(volatility_bps=49),
                        dict(volatility_bps=301), dict(spread_bps=None), dict(volatility_bps=float("nan"))):
            self.assertEqual(assess(samples, dict(_ROW, **changes), D(8), _NOW)["level"], "medium")

    def test_trigger_and_horizon_weight_matches_without_looking_ahead(self):
        samples = [_sample(i, .01) for i in (2, 3, 4)] + [
            _sample(1, -.01, trigger="SMA 9/21", horizon_minutes=30),
            _sample(10000, 1, available_ms=_NOW + 1), _sample(-100, 1)]
        result = assess(samples, _ROW, D(8), _NOW)
        self.assertEqual(result["neighbors"], 4)
        self.assertLess(result["mean_pct"], 0)
        self.assertEqual(result["level"], "medium")
        changed = dict(_ROW, horizon_minutes=60)
        self.assertEqual(assess(samples, changed, D(8), _NOW)["level"], "low")
        samples[3]["closed_ms"] = _NOW - 2 * _DAY
        self.assertEqual(assess(samples, _ROW, D(8), _NOW)["level"], "low")

    def test_summary_is_public_and_does_not_pool_other_pairs_for_risk(self):
        samples = [_sample(i, -.01, client_id="private") for i in range(7)]
        samples += [_sample(1500, .09, market="WOO/USDT"), _sample(1600, 0, market="WOO/USDT")]
        stats, markets = summary(samples[::-1], D(8), _NOW)
        self.assertEqual((stats["count"], stats["wins"], stats["losses"]), (9, 1, 7))
        self.assertAlmostEqual(stats["net_usdt"], .02)
        self.assertEqual(len(stats["latest"]), 6)
        self.assertNotIn("client_id", stats["latest"][0])
        self.assertEqual(stats["latest"][0]["closed_ms"], _NOW)
        self.assertEqual([(p["market"], p["level"], p["cap_usdt"]) for p in markets],
                         [("SHELL/USDT", "high", "0"), ("WOO/USDT", "medium", "6")])

    def test_off_keeps_limit_and_invalid_config_is_rejected(self):
        samples = [_sample(i, -.1) for i in range(4)]
        del os.environ["LIVE_MULTI_AI_RISK"]
        self.assertEqual(mode(), "off")
        self.assertEqual(assess(samples, _ROW, D("7.5"), _NOW)["cap_usdt"], "7.5")
        self.assertEqual(summary(samples, D(8), _NOW)[1][0]["cap_usdt"], "8")
        os.environ["LIVE_MULTI_AI_RISK"] = "yes"
        with self.assertRaises(ValueError):
            mode()
