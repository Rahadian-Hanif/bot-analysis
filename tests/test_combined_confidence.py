import sys
import unittest
from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import patch

from bot.adaptive_model import assess, load_estimator, train
from bot.combined_strategy import confident, evaluate
from bot.horizon_model import decode_horizons, forecasts, train_horizons
from tests.test_adaptive_model import _history
from tests.test_horizon_model import _BOOK, _CONFIG, _START, _bars, _candles


def _moves(model, moves):
    """Fix the entire neighborhood so nearest-neighbor ordering cannot affect counts."""
    rows = tuple(replace(row, move_bps=D(move)) for row, move in zip(model.normalized_examples, moves))
    return replace(model, normalized_examples=rows)


class ConfidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.meta = train(_history(112), _START)
        cls.base = load_estimator(cls.meta)
        cls.long = decode_horizons(train_horizons(_bars(2000), _START, horizons=(180, 240)),
                                   _START, horizons=(180, 240))
        cls.book = replace(_BOOK, bid_quantity=D(5), ask_quantity=D(5))

    def decision(self, moves, models=None, **kwargs):
        return evaluate(self.meta, _moves(self.base, moves), models or {}, _candles(), _CONFIG, self.book, **kwargs)

    def test_positive_mean_and_median_alone_cannot_qualify(self):
        weak = self.decision([400] * 14 + [0] * 11)
        self.assertGreater(weak["estimated_net_usdt"], 0)
        self.assertGreater(weak["median_net_usdt"], 0)
        self.assertEqual((weak["wins"], weak["probability"]), (14, .56))
        self.assertFalse(weak["admitted"])
        self.assertIn("15/25", weak["reason"])
        passed = self.decision([400] * 15 + [0] * 10)
        self.assertEqual((passed["wins"], passed["probability"]), (15, .60))
        self.assertTrue(passed["admitted"])
        median = 8 * (1.04 * (109.99 / 110) * .995956 ** 2 * .999 / 1.001 - 1)
        self.assertAlmostEqual(passed["median_net_usdt"], median)

    def test_single_large_winner_does_not_distort_live_or_change_paper(self):
        moves = [6000] + [115] * 14 + [0] * 10
        old = assess(self.meta, _candles(), _CONFIG, self.book, scanner_estimator=_moves(self.base, moves))
        self.assertTrue(old["admitted"])
        row = self.decision(moves)
        self.assertEqual(row["wins"], 15)
        self.assertLess(row["estimated_net_usdt"], 0)
        self.assertFalse(row["admitted"])

    def test_shell_like_long_horizon_rejected_but_another_horizon_can_qualify(self):
        models = {180: _moves(self.long[180], [700] * 12 + [0] * 13)}
        old = forecasts(models, _candles(), _CONFIG, self.book, horizons=(180,))
        self.assertTrue(old[0]["admitted"])
        row = self.decision([0] * 25, models)
        self.assertFalse(row["admitted"])
        self.assertEqual((row["horizon_minutes"], row["wins"]), (180, 12))
        self.assertGreater(row["estimated_net_usdt"], 0)
        self.assertLess(row["median_net_usdt"], 0)
        models[240] = _moves(self.long[240], [300] * 15 + [0] * 10)
        passed = self.decision([0] * 25, models)
        self.assertTrue(passed["admitted"])
        self.assertEqual((passed["horizon_minutes"], passed["wins"]), (240, 15))
        self.assertFalse(passed["forecasts"][-2]["admitted"])

    def test_invalid_missing_or_inconsistent_score_is_never_accepted(self):
        row = dict(neighbors=25, wins=15, probability=.60, estimated_net_usdt=.04, median_net_usdt=.01)
        self.assertTrue(confident(row))
        for key in row:
            self.assertFalse(confident({k: v for k, v in row.items() if k != key}))
            for value in (None, True, 0, -1, "15", float("nan"), float("inf")):
                with self.subTest(key=key, value=value):
                    self.assertFalse(confident({**row, key: value}))
        self.assertFalse(confident(dict(row, probability=.64)))
        self.assertFalse(confident(dict(row, neighbors=24)))
        self.assertFalse(confident(dict(row, wins=15.0)))

    def test_confidence_is_checked_against_exit_outcomes(self):
        def rescore(choices, exit_models, *args, adaptive):
            if exit_models:
                wins = exit_models[15]
                choices[0].update(wins=wins, probability=wins / 25, exit_trained=True)

        with patch.dict(sys.modules, {"bot.exit_learning": SimpleNamespace(rescore=rescore)}):
            self.assertFalse(self.decision([400] * 25, exit_models={})["admitted"])
            self.assertFalse(self.decision([400] * 25, exit_models={15: 14})["admitted"])
            row = self.decision([400] * 14 + [0] * 11, exit_models={15: 15})
            self.assertTrue(row["admitted"])
            self.assertTrue(row["exit_trained"])
