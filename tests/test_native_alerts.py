"""Read-only stop monitoring with temporary ledgers and no Telegram transport."""

import os
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from bot.live_store import LiveStore
from bot.monitor_store import enqueue_notification, initialize_monitor, observation_transaction
from bot.multi_alerts import multi_alerts
from bot.multi_ledger import Ledger
from bot.native_stops import REASON
from tests.test_multi_alerts import _MARKET, _MIN, _RECAP, _START, _fill


class NativeAlertTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, clear=True, LIVE_MULTI_PILOT="on", LIVE_MULTI_HOLD="adaptive",
                         LIVE_MULTI_NATIVE_STOP="on")
        env.start()
        self.addCleanup(env.stop)
        self.live, self.monitor = [str(Path(tmp.name) / name) for name in ("live.db", "monitor.db")]
        initialize_monitor(self.monitor)
        store = LiveStore(self.live)
        store.initialize()
        self.revision = store.set_settings(True, D(8), _START - 300_000).revision
        self.ledger = Ledger(Path(self.live))
        self.ledger.initialize()
        self.ledger.mark(_START, {}, D(1))
        entry = self.ledger.reserve(_START, _MARKET, 1, "BUY", D(7), D(1), "BUY", self.revision,
                                    bid=D(".999"), signal_ms=_START - 2001, pilot_end_ms=_RECAP)
        self.ledger.settle(entry.client_id, _fill(1, 7, 7), _START)
        sell = self.ledger.reserve(_START + 1000, _MARKET, 1, "SELL", D("6.9"), D(".90"), REASON,
                                   self.revision, stop_price=D(".97"))
        self.stop_id = sell.client_id
        self.assertEqual(self.ledger.authorize(self.stop_id, sell.created_ms), "allowed")
        self.ledger.remember(self.stop_id, "2")

    def observe(self, now):
        with observation_transaction(self.monitor) as db:
            return [a for a in multi_alerts(db, self.live, now) if enqueue_notification(db, a)]

    def note(self, mode, now):
        with self.ledger.store._write() as db:
            db.execute("UPDATE multi_native_stops SET mode=?,updated_ms=? WHERE client_id=?",
                       (mode, now, self.stop_id))

    def test_resting_stop_silent_then_fill_uses_confirmation_time_once(self):
        self.note("open", _START + 2 * _MIN)
        buy, = self.observe(_START + 2 * _MIN)
        self.assertIn("BUY DOGE/USDT", buy.message)
        initialize_monitor(self.monitor)
        self.assertEqual(self.observe(_START + 3 * _MIN), [])
        now = _START + 4 * _MIN
        self.ledger.settle(self.stop_id, _fill(2, "6.9", "6.6", ".01"), now)
        trigger, sale = self.observe(now)
        self.assertIn("Stop-loss", trigger.message)
        self.assertIn("Konfirmasi SELL 17/12 10:04:02 WIB", sale.message)
        self.assertIn("4 menit 0 detik", sale.message)
        self.assertIn("-0.31000000 USDT", sale.message)
        self.assertEqual(self.observe(now + _MIN), [])

    def test_unknown_warns_but_confirmed_zero_cancel_is_silent_and_next_sell_survives(self):
        now = _START + 2 * _MIN
        self.note("unknown", now)
        _, pending = self.observe(now)
        self.assertIn("belum terkonfirmasi", pending.message)
        self.ledger.settle(self.stop_id, _fill(2, 0, 0, status="canceled"), now + 1)
        self.assertEqual(self.observe(now + 2), [])
        sale = self.ledger.reserve(now + 3, _MARKET, 1, "SELL", D("6.9"), D(".90"), "Exit", self.revision)
        self.ledger.settle(sale.client_id, _fill(3, "6.9", 7), now + 4)
        alert, = self.observe(now + 5)
        self.assertIn("SELL DOGE/USDT terisi penuh", alert.message)

    def test_partial_fill_on_cancel_after_midnight_not_lost_at_first_install(self):
        report = replace(_fill(2, 3, "2.91", ".01", "canceled"), last_fill_ms=_RECAP - 1)
        self.ledger.settle(self.stop_id, report, _RECAP)
        trigger, sale = self.observe(_RECAP)
        self.assertIn("Stop-loss", trigger.message)
        self.assertIn("terisi sebagian", sale.message)
        self.assertIn("Konfirmasi SELL 18/12 00:05:00 WIB", sale.message)
        self.assertIn("-0.10000000 USDT", sale.message)
        self.assertEqual(self.observe(_RECAP + _MIN), [])
