import os
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from bot.config import INTERVAL_MS, Settings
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
        return [alert.event_key for alert in observe(self.paper_path, self.monitor_path, self.settings, time)]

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
