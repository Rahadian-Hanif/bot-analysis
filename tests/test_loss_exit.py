import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from bot.loss_exit_store import LossExitStore
from tests.test_timed_exit_paper import _BUY, _MINUTE, _START, _book


class LossExitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = LossExitStore(self.root)
        self.config = self.store.initialize(_START - 1)

    def tick(self, minute, signal="HOLD", *, bid="49000", depth="1", block=None):
        at = _BUY + minute * _MINUTE
        stamp = at - 1_001 if signal != "HOLD" else None
        self.store.observe(
            self.config, _book(at, bid, depth), at, baseline=(stamp, signal),
            scalp=(stamp, "HOLD" if block else signal), scalp_buy_block=block,
        )
        return self.store.report(at)["groups"]

    def test_new_period_ignores_old_signals_expired_books_and_duplicate_ticks(self):
        self.assertEqual((self.config.started_ms, self.config.ends_ms), (_START, _START + 10 * 86_400_000))
        self.assertEqual(self.store.report(_START - 1)["status"], "waiting")
        old = (_START - 1, "BUY")
        self.store.observe(self.config, _book(_START, "49000"), _START, baseline=old, scalp=old)
        buy = (_BUY - 1, "BUY")
        self.store.observe(self.config, _book(_BUY - 5_000, "49000"), _BUY, baseline=buy, scalp=buy)
        blank = self.store.report(_BUY)
        self.assertEqual(blank["quote_samples"], 1)
        self.assertTrue(all(a["net_usdt"] is None for g in blank["groups"].values() for a in g.values()))
        self.tick(0, "BUY", block="trend_down")
        self.store = LossExitStore(self.root)
        self.assertEqual(self.store.initialize(_BUY + 5_000), self.config)
        groups = self.tick(0, "BUY")
        self.assertEqual(self.store.report(_BUY)["quote_samples"], 2)
        self.assertTrue(all(a["buys"] == 1 for a in groups["sma"].values()))
        self.assertTrue(all(a["buys"] == 0 for a in groups["pilot"].values()))
        self.assertEqual(self.store.report(self.config.ends_ms)["status"], "incomplete")

    def test_both_groups_use_the_same_book_but_have_separate_controls(self):
        groups = self.tick(0, "BUY")
        fee = self.config.fee_rate
        # An 8 USDT cap rounds to 0.00016 BTC at the executable ask of 49000.01.
        net = Decimal("0.00016") * (49000 * (1 - fee) ** 2 - Decimal("49000.01"))
        for group in groups.values():
            for arm in group.values():
                self.assertEqual(Decimal(arm["net_usdt"]), net)
                self.assertEqual(Decimal(arm["drawdown_pct"]), -net / 1000 * 100)
        groups = self.tick(15)
        self.assertEqual(groups["pilot"]["current"]["completed_trades"], 1)
        self.assertEqual(groups["sma"]["current"]["completed_trades"], 0)
        # Bid exceeds the entry ask, but does not yet cover both fees.
        groups = self.tick(30, bid="49100")
        for group in groups.values():
            early = group["time_30"]
            self.assertEqual((early["time_exits"], early["completed_trades"]), (1, 1))
            self.assertLess(Decimal(early["realized_usdt"]), 0)
            self.assertEqual(group["time_45"]["open_position_ms"], _BUY)
        self.tick(45, bid="48800")
        groups = self.tick(60, "SELL", bid="48500")
        for group in groups.values():
            current = group["current"]
            for name in ("time_30", "time_45"):
                arm = group[name]
                self.assertEqual((arm["completed_trades"], arm["time_exits"]), (1, 1))
                self.assertEqual(Decimal(arm["delta_net_usdt"]),
                                 Decimal(arm["net_usdt"]) - Decimal(current["net_usdt"]))
                self.assertEqual(Decimal(arm["delta_drawdown_pp"]),
                                 Decimal(arm["drawdown_pct"]) - Decimal(current["drawdown_pct"]))
        self.assertLess(Decimal(groups["sma"]["time_30"]["delta_drawdown_pp"]), 0)
        self.assertGreater(Decimal(groups["sma"]["time_30"]["delta_net_usdt"]), 0)

    def test_profitable_executable_check_only_runs_once_even_after_restart(self):
        self.tick(0, "BUY")
        self.tick(30, depth="0.00001")
        self.tick(31, bid="50000")
        self.store = LossExitStore(self.root)
        self.store.initialize(_BUY + 32 * _MINUTE)
        arm = self.tick(32)["sma"]["time_30"]
        self.assertEqual((arm["open_position_ms"], arm["time_exits"], arm["time_checks_missed"]), (_BUY, 0, 0))
        group = self.tick(45, "SELL")["sma"]
        self.assertTrue(all(a["completed_trades"] == 1 and a["time_exits"] == 0 for a in group.values()))

    def test_no_late_loss_check_after_insufficient_volume(self):
        self.tick(0, "BUY")
        self.tick(30, depth="0.00001")
        self.tick(32, depth="0.00001")
        group = self.tick(45)["sma"]
        early = group["time_30"]
        self.assertEqual((early["time_checks_missed"], early["completed_trades"]), (1, 0))
        self.assertEqual(group["time_45"]["time_exits"], 1)

    def test_overdue_check_is_reported_even_when_next_signal_is_sell(self):
        self.tick(0, "BUY")
        group = self.tick(35, "SELL")["sma"]
        self.assertEqual(group["time_30"]["time_checks_missed"], 1)
        self.assertEqual(group["time_45"]["time_checks_missed"], 0)
        self.assertTrue(all(a["completed_trades"] == 1 and not a["time_exits"] for a in group.values()))

    def test_all_six_stop_opening_positions_before_the_last_check_window(self):
        at = self.config.ends_ms - 46 * _MINUTE
        buy = (at - 1, "BUY")
        self.store.observe(self.config, _book(at, "49000"), at, baseline=buy, scalp=buy)
        groups = self.store.report(at)["groups"]
        self.assertTrue(all(a["buy_signals"] == 1 and a["buys"] == 0 for g in groups.values() for a in g.values()))

    def test_stop_loss_and_daily_buy_limit_still_apply(self):
        self.tick(0, "BUY")
        groups = self.tick(5, bid="47000")
        for group in groups.values():
            self.assertTrue(all(a["completed_trades"] == 1 and a["time_exits"] == 0 for a in group.values()))
        self.tick(15, "BUY")
        self.tick(30, "SELL")
        groups = self.tick(45, "BUY")
        for group in groups.values():
            self.assertTrue(all(a["buys"] == 2 and a["completed_trades"] == 2 for a in group.values()))
