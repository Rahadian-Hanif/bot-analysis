import json
import unittest
from dataclasses import replace
from decimal import Decimal

from bot.forward_paper import ForwardConfig
from bot.hold_model import HOLD_MINUTES, assess, train
from bot.market import Candle
from bot.training_market import TrainingBar
from bot.training_strategy import BAR_MS
from tests.test_quote_paper import _quote


_START = 1_800_000_000_000
_CONFIG = ForwardConfig(
    _START, _START + 86_400_000, _START - 1, Decimal("0.004044"), Decimal(8), Decimal("0.03"),
    Decimal(1), Decimal(250), Decimal(120), 0, None,
)
_BOOK = _quote("101.99", "102", _START + 99 * BAR_MS)
_SIGNAL = [100] * 98 + [105]


def _history(after=104):
    # One upward crossover per cycle. The following candle opens at 102.
    closes = ([100] * 30 + [102] + [after] * 25) * 30
    return [
        TrainingBar(_START + (i - len(closes)) * BAR_MS, Decimal(closes[i - 1]), Decimal(200),
                    Decimal(80), Decimal(price), Decimal(1))
        for i, price in enumerate(closes)
    ]


def _candles(prices):
    return [
        Candle(_START + i * BAR_MS, _START + (i + 1) * BAR_MS - 1, Decimal(price))
        for i, price in enumerate(prices)
    ]


class HoldModelTests(unittest.TestCase):
    def test_same_completed_buy_signals_only_before_cutoff(self):
        history = _history()
        model = train(history, _START)
        self.assertEqual(model["status"], "ready")
        self.assertEqual(model["samples"], 28)
        expected = [_START + (31 + 56 * i - len(history)) * BAR_MS - 1 for i in range(2, 30)]
        for minutes in HOLD_MINUTES:
            rows = model["models"][str(minutes)]["normalized_examples"]
            self.assertEqual([row["signal_ms"] for row in rows], expected)
        earlier = train(history, _START - 2 * BAR_MS)
        self.assertEqual(earlier["samples"], model["samples"] - 1)
        self.assertEqual(earlier, train(history[:-2], _START - 2 * BAR_MS))
        with self.assertRaises(ValueError):
            assess(dict(model, cutoff_ms=_START + 1), _candles(_SIGNAL), _CONFIG, _BOOK)

    def test_exit_labels_use_first_sell_or_cap_and_never_future_high(self):
        history = _history()
        # Last BUY is followed by five higher closes, then a bearish crossover.
        for index, close in enumerate([90] * 5 + [109] * 15, start=len(history) - 20):
            history[index] = replace(history[index], close=Decimal(close))
        model = train(history, _START)
        for minutes, price in zip(HOLD_MINUTES, (104, 90, 90, 90)):
            last = model["models"][str(minutes)]["normalized_examples"][-1]
            self.assertAlmostEqual(float(last["move_bps"]), 10_000 * (price / 102 - 1))

    def test_recovery_uses_two_improving_closed_quarters_and_rising_sma(self):
        model = train([], _START)
        prices = [p for p in [110] * 21 + [100] * 10 + [101, 102] for _ in range(3)]
        result = assess(model, _candles(prices), _CONFIG, _BOOK)
        self.assertFalse(result["trend_up"])
        self.assertTrue(result["recovering"])
        self.assertLess(result["trend_gap_bps"], 0)
        for partial in ([200], [80, 78]):
            later = assess(model, _candles(prices + partial), _CONFIG, _BOOK)
            self.assertTrue(later["recovering"])
            self.assertEqual(later["trend_gap_bps"], result["trend_gap_bps"])
        weaker = assess(model, _candles(prices[:-1] + [97]), _CONFIG, _BOOK)
        self.assertFalse(weaker["recovering"])
        up = assess(model, _candles(_SIGNAL), _CONFIG, _BOOK)
        self.assertTrue(up["trend_up"])
        self.assertFalse(up["recovering"])
        self.assertTrue(all(not r["admitted"] and r["probability"] is None for r in up["horizons"].values()))

    def test_estimates_use_round_trip_costs_and_separate_volatility_gate(self):
        model = json.loads(json.dumps(train(_history(), _START)))
        candles = _candles(_SIGNAL)
        result = assess(model, candles, _CONFIG, _BOOK)
        expected = 8 * ((104 / 102) * (101.99 / 102) * 0.995956 ** 2 * 0.999 / 1.001 - 1)
        for row in result["horizons"].values():
            self.assertTrue(row["admitted"])
            self.assertEqual((row["neighbors"], row["wins"], row["probability"]), (25, 25, 1))
            self.assertAlmostEqual(row["expected_net_usdt"], expected)
        calm = assess(model, _candles(_SIGNAL[:-1] + ["100.01"]), _CONFIG, _BOOK)["horizons"]["15"]
        self.assertGreater(calm["expected_net_usdt"], 0)
        self.assertFalse(calm["admitted"])
        wide = assess(model, candles, _CONFIG, replace(_BOOK, bid=Decimal(99)))["horizons"]["30"]
        self.assertLess(wide["expected_net_usdt"], 0)
        self.assertFalse(wide["admitted"])
        loss = assess(train(_history(102), _START), candles, _CONFIG, _BOOK)["horizons"]["120"]
        self.assertFalse(loss["admitted"])
        self.assertEqual(loss["probability"], 0)
        candles[-4] = candles[-3]
        with self.assertRaises(ValueError):
            assess(model, candles, _CONFIG, _BOOK)
