"""Test the monitor alongside a real temporary ledger. No exchange or Telegram requests."""

import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

import httpx

from bot.config import Settings
from bot.live_exchange import OrderReport
from bot.live_store import LiveStore
from bot.live_worker import JAKARTA
from bot.monitor import _deliver, observe
from bot.monitor_store import initialize_monitor, next_notification
from bot.multi_ledger import Ledger
from bot.store import initialize
from bot.telegram import TelegramNotifier


_START = int(datetime(2026, 12, 17, 10, 0, 2, tzinfo=JAKARTA).timestamp()) * 1000
_RECAP = int(datetime(2026, 12, 18, 0, 5, tzinfo=JAKARTA).timestamp()) * 1000
_MIN = 60_000
_MARKET = "DOGE/USDT"
_STOP = "Stop-loss posisi."


def _fill(number, qty, quote, fee="0", status="filled"):
    return OrderReport(str(number), status, D(qty), D(quote), D(0), D(fee), True, True)


class MultiAlertTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {"LIVE_MULTI_PILOT": "on", "LIVE_MULTI_HOLD": "adaptive"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.settings = Settings.from_env()
        self.paper, self.monitor, self.live = [str(Path(temp.name) / name)
                                              for name in ("bot.db", "monitor.db", "live.db")]
        initialize(self.paper, self.settings.initial_quote, self.settings.symbol, self.settings.interval)
        initialize_monitor(self.monitor)
        store = LiveStore(self.live)
        store.initialize()
        self.revision = store.set_settings(True, D(8), _START - 300_000).revision
        self.ledger = Ledger(Path(self.live))
        self.ledger.initialize()
        self.ledger.mark(_START, {}, D(1))

    def observe(self, now=_START):
        return [a for a in observe(self.paper, self.monitor, self.settings, now, live_path=self.live)
                if a.event_key.startswith("multi-")]

    def reserve(self):
        return self.ledger.reserve(_START, _MARKET, 1, "BUY", D(7), D(1), "BUY", self.revision,
                                   bid=D(".999"), signal_ms=_START - 2001, pilot_end_ms=_RECAP)

    def enter(self):
        order = self.reserve()
        self.ledger.settle(order.client_id, _fill(1, 7, 7), _START)
        return order

    def sell(self, now, reason=_STOP, qty="6.9"):
        return self.ledger.reserve(now, _MARKET, 1, "SELL", D(qty), D(".90"), reason, self.revision)

    def test_trigger_before_order_retries_partial_fill_and_restart(self):
        entry = self.enter()
        buy, = self.observe()
        self.assertIn("BUY DOGE/USDT terisi penuh", buy.message)
        self.assertIn("7.00000000 USDT", buy.message)
        self.assertEqual(next_notification(self.monitor, _START).message, buy.message)
        self.ledger.latch_exit(_MARKET, _STOP)
        stop, = self.observe(_START + 1)
        self.assertEqual(stop.event_key, "multi-stop:" + entry.client_id)
        self.assertIn("terpicu", stop.message)
        initialize_monitor(self.monitor)
        for i in (1, 2):
            sell = self.sell(_START + i * 1000)
            self.ledger.rejected(sell.client_id, "do not forward API errors")
            messages = self.observe(_START + i * 1000)
            self.assertEqual(len(messages), int(i == 1))
            if messages:
                self.assertNotIn("API errors", messages[0].message)
        sell = self.sell(_START + 3 * _MIN)
        self.ledger.settle(sell.client_id, _fill(2, 3, "2.91", ".01", "expired"), _START + 3 * _MIN)
        partial, = self.observe(_START + 3 * _MIN)
        self.assertIn("terisi sebagian", partial.message)
        self.assertIn("-0.10000000 USDT", partial.message)
        self.assertIn("3 menit 0 detik", partial.message)
        self.assertEqual(self.observe(_START + 4 * _MIN), [])

    def test_fast_stop_sold_between_polls_and_net_after_fees(self):
        self.enter()
        order = self.sell(_START + 5_000)
        self.ledger.settle(order.client_id, _fill(2, "6.9", "6.6", ".01"), _START + 5_001)
        state = self.ledger.snapshot()
        self.assertIsNone(state.market)
        buy, trigger, sale = self.observe(_START + 30_000)
        self.assertIn("BUY DOGE/USDT", buy.message)
        self.assertIn("Stop-loss", trigger.message)
        self.assertIn("SELL DOGE/USDT", sale.message)
        self.assertIn("-0.31000000 USDT", sale.message)
        self.assertEqual(self.ledger.snapshot(), state)
        self.assertEqual(self.observe(_START + _MIN), [])

    def test_hold_transitions_after_downtime_are_in_order_and_deduplicated(self):
        self.enter()
        for minute in (15, 30, 60):
            now = _START + minute * _MIN
            state = self.ledger.mark(now, {_MARKET: D("1.1")}, D(1))
            plan = self.ledger.hold(state)
            self.assertIsNotNone(self.ledger.extend_hold(state, plan, now, self.revision,
                                                       D("1.1"), D(".12"), now + 1000))
        order = self.sell(_START + 120 * _MIN, "Batas pegang 120 menit.")
        self.ledger.settle(order.client_id, _fill(2, "6.9", "7.6", ".01"), _START + 120 * _MIN)
        messages = self.observe(_START + 121 * _MIN)
        self.assertEqual([a.event_key.split(":")[0] for a in messages],
                         ["multi-order", "multi-hold", "multi-hold", "multi-hold", "multi-order"])
        for alert, span in zip(messages[1:4], ["15 → 30", "30 → 60", "60 → 120"]):
            self.assertIn(span, alert.message)
            self.assertIn("Estimasi bersih saat evaluasi +0.12000000 USDT", alert.message)
        self.assertIn("+0.69000000 USDT", messages[-1].message)
        self.assertEqual(self.observe(_START + 122 * _MIN), [])

