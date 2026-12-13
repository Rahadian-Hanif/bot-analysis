import os
import unittest
from dataclasses import replace
from decimal import Decimal
from unittest.mock import patch

from bot.buy_horizon_audit import audit_buy_horizons
from bot.config import Settings
from bot.training_market import TrainingBar
from bot.training_strategy import BAR_MS


_START = 1_800_000_000_000


def _bars(exit_prices: dict[int, int] | None = None) -> list[TrainingBar]:
    prices = exit_prices or {}
    rows = []
    for index in range(66):
        opened = Decimal(prices.get(index, 100))
        close = Decimal(110 if index in (8, 14) else 100)
        low, high = min(opened, close), max(opened, close)
        if index == 10:
            low, high = Decimal(30), Decimal(250)
        rows.append(TrainingBar(_START + index * BAR_MS, opened, high, low, close, Decimal(1)))
    return rows


class BuyHorizonAuditTests(unittest.TestCase):
    def setUp(self):
        with patch.dict(os.environ, {}, clear=True):
            self.settings = replace(
                Settings.from_env(), fast_ma=1, slow_ma=2,
                initial_quote=Decimal(1_000), max_position_quote=Decimal(250), trade_quote=Decimal(8),
                fee_rate=Decimal("0.01"), slippage=Decimal("0.02"),
            )
        self.bars = _bars({18: 114, 24: 100, 33: 90, 39: 100, 57: 119, 63: 110})
        self.start = _START + 9 * BAR_MS
        self.end = _START + len(self.bars) * BAR_MS

    def test_each_raw_buy_is_measured_at_exact_elapsed_open_after_both_sides_of_costs(self):
        report = audit_buy_horizons(self.bars, self.settings, self.start, self.end)
        self.assertEqual(report["buy_signals"], 2)
        for row, minutes, breakeven, median_exit_value in zip(
            report["horizons"], (45, 120, 240), (1, 0, 2), ("103.8114", "92.169", "111.0879"),
        ):
            with self.subTest(minutes=minutes):
                self.assertEqual(
                    (row["minutes"], row["eligible_signals"], row["breakeven_count"]), (minutes, 2, breakeven),
                )
                self.assertEqual(row["breakeven_pct"], 50 * breakeven)
                expected = (Decimal(median_exit_value) - Decimal("103.02")) / Decimal("103.02")
                self.assertAlmostEqual(row["median_net_bps"], expected * 10_000, places=22)
                self.assertAlmostEqual(row["median_net_usdt"], expected * 8, places=22)

    def test_targets_at_the_exclusive_boundary_are_unavailable_and_exact_zero_is_break_even(self):
        settings = replace(self.settings, fee_rate=Decimal(0), slippage=Decimal(0))
        end = _START + 57 * BAR_MS
        report = audit_buy_horizons(_bars(), settings, self.start, end)
        self.assertEqual(report["buy_signals"], 2)
        forty_five, two_hours, four_hours = report["horizons"]
        self.assertEqual(forty_five["breakeven_count"], 2)
        self.assertEqual(two_hours["breakeven_pct"], 100)
        self.assertEqual(two_hours["median_net_bps"], 0)
        self.assertEqual(four_hours["eligible_signals"], 0)
        self.assertEqual(four_hours["breakeven_count"], 0)
        self.assertIsNone(four_hours["breakeven_pct"])
        self.assertIsNone(four_hours["median_net_bps"])
        self.assertIsNone(four_hours["median_net_usdt"])

    def test_rejects_gaps_and_insufficient_warmup(self):
        with self.assertRaisesRegex(ValueError, "contiguous"):
            audit_buy_horizons(self.bars[:10] + self.bars[11:], self.settings, self.start, self.end)
        with self.assertRaisesRegex(ValueError, "completed candles"):
            audit_buy_horizons(self.bars, self.settings, _START, self.end)

    def test_matched_horizons_wait_for_the_same_outcome_and_bound_new_entries(self):
        report = audit_buy_horizons(
            self.bars, self.settings, self.start, _START + 24 * BAR_MS,
            horizons_minutes=(15, 45), matched_signals=True,
        )
        self.assertEqual(report["buy_signals"], 2)
        self.assertEqual([row["eligible_signals"] for row in report["horizons"]], [1, 1])

        report = audit_buy_horizons(
            self.bars, self.settings, self.start, _START + 25 * BAR_MS,
            horizons_minutes=(15, 45), entry_end_ms=_START + 18 * BAR_MS, matched_signals=True,
        )
        self.assertEqual(report["buy_signals"], 2)
        self.assertEqual([row["eligible_signals"] for row in report["horizons"]], [2, 2])

        bounded = audit_buy_horizons(
            self.bars, self.settings, self.start, _START + 25 * BAR_MS,
            horizons_minutes=(15, 45), entry_end_ms=_START + 15 * BAR_MS, matched_signals=True,
        )
        self.assertEqual(bounded["buy_signals"], 1)
