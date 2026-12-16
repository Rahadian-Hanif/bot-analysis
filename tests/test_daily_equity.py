import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from bot import daily_equity
from bot.live_store import LiveStore
from bot.live_worker import JAKARTA
from tests.test_timed_exit_paper import _book


_MIDNIGHT = int(datetime(2026, 12, 17, tzinfo=JAKARTA).timestamp()) * 1000
_DAY = 86_400_000


class DailyEquityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.live = LiveStore(self.root / "live.db")
        self.live.initialize()
        self.live.set_settings(True, Decimal(8), _MIDNIGHT - 100_000)
        self.connect()

    def connect(self):
        self.db = sqlite3.connect(self.root / "research.db")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(daily_equity.SCHEMA)

    def tick(self, delay, price="50000", *, state="waiting", book=None):
        at = _MIDNIGHT + delay
        if state:
            self.live.update_activity(state, "BTC", at)
        with self.db, patch.object(self.live, "_write", side_effect=AssertionError):
            daily_equity.observe(self.db, self.live, at, book or _book(at, price))
        return daily_equity.report(self.db, at)

    def reserve(self):
        return self.live.claim_order(
            side="BUY", price=Decimal(50000), quantity=Decimal("0.00015"),
            candle_close=_MIDNIGHT - 2000, created_ms=_MIDNIGHT - 1000,
            expected_revision=self.live.snapshot().revision,
        ).client_id

    def test_midnight_mark_includes_dust_and_never_overwrites_reference(self):
        self.live.settle_order(self.reserve(), order_id="test", status="expired",
                               executed_qty=Decimal("0.00001"), executed_quote=Decimal("0.5"),
                               commission_base=Decimal(0), commission_quote=Decimal(0))
        self.live.start_day("2026-12-16", Decimal(1))
        self.live.update_activity("waiting", "BTC", _MIDNIGHT)
        original = self.live.path.read_bytes()
        with patch.object(self.live, "_connect", wraps=self.live._connect) as connect:
            row = self.tick(5000, state=None)
            connect.assert_called_once_with(read_only=True)
        self.assertEqual(self.live.path.read_bytes(), original)
        self.assertEqual((row["day"], row["snapshot_ms"], row["status"]),
                         ("2026-12-17", _MIDNIGHT + 5000, "midnight"))
        self.assertEqual(Decimal(row["opening_usdt"]), Decimal("-0.005"))
        self.connect()
        self.tick(5000, "55000")
        self.tick(1000, "59000")
        row = self.tick(20000, "49000", state="paused")
        self.assertEqual(row["snapshot_ms"], _MIDNIGHT + 5000)
        self.assertEqual(Decimal(row["change_usdt"]), Decimal("-0.0099"))
        self.assertEqual(len(row["history"]), 1)
        self.assertEqual(self.live.snapshot().day, "2026-12-16")

    def test_rollover_does_not_reuse_yesterday_or_backdate_a_late_start(self):
        self.tick(-2000)
        row = daily_equity.report(self.db, _MIDNIGHT)
        self.assertEqual(row["status"], "waiting")
        self.assertIsNone(row["change_usdt"])
        self.assertIsNone(row["snapshot_ms"])
        self.assertEqual(row["history"][0]["day"], "2026-12-16")
        self.assertFalse(self.tick(15000, state="error")["fresh"])
        row = self.tick(60000)
        self.assertEqual((row["status"], row["snapshot_ms"]), ("partial", _MIDNIGHT + 60000))
        self.assertEqual(row["history"][1]["observed_ms"], _MIDNIGHT - 2000)

    def test_bad_quotes_and_outdated_heartbeat_do_not_seed_or_preserve_a_fresh_mark(self):
        book = _book(_MIDNIGHT, "50000")
        for delay, invalid in enumerate((replace(book, quote_expires_ms=_MIDNIGHT),
                                         replace(book, quote_expires_ms=_MIDNIGHT + 60000),
                                         replace(book, bid=Decimal("NaN")), replace(book, bid=Decimal(55000)))):
            self.assertFalse(self.tick(delay, book=invalid)["fresh"])
        self.assertEqual(self.tick(50000, state=None)["status"], "waiting")
        self.assertTrue(self.tick(58000)["fresh"])
        stale = daily_equity.report(self.db, _MIDNIGHT + 110000)
        self.assertFalse(stale["fresh"])
        self.assertIsNone(stale["change_usdt"])
        self.assertIsNone(stale["history"][0]["current_usdt"])

    def test_pending_and_fee_deferral_suspend_changes_even_with_recent_mark(self):
        self.tick(-4000)
        client = self.reserve()
        row = self.tick(-500)
        self.assertFalse(row["fresh"])
        self.assertIsNone(row["change_usdt"])
        self.live.defer_buy_fees(client, order_id="test", status="filled",
                                executed_qty=Decimal("0.00015"), executed_quote=Decimal("7.50"))
        row = self.tick(1000)
        self.assertIsNone(row["opening_usdt"])
        self.assertIn("biaya", row["reason"])

    def test_history_is_bounded_and_halt_does_not_stop_valuation(self):
        self.live.start_day("2026-12-17", Decimal(0))
        self.live.halt_for_day("2026-12-17")
        self.assertTrue(self.tick(0)["fresh"])
        for n in range(1, 8):
            row = self.tick(n * _DAY)
        self.assertEqual(len(row["history"]), 7)
        self.assertEqual(row["history"][-1]["day"], "2026-12-18")
