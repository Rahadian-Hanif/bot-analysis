import unittest
from dataclasses import replace
from decimal import Decimal
from unittest.mock import patch

from bot.config import Settings
from bot.training import _DAY_MS, _known_outcomes, evaluate_buy_filter
from bot.training_model import fit_buy_score
from bot.training_strategy import Sample


class TrainingPipelineTests(unittest.TestCase):
    def test_fit_scores_examples_and_handles_constant_features(self):
        model = fit_buy_score([((-3, 1), False), ((-1, 1), False), ((1, 1), True), ((3, 1), True)])
        self.assertGreater(model.score((3, 1)), model.score((-3, 1)))
        self.assertEqual(model.scales[1], 1.0)
        self.assertAlmostEqual(model.score((0, 1)), 0.5)

    def test_outcomes_on_next_period_boundary_are_excluded(self):
        inside = Sample(10, 11, (1.0,), {}, Decimal(20), 99)
        leaks = replace(inside, policy_exit_ms=100)
        unfinished = replace(inside, policy_exit_ms=None, policy_return_bps=None)
        self.assertEqual(_known_outcomes([inside, leaks, unfinished], 10, 100), [inside])

    def test_changing_test_labels_does_not_change_fit_or_threshold(self):
        start = 900_000
        end = start + 180 * _DAY_MS
        samples = []
        for day in range(1, 179):
            entry = start + day * _DAY_MS
            value = Decimal(30 if day % 2 == 0 else -25)
            samples.append(Sample(entry - 1, entry, (float(day % 2),), {1: value}, value, entry + 900_000))
        changed = [replace(sample, policy_return_bps=-sample.policy_return_bps)
                   if sample.entry_ms >= start + 135 * _DAY_MS else sample for sample in samples]

        def simulated(_bars, _settings, start_ms, end_ms, entries=None):
            trades = len(entries) if entries is not None else (end_ms - start_ms) // _DAY_MS
            return {"net_usdt": -Decimal(trades), "drawdown_pct": Decimal(1), "completed_trades": trades}

        with patch("bot.training.replay_training", side_effect=simulated):
            original, scores = evaluate_buy_filter([], samples, Settings.from_env(), start, end)
            retest, new_scores = evaluate_buy_filter([], changed, Settings.from_env(), start, end)
        self.assertEqual(original["model"], retest["model"])
        self.assertEqual(original["cutoff"], retest["cutoff"])
        self.assertEqual(scores, new_scores)
        self.assertNotEqual(original["dataset"]["selected_test_profitable"], retest["dataset"]["selected_test_profitable"])
