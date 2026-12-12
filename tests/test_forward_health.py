import unittest

from bot.forward_health import summarize_health


NOW = 1_800_000_000_000
HEARTBEAT = {
    "first_heartbeat_ms": NOW - 3_600_000, "heartbeat_ms": NOW - 30_000,
    "last_candle_ms": NOW - 14 * 60_000, "retry_until_ms": None,
}


class ForwardHealthTests(unittest.TestCase):
    def test_quote_freshness_follows_active_and_idle_poll_cadence(self):
        status = dict(now_ms=NOW, ends_ms=NOW + 60_000, quote_ms=NOW - 14 * 60_000, telemetry=HEARTBEAT)
        self.assertEqual(summarize_health(**status, has_position=False)["status"], "healthy")
        self.assertEqual(summarize_health(**status, has_position=True)["stale_components"], ["quotes"])

    def test_backoff_defers_worker_alert_while_candle_and_quote_are_checked(self):
        late = dict(HEARTBEAT, heartbeat_ms=NOW - 180_000, last_candle_ms=NOW - 18 * 60_000)
        status = dict(now_ms=NOW, ends_ms=NOW + 60_000, quote_ms=NOW - 18 * 60_000, has_position=False)
        self.assertEqual(summarize_health(**status, telemetry=late)["stale_components"], ["worker", "candles", "quotes"])
        backoff = dict(late, retry_until_ms=NOW + 30_000)
        self.assertEqual(summarize_health(**status, telemetry=backoff)["stale_components"], ["candles", "quotes"])

    def test_waiting_uses_startup_grace_and_experiment_end_suppresses_alerts(self):
        start = dict(HEARTBEAT, first_heartbeat_ms=NOW - 60_000, last_candle_ms=None)
        status = dict(now_ms=NOW, ends_ms=NOW + 60_000, quote_ms=None, has_position=False)
        self.assertEqual(summarize_health(**status, telemetry=None)["status"], "waiting")
        self.assertEqual(summarize_health(**status, telemetry=start)["status"], "waiting")
        past_grace = dict(start, first_heartbeat_ms=NOW - 121_000)
        self.assertEqual(summarize_health(**status, telemetry=past_grace)["stale_components"], ["candles", "quotes"])
        ended = summarize_health(**dict(status, ends_ms=NOW), telemetry=past_grace)
        self.assertEqual((ended["status"], ended["stale_components"]), ("ended", []))
