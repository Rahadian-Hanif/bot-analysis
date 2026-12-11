import os
import unittest
from dataclasses import replace
from decimal import Decimal
from unittest.mock import patch

from bot.config import INTERVAL_MS, Settings
from bot.evaluate import Metrics, _window_candidates
from bot.historical_backtest import historical_backtest
from bot.market import Candle


def historical_prices(count: int) -> list[Candle]:
    width = INTERVAL_MS["15m"]
    start = 1_700_000_000_000 // width * width
    return [
        Candle(start + index * width, start + (index + 1) * width - 1, Decimal(100 + abs(index % 23 - 11)))
        for index in range(count)
    ]


class HistoricalBacktestTests(unittest.TestCase):
    def setUp(self) -> None:
        with patch.dict(os.environ, clear=True):
            self.settings = Settings.from_env()

    def test_one_fixed_candidate_and_four_later_nonoverlapping_periods(self):
        candles = historical_prices(250)
        warmup = max(slow for _, slow in _window_candidates(self.settings))
        split = warmup + (len(candles) - warmup) // 3
        report = historical_backtest(self.settings, candles, len(candles))
        changed_future = [
            replace(candle, close=candle.close + 500) if index >= split else candle
            for index, candle in enumerate(candles)
        ]
        revised = historical_backtest(self.settings, changed_future, len(candles))

        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["candidate"]["training"], revised["candidate"]["training"])
        for window in ("fast_ma", "slow_ma"):
            self.assertEqual(report["candidate"][window], revised["candidate"][window])
        periods = report["periods"]
        self.assertEqual(len(periods), 4)
        self.assertEqual(sum(period["scored_candles"] for period in periods), len(candles) - split)
        preceding = [report["training_period"], *periods[:-1]]
        for earlier, later in zip(preceding, periods):
            self.assertLess(earlier["last_candle_close_utc"], later["first_candle_open_utc"])
        for name in ("baseline", "candidate"):
            summary = report[name]["summary"]
            self.assertEqual(Decimal(summary["net_quote"]), sum(Decimal(row[name]["net_quote"]) for row in periods))
            self.assertEqual(
                Decimal(summary["max_drawdown_pct"]), max(Decimal(row[name]["max_drawdown_pct"]) for row in periods),
            )

    def test_candidate_must_win_a_majority_even_with_more_total_profit(self):
        candles = historical_prices(250)
        warmup = max(slow for _, slow in _window_candidates(self.settings))
        chosen = (7, 16)

        def evaluate(scores: list[int]) -> dict:
            holdout = {}

            def replay(_candles, start, _end, settings):
                pair = settings.fast_ma, settings.slow_ma
                if start == warmup:
                    gain = 10 if pair == chosen else 0
                else:
                    index = holdout.setdefault(start, len(holdout))
                    gain = scores[index] if pair == chosen else 1
                return Metrics(Decimal(gain), Decimal(1), 4, 2, Decimal(gain))

            with patch("bot.historical_backtest._replay", side_effect=replay):
                return historical_backtest(self.settings, candles, len(candles))

        two_wins = evaluate([6, 6, -1, -1])
        self.assertTrue(two_wins["criteria"]["better_net_than_baseline"])
        self.assertFalse(two_wins["criteria"]["majority_periods"])
        self.assertFalse(two_wins["candidate_eligible"])
        three_wins = evaluate([2, 2, 2, -1])
        self.assertEqual(three_wins["candidate_win_periods"], 3)
        self.assertTrue(three_wins["candidate_eligible"])

    def test_gap_does_not_supply_fabricated_training_candles(self):
        candles = historical_prices(260)
        report = historical_backtest(self.settings, candles[:100] + candles[101:], len(candles))
        self.assertEqual(report["status"], "insufficient_data")
        self.assertEqual(report["coverage"]["missing_candles"], 1)
        self.assertEqual(report["coverage"]["older_candles_before_gap"], 100)
        self.assertEqual(report["coverage"]["contiguous_candles"], 159)
        self.assertIsNone(report["candidate"])

    def test_rejects_unclosed_misaligned_and_duplicate_candles(self):
        first, second = historical_prices(2)
        with patch("bot.historical_backtest.time.time_ns", return_value=second.close_time * 1_000_000):
            with self.assertRaisesRegex(ValueError, "Invalid historical candle"):
                historical_backtest(self.settings, [first, second], 2)
        with self.assertRaisesRegex(ValueError, "Invalid historical candle"):
            historical_backtest(self.settings, [replace(first, open_time=first.open_time + 1)], 1)
        with self.assertRaisesRegex(ValueError, "chronological"):
            historical_backtest(self.settings, [first, first], 2)
