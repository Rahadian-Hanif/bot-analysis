import json
import unittest
from dataclasses import replace
from decimal import Decimal

from bot.adaptive_model import assess, train
from bot.forward_paper import ForwardConfig
from bot.market import Candle
from bot.training_market import TrainingBar
from bot.training_strategy import BAR_MS
from tests.test_quote_paper import _quote


_START = 1_800_000_000_000
_SIGNAL = [90] * 36 + [100] * 28 + [110]
_CONFIG = ForwardConfig(
    _START, _START + 86_400_000, _START - 1, Decimal("0.004044"), Decimal(8), Decimal("0.03"),
    Decimal(1), Decimal(250), Decimal(120), 0, None,
)
_BOOK = _quote("109.99", "110", _START + BAR_MS)


def _history(after: int) -> list[TrainingBar]:
    # Each quarter-hour has the same forward return in a steadily rising trend.
    count = 180
    return [
        TrainingBar(
            _START + (index - count) * BAR_MS, Decimal(110) * scale, Decimal(200),
            Decimal(89), Decimal(after) * scale, Decimal(5),
        )
        for index in range(count)
        for scale in [1 + Decimal(index // 3) / 10000]
    ]


def _candles(prices: list) -> list[Candle]:
    return [
        Candle(_START + index * BAR_MS, _START + (index + 1) * BAR_MS - 1, Decimal(price))
        for index, price in enumerate(prices)
    ]


class AdaptiveModelTests(unittest.TestCase):
    def test_outcomes_require_a_full_horizon_before_cutoff(self):
        history = _history(112)
        model = train(history, _START)
        self.assertEqual(model["status"], "ready")
        stamps = [row["signal_ms"] for row in model["estimator"]["normalized_examples"]]
        self.assertTrue(all(b - a >= 3 * BAR_MS for a, b in zip(stamps, stamps[1:])))
        earlier = train(history, _START - 1)
        self.assertEqual(earlier["samples"], model["samples"] - 1)
        self.assertEqual(earlier, train(history[:-1], _START - 1))
        late_model = dict(model, cutoff_ms=_START + 1)
        with self.assertRaises(ValueError):
            assess(late_model, _candles(_SIGNAL), _CONFIG, _BOOK)

    def test_net_forecast_uses_completed_move_and_both_sides_of_the_book(self):
        model = json.loads(json.dumps(train(_history(112), _START)))
        estimate = assess(model, _candles(_SIGNAL), _CONFIG, _BOOK)
        self.assertTrue(estimate["admitted"])
        self.assertEqual((estimate["neighbors"], estimate["probability"]), (25, 1))
        expected = 8 * ((112 / 110) * (109.99 / 110) * 0.995956 ** 2 * 0.999 / 1.001 - 1)
        self.assertAlmostEqual(estimate["estimated_net_usdt"], expected)
        wide = assess(model, _candles(_SIGNAL), _CONFIG, replace(_BOOK, bid=Decimal(108)))
        self.assertFalse(wide["admitted"])
        self.assertLess(wide["estimated_net_usdt"], 0)
        # Even though the artificial high is 200, the 15m close of 111 cannot recover costs.
        loss = assess(train(_history(111), _START), _candles(_SIGNAL), _CONFIG, _BOOK)
        self.assertEqual(loss["probability"], 0)
        self.assertFalse(loss["admitted"])

    def test_volatility_regime_and_non_buy_context_are_independent_gates(self):
        model = train(_history(112), _START)
        calm = assess(model, _candles(["99.98"] * 36 + [100] * 28 + ["100.01"]), _CONFIG, _BOOK)
        self.assertGreater(calm["estimated_net_usdt"], 0)
        self.assertFalse(calm["volatility_ok"])
        self.assertFalse(calm["admitted"])
        for price, regime in ((100, "sideways"), (90, "bearish")):
            result = assess(model, _candles(_SIGNAL[:-1] + [price]), _CONFIG, _BOOK)
            self.assertEqual(result["regime"], regime)
            self.assertFalse(result["admitted"])
            self.assertIsNone(result["probability"])
        empty = assess(train([], _START), _candles(_SIGNAL), _CONFIG, _BOOK)
        self.assertFalse(empty["admitted"])
        self.assertIsNone(empty["estimated_net_usdt"])
        candles = _candles(_SIGNAL)
        candles[5] = candles[4]
        with self.assertRaises(ValueError):
            assess(model, candles, _CONFIG, _BOOK)