    def test_pending_then_rejected_has_no_false_buy_or_adaptive_alert(self):
        order = self.reserve()
        self.assertEqual(self.observe(_START + _MIN - 1), [])
        pending, = self.observe(_START + _MIN)
        self.assertIn("belum terkonfirmasi", pending.message)
        self.assertEqual(self.observe(_START + 2 * _MIN), [])
        self.ledger.rejected(order.client_id, "rejected")
        rejected, = self.observe(_START + 3 * _MIN)
        self.assertIn("ditolak tanpa terisi", rejected.message)
        self.assertEqual(self.observe(_START + 4 * _MIN), [])

    def test_deferred_fees_replay_sell_and_recap_only_when_final(self):
        order = self.reserve()
        self.ledger.defer_buy(order.client_id, OrderReport("1", "filled", D(7), D(7), details_confirmed=True), _START)
        sale = self.sell(_START + _MIN, "SELL", "6.8")
        self.ledger.settle(sale.client_id, _fill(2, "6.8", 7, ".01"), _START + _MIN)
        before = self.ledger.snapshot().realized
        buy, sell = self.observe(_START + 2 * _MIN)
        for a in (buy, sell):
            self.assertIn("belum final", a.message)
            self.assertNotIn("Laba/rugi", a.message)
        self.assertEqual(self.observe(_RECAP), [])
        self.ledger.finalize_buy(order.client_id, _fill(1, 7, 7, ".007"))
        final = self.ledger.snapshot().realized
        self.assertNotEqual(before, final)
        buy, sell, daily = self.observe(_RECAP + _MIN)
        self.assertIn("konfirmasi biaya akhir", buy.message)
        self.assertIn("0.007 USDT", buy.message)
        self.assertIn(f"{final:+.8f} USDT", sell.message)
        self.assertIn(f"{final:+.8f} USDT", daily.message)
        self.assertIn("Win rate 100.0%", daily.message)
        self.assertEqual(self.observe(_RECAP + 2 * _MIN), [])

    def test_daily_wib_rollover_after_restart_and_catch_up_once(self):
        self.assertEqual(self.observe(), [])
        self.assertEqual(self.observe(_RECAP - 1), [])
        initialize_monitor(self.monitor)
        daily, = self.observe(_RECAP)
        self.assertEqual(daily.event_key, "multi-daily:2026-12-17")
        self.assertIn("Win rate —", daily.message)
        self.assertEqual(self.observe(_RECAP + 1), [])
        later = _RECAP + 2 * 86_400_000
        self.assertEqual(self.observe(later)[0].event_key, "multi-daily:2026-12-18")
        self.assertEqual(self.observe(later + 1)[0].event_key, "multi-daily:2026-12-19")
        self.assertEqual(self.observe(later + 2), [])

    def test_cursor_and_outbox_roll_back_together(self):
        self.enter()
        with patch("bot.monitor.enqueue_notification", side_effect=sqlite3.OperationalError("outbox offline")):
            with self.assertRaises(sqlite3.OperationalError):
                self.observe()
        self.assertEqual(len(self.observe()), 1)
        self.assertEqual(self.observe(), [])

    def test_outbox_to_telegram_with_in_memory_http_transport(self):
        self.enter()
        sale = self.sell(_START + 5_000)
        self.ledger.settle(sale.client_id, _fill(2, "6.9", "6.6", ".01"), _START + 5_001)
        messages = [a.message for a in self.observe(_START + 6_000)]
        self.assertEqual(len(messages), 3)
        sent = []

        def accept(request):
            self.assertEqual(request.url.path, "/bot123:fake/sendMessage")
            payload = json.loads(request.content)
            self.assertEqual(payload["chat_id"], 456)
            sent.append(payload["text"])
            return httpx.Response(200, json={"ok": True})

        # Stop the dispatcher on the first idle poll after draining its queue.
        client = httpx.AsyncClient(transport=httpx.MockTransport(accept))
        with patch("bot.monitor.httpx.AsyncClient", return_value=client), \
                patch("bot.monitor.asyncio.sleep", side_effect=asyncio.CancelledError), \
                self.assertRaises(asyncio.CancelledError):
            asyncio.run(_deliver(self.monitor, TelegramNotifier("123:fake", 456)))
        self.assertEqual(sent, messages)
        self.assertIsNone(next_notification(self.monitor, _RECAP))
        self.assertEqual(self.observe(_START + 10_000), [])

    def test_pilot_off_and_no_old_backlog_on_first_install(self):
        self.enter()
        with patch.dict(os.environ, LIVE_MULTI_PILOT="off"):
            self.assertEqual(self.observe(), [])
        self.assertEqual(self.observe(_RECAP), [])
