"""Exercise tiered BUY enforcement with an isolated SQLite position ledger."""

import os
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from bot import multi_risk
from bot.live_store import LiveStore
from bot.multi_ledger import Ledger
from tests.test_multi_ledger import _BAR, _NOW, _receipt

_PAIR = "SHELL/USDT"
_HOUR = 3_600_000
_SETTINGS = SimpleNamespace(max_position_quote=D(8), max_daily_loss_quote=D(1), stop_loss=D(".03"))


def _row(now):
    return dict(market=_PAIR, trigger="SMA 9/21", horizon_minutes=30, wins=18,
                signal_ms=now // _BAR * _BAR - 1, spread_bps=10, volatility_bps=100)


class MultiRiskTests(unittest.TestCase):
    def setUp(self):
        flags = patch.dict(os.environ, LIVE_MULTI_AI_RISK="tiered", LIVE_MULTI_NATIVE_STOP="off",
                           LIVE_MULTI_PILOT="on", LIVE_MULTI_HOLD="adaptive",
                           LIVE_MULTI_OPPORTUNITIES="on", LIVE_MULTI_COMBINED="on")
        flags.start()
        self.addCleanup(flags.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "isolated.db"
        self.store = LiveStore(path)
        self.store.initialize()
        control = self.store.set_settings(True, D(8), _NOW - 5 * _HOUR, multi=True, max_daily_buy_orders=None)
        self.revision = control.revision
        self.ledger = Ledger(path)
        self.ledger.initialize()

    def score(self, now=_NOW, cap="8"):
        return multi_risk.score(self.store, _row(now), D(cap), now, self.revision)

    def buy(self, now=_NOW, quantity="5.9"):
        row = _row(now)
        prediction = dict(horizon_minutes=30, wins=18, estimated_net_usdt=.08,
                          median_net_usdt=.06, observed_ms=now)
        return self.ledger.reserve(now, _PAIR, 1, "BUY", D(quantity), D(1), "BUY", self.revision,
                                   signal_ms=row["signal_ms"], bid=D(".999"), trigger=row["trigger"],
                                   pilot_end_ms=now + 5 * _HOUR, prediction=prediction)

    def test_reservation_requires_score_and_includes_fee_reserve_in_cap(self):
        self.ledger.mark(_NOW, {}, D(1))
        with self.assertRaises(ValueError):
            self.buy()
        score = self.score()
        self.assertEqual((score["level"], score["cap_usdt"]), ("medium", "6"))
        with self.assertRaises(ValueError):
            self.buy(quantity="6")  # 6.06 with the BUY fee reserve
        self.assertIsNone(self.ledger.snapshot().pending)
        order = self.buy()
        self.assertEqual(self.ledger.authorize(order.client_id, _NOW + 1), "allowed")

    def test_reservation_cannot_bypass_a_lowered_cap_at_authorization(self):
        self.ledger.mark(_NOW, {}, D(1))
        self.score()
        order = self.buy()
        self.score(_NOW + 1, cap="5")
        self.assertEqual(self.ledger.authorize(order.client_id, _NOW + 2), "blocked")
        self.assertIsNone(self.ledger.snapshot().pending.submitted_ms)

    def test_score_is_bound_to_signal_pair_revision_and_time(self):
        signal = _row(_NOW)["signal_ms"]
        self.score()
        with closing(self.store._connect(read_only=True)) as db:
            multi_risk.check_cap(db, signal, _PAIR, self.revision, _NOW, D(6))
            for stamp, name, revision, now in (
                (signal, _PAIR, self.revision, _NOW - 1),
                (signal, _PAIR, self.revision, signal + 60_001),
                (signal + _BAR, _PAIR, self.revision, _NOW + _BAR),
                (signal, "WOO/USDT", self.revision, _NOW),
                (signal, _PAIR, self.revision + 1, _NOW),
            ):
                with self.subTest(stamp=stamp, name=name, revision=revision, now=now):
                    with self.assertRaises(ValueError):
                        multi_risk.check_cap(db, stamp, name, revision, now, D(1))

    def test_realized_losses_update_report_and_block_even_a_small_buy_after_cooldown(self):
        for i in range(3):
            now = _NOW - (3 - i) * _HOUR
            self.ledger.mark(now, {_PAIR: D(".999")}, D(1))
            self.assertEqual(self.score(now)["level"], "medium")
            buy = self.buy(now)
            self.assertEqual(self.ledger.authorize(buy.client_id, now + 1), "allowed")
            self.ledger.settle(buy.client_id, _receipt(10 + i, "5.9", "5.9", fee=".01"), now + 2)
            close = now + 900_000
            sale = self.ledger.reserve(close, _PAIR, 1, "SELL", D("5.8"), D(".985"),
                                       "SELL", self.revision)
            self.assertEqual(self.ledger.authorize(sale.client_id, close + 1), "allowed")
            self.ledger.settle(sale.client_id, _receipt(20 + i, "5.8", "5.713", fee=".01"), close + 2)
            self.assertIsNone(self.ledger.snapshot().market)
        state = self.ledger.mark(_NOW, {_PAIR: D(".999")}, D(1))
        self.assertFalse(state.halted)
        self.assertNotIn(_PAIR, self.ledger.cooldowns(_NOW))
        score = self.score()
        self.assertEqual((score["level"], score["cap_usdt"]), ("high", "0"))
        with self.assertRaises(ValueError):
            self.buy(quantity="1")
        self.store.update_activity("waiting", "waiting", _NOW)
        report = multi_risk.report(self.store, _SETTINGS, _NOW)
        self.assertEqual(report["status"], "running")
        self.assertEqual(report["risk"]["latest"], score)
        self.assertEqual(report["risk"]["markets"][0]["level"], "high")
        learning = report["learning"]
        self.assertEqual((learning["count"], learning["losses"], learning["wins"]), (3, 3, 0))
        self.assertAlmostEqual(learning["net_usdt"], float(state.realized))
        self.assertEqual(learning["latest"][0]["estimate_usdt"], .08)
        self.assertEqual(report["stop"]["mode"], "off")
        self.assertEqual(multi_risk.report(self.store, _SETTINGS, _NOW + 46_000)["status"], "stale")
