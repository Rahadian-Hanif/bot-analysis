import unittest
from dataclasses import replace
from decimal import Decimal
from unittest.mock import patch

from bot.breakeven_model import AnalogExample, fit_move_estimator
from bot.config import Settings
from bot.policy_evaluation import (
    MIN_BREAKEVEN_PCT, NEIGHBORS, _sample_policy_exit, _score_buy, fit_policy_model,
)
from bot.training_market import TrainingBar
from bot.training_strategy import BAR_MS, FEATURE_NAMES


_START = 1_800_000_000_000
_FEATURES = (0.0,) * len(FEATURE_NAMES)
_BUY = (Decimal(100),) * 21 + (Decimal(101),)
_SELL = (Decimal(100),) * 21 + (Decimal(99),)


def _bar(index: int, price: int) -> TrainingBar:
    value = Decimal(price)
    return TrainingBar(_START + index * BAR_MS, value, value, value, value, Decimal(1))


class PolicyEvaluationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = replace(
            Settings.from_env(), fast_ma=9, slow_ma=21, trade_quote=Decimal(8), initial_quote=Decimal(1000),
            max_position_quote=Decimal(250), max_daily_loss_quote=Decimal(30),
            stop_loss=Decimal("0.03"), fee_rate=Decimal("0.004044"), slippage=Decimal("0.0011"),
        )

    def test_scores_require_both_break_even_frequency_and_positive_mean_net(self):
        cases = (
            ([0] + [500] * 4 + [-50] * 20, 5, Decimal("0.032"), "accepted"),
            ([900] * 4 + [-100] * 21, 4, Decimal("0.048"), "low_break_even_probability"),
            ([100] * 5 + [-100] * 20, 5, Decimal("-0.048"), "nonpositive_expected_net"),
        )
        for returns, break_even, expected_net, reason in cases:
            with self.subTest(reason=reason):
                model = fit_move_estimator([
                    AnalogExample(_START + index, _FEATURES, Decimal(value)) for index, value in enumerate(returns)
                ], neighbors=NEIGHBORS)
                score = _score_buy(model, _FEATURES, Decimal(8), MIN_BREAKEVEN_PCT)
                self.assertEqual(score["break_even_count"], break_even)
                self.assertEqual(score["expected_net_usdt"], expected_net)
                self.assertEqual(score["reason"], reason)
                self.assertEqual(score["accepted"], reason == "accepted")

    def test_uses_same_stop_and_sell_rules_and_keeps_open_outcomes_pending(self):
        bars = [_bar(0, 100), _bar(1, 95), _bar(2, 110)]
        histories = {bars[0].open_ms: _BUY, bars[2].open_ms: _SELL}
        stop = _sample_policy_exit(bars, 0, histories, self.settings)
        self.assertEqual((stop.exit_reason, stop.exit_ms), ("stop_loss", bars[1].open_ms))
        self.assertLess(stop.net_usdt, 0)

        bars[1] = _bar(1, 100)
        sell = _sample_policy_exit(bars, 0, histories, self.settings)
        self.assertEqual((sell.exit_reason, sell.exit_ms), ("bearish_crossover", bars[2].open_ms))
        self.assertGreater(sell.net_usdt, 0)

        pending = _sample_policy_exit(bars[:2], 0, histories, self.settings)
        self.assertIsNone(pending.exit_ms)
        self.assertIsNone(pending.net_usdt)

    def test_fit_excludes_an_exit_at_the_exclusive_end(self):
        bars = [_bar(index, 100 if index % 3 != 1 else 95) for index in range(3 * NEIGHBORS + 2)]
        inputs = {bar.open_ms: _FEATURES for bar in bars[::3]}
        histories = dict.fromkeys(inputs, _BUY)
        fit_end = bars[-1].open_ms
        with (
            patch("bot.policy_evaluation.buy_signal_inputs", return_value=inputs),
            patch("bot.policy_evaluation._signal_history", return_value=histories),
        ):
            model = fit_policy_model(bars, self.settings, fit_end)
        self.assertEqual(len(model.normalized_examples), NEIGHBORS)
        self.assertNotIn(fit_end - BAR_MS - 1, {example.signal_ms for example in model.normalized_examples})
