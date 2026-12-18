"""Combined cooldowns and immutable BUY forecasts on temporary ledgers only."""

import os
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from bot.live_exchange import OrderReport
from bot.live_store import LiveStore
from bot.live_worker import JAKARTA
from bot.multi_hold import FAST_EXIT, MINUTE
from bot.multi_ledger import Ledger


_START = int(datetime(2026, 12, 17, 23, 55, 2, tzinfo=JAKARTA).timestamp() * 1000)
_BAR = 5 * MINUTE
_PAIR = "SHELL/USDT"
_FORECAST = dict(horizon_minutes=180, wins=15, median_net_usdt=.003, estimated_net_usdt=.024,
                 observed_ms=_START - 500)


def _fill(number, size, quote, fee="0", status="filled"):
    return OrderReport(str(number), status, D(size), D(quote), D(0), D(fee), True, True)


class CombinedCooldownTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        mode = patch.dict(os.environ, LIVE_MULTI_HOLD="adaptive", LIVE_MULTI_OPPORTUNITIES="on",
                          LIVE_MULTI_COMBINED="on")
        mode.start()
        self.addCleanup(mode.stop)
        self.store = LiveStore(Path(tmp.name) / "live.db")
        self.store.initialize()
        self.control = self.store.set_settings(True, D(8), _START - _BAR, max_daily_buy_orders=None, multi=True)
        self.ledger = Ledger(self.store.path)
        self.ledger.initialize()
        self.ledger.mark(_START, {}, D(1))

    def buy(self, now=_START, market=_PAIR, prediction=None):
        return self.ledger.reserve(now, market, 1, "BUY", D(7), D(1), "SMA", self.control.revision,
                                   signal_ms=now // _BAR * _BAR - 1, bid=D(".999"),
                                   pilot_end_ms=now + 300 * MINUTE, trigger="SMA 9/21", prediction=prediction)

    def enter(self, prediction=None):
        order = self.buy(prediction=prediction)
        self.assertEqual(self.ledger.authorize(order.client_id, _START), "allowed")
        self.ledger.settle(order.client_id, _fill(1, 7, 7), _START)

    def sell(self, now=_START + 1000, qty="6.9", reason="SELL"):
        order = self.ledger.reserve(now, _PAIR, 1, "SELL", D(qty), D(1), reason, self.control.revision)
        self.assertEqual(self.ledger.authorize(order.client_id, now), "allowed")
        return order.client_id

    def test_net_loss_after_fees_survives_midnight_and_restart_until_confirmation_plus_30m(self):
        self.enter()
        sale = self.sell()
        receipt = replace(_fill(2, "6.9", "6.91", ".02"), last_fill_ms=_START + 2000)
        confirmation = _START + 10_000
        self.ledger.settle(sale, receipt, confirmation)
        self.ledger = Ledger(self.store.path)
        self.ledger.initialize()
        self.ledger.settle(sale, receipt, confirmation + 1000)
        expires = confirmation + 30 * MINUTE
        self.assertEqual(self.ledger.report(_START + _BAR)["cooldowns"], {_PAIR: expires})
        self.ledger.mark(expires - 1, {_PAIR: D(1)}, D(1))
        with self.assertRaisesRegex(ValueError, "30 menit"):
            self.buy(expires - 1)
        self.assertEqual(self.ledger.cooldowns(expires), {})
        order = self.buy(expires)
        self.assertEqual(self.ledger.authorize(order.client_id, expires), "allowed")

    def test_other_pairs_remain_eligible_and_cooldown_is_checked_again_before_post(self):
        self.enter()
        self.ledger.settle(self.sell(), _fill(2, "6.9", "6.9", ".02"), _START + 1001)
        now = _START + _BAR
        self.ledger.mark(now, {_PAIR: D(1)}, D(1))
        with patch.dict(os.environ, LIVE_MULTI_COMBINED="off"):
            self.assertEqual(self.ledger.cooldowns(now), {})
            reserved = self.buy(now)
        self.assertEqual(self.ledger.authorize(reserved.client_id, now), "blocked")
        self.ledger.rejected(reserved.client_id, "Blocked")
        now += _BAR
        self.ledger.mark(now, {_PAIR: D(1)}, D(1))
        other = self.buy(now, "BTC/USDT")
        self.assertEqual(self.ledger.authorize(other.client_id, now), "allowed")

    def test_no_fill_or_break_even_does_not_pause_partial_loss_never_blocks_exit(self):
        self.enter()
        self.ledger.settle(self.sell(), _fill(2, 0, 0, status="expired"), _START + 1001)
        self.ledger.settle(self.sell(_START + 2000), _fill(3, 1, 1, status="expired"), _START + 2001)
        self.assertEqual(self.ledger.cooldowns(_START + 2002), {})
        self.ledger.settle(self.sell(_START + 3000, "5.9"), _fill(4, 2, 2, ".01", "expired"), _START + 3001)
        expiry = _START + 3001 + 30 * MINUTE
        self.assertEqual(self.ledger.cooldowns(_START + 3002), {_PAIR: expiry})
        self.ledger.settle(self.sell(_START + 4000, "3.95"), _fill(5, "3.95", "4"), _START + 4001)
        self.assertIsNone(self.ledger.snapshot().market)
        self.assertEqual(self.ledger.cooldowns(_START + 4002), {_PAIR: expiry})

    def test_corrected_buy_fee_removes_provisional_loss(self):
        order = self.buy()
        self.ledger.defer_buy(order.client_id, OrderReport("1", "filled", D(7), D(7), details_confirmed=True), _START)
        self.ledger.settle(self.sell(qty="6.8"), _fill(2, "6.8", "6.81"), _START + 1001)
        self.assertLess(self.ledger.snapshot().realized, 0)
        self.ledger.finalize_buy(order.client_id, _fill(1, 7, 7))
        self.assertGreater(self.ledger.snapshot().realized, 0)
        self.assertEqual(self.ledger.cooldowns(_START + 1002), {})

    def test_invalid_prediction_rolls_back_reservation_and_valid_prediction_is_pinned(self):
        for changes in (dict(wins=14), dict(estimated_net_usdt=float("nan")), dict(median_net_usdt=0),
                        dict(observed_ms=_START - _BAR), dict(observed_ms=_START + 1), dict(horizon_minutes=999)):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.buy(prediction=dict(_FORECAST, **changes))
        self.assertEqual(self.ledger.report(_START)["orders"], [])
        self.enter(prediction=_FORECAST)
        self.ledger = Ledger(self.store.path)
        status = self.ledger.report(_START + 1)
        self.assertEqual(status["orders"][0]["prediction"], _FORECAST)
        self.assertEqual(status["entry_horizon_minutes"], 180)
        self.assertTrue(status["profit_lock"])
        self.sell(reason=FAST_EXIT)

    def test_old_entry_has_no_new_profit_lock(self):
        self.enter()
        self.assertIsNone(self.ledger.report(_START)["orders"][0]["prediction"])
        with self.assertRaises(ValueError):
            self.sell(reason=FAST_EXIT)
