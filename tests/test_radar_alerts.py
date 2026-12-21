"""Temporary local monitor queue, no Telegram, exchange or production database access."""

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bot.config import Settings
from bot.monitor import observe
from bot.monitor_store import (
    Alert, enqueue_notification, initialize_monitor, mark_delivered, next_notification,
    observation_transaction, postpone_notification,
)
from bot.radar_alerts import radar_alerts


_START = 1_800_000_000_000
_MIN = 60_000


def _row(market, *flags, **kwargs):
    return dict({"market": market + "/USDT", "flags": list(flags), "change_24h_pct": 12.5,
                 "change_5m_pct": 1.25, "change_1m_pct": .05, "volume_5m_ratio": 2.5,
                 "volume_1m_ratio": 1.1, "admitted": False}, **kwargs)


def _report(now, *rows):
    return {"observed_ms": now, "status": "running",
            "signals": [dict({"observed_ms": now}, **row) for row in rows]}


class RadarAlertTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = str(Path(tmp.name) / "monitor.db")
        initialize_monitor(self.path)

    def batch(self, now, *rows, report=None):
        with observation_transaction(self.path) as db, patch(
            "bot.radar_alerts._report", return_value=_report(now, *rows) if report is None else report,
        ):
            alerts = radar_alerts(db, now)
            for alert in alerts:
                self.assertTrue(enqueue_notification(db, alert))
            return alerts

    def test_live_gate_and_source_failure_do_not_block_operational_alerts(self):
        directory = Path(self.path).parent
        with patch.dict(os.environ, {"LIVE_MULTI_PILOT": "on"}, clear=True), \
                patch("bot.radar_alerts._report", return_value=_report(_START, _row("HOME", "gainer"))) as read, \
                patch("bot.monitor.multi_alerts", return_value=[]):
            args = str(directory / "paper.db"), self.path, Settings.from_env(), _START
            options = dict(live_path=str(directory / "live.db"))
            self.assertFalse(observe(*args, **options))
            read.assert_not_called()
            os.environ["LIVE_MARKET_RADAR"] = "on"
            alert, = observe(*args, **options)
            self.assertIn("HOME/USDT", alert.message)
            read.side_effect = sqlite3.OperationalError("unavailable")
            stop = Alert("multi-stop:example", "Stop-loss")
            with patch("bot.monitor.multi_alerts", return_value=[stop]):
                self.assertEqual(observe(*args, **options), [stop])
            self.assertEqual(next_notification(self.path, _START).message, stop.message)

    def test_initial_digest_prioritizes_and_combines_all_four_detectors(self):
        rows = [_row("HOME", "gainer"), _row("KAT", "momentum", "volume"),
                _row("NEW", "breakout", "volume"), _row("ETH", "momentum"),
                _row("FAST", "volume", change_5m_pct=.6), _row("HOME", "gainer")]
        alert, = self.batch(_START, *rows)
        self.assertEqual(alert.event_key, f"radar:{_START}")
        self.assertIn("WIB", alert.message)
        self.assertIn("Pantauan pasar", alert.message)
        self.assertIn("vol 5m 2,5×", alert.message)
        self.assertEqual(alert.message.count("HOME/USDT"), 1)
        self.assertLess(alert.message.index("NEW/USDT"), alert.message.index("KAT/USDT"))
        self.assertLess(alert.message.index("KAT/USDT"), alert.message.index("HOME/USDT"))
        self.assertIn("FAST/USDT", alert.message)
        self.assertIn("10 teratas 24j +12,50%", alert.message)

    def test_one_digest_for_a_large_scan_no_repeat_or_replay_after_restart(self):
        rows = [_row(f"COIN{i}", "momentum") for i in range(520)]
        alert, = self.batch(_START, *rows)
        self.assertEqual(alert.message.count("/USDT"), 5)
        self.assertIn("515 pair", alert.message)
        self.assertLess(len(alert.message), 4096)
        initialize_monitor(self.path)
        self.assertFalse(self.batch(_START, _row("NEW", "gainer")))
        self.assertFalse(self.batch(_START + 5 * _MIN, *rows))
        self.assertFalse(self.batch(_START + 5 * _MIN - 1, _row("NEW", "gainer")))

    def test_new_flags_wait_for_fresh_observation_and_rearm_after_quiet_period(self):
        gain = _row("HOME", "gainer")
        spike = _row("HOME", "gainer", "breakout", "volume")
        self.assertTrue(self.batch(_START, gain))
        self.assertFalse(self.batch(_START + 4 * _MIN, spike, _row("STALE", "momentum")))
        alert, = self.batch(_START + 5 * _MIN, spike)
        self.assertIn("breakout 5m", alert.message)
        self.assertNotIn("STALE", alert.message)
        self.assertFalse(self.batch(_START + 10 * _MIN, spike))
        self.assertFalse(self.batch(_START + 15 * _MIN, gain))
        self.assertFalse(self.batch(_START + 20 * _MIN, spike))
        self.assertFalse(self.batch(_START + 25 * _MIN))
        self.assertTrue(self.batch(_START + 36 * _MIN, spike))

    def test_no_historical_stale_future_or_invalid_markets(self):
        for age in (-1, 25_001):
            self.assertFalse(self.batch(_START, report=_report(_START - age, _row("X", "momentum"))))
        for status in ("waiting", "finished", "stale"):
            self.assertFalse(self.batch(_START, report=dict(_report(_START, _row("X", "gainer")), status=status)))
        rows = [_row("X", "momentum", observed_ms=_START - _MIN),
                _row("A\nB", "gainer"), _row("Y", "volume", change_5m_pct=.2),
                _row("BAD", "momentum", change_5m_pct=float("nan")), _row("P", "breakout", volume_5m_ratio=1),
                _row("Z", "gainer", change_24h_pct=None)]
        self.assertFalse(self.batch(_START, report=dict(_report(_START, *rows), recent=[_row("OLD", "gainer")])))

    def test_expired_digest_is_not_delivered_or_retried_and_orders_have_priority(self):
        self.batch(_START, _row("HOME", "gainer"))
        digest = next_notification(self.path, _START)
        postpone_notification(self.path, digest.id, _START + 120_000)
        with observation_transaction(self.path) as db:
            enqueue_notification(db, Alert("multi-order:1", "SELL"))
        first = next_notification(self.path, _START + 5000)
        self.assertEqual(first.message, "SELL")
        mark_delivered(self.path, first.id, _START + 5000)
        self.assertIsNone(next_notification(self.path, _START + 121_000))

    def test_explicit_telegram_pause_applies_even_when_digest_expires(self):
        self.batch(_START, _row("HOME", "gainer"))
        digest = next_notification(self.path, _START)
        until = _START + 180_000
        postpone_notification(self.path, digest.id, until, until)
        with observation_transaction(self.path) as db:
            enqueue_notification(db, Alert("multi-stop:1", "STOP"))
        self.assertIsNone(next_notification(self.path, until - 1))
        self.assertEqual(next_notification(self.path, until).message, "STOP")
