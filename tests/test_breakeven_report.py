import unittest
from decimal import Decimal

from bot.breakeven_report import _HORIZON_MS, _break_even_bps, _training_examples
from bot.training_market import TrainingBar
from bot.training_strategy import BAR_MS, BPS, FEATURE_NAMES


class BreakEvenReportTests(unittest.TestCase):
    def test_training_labels_exclude_outcome_at_or_after_validation_boundary(self):
        start = 1_800_000_000_000
        horizon_bars = _HORIZON_MS // BAR_MS
        prices = [Decimal(100)] * (horizon_bars + 3)
        prices[horizon_bars] = Decimal(102)
        prices[horizon_bars + 1] = Decimal(150)
        bars = [TrainingBar(start + i * BAR_MS, price, price, price, price, Decimal(1)) for i, price in enumerate(prices)]
        fit_end = start + _HORIZON_MS + BAR_MS
        vector = (0.0,) * len(FEATURE_NAMES)
        inputs = {start: vector, start + BAR_MS: vector, fit_end: vector}

        example, = _training_examples(bars, inputs, fit_end)
        self.assertEqual(example.signal_ms, start - 1)
        self.assertEqual(example.move_bps, Decimal(200))

    def test_break_even_move_matches_replay_cost_convention(self):
        fee = Decimal("0.004044")
        effective_adjustment = Decimal("0.0011")
        move = _break_even_bps(fee, effective_adjustment)
        opening_mid = Decimal(100)
        budget = Decimal(8)
        buy_price = opening_mid * (1 + effective_adjustment)
        bought_btc = budget / (buy_price * (1 + fee))
        exit_mid = opening_mid * (1 + move / BPS)
        net_proceeds = bought_btc * exit_mid * (1 - effective_adjustment) * (1 - fee)
        self.assertAlmostEqual(net_proceeds, budget, places=20)
