"""Synthetic single-position snapshots. No exchange, files or worker process."""

import sqlite3
import unittest

from bot.live_outcomes import settled


class LiveOutcomesTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE multi_state(id,market,marked_ms,equity);
            INSERT INTO multi_state VALUES(1,NULL,180000,'0.08');
            CREATE TABLE multi_orders(
                client_id,market,kind,side,created_ms,submitted_ms,signal_ms,status,
                quantity,executed_qty,executed_quote,commission_quote,filled_day,realized_usdt);
            CREATE TABLE multi_deferred(client_id,active);
        """)

    def extended(self):
        self.db.executescript("""
            CREATE TABLE multi_sell_confirmations(client_id,confirmed_ms);
            CREATE TABLE multi_entry_predictions(
                signal_ms,horizon_minutes,wins,estimated_net_usdt,observed_ms);
            CREATE TABLE multi_combined_entries(signal_ms,trigger);
            INSERT INTO multi_entry_predictions VALUES(59999,30,18,0.03,60003);
            INSERT INTO multi_combined_entries VALUES(59999,'SMA 5/13');
        """)

    def buy(self, stamp=60005, status="filled"):
        self.db.execute("""
            INSERT INTO multi_orders VALUES(?, 'ABC/USDT', 1,'BUY', ?, ?, ?, ?,
                '8', ?, ?, '0.01', ?, NULL)
        """, (str(stamp), stamp, stamp, stamp - 6, status, "8" if status == "filled" else "0",
              "7.99" if status == "filled" else "0", "2026-12-18" if status == "filled" else None))

    def sell(self, stamp=120003, status="filled", qty="7.9", net=".08", confirmed=None):
        self.db.execute("""
            INSERT INTO multi_orders VALUES(?, 'ABC/USDT', 1,'SELL', ?, ?, NULL, ?,
                '7.9', ?, '8.1', '0.01', '2026-12-18', ?)
        """, (str(stamp), stamp, stamp + 1, status, qty, net))
        if confirmed:
            self.db.execute("INSERT INTO multi_sell_confirmations VALUES(?,?)", (str(stamp), confirmed))

    def test_fee_final_net_and_frozen_prediction_with_strict_cutoff(self):
        self.extended()
        self.buy()
        self.sell(confirmed=120005)
        self.db.execute("PRAGMA query_only=ON")
        self.assertEqual(settled(self.db, 120005), [])
        point, = settled(self.db, 120006)
        self.assertEqual((point["market"], point["signal_ms"], point["closed_ms"]),
                         ("ABC/USDT", 59999, 120005))
        self.assertEqual((point["cost_usdt"], point["net_usdt"], point["return_pct"]), (8, .08, 1))
        self.assertEqual((point["trigger"], point["wins"], point["horizon_minutes"], point["estimate_usdt"]),
                         ("SMA 5/13", 18, 30, .03))
        self.assertFalse(point["legacy_time"])
        self.assertEqual(point["hold_minutes"], 1)
        self.assertIsNone(self.db.row_factory)

    def test_partial_receipts_form_one_outcome_only_when_remainder_closed(self):
        self.extended()
        self.buy()
        self.sell(82000, "expired", "1.5", "-0.11", 82005)
        self.sell(98000, "canceled", "0", None)
        self.db.execute("UPDATE multi_state SET market='ABC/USDT'")
        self.assertEqual(settled(self.db, 180001), [])
        self.sell(120003, "canceled", "6.3", "0.08", 120005)
        self.db.execute("UPDATE multi_state SET market=NULL")
        self.assertEqual(settled(self.db, 180000), [])
        sample, = settled(self.db, 180001)
        self.assertEqual((sample["net_usdt"], sample["available_ms"]), (-.03, 180000))

    def test_provisional_fees_require_finalization_and_a_post_correction_mark(self):
        self.extended()
        self.buy()
        self.db.execute("INSERT INTO multi_deferred VALUES('60005',1)")
        self.sell(confirmed=120005)
        self.assertEqual(settled(self.db, 180001), [])
        self.db.execute("UPDATE multi_deferred SET active=0")
        self.db.execute("UPDATE multi_state SET equity=NULL")
        self.db.execute("UPDATE multi_orders SET realized_usdt='0.09' WHERE side='SELL'")
        self.assertEqual(settled(self.db, 180001), [])
        self.db.execute("UPDATE multi_state SET equity='0.09'")
        self.assertEqual(settled(self.db, 180000), [])
        point, = settled(self.db, 180001)
        self.assertEqual(point["net_usdt"], .09)

    def test_old_ledger_uses_next_reservation_or_flat_mark_as_availability_bound(self):
        self.buy()
        self.sell()
        self.buy(150000, "rejected")
        self.buy(160000)
        self.sell(175000, net="-.02")
        self.assertEqual(settled(self.db, 150000), [])
        early, = settled(self.db, 150001)
        self.assertTrue(early["legacy_time"])
        self.assertIsNone(early["horizon_minutes"])
        self.assertIsNone(early["trigger"])
        self.assertEqual((early["closed_ms"], early["available_ms"]), (120004, 150000))
        self.assertEqual([x["net_usdt"] for x in settled(self.db, 180001)], [.08, -.02])

    def test_pending_mismatched_or_incomplete_receipts_never_supply_a_label(self):
        self.buy()
        self.sell(status="pending", net=None)
        self.assertEqual(settled(self.db, 180001), [])
        self.db.execute("UPDATE multi_orders SET status='filled' WHERE side='SELL'")
        self.assertEqual(settled(self.db, 180001), [])
        self.db.execute("UPDATE multi_orders SET realized_usdt='NaN' WHERE side='SELL'")
        self.assertEqual(settled(self.db, 180001), [])
        self.db.execute("UPDATE multi_orders SET market='XYZ/USDT',realized_usdt='1' WHERE side='SELL'")
        self.assertEqual(settled(self.db, 180001), [])
