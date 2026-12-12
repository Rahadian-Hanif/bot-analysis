import os
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from bot.config import INTERVAL_MS, Settings
from bot.live_store import LiveOrder, LiveStopState, LiveStore
from bot.monitor import observe
from bot.monitor_health import WorkerHealth, start_worker_health, write_worker_health
from bot.monitor_store import initialize_monitor, mark_delivered, next_notification, postpone_notification
from bot.store import initialize, load_state, record_decision


class MonitorTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.paper_path = str(Path(directory.name) / "bot.db")
        self.monitor_path = str(Path(directory.name) / "monitor.db")
        self.live_path = str(Path(directory.name) / "live.db")
        with patch.dict(os.environ, clear=True):
            self.settings = Settings.from_env()
        self.width = INTERVAL_MS[self.settings.interval]
        self.start = 1_767_225_600_000
        initialize(self.paper_path, self.settings.initial_quote, self.settings.symbol, self.settings.interval)
        initialize_monitor(self.monitor_path)

    def record(self, index: int, reason: str, action: str = "HOLD") -> int:
        candle_open = self.start + self.width * index
        state = load_state(self.paper_path)
        record_decision(
            self.paper_path, state.last_candle_open, replace(state, last_candle_open=candle_open),
            candle_close=candle_open + self.width - 1, price=Decimal(100),
            signal="HOLD", action=action, reason=reason, equity=Decimal(990),
            fill_price=None, fill_quantity=None, fee=None,
        )
        return candle_open + self.width

    def observe(self, time: int) -> list[str]:
        return [alert.event_key for alert in observe(
            self.paper_path, self.monitor_path, self.settings, time, live_path=self.live_path,
        )]

    def live_store(self, enabled_since: int) -> LiveStore:
        store = LiveStore(self.live_path)
        store.initialize()
        store.set_settings(True, Decimal(8), enabled_since)
        return store

    def claim_buy(self, store: LiveStore, now: int) -> LiveOrder:
        order = store.claim_order(
            side="BUY", candle_close=now - 1, price=Decimal("50000"), quantity=Decimal("0.00015"),
            expected_revision=store.snapshot().revision, created_ms=now,
        )
        self.assertIsNotNone(order)
        return order

    def test_worker_and_risk_alerts_are_queued_once(self):
        time = self.record(0, "stop_loss", "SELL")
        health = WorkerHealth("first", time, time, time, 0, None, None)
        start_worker_health(self.paper_path, health)
        self.assertEqual(self.observe(time), [])

        self.record(1, "stop_loss", "SELL")
        self.record(2, "daily_loss_limit")
        time = self.record(3, "daily_loss_limit")
        health = WorkerHealth("second", time, time, time, 0, None, None)
        start_worker_health(self.paper_path, health)
        self.assertEqual([key.split(":")[0] for key in self.observe(time)], [
            "worker-restarted", "stop-loss", "daily-loss-limit",
        ])
        self.assertEqual(self.observe(time + 1), [])

        write_worker_health(self.paper_path, replace(health, consecutive_failures=3, last_error="HTTP 429"))
        self.assertEqual([key.split(":")[0] for key in self.observe(time + 2)], ["outage"])
        self.assertEqual(self.observe(time + 3), [])
        write_worker_health(self.paper_path, health)
        self.assertEqual([key.split(":")[0] for key in self.observe(time + 4)], ["recovery"])

        pending = next_notification(self.monitor_path, time + 4)
        postpone_notification(self.monitor_path, pending.id, time + 100)
        self.assertIsNone(next_notification(self.monitor_path, time + 99))
        self.assertEqual(next_notification(self.monitor_path, time + 100).attempts, 1)
        mark_delivered(self.monitor_path, pending.id, time + 100)
        self.assertNotEqual(next_notification(self.monitor_path, time + 100).id, pending.id)

    def test_evaluation_ready_notifies_once(self):
        time = self.record(0, "no_crossover")
        progress = {"contiguous_candles": 126, "required_candles": 126}
        with patch("bot.monitor.evaluation_progress", return_value=progress) as readiness:
            self.assertEqual(self.observe(time), ["evaluation:BTC/USDT:15m:9:21"])
            self.assertEqual(self.observe(time + 1), [])
            readiness.assert_called_once()

    def test_pending_order_alert_waits_then_partial_ioc_settlement_notifies_once(self):
        now = self.start
        store = self.live_store(now - 100)
        order = self.claim_buy(store, now)
        self.assertEqual(self.observe(now + 59_999), [])
        self.assertEqual(self.observe(now + 60_000), [f"live-order:{order.client_id}:pending"])
        self.assertEqual(self.observe(now + 60_001), [])
        store.settle_order(
            order.client_id, order_id="71", status="expired", executed_qty=Decimal("0.0001"),
            executed_quote=Decimal("5"), commission_base=Decimal(0), commission_quote=Decimal(0),
        )
        alerts = observe(self.paper_path, self.monitor_path, self.settings, now + 60_002, live_path=self.live_path)
        self.assertEqual([alert.event_key for alert in alerts], [f"live-order:{order.client_id}:terminal"])
        self.assertIn("terisi sebagian (0.0001 dari 0.00015 BTC)", alerts[0].message)
        self.assertEqual(self.observe(now + 60_003), [])

    def test_unknown_order_closure_alert_distinguishes_it_from_exchange_cancellation(self):
        now = self.start
        store = self.live_store(now - 100)
        order = self.claim_buy(store, now)
        self.assertIn(f"live-order:{order.client_id}:pending", self.observe(now + 60_000))

        checks = {"grace_ms": 600_000, "min_confirmation_interval_ms": 30_000}
        self.assertFalse(store.confirm_missing_order(order.client_id, now + 610_000, **checks))
        self.assertTrue(store.confirm_missing_order(order.client_id, now + 640_000, **checks))

        alerts = observe(self.paper_path, self.monitor_path, self.settings, now + 640_001, live_path=self.live_path)
        terminal = next(alert for alert in alerts if alert.event_key == f"live-order:{order.client_id}:terminal")
        self.assertIn("ditutup di bot", terminal.message)
        self.assertNotIn("dibatalkan", terminal.message)
        self.assertNotIn(terminal.event_key, self.observe(now + 640_002))

    def test_first_scan_avoids_old_terminal_orders_but_keeps_old_pending(self):
        now = self.start
        store = self.live_store(now - 7_200_000)
        zero = Decimal(0)
        old = self.claim_buy(store, now - 3_600_001)
        store.settle_order(
            old.client_id, order_id=None, status="expired", executed_qty=zero,
            executed_quote=zero, commission_base=zero, commission_quote=zero,
        )
        pending = self.claim_buy(store, now - 3_600_000)
        self.assertEqual(self.observe(now), [f"live-order:{pending.client_id}:pending"])
        store.settle_order(
            pending.client_id, order_id=None, status="rejected", executed_qty=zero,
            executed_quote=zero, commission_base=zero, commission_quote=zero,
        )
        alerts = observe(self.paper_path, self.monitor_path, self.settings, now + 1, live_path=self.live_path)
        self.assertEqual([alert.event_key for alert in alerts], [f"live-order:{pending.client_id}:terminal"])
        self.assertIn("ditolak", alerts[0].message)

    def test_empty_live_start_still_captures_orders_after_monitor_downtime(self):
        now = self.start
        store = self.live_store(now - 100)
        self.assertEqual(self.observe(now), [])
        order = self.claim_buy(store, now + 1_000)
        zero = Decimal(0)
        store.settle_order(
            order.client_id, order_id="83", status="filled", executed_qty=order.quantity,
            executed_quote=order.price * order.quantity, commission_base=zero, commission_quote=zero,
        )
        alerts = [key for key in self.observe(now + 3_600_000) if key.startswith("live-order:")]
        self.assertEqual(alerts, [f"live-order:{order.client_id}:terminal"])

    def test_intrabar_alerts_resume_without_duplicates_after_restart(self):
        now = self.start
        self.assertEqual(self.observe(now), [])
        store = self.live_store(now - 100)
        triggered = LiveStopState(
            mode="shadow", status="triggered", message="Stop-loss mencapai ambang di mode pantau.",
            checked_ms=now, bid=Decimal("47000"), trigger_price=Decimal("47500"),
        )
        store.record_stop_status(triggered)
        alerts = observe(self.paper_path, self.monitor_path, self.settings, now, live_path=self.live_path)
        first = next(alert for alert in alerts if alert.event_key.startswith("live-stop:"))
        self.assertIn("terpicu (mode pantau)", first.message)
        self.assertIn("Bid 47000 USDT/BTC", first.message)
        self.assertIn("Ambang stop-loss 47500 USDT/BTC", first.message)

        initialize_monitor(self.monitor_path)
        store.record_stop_status(replace(triggered, checked_ms=now + 1, bid=Decimal("46990")))
        self.assertNotIn(first.event_key, self.observe(now + 1))

        store.record_stop_status(LiveStopState(
            mode="active", status="blocked", message="Harga tidak cukup segar untuk pemeriksaan risiko.",
            checked_ms=now + 2, bid=None, trigger_price=Decimal("47500"),
        ))
        alerts = observe(self.paper_path, self.monitor_path, self.settings, now + 2, live_path=self.live_path)
        second = next(alert for alert in alerts if alert.event_key.startswith("live-stop:"))
        self.assertNotEqual(first.event_key, second.event_key)
        self.assertIn("tertunda (mode eksekusi)", second.message)
        self.assertIn("Harga tidak cukup segar", second.message)
        self.assertFalse(any(key.startswith("live-stop:") for key in self.observe(now + 3)))

    def test_intrabar_sell_alert_reports_partial_result_and_trigger(self):
        now = self.start
        store = self.live_store(now - 100)
        buy = self.claim_buy(store, now)
        zero = Decimal(0)
        store.settle_order(
            buy.client_id, order_id="212", status="filled", executed_qty=buy.quantity,
            executed_quote=Decimal("7.50"), commission_base=zero, commission_quote=zero,
        )
        state = store.snapshot()
        sell = store.claim_order(
            side="SELL", candle_close=now + 1, price=Decimal("47000"), quantity=Decimal("0.00014"),
            expected_revision=state.revision, created_ms=now + 1,
            expected_position=(state.quantity, state.entry_cost, state.realized_pnl),
            stop_trigger_price=Decimal("47500"),
        )
        self.assertIsNotNone(sell)
        store.settle_order(
            sell.client_id, order_id="213", status="expired", executed_qty=Decimal("0.00012"),
            executed_quote=Decimal("5.64"), commission_base=zero, commission_quote=zero,
        )
        alerts = observe(self.paper_path, self.monitor_path, self.settings, now + 2, live_path=self.live_path)
        result = next(alert for alert in alerts if alert.event_key == f"live-order:{sell.client_id}:terminal")
        self.assertIn("SELL stop-loss intrakandle", result.message)
        self.assertIn("terisi sebagian", result.message)
        self.assertIn("Ambang stop-loss 47500 USDT/BTC", result.message)
        self.assertNotIn(result.event_key, self.observe(now + 3))

    def test_live_heartbeat_alert_and_debounced_recovery_persist_across_restart(self):
        now = self.record(0, "no_crossover")
        store = self.live_store(now - 200_000)
        store.update_activity("watching", "Candle sudah diperiksa.", now)
        health = WorkerHealth("first", now, now, now, 0, None, None)
        start_worker_health(self.paper_path, health)
        self.assertEqual(self.observe(now), [])

        write_worker_health(self.paper_path, replace(health, updated_at=now + 91_000))
        self.assertEqual(self.observe(now + 91_000), [])
        initialize_monitor(self.monitor_path)
        self.assertEqual(self.observe(now + 120_999), [])
        alerts = observe(self.paper_path, self.monitor_path, self.settings, now + 121_000, live_path=self.live_path)
        self.assertEqual(len(alerts), 1)
        self.assertTrue(alerts[0].event_key.startswith("live-health:outage:"))
        self.assertIn("Heartbeat", alerts[0].message)
        self.assertEqual(self.observe(now + 121_001), [])

        store.update_activity("watching", "Candle sudah diperiksa.", now + 122_000)
        self.assertEqual(self.observe(now + 122_000), [])
        self.assertEqual(self.observe(now + 151_999), [])
        self.assertEqual(self.observe(now + 152_000), [alerts[0].event_key.replace(":outage:", ":recovery:")])
        self.assertEqual(self.observe(now + 152_001), [])

    def test_live_error_alert_requires_sustained_worker_reports(self):
        now = self.record(0, "no_crossover")
        store = self.live_store(now - 200_000)
        health = WorkerHealth("first", now, now, now, 0, None, None)
        start_worker_health(self.paper_path, health)
        store.update_activity("error", "temporary", now)
        self.assertEqual(self.observe(now), [])
        store.update_activity("waiting", "Menunggu sinyal BUY baru.", now + 29_999)
        self.assertEqual(self.observe(now + 30_000), [])
        store.update_activity("error", "temporary", now + 60_000)
        self.assertEqual(self.observe(now + 60_000), [])
        store.update_activity("error", "temporary", now + 119_999)
        write_worker_health(self.paper_path, replace(health, updated_at=now + 119_999))
        self.assertEqual(self.observe(now + 119_999), [])
        alerts = observe(self.paper_path, self.monitor_path, self.settings, now + 120_000, live_path=self.live_path)
        self.assertEqual(len(alerts), 1)
        self.assertTrue(alerts[0].event_key.startswith("live-health:outage:"))
        self.assertIn("API atau operasional", alerts[0].message)

    def test_shared_stale_candle_reports_one_outage_with_live_context(self):
        now = self.record(0, "no_crossover")
        store = self.live_store(now - 200_000)
        store.update_activity("waiting", "Menunggu sinyal BUY baru.", now)
        health = WorkerHealth("first", now, now, now, 0, None, None)
        start_worker_health(self.paper_path, health)
        self.assertEqual(self.observe(now), [])

        later = now + self.width + 90_001
        store.update_activity("waiting", "Menunggu sinyal dari candle terbaru.", later)
        write_worker_health(self.paper_path, replace(health, updated_at=later))
        alerts = observe(self.paper_path, self.monitor_path, self.settings, later, live_path=self.live_path)
        self.assertEqual(len(alerts), 1)
        self.assertTrue(alerts[0].event_key.startswith("outage:"))
        self.assertIn("Candle tertutup terbaru terlambat", alerts[0].message)
        self.assertIn("Worker live memakai sinyal candle", alerts[0].message)
        self.assertEqual(self.observe(later + 30_000), [])

    def test_paused_live_health_is_quiet_while_pending_order_is_monitored(self):
        now = self.start
        store = self.live_store(now - 200_000)
        pending = self.claim_buy(store, now)
        self.assertEqual(self.observe(now), [])
        store.set_settings(False, Decimal(8), now + 1)
        keys = self.observe(now + 60_000)
        self.assertIn(f"live-order:{pending.client_id}:pending", keys)
        self.assertFalse(any(key.startswith("live-health:") for key in keys))
        self.assertFalse(any(key.startswith("live-health:") for key in self.observe(now + 600_000)))
