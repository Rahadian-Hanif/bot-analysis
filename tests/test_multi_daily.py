import sqlite3
import unittest
from datetime import date, datetime, timedelta

from bot.live_worker import JAKARTA
from bot.multi_daily import daily_recap
from bot.multi_ledger import _SCHEMA


_DAY = date(2026, 12, 17)
_NEXT = _DAY + timedelta(days=1)
_MIDNIGHT = int(datetime(2026, 12, 18, tzinfo=JAKARTA).timestamp()) * 1000


class MultiDailyTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        for statement in _SCHEMA:
            self.db.execute(statement)
        self.db.execute("INSERT INTO multi_state(id) VALUES(1)")
        self.number = 0

    def order(self, side, net=None, *, day=_DAY, status="filled", created=None):
        self.number += 1
        filled = status == "filled" or net is not None
        self.db.execute("""
            INSERT INTO multi_orders(client_id, market, kind, side, quantity, price, created_ms, revision,
                                     reason, status, executed_qty, filled_day, realized_usdt)
            VALUES(?, 'DOGE/USDT', 1, ?, '2', '1', ?, 1, 'test', ?, ?, ?, ?)
        """, (str(self.number), side, created or _MIDNIGHT - 1, status,
              "2" if status == "filled" else "1" if filled else "0", day.isoformat() if filled else None, net))

    def test_no_fills_and_no_writes(self):
        self.order("BUY", status="rejected")
        self.order("BUY", status="expired")
        self.order("BUY", day=_NEXT, created=_MIDNIGHT)
        self.db.execute("PRAGMA query_only=1")
        recap = daily_recap(self.db, _DAY)
        self.assertIn("2026-12-17 WIB", recap)
        self.assertIn("BUY 0 · SELL 0", recap)
        self.assertIn("Bersih +0.00000000 USDT", recap)
        self.assertIn("Win rate —", recap)

    def test_partial_sales_do_not_inflate_profit_or_win_rate(self):
        self.order("BUY")
        self.order("SELL", "0.13700001", status="expired")
        self.order("SELL", "-0.01")
        self.order("BUY")
        self.order("SELL", "-0.025")
        self.order("BUY")
        self.order("SELL", "0.1", status="expired")
        self.order("SELL", "0.2", status="expired")
        self.order("SELL", "-0.3")
        recap = daily_recap(self.db, _DAY)
        self.assertIn("BUY 3 · SELL 6", recap)
        self.assertIn("Laba 0.12700001 USDT · Rugi -0.02500000 USDT", recap)
        self.assertIn("Bersih +0.10200001 USDT", recap)
        self.assertIn("Posisi selesai 3 · Untung 1 · Rugi 1 · Impas 1", recap)
        self.assertIn("Win rate 33.3%", recap)

    def test_overnight_position_uses_realized_day_but_full_result_for_win_rate(self):
        self.order("BUY")
        self.order("SELL", "-0.4", status="expired")
        self.db.execute("UPDATE multi_state SET market='DOGE/USDT'")
        before = daily_recap(self.db, _DAY)
        self.assertIn("Bersih -0.40000000 USDT", before)
        self.assertIn("Posisi selesai 0", before)
        self.order("SELL", "0.3", day=_NEXT, created=_MIDNIGHT)
        self.order("BUY", day=_NEXT, created=_MIDNIGHT + 1)
        self.assertEqual(daily_recap(self.db, _DAY), before)
        after = daily_recap(self.db, _NEXT)
        self.assertIn("Bersih +0.30000000 USDT", after)
        self.assertIn("Posisi selesai 1 · Untung 0 · Rugi 1", after)
        self.assertIn("Win rate 0.0%", after)

    def test_wait_for_fee_replay_including_prior_day_buy(self):
        self.order("BUY")
        self.db.execute("INSERT INTO multi_deferred(client_id,quantity,cost,realized) VALUES('1','0','0','0')")
        self.order("SELL", "0.01", day=_NEXT, created=_MIDNIGHT)
        self.assertIsNone(daily_recap(self.db, _NEXT))
        self.db.execute("UPDATE multi_deferred SET active=0")
        self.db.execute("UPDATE multi_orders SET realized_usdt='-0.02' WHERE side='SELL'")
        self.assertIn("Bersih -0.02000000 USDT", daily_recap(self.db, _NEXT))

    def test_pending_at_wib_midnight_does_not_delay_previous_day(self):
        self.order("BUY", status="pending", created=_MIDNIGHT)
        self.assertIsNotNone(daily_recap(self.db, _DAY))
        self.assertIsNone(daily_recap(self.db, _NEXT))
        self.db.execute("UPDATE multi_orders SET created_ms=?", (_MIDNIGHT - 1,))
        self.assertIsNone(daily_recap(self.db, _DAY))
