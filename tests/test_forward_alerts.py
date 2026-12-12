import tempfile
import unittest
from pathlib import Path

from bot.forward_alerts import observe
from bot.forward_outages import initialize_outages, outage_seconds
from bot.monitor_store import initialize_monitor, mark_delivered, next_notification


class ForwardAlertTests(unittest.TestCase):
    def setUp(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.path = str(Path(storage.name) / "forward-alerts.db")
        initialize_monitor(self.path)
        initialize_outages(self.path)

    def test_incident_survives_restart_with_a_single_paired_recovery(self):
        stale = {"status": "stale", "stale_components": ["quotes", "worker"]}
        healthy = {"status": "healthy"}
        outage = observe(stale, self.path, 1)
        self.assertIn("bid/ask", outage.message)

        initialize_monitor(self.path)
        initialize_outages(self.path)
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

    def test_outage_duration_clips_completed_and_ongoing_observations(self):
        healthy = {"status": "healthy"}
        stale = {"status": "stale", "stale_components": ["quotes"]}
        for status, ms in (
            (healthy, 1_000), (stale, 31_000), (stale, 61_000), (healthy, 91_000),
            (stale, 121_000), (stale, 151_000),
        ):
            observe(status, self.path, ms)

        path = Path(self.path)
        self.assertIsNone(outage_seconds(path, 0, 1_000, 200_000))
        self.assertEqual(outage_seconds(path, 1_000, 31_000, 200_000), 0)
        self.assertEqual(outage_seconds(path, 51_000, 101_000, 200_000), 40)
        self.assertEqual(outage_seconds(path, 81_000, 200_000, 140_000), 29)
        self.assertEqual(outage_seconds(path, 81_000, 200_000, 200_000), 40)

    def test_monitor_gaps_clock_reversal_and_run_end_do_not_extend_outage(self):
        stale = {"status": "stale", "stale_components": ["worker"]}
        for status, ms in (
            (stale, 1_000), (stale, 31_000), (stale, 21_000), (None, 61_000),
            (stale, 121_000), (stale, 151_000), (stale, 271_000), ({"status": "ended"}, 301_000),
        ):
            observe(status, self.path, ms)

        path = Path(self.path)
        self.assertEqual(outage_seconds(path, 0, 350_000, 350_000), 60)
        self.assertIsNone(outage_seconds(path, 32_000, 120_000, 350_000))
        self.assertIsNone(outage_seconds(path, 152_000, 270_000, 350_000))
        self.assertIsNone(outage_seconds(path, 272_000, 350_000, 350_000))

    def test_old_monitor_without_intervals_stays_readable(self):
        path = Path(self.path).with_name("legacy-forward-alerts.db")
        self.assertIsNone(outage_seconds(path, 0, 31_000, 35_000))
        self.assertFalse(path.exists())
        initialize_monitor(str(path))
        self.assertIsNone(outage_seconds(path, 0, 31_000, 35_000))
        initialize_outages(str(path))
        self.assertIsNone(outage_seconds(path, 0, 31_000, 35_000))
