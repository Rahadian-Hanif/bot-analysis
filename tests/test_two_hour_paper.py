import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from bot.breakeven_model import AnalogExample, fit_move_estimator
from bot.config import Settings
from bot.historical_candles import HistoricalDataError
from bot.training_strategy import FEATURE_NAMES, HOUR_MS
from bot.two_hour_paper import (
    _FINALIZATION_DELAY_MS, _NEW_CACHE, _Trial, _load_trial, read_two_hour_report, refresh_two_hour_report,
)


_FIT_START = 1_800_000_000_000
_FIT_END = _FIT_START + 90 * 24 * HOUR_MS
_START = _FIT_END + 90 * 24 * HOUR_MS
_END = _START + 2 * HOUR_MS


class TwoHourPaperTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.directory = Path(storage.name)
        self.settings = replace(Settings.from_env(), trade_quote=Decimal(8), slippage=Decimal("0.0011"))
        self.model = fit_move_estimator(
            [AnalogExample(_FIT_START, (1.0,) * len(FEATURE_NAMES), Decimal(40))], neighbors=1,
        )
        self.trial = _Trial(_START, _END, 90, _FIT_START, _FIT_END, Decimal(2), Decimal(10), self.settings, self.model)

    def test_trial_is_persisted_and_does_not_refit_after_restart(self):
        audit = {
            "buy_audit": {"buy_signals": 118}, "source_report_generated_ms": 20, "generated_ms": 90,
            "fit_start_ms": _FIT_START, "fit_end_ms": _FIT_END, "end_ms": _START,
            "spread_bps": "2", "slippage_bps": "10", "fee_bps": "40.44",
        }
        training = {"generated_ms": 20, "split": {"start_ms": _FIT_START, "validation_start_ms": _FIT_END, "end_ms": _START}}
        with (
            patch("bot.two_hour_paper.read_breakeven_report", return_value=audit),
            patch("bot.two_hour_paper.read_training_report", return_value=training),
            patch("bot.two_hour_paper.replay_settings", return_value=self.settings),
            patch("bot.two_hour_paper._cached_bars", return_value=[]),
            patch("bot.two_hour_paper.fit_two_hour_model", return_value=(self.model, 1)),
        ):
            created = _load_trial(self.directory)
        with patch("bot.two_hour_paper.fit_two_hour_model", side_effect=AssertionError("must not refit")):
            self.assertEqual(_load_trial(self.directory), created)
        self.assertEqual(created.start_ms, _START)
        self.assertEqual(created.settings.slippage, Decimal("0.0011"))

    async def test_updates_only_missing_hours_and_seals_only_after_verified_coverage(self):
        client = Mock()
        first_target = _START + HOUR_MS
        result = {"start_ms": _START, "end_ms": first_target, "baseline": {"net_usdt": Decimal("-0.12")},
                  "candidate": {"net_usdt": Decimal(0)}, "accepted_signals": 0, "test_buy_signals": 1}
        with (
            patch("bot.two_hour_paper.load_training_bars", AsyncMock(return_value=[])) as downloads,
            patch("bot.two_hour_paper._cached_bars", return_value=[]),
            patch("bot.two_hour_paper.evaluate_two_hour_window", return_value=result),
        ):
            initial = await refresh_two_hour_report(
                client, self.directory, self.trial, [], None, now_ms=first_target + _FINALIZATION_DELAY_MS,
            )
            self.assertEqual((initial["status"], initial["end_ms"], initial["observed_until_ms"]), ("running", _END, first_target))
            before = read_two_hour_report(self.directory)
            downloads.side_effect = HistoricalDataError("missing last candle")
            with self.assertRaises(HistoricalDataError):
                await refresh_two_hour_report(client, self.directory, self.trial, [], initial, now_ms=_END + HOUR_MS)
            self.assertEqual(read_two_hour_report(self.directory), before)
            downloads.side_effect = None
            sealed = await refresh_two_hour_report(client, self.directory, self.trial, [], initial, now_ms=_END + HOUR_MS)
            self.assertEqual((sealed["status"], sealed["observed_until_ms"]), ("complete", _END))
            downloads.assert_awaited_with(client, self.directory / _NEW_CACHE, first_target, _END)
            called = downloads.await_count
            self.assertIs(
                await refresh_two_hour_report(client, self.directory, self.trial, [], sealed, now_ms=_END + 2 * HOUR_MS),
                sealed,
            )
            self.assertEqual(downloads.await_count, called)
