import json
import unittest
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal as D

from bot.forward_paper import ForwardConfig
from bot.horizon_model import HORIZONS, decode_horizons, forecasts, train_horizons
from bot.live_exchange import MarketSnapshot
from bot.market import Candle
from bot.training_market import TrainingBar
from bot.training_strategy import BAR_MS


_START = 1_800_000_000_000
_CONFIG = ForwardConfig(
    _START, _START + 86_400_000, _START - 1, D("0.004044"), D(8), D("0.03"),
    D(1), D(250), D(120), 0, None,
)
_BOOK = MarketSnapshot(D("109.99"), D(110), D(0), D(8), D(".01"), D(".001"), None, D(".001"), D(5), None)
_BUY = [90] * 71 + [100] * 28 + [110]


def _bars(count=1000):
    return [
        TrainingBar(_START + (i - count) * BAR_MS, D(100), D(120), D(80), D(103), D(10))
        for i in range(count)
    ]


def _candles(prices=_BUY):
    return [Candle(_START + i * BAR_MS, _START + (i + 1) * BAR_MS - 1, D(p)) for i, p in enumerate(prices)]


class HorizonModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.payload = json.loads(json.dumps(train_horizons(_bars(), _START), allow_nan=False))
        cls.models = decode_horizons(cls.payload, _START)

    def test_non_overlapping_labels_use_exact_future_close_and_pre_entry_features(self):
        history = _bars()
        models = self.models
        self.assertEqual(set(models), set(HORIZONS))
        for minutes, model in models.items():
            duration = minutes * 60_000
            rows = model.normalized_examples
            self.assertTrue(all(b.signal_ms - a.signal_ms >= duration for a, b in zip(rows, rows[1:])))
            self.assertEqual(rows[-1].signal_ms + duration, _START - 1)
            self.assertEqual(rows[-1].move_bps, D(300))
        # Change just the last completed close. Inputs and earlier labels stay fixed.
        history[-1] = replace(history[-1], close=D(106))
        edited = decode_horizons(train_horizons(history, _START), _START)
        for minutes, model in models.items():
            new = edited[minutes].normalized_examples
            self.assertEqual(model.normalized_examples[:-1], new[:-1])
            self.assertEqual(model.normalized_examples[-1].features, new[-1].features)
            self.assertEqual(new[-1].move_bps, D(600))
        self.assertEqual(train_horizons(history, _START - 1), train_horizons(history[:-1], _START - 1))

    def test_costs_and_order_amount_apply_to_each_horizon(self):
        rows = forecasts(self.models, _candles(), _CONFIG, _BOOK)
        self.assertEqual([r["minutes"] for r in rows], list(HORIZONS))
        expected = 8 * (1.03 * (109.99 / 110) * .995956 ** 2 * .999 / 1.001 - 1)
        for row in rows:
            self.assertTrue(row["admitted"])
            self.assertEqual((row["probability"], row["neighbors"]), (1, 25))
            self.assertAlmostEqual(row["estimated_net_usdt"], expected)
        small = forecasts(self.models, _candles(), replace(_CONFIG, order_limit=D(6)), _BOOK)
        self.assertAlmostEqual(small[0]["estimated_net_usdt"], expected * 6 / 8)
        wide = forecasts(self.models, _candles(), _CONFIG, replace(_BOOK, bid=D("109.5")))
        self.assertTrue(all(not r["admitted"] and r["estimated_net_usdt"] > 0 for r in wide))

    def test_volatility_is_measured_per_horizon_and_buy_gates_remain(self):
        # Strong move more than six hours ago, low volatility over the last six hours.
        prices = [90] * 26 + ["99.98"] * 38 + [100] * 35 + ["100.1"]
        rows = forecasts(self.models, _candles(prices), _CONFIG, _BOOK)
        self.assertEqual([r["volatility_ok"] for r in rows], [False, True, True])
        self.assertEqual([r["admitted"] for r in rows], [False, True, True])
        weak_hour = _BUY.copy()
        weak_hour[-13] = 111
        for prices in (_BUY[:-1] + [100], [120] * 71 + [100] * 28 + [110], weak_hour,
                       ["99.99"] * 71 + [100] * 28 + ["100.01"]):
            self.assertFalse(any(r["admitted"] for r in forecasts(self.models, _candles(prices), _CONFIG, _BOOK)))
        end = _candles()[-1].close_time + 1 + 60 * 60_000
        limited = forecasts(self.models, _candles(), replace(_CONFIG, ends_ms=end), _BOOK)
        self.assertEqual([r["admitted"] for r in limited], [True, True, False])

    def test_insufficient_long_horizon_does_not_disable_a_shorter_one(self):
        saved = train_horizons(_bars(220), _START)
        models = decode_horizons(saved, _START)
        self.assertEqual(set(models), {30})
        short, *longer = forecasts(models, _candles(), _CONFIG, _BOOK)
        self.assertTrue(short["admitted"])
        self.assertTrue(all(not r["admitted"] and r["estimated_net_usdt"] is None for r in longer))
        saved["models"]["120"]["status"] = "ready"
        with self.assertRaises(ValueError):
            decode_horizons(saved, _START)

    def test_best_outlier_or_too_few_wins_cannot_authorize_a_buy(self):
        saved = train_horizons(_bars(220), _START)
        rows = saved["models"]["30"]["estimator"]["normalized_examples"]
        self.assertEqual(len(rows), 25)
        for moves, enough_wins in (([6000, 200, 200] + [0] * 22, True), ([4000, 4000] + [100] * 23, False)):
            for row, move in zip(rows, moves):
                row["move_bps"] = str(move)
            score = forecasts(decode_horizons(saved, _START), _candles(), _CONFIG, _BOOK)[0]
            self.assertFalse(score["admitted"])
            self.assertEqual(score["probability"] >= .12, enough_wins)
            self.assertEqual(score["estimated_net_usdt"] <= 0, enough_wins)

    def test_invalid_model_dates_shapes_and_candle_gaps_rejected(self):
        with self.assertRaises(ValueError):
            decode_horizons(self.payload, _START + 1)
        for patch in ({"minutes": 60}, {"samples": 100}, {"status": "invalid"}):
            saved = deepcopy(self.payload)
            saved["models"]["30"].update(patch)
            with self.assertRaises(ValueError):
                decode_horizons(saved, _START)
        for patch in ({"signal_ms": _START - 1}, {"move_bps": "Infinity"}, {"features": [float("nan")] * 5}):
            saved = deepcopy(self.payload)
            saved["models"]["120"]["estimator"]["normalized_examples"][-1].update(patch)
            with self.assertRaises(ValueError):
                decode_horizons(saved, _START)
        with self.assertRaises(ValueError):
            forecasts(self.models, _candles(), replace(_CONFIG, started_ms=_START - 1), _BOOK)
        with self.assertRaises(ValueError):
            forecasts(self.models, _candles()[:80] + _candles()[81:], _CONFIG, _BOOK)
