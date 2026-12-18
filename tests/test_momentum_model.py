"""Synthetic walks only. No market, account or ledger access."""

import unittest

from bot.momentum_model import fit, training_bank


def _x(i):
    return dict(trigger="SMA 9/21", momentum_5_pct=i / 100, momentum_15_pct=i / 40,
                momentum_60_pct=i / 20, sma_gap_pct=i / 80, volatility_pct=0.2,
                volume_ratio=1 + i / 20, spread_pct=0.04, accel_5_pp=i / 200,
                volume_growth_ratio=1 + i / 10, volume_accel=i / 8, volume_3_ratio=1 + i / 30)


def _row(i):
    return dict(id=i, checked=i + 1, x=_x(i), net=0.1 if i == 0 else -0.1, reference=i == 0)


class MomentumModelTests(unittest.TestCase):
    def test_known_outcomes_only_and_unchanged_reference_weight(self):
        rows = [_row(i) for i in range(15)]
        self.assertIsNone(fit(rows, 15).predict(_x(0)))
        model = fit(rows, 16)
        self.assertEqual((model.trained, model.profitable), (15, 1))
        first = model.predict(_x(0))
        self.assertTrue(first["similar"])
        self.assertEqual((first["neighbors"], first["wins"], first["train_size"]), (7, 1, 15))
        self.assertGreater(first["estimate_usdt"], -0.5 / 7)
        self.assertLess(first["estimate_usdt"], 0.1)
        self.assertFalse(model.predict(_x(14))["similar"])
        self.assertAlmostEqual(model.predict(_x(14))["estimate_usdt"], -0.1)
        future = [dict(_row(0), checked=16, net=999), dict(_row(16), checked=17, net=999)]
        self.assertEqual(fit(rows + future, 16).predict(_x(0)), first)
        unmarked = [dict(r, reference=False) for r in rows]
        self.assertEqual(fit(unmarked, 16).predict(_x(0)), dict(first, similar=False))

    def test_accelerations_change_neighbors_and_ties_ignore_input_order(self):
        for key in ("accel_5_pp", "volume_accel", "volume_growth_ratio"):
            with self.subTest(key=key):
                rows = [dict(_row(i), checked=10, x=_x(0), net=0.03 if i < 7 else -0.09)
                        for i in range(14)]
                for row in rows[7:]:
                    row["x"][key] = 2
                rows.append(_row(80))
                model = fit(rows, 100)
                self.assertEqual(model.predict(_x(0))["wins"], 7)
                query = dict(_x(0), **{key: 2})
                self.assertEqual(model.predict(query)["wins"], 0)
                self.assertEqual(model.predict(query), fit(rows[::-1], 100).predict(query))
                # All 14 equidistant, oldest IDs win ties when observation times match.
                tied = [dict(r, x=_x(0)) for r in rows[:-1]] + [rows[-1]]
                self.assertEqual(fit(tied[::-1], 100).predict(_x(0))["wins"], 7)

    def test_incomplete_conflicting_or_degenerate_samples_abstain(self):
        rows = [_row(i) for i in range(15)]
        model = fit(rows, 40)
        for bad in (None, {}, dict(_x(0), trigger=""), dict(_x(0), spread_pct=True),
                    dict(_x(0), volume_ratio=-1), dict(_x(0), volume_accel=float("nan"))):
            self.assertIsNone(model.predict(bad))
        invalid = [None, dict(_row(20), net=float("inf")), dict(_row(21), x={}),
                   dict(_row(22), checked=True), dict(_row(23), reference=1)]
        self.assertEqual(fit(rows + invalid, 40).trained, 15)
        self.assertEqual(fit(rows + [dict(_row(0), net=-1)], 40).trained, 14)
        self.assertIsNone(fit([dict(r, x=_x(0)) for r in rows], 40).predict(_x(0)))

    def test_recent_sample_window_is_bounded_and_deterministic(self):
        rows = [_row(i) for i in range(1501)]
        model = fit(rows[::-1], 1600)
        self.assertEqual((model.trained, model.profitable), (1500, 0))
        self.assertFalse(model.predict(_x(0))["similar"])

    def test_scanner_window_keeps_all_prior_neighbors_after_late_bid(self):
        signal = 299999
        rows = [dict(_row(i), checked=10) for i in range(1501)]
        rows.append(dict(_row(2000), checked=signal + 50, net=9))
        bank = training_bank(rows, signal + 100)
        self.assertEqual(len(bank), 1501)
        for cutoff in (signal, signal + 300000):
            self.assertEqual(fit(bank, cutoff).predict(_x(0)), fit(rows, cutoff).predict(_x(0)))
