import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from bot.live_exchange import MarketSnapshot
from bot.policy_paper import _write_json
from bot.quote_paper import _TRIAL_FILE as _SOURCE_TRIAL
from bot.timed_exit_paper import _STORE_FILE, _config, _freeze_trial, read_timed_exit_paper_report
from bot.timed_exit_store import TimedExitStore
from bot.training_strategy import SIGNAL_MS


_START = 1_800_000_000_000
_BUY = _START + SIGNAL_MS + 1_000
_MINUTE = 60_000


def _book(at: int, bid: str, depth: str = "1") -> MarketSnapshot:
    return MarketSnapshot(
        bid=Decimal(bid), ask=Decimal(bid) + Decimal("0.01"), free_base=Decimal(0), free_quote=Decimal(0),
        price_tick=Decimal("0.01"), quantity_min=Decimal("0.00001"), quantity_max=None,
        quantity_step=Decimal("0.00001"), min_notional=Decimal(5), max_notional=None,
        bid_quantity=Decimal(depth), ask_quantity=Decimal(1), quote_expires_ms=at + 5_000,
    )


class TimedExitPaperTests(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)
        _write_json(self.directory / _SOURCE_TRIAL, {
            "max_daily_loss_usdt": "1",
            "policy": {
                "slippage_bps": "10",
                "settings": {
                    "symbol": "BTC/USDT", "interval": "15m", "fast_ma": 9, "slow_ma": 21,
                    "trade_quote": "8", "fee_rate": "0.004044", "stop_loss": "0.03",
                    "max_position_quote": "250", "live_max_entry_rise_bps": "120",
                },
            },
        })
        with patch("bot.timed_exit_paper._now_ms", return_value=_START - 1):
            self.trial = _freeze_trial(self.directory)
        self.store = TimedExitStore(self.directory / _STORE_FILE)
        self.store.initialize()
        self.config = _config(self.trial, *self.trial["bounds_ms"][:2])

    def event(self, minutes: int, bid: str, signal: str = "HOLD", depth: str = "1") -> None:
        observed = _BUY + minutes * _MINUTE
        signal_ms = observed - 1_001 if signal != "HOLD" else None
        self.store.observe(self.config, _book(observed, bid, depth), observed, signal_ms, signal)

    def test_three_periods_stay_frozen_and_waiting_has_no_results(self):
        self.assertEqual(self.trial["bounds_ms"], [_START + day * 86_400_000 for day in (0, 10, 20, 30)])
        with patch("bot.timed_exit_paper._now_ms", return_value=_START + SIGNAL_MS):
            self.assertEqual(_freeze_trial(self.directory), self.trial)
        view = read_timed_exit_paper_report(self.directory, now_ms=_START)
        self.assertEqual(view["status"], "waiting")
        self.assertTrue(all(row["arms"] is None for row in view["periods"]))

    def test_time_45_exit_matches_a_later_profitable_baseline_close(self):
        self.event(0, "49000", "BUY")
        self.event(44, "48990")
        self.event(45, "48990")
        running = self.store.report()[_START]["arms"]
        self.assertEqual(running["time_45"]["comparison"]["pending"], 1)
        self.assertEqual(running["time_90"]["completed_trades"], 0)
        self.event(60, "50000", "SELL")
        self.event(60, "52000", "SELL")  # Duplicate observation must leave the earlier fill intact.
        result = self.store.report()[_START]
        baseline, early, late = (result["arms"][name] for name in ("baseline", "time_45", "time_90"))
        self.assertEqual(result["buy_signals"], 1)
        self.assertEqual(result["quote_samples"], 4)
        self.assertEqual(early["time_exits"], 1)
        self.assertLess(Decimal(early["realized_usdt"]), 0)
        self.assertGreater(Decimal(baseline["realized_usdt"]), 0)
        self.assertEqual(early["comparison"]["baseline_profitable"], 1)
        self.assertEqual(early["comparison"]["pending"], 0)
        self.assertEqual(late["net_usdt"], baseline["net_usdt"])

    def test_first_executable_checkpoint_decides_once_and_requires_depth(self):
        self.event(0, "49000", "BUY")
        self.event(45, "48990", depth="0.00001")
        self.assertEqual(self.store.report()[_START]["arms"]["time_45"]["completed_trades"], 0)
        self.event(46, "50000")
        self.event(47, "48990")
        result = self.store.report()[_START]["arms"]["time_45"]
        self.assertEqual(result["time_exits"], 0)
        self.assertEqual(result["completed_trades"], 0)
        self.assertEqual(result["time_checks_missed"], 0)

    def test_long_quote_gap_does_not_turn_time_45_into_a_late_exit(self):
        self.event(0, "49000", "BUY")
        self.event(90, "48990")
        result = self.store.report()[_START]["arms"]
        self.assertEqual(result["time_45"]["time_exits"], 0)
        self.assertEqual(result["time_45"]["time_checks_missed"], 1)
        self.assertEqual(result["time_90"]["time_exits"], 1)
        self.assertEqual(result["time_90"]["comparison"]["pending"], 1)

    def test_crossover_sell_has_priority_at_the_same_checkpoint(self):
        self.event(0, "49000", "BUY")
        self.event(45, "48990", "SELL")
        arms = self.store.report()[_START]["arms"]
        self.assertEqual(arms["time_45"]["time_exits"], 0)
        self.assertEqual(arms["time_45"]["completed_trades"], 1)
        self.assertEqual(arms["time_45"]["net_usdt"], arms["baseline"]["net_usdt"])
