import os
import unittest
from decimal import Decimal
from unittest.mock import patch

from bot.config import INTERVAL_MS, Settings
from bot.evaluate import dashboard_evaluation, evaluation_progress


def recorded_prices(count: int, *, add_gap: bool = False) -> list[dict]:
    width = INTERVAL_MS["15m"]
    start = 1_767_225_600_000
    opens = [start + index * width for index in range(count)]
    if add_gap:
        opens = [start - width * 2, *opens]
    return [
        {"candle_open": opened, "candle_close": opened + width - 1,
         "price": str(100 + abs((index % 18) - 9))}
        for index, opened in reversed(list(enumerate(opens)))
    ]


class EvaluationTests(unittest.TestCase):
    def evaluation(self, rows: list[dict]) -> dict:
        with patch.dict(os.environ, clear=True):
            settings = Settings.from_env()
        status = {"symbol": settings.symbol, "interval": settings.interval}
        with (
            patch("bot.evaluate.read_status", return_value=status),
            patch("bot.evaluate.read_decisions", return_value=rows),
        ):
            return dashboard_evaluation(settings, "unused.db")

    def test_insufficient_data_counts_only_contiguous_tail(self):
        result = self.evaluation(recorded_prices(125, add_gap=True))
        self.assertEqual(result["progress"], {
            "contiguous_candles": 125, "required_candles": 126, "older_rows_before_gap": 1,
        })
        self.assertIsNone(result["report"])

    def test_progress_can_compute_readiness_without_replaying_strategy(self):
        with patch.dict(os.environ, clear=True):
            settings = Settings.from_env()
        with (
            patch("bot.evaluate.read_status", return_value={"symbol": settings.symbol, "interval": settings.interval}),
            patch("bot.evaluate.read_decisions", return_value=recorded_prices(126)),
            patch("bot.evaluate._evaluation_report") as replay,
        ):
            progress = evaluation_progress(settings, "unused.db")
        self.assertEqual((progress["contiguous_candles"], progress["required_candles"]), (126, 126))
        replay.assert_not_called()

    def test_minimum_history_reports_separate_training_and_held_out_results(self):
        result = self.evaluation(recorded_prices(126))
        report = result["report"]
        training = report["training_period"]
        held_out = report["held_out_period"]
        self.assertLess(training["last_candle_close_utc"], held_out["first_candle_open_utc"])
        self.assertEqual((training["scored_candles"], held_out["scored_candles"]), (70, 30))
        initial = Decimal(report["starting_quote_per_period"])
        for name in ("baseline", "candidate"):
            metrics = report[name]["held_out"]
            self.assertAlmostEqual(Decimal(metrics["net_quote"]), Decimal(metrics["return_pct"]) * initial / 100)
            self.assertGreaterEqual(Decimal(metrics["max_drawdown_pct"]), 0)
