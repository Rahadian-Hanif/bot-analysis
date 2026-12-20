"""Synthetic candle, outcome chronology and surge scoring checks."""

import unittest
from dataclasses import replace
from decimal import Decimal as D

from bot.scanner_activity import ActivityCandle
from bot.surge_model import detect, fit, signal_features
from bot.training_strategy import BAR_MS


_SIGNAL = 1_800_000_000_000 - 1
_BURST = dict(trigger="SMA 9/21", momentum_5_pct=1.025, momentum_15_pct=2.189, accel_5_pp=2.151,
              volume_ratio=4.08, volume_3_ratio=13.74, volume_growth_ratio=.13, spread_pct=.1126)


def _row(i, net=.04, x=None):
    signal = _SIGNAL - (i + 4) * BAR_MS
    return dict(id=i + 1, market=f"COIN{i}/USDT", signal=signal, checked=signal + 3 * BAR_MS + 3_000,
                limit=8., x=x or _BURST.copy(), net=net)


class SurgeTests(unittest.TestCase):
    def test_closed_candles_and_aggregate_volume_even_after_peak(self):
        bars = [ActivityCandle(t, t + BAR_MS - 1, D(100), D(120), D(80), D(10))
                for t in range(_SIGNAL + 1 - 21 * BAR_MS, _SIGNAL + 1, BAR_MS)]
        bars[-2] = replace(bars[-2], quote_volume=D(300))
        bars[-1] = replace(bars[-1], close=D(102), quote_volume=D(40))
        row = dict(signal_ms=_SIGNAL, bid=D("99.9"), ask="100", trigger="SMA 9/21")
        x = signal_features(bars, row)
        self.assertTrue(detect(x))
        self.assertAlmostEqual(x["volume_ratio"], 4.)
        self.assertLess(x["volume_growth_ratio"], 1.)
        self.assertGreater(x["volume_3_ratio"], 10.)
        self.assertAlmostEqual(x["spread_pct"], .1)
        self.assertFalse(signal_features(bars, dict(row, bid="101")))
        self.assertFalse(signal_features(bars, dict(row, signal_ms=_SIGNAL - BAR_MS)))
        self.assertFalse(signal_features(bars[:-1], row))
        self.assertFalse(signal_features([bars[1], *bars[1:]], row))

    def test_pattern_detection_and_profitability_are_separate(self):
        self.assertTrue(detect(_BURST))
        model = fit([], _SIGNAL)
        forecast = model.predict(_BURST)
        self.assertFalse(forecast["qualified"])
        self.assertEqual(forecast["neighbors"], 0)
        self.assertIsNone(forecast["estimate_usdt"])
        self.assertIsNone(forecast["median_net_usdt"])
        for k, v in (("momentum_5_pct", .69), ("momentum_15_pct", .99), ("accel_5_pp", .49),
                     ("volume_ratio", 2.9), ("volume_3_ratio", 2.9), ("volume_ratio", True),
                     ("spread_pct", float("nan")), ("trigger", None)):
            self.assertIsNone(model.predict(dict(_BURST, **{k: v})))

    def test_strict_time_boundary_and_deduplication(self):
        rows = [_row(i) for i in range(25)]
        baseline = fit(rows, _SIGNAL).predict(_BURST)
        at_cutoff = dict(rows[0], signal=_SIGNAL - 3 * BAR_MS, checked=_SIGNAL, net=-1)
        future = dict(at_cutoff, checked=_SIGNAL + 1)
        self.assertEqual(fit(rows + [at_cutoff, future], _SIGNAL).predict(_BURST), baseline)
        conflicting = [dict(rows[0], net=-1), dict(rows[1], id=81)]
        self.assertEqual(fit(rows + conflicting, _SIGNAL).trained, 23)
        malformed = [None, dict(rows[0], checked=rows[0]["signal"] + 1), dict(rows[0], net=float("inf")),
                     dict(rows[0], limit=0), dict(rows[0], limit=1e-320), dict(rows[0], x={})]
        self.assertEqual(fit(rows + malformed, _SIGNAL).trained, 25)

    def test_nearest_ties_never_use_profit_or_market_identity(self):
        rows = [_row(i) for i in range(25)] + [_row(25, net=-8)]
        rows.append(_row(26, net=-2, x=dict(_BURST, volume_ratio=200)))
        model = fit(rows, _SIGNAL)
        self.assertEqual(model.predict(_BURST), fit(rows[::-1], _SIGNAL).predict(_BURST))
        self.assertEqual(model.predict(_BURST)["wins"], 25)
        self.assertEqual(model.predict(rows[-1]["x"])["wins"], 24)

    def test_scale_net_and_preserve_risk_checks(self):
        rows = [_row(i, .08 if i < 15 else -.04) for i in range(25)]
        self.assertFalse(fit(rows[:-1], _SIGNAL).predict(_BURST)["qualified"])
        model = fit(rows, _SIGNAL)
        pred = model.predict(_BURST, D(6))
        self.assertTrue(pred["qualified"])
        self.assertEqual((pred["neighbors"], pred["wins"]), (25, 15))
        self.assertAlmostEqual(pred["median_net_usdt"], .06)
        self.assertAlmostEqual(pred["estimate_usdt"], .024)
        self.assertAlmostEqual(model.predict(_BURST)["estimate_usdt"], .032)
        self.assertFalse(model.predict(dict(_BURST, spread_pct=.21))["qualified"])
        self.assertIsNone(model.predict(_BURST, 9))
        self.assertIsNone(model.predict(_BURST, D("NaN")))
        rows[14]["net"] = -.04
        self.assertFalse(fit(rows, _SIGNAL).predict(_BURST)["qualified"])

    def test_large_winner_cannot_mask_losses(self):
        rows = [_row(i, .01 if i < 15 else -.04) for i in range(25)]
        rows[0]["net"] = 1.5
        pred = fit(rows, _SIGNAL).predict(_BURST)
        self.assertEqual(pred["wins"], 15)
        self.assertGreater(pred["median_net_usdt"], 0)
        self.assertLess(pred["estimate_usdt"], 0)
        self.assertFalse(pred["qualified"])
