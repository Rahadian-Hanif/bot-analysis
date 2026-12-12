import tempfile
import unittest
from pathlib import Path

from bot.forward_alerts import observe
from bot.monitor_store import initialize_monitor, mark_delivered, next_notification


class ForwardAlertTests(unittest.TestCase):
    def setUp(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.path = str(Path(storage.name) / "forward-alerts.db")
        initialize_monitor(self.path)

    def test_incident_survives_restart_with_a_single_paired_recovery(self):
        stale = {"status": "stale", "stale_components": ["quotes", "worker"]}
        healthy = {"status": "healthy"}
        outage = observe(stale, self.path, 1)
        self.assertIn("bid/ask", outage.message)

        initialize_monitor(self.path)
        self.assertIsNone(observe({"status": "stale", "stale_components": ["candles"]}, self.path, 2))
        recovery = observe(healthy, self.path, 3)
        self.assertEqual(recovery.event_key, outage.event_key.replace(":outage:", ":recovery:"))
        self.assertIsNone(observe(healthy, self.path, 4))

        for alert in (outage, recovery):
            pending = next_notification(self.path, 5)
            self.assertEqual(pending.message, alert.message)
            mark_delivered(self.path, pending.id, 5)
        self.assertIsNone(next_notification(self.path, 5))
        self.assertNotEqual(observe(stale, self.path, 6).event_key, outage.event_key)

    def test_waiting_and_ended_status_do_not_trigger_recovery(self):
        self.assertIsNone(observe(None, self.path, 1))
        outage = observe({"status": "stale", "stale_components": ["worker"]}, self.path, 2)
        for status in ("waiting", "ended"):
            self.assertIsNone(observe({"status": status}, self.path, 3))

        pending = next_notification(self.path, 4)
        self.assertEqual(pending.message, outage.message)
        mark_delivered(self.path, pending.id, 4)
        self.assertIsNone(next_notification(self.path, 4))
