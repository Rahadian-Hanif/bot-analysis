import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from bot.forward_weekly import (
    WEEKLY_SCHEMA, begin_weekly_tracking, record_weekly_mark, week_start_ms, weekly_report,
)


WIB = timezone(timedelta(hours=7))


def _ms(day: int, hour: int = 0, minute: int = 0, second: int = 0) -> int:
    return int(datetime(2026, 12, day, hour, minute, second, tzinfo=WIB).timestamp()) * 1_000


class ForwardWeeklyTests(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(":memory:")
        self.addCleanup(self.connection.close)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(WEEKLY_SCHEMA)
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.alert_path = Path(storage.name) / "forward-alerts.db"

    def mark(self, observed_ms, prior, equity, *, sold=False):
        record_weekly_mark(
            self.connection, observed_ms=observed_ms, arm="baseline",
            prior_equity=Decimal(prior), equity=Decimal(equity), sold=sold,
        )

    def report(self, start, end, now):
        return weekly_report(
            self.connection, experiment_start_ms=start, experiment_end_ms=end,
            now_ms=now, alert_path=self.alert_path,
        )

    def test_week_rolls_over_at_midnight_wib(self):
        self.assertEqual(week_start_ms(_ms(13, 23, 59, 59)), _ms(7))
        self.assertEqual(week_start_ms(_ms(14)), _ms(14))

    def test_market_marks_start_each_week_at_its_own_equity_and_peak(self):
        begin_weekly_tracking(self.connection, _ms(14))
        self.mark(_ms(14, 1), "1000", "1040")
        self.mark(_ms(20, 23), "1040", "1010", sold=True)
        self.mark(_ms(21, 0, 5), "1010", "1000")
        self.mark(_ms(21, 1), "1000", "1005")

        current, previous = self.report(_ms(14), _ms(28), _ms(21, 2))["weeks"]
        self.assertEqual((previous["starts_ms"], previous["ends_ms"], previous["status"]), (_ms(14), _ms(21), "complete"))
        self.assertEqual((current["starts_ms"], current["status"]), (_ms(21), "running"))
        prior_arm, current_arm = previous["arms"]["baseline"], current["arms"]["baseline"]
        self.assertEqual((Decimal(prior_arm["net_usdt"]), prior_arm["closed_trades"]), (Decimal("10"), 1))
        self.assertAlmostEqual(Decimal(prior_arm["drawdown_pct"]), Decimal("30") / Decimal("1040") * 100)
        self.assertEqual((Decimal(current_arm["net_usdt"]), current_arm["closed_trades"]), (Decimal("-5"), 0))
        self.assertAlmostEqual(Decimal(current_arm["drawdown_pct"]), Decimal("10") / Decimal("1010") * 100)
        self.assertIsNone(previous["outage_seconds"])
        self.assertFalse(self.alert_path.exists())

    def test_experiment_stubs_stay_partial_and_tracking_start_is_immutable(self):
        experiment_start, experiment_end = _ms(12, 12), _ms(14, 13)
        tracked_since = _ms(12, 20)
        begin_weekly_tracking(self.connection, tracked_since)
        begin_weekly_tracking(self.connection, _ms(13, 1))
        self.mark(_ms(12, 21), "1000", "1000")
        self.mark(_ms(14, 1), "1000", "1005")

        report = self.report(experiment_start, experiment_end, _ms(14, 14))
        self.assertEqual(report["tracked_since_ms"], tracked_since)
        latest, earliest = report["weeks"]
        self.assertEqual((earliest["starts_ms"], earliest["ends_ms"], earliest["status"]), (experiment_start, _ms(14), "partial"))
        self.assertEqual((latest["starts_ms"], latest["ends_ms"], latest["status"]), (_ms(14), experiment_end, "partial"))

    def test_buy_signals_use_wib_week_of_the_closed_candle_and_exclude_unpriced_attempts(self):
        begin_weekly_tracking(self.connection, _ms(14))
        self.connection.execute(
            """
            CREATE TABLE forward_buy_decisions (
                signal_ms INTEGER, arm TEXT, observed_ms INTEGER, score REAL, code TEXT, baseline_outcome_usdt TEXT
            )
            """,
        )
        for released, score, code, pnl in (
            (_ms(15), 0.2, "below_cutoff", "-0.25"),
            (_ms(21), None, "score_missing", "0.30"),
            (_ms(21, 3), None, "quote_missing", None),
        ):
            self.connection.executemany(
                "INSERT INTO forward_buy_decisions VALUES (?, ?, ?, ?, ?, ?)",
                ((released - 1, "baseline", released, score, "filled", pnl),
                 (released - 1, "candidate", released, score, code, None)),
            )
        current, previous = self.report(_ms(14), _ms(28), _ms(21, 10))["weeks"]
        self.assertEqual((previous["buy_signals"], previous["unscored_buys"], previous["outcomes"]["avoided_losses"]), (1, 0, 1))
        self.assertEqual((current["buy_signals"], current["unscored_buys"], current["outcomes"]["missed_gains"]), (1, 1, 0))
