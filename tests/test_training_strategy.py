import os
import unittest
from dataclasses import replace
from decimal import Decimal
from unittest.mock import patch

from bot.config import Settings
from bot.training_strategy import (
    BAR_MS, HORIZONS, HOUR_MS, TrainingBar, buy_signal_inputs, features_for_buy_signal, replay_training, training_samples,
)


def candles() -> list[TrainingBar]:
    begin = 1_700_000_000_000 // HOUR_MS * HOUR_MS
    rows = []
    for index in range(100 * HOUR_MS // BAR_MS):
        price = Decimal(1000 + abs(index // 3 % 36 - 18) * 3)
        rows.append(TrainingBar(begin + index * BAR_MS, price, price + 1, price - 1, price, Decimal(25 + index % 31)))
    return rows


class TrainingStrategyTests(unittest.TestCase):
    def setUp(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.settings = replace(Settings.from_env(), trade_quote=Decimal(8))
        self.bars = candles()

    def test_future_open_does_not_change_features_of_a_finalized_signal(self):
        original = training_samples(self.bars, self.settings)[0]
        self.assertEqual(original.signal_ms + 1, original.entry_ms)
        index = (original.entry_ms - self.bars[0].open_ms) // BAR_MS
        at_open = list(self.bars)
        bar = at_open[index]
        at_open[index] = replace(bar, open_price=bar.open_price * 2, high=bar.high * 2, volume=bar.volume * 10)
        self.assertEqual(training_samples(at_open, self.settings)[0].features, original.features)

        modified = list(self.bars)
        gap = modified[index + 1]
        modified[index + 1] = replace(
            gap, open_price=gap.open_price / 2, low=gap.low / 2,
        )
        changed = training_samples(modified, self.settings)[0]
        self.assertEqual(changed.features, original.features)
        self.assertEqual(changed.entry_ms, original.entry_ms)
        self.assertEqual(changed.policy_exit_ms, gap.open_ms)
        self.assertEqual(set(changed.horizon_returns_bps), set(HORIZONS))
        self.assertTrue(all(value == changed.policy_return_bps for value in changed.horizon_returns_bps.values()))

    def test_unobserved_exit_is_missing_instead_of_forced_at_data_end(self):
        sample = training_samples(self.bars, self.settings)[0]
        entry = (sample.entry_ms - self.bars[0].open_ms) // BAR_MS
        at_end = training_samples(self.bars[:entry + 1], self.settings)[0]
        self.assertEqual(at_end.features, sample.features)
        self.assertEqual(at_end.horizon_returns_bps, {})
        self.assertIsNone(at_end.policy_return_bps)
        self.assertIsNone(at_end.policy_exit_ms)

    def test_feature_only_inputs_use_training_features_without_calculating_labels(self):
        expected = [(sample.entry_ms, sample.features) for sample in training_samples(self.bars, self.settings)]
        self.assertTrue(expected)
        with patch("bot.training_strategy._sample_labels", side_effect=AssertionError("Unexpected label calculation")):
            self.assertEqual(list(buy_signal_inputs(self.bars, self.settings).items()), expected)

    def test_forward_features_match_training_at_exact_signal_close(self):
        sample = training_samples(self.bars, self.settings)[0]
        entry = (sample.entry_ms - self.bars[0].open_ms) // BAR_MS
        self.assertEqual(features_for_buy_signal(self.bars[:entry], sample.signal_ms, self.settings), sample.features)
        with self.assertRaisesRegex(ValueError, "exact fifteen-minute"):
            features_for_buy_signal(self.bars[:entry + 1], sample.signal_ms, self.settings)
        flat = [replace(bar, open_price=Decimal(100), high=Decimal(100), low=Decimal(100), close=Decimal(100))
                for bar in self.bars[:entry]]
        self.assertIsNone(features_for_buy_signal(flat, sample.signal_ms, self.settings))

    def test_one_accepted_buy_has_same_real_exit_as_its_policy_label(self):
        sample = training_samples(self.bars, self.settings)[0]
        self.assertIsNotNone(sample.policy_exit_ms)
        self.assertIsNotNone(sample.policy_return_bps)
        result = replay_training(self.bars, self.settings, sample.entry_ms, sample.policy_exit_ms + BAR_MS,
                                 frozenset((sample.signal_ms,)))
        self.assertEqual(result["buy_entries"], 1)
        self.assertEqual(result["completed_trades"], 1)
        expected = sample.policy_return_bps * self.settings.trade_quote / 10_000
        self.assertAlmostEqual(result["net_usdt"], expected, places=10)

    def test_blocked_buys_and_missing_bars(self):
        start = self.bars[0].open_ms + 60 * HOUR_MS
        end = self.bars[-1].open_ms + BAR_MS
        flat = replay_training(self.bars, self.settings, start, end, frozenset())
        self.assertEqual(flat["net_usdt"], 0)
        self.assertEqual(flat["drawdown_pct"], 0)
        self.assertEqual(flat["buy_entries"], 0)
        self.assertGreater(flat["blocked_signals"], 0)
        with self.assertRaisesRegex(ValueError, "contiguous"):
            training_samples(self.bars[:100] + self.bars[101:], self.settings)


if __name__ == "__main__":
    unittest.main()
