import os
import unittest
from dataclasses import replace
from decimal import Decimal
from unittest.mock import patch

from bot.breakeven_model import AnalogExample, fit_move_estimator
from bot.config import Settings
from bot.training_market import TrainingBar
from bot.training_strategy import BAR_MS, FEATURE_NAMES, HOUR_MS
from bot.two_hour_evaluation import HORIZON_MINUTES, NEIGHBORS, evaluate_two_hour_window, fit_two_hour_model


_START = 1_800_000_000_000
_PROFILE = (0.0,) * len(FEATURE_NAMES)


def _bar(index: int, price: Decimal) -> TrainingBar:
    return TrainingBar(_START + index * BAR_MS, price, price + 1, price - 1, price, Decimal(25 + index % 31))


def _constant_model(move_bps: int, latest_signal_ms: int):
    return fit_move_estimator([
        AnalogExample(latest_signal_ms - index, _PROFILE, Decimal(move_bps)) for index in range(NEIGHBORS)
    ], neighbors=NEIGHBORS)


class TwoHourEvaluationTests(unittest.TestCase):
    def setUp(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.settings = replace(Settings.from_env(), trade_quote=Decimal(8), slippage=Decimal("0.0011"))

    def test_fit_uses_two_hour_open_and_excludes_target_at_fit_endpoint(self):
        horizon_ms = HORIZON_MINUTES * 60_000
        entries = {_START + index * 3 * BAR_MS: _PROFILE for index in range(1, NEIGHBORS + 2)}
        fit_end_ms = max(entries) + horizon_ms
        first_index = 3
        prices = {
            first_index + 45 * 60_000 // BAR_MS: Decimal(150),
            first_index + horizon_ms // BAR_MS: Decimal(102),
            (fit_end_ms - _START) // BAR_MS: Decimal(250),
        }
        bars = [_bar(index, prices.get(index, Decimal(100))) for index in range((fit_end_ms - _START) // BAR_MS + 1)]

        with patch("bot.two_hour_evaluation.buy_signal_inputs", return_value=entries) as inputs:
            model, sample_count = fit_two_hour_model(bars, self.settings, fit_end_ms)

        self.assertEqual(inputs.call_args.args[0][-1].open_ms, fit_end_ms - BAR_MS)
        self.assertEqual(sample_count, NEIGHBORS)
        self.assertEqual(model.neighbors, NEIGHBORS)
        self.assertEqual(model.normalized_examples[0].move_bps, Decimal(200))
        self.assertNotIn(max(entries) - 1, {example.signal_ms for example in model.normalized_examples})

    def test_comparison_applies_same_costs_and_exit_policy_to_both_arms(self):
        bars = [_bar(index, Decimal(1000 + abs(index // 3 % 36 - 18) * 3))
                for index in range(72 * HOUR_MS // BAR_MS)]
        start_ms = _START + 54 * HOUR_MS
        end_ms = _START + 72 * HOUR_MS
        passed = evaluate_two_hour_window(bars, self.settings, _constant_model(104, _START - 1), start_ms, end_ms)
        rejected = evaluate_two_hour_window(bars, self.settings, _constant_model(100, _START - 1), start_ms, end_ms)

        self.assertGreater(passed["test_buy_signals"], 0)
        self.assertGreater(passed["baseline"]["completed_trades"], 0)
        self.assertEqual(passed["accepted_signals"], passed["test_buy_signals"])
        self.assertEqual(passed["candidate"], passed["baseline"])
        self.assertEqual(rejected["baseline"], passed["baseline"])
        self.assertEqual(rejected["accepted_signals"], 0)
        self.assertEqual(rejected["candidate"]["completed_trades"], 0)
        self.assertEqual(rejected["candidate"]["net_usdt"], 0)
        self.assertGreater(passed["break_even_bps"], Decimal(100))
        self.assertLess(passed["break_even_bps"], Decimal(104))

    def test_comparison_rejects_model_with_a_label_touching_the_new_period(self):
        start_ms = _START + 54 * HOUR_MS
        latest_signal_ms = start_ms - HORIZON_MINUTES * 60_000 - 1
        model = _constant_model(104, latest_signal_ms)

        with self.assertRaisesRegex(ValueError, "must precede"):
            evaluate_two_hour_window([], self.settings, model, start_ms, start_ms + HOUR_MS)
