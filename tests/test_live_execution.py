import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from bot.live_execution import EXECUTION_SCHEMA, execution_report, record_execution_result, record_submission
from bot.live_store import LiveOrder


class LiveExecutionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "live.db"
        self.order = LiveOrder(
            client_id="original", candle_close=900, created_ms=1_000, side="BUY", price=Decimal("100"),
            quantity=Decimal(2), order_id="remote", status="filled", executed_qty=Decimal(2),
            executed_quote=Decimal(196), commission_base=Decimal("0.002"), commission_quote=Decimal("0.2"),
        )
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("CREATE TABLE live_orders (client_id TEXT PRIMARY KEY)")
            connection.execute(EXECUTION_SCHEMA)
            connection.execute("INSERT INTO live_orders VALUES (?)", (self.order.client_id,))

    def report(self, *orders):
        store = SimpleNamespace(path=self.path, recent_orders=lambda limit: list(orders[:limit]))
        return execution_report(store)

    def test_buy_prices_fees_and_timings(self):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            self.assertTrue(record_submission(
                connection, client_id=self.order.client_id, signal_ms=900, sent_ms=1_050,
                estimated_fee_rate=Decimal("0.004044"),
            ))
        record_execution_result(self.path, client_id=self.order.client_id, last_fill_ms=1_150)
        report = self.report(self.order)
        self.assertEqual(report["summary"], {
            "orders": 1, "fills": 1, "sampled_latency": 1, "median_send_to_fill_ms": 100,
        })
        row = report["orders"][0]
        self.assertEqual(row["signal_to_send_ms"], 150)
        self.assertEqual(row["send_to_fill_ms"], 100)
        self.assertEqual(row["limit_price_usdt"], "100")
        self.assertEqual(row["fill_price_usdt"], "98")
        self.assertEqual(row["price_difference_bps"], "-200")
        self.assertEqual(row["estimated_fee_usdt"], "0.792624")
        self.assertEqual(row["actual_fee_usdt"], "0.396")

    def test_historical_partial_sell_shows_price_but_not_invented_latency_or_estimate(self):
        sell = replace(self.order, side="SELL", status="expired", executed_qty=Decimal(1), executed_quote=Decimal(98))
        row = self.report(sell)["orders"][0]
        self.assertEqual(row["price_difference_bps"], "200")
        self.assertIsNotNone(row["actual_fee_usdt"])
        self.assertIsNone(row["estimated_fee_usdt"])
        self.assertIsNone(row["signal_to_send_ms"])
        self.assertIsNone(row["send_to_fill_ms"])

    def test_unreconciled_fee_is_not_reported_as_final(self):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            record_submission(connection, client_id=self.order.client_id, sent_ms=1_050, signal_ms=None,
                              estimated_fee_rate=Decimal("0.004044"))
        row = self.report(replace(self.order, fee_accounting_pending=True))["orders"][0]
        self.assertEqual(row["fill_price_usdt"], "98")
        self.assertEqual(row["estimated_fee_usdt"], "0.792624")
        self.assertIsNone(row["actual_fee_usdt"])

    def test_intent_single_use_supports_diagnostic_first_and_retains_authenticated_latest_fill(self):
        record_execution_result(
            self.path, client_id=self.order.client_id, last_fill_ms=1_000,
            message="Gagal menuju https://example.com/orders?signature=hidden authorization: Bearer abcdefg",
        )
        with closing(sqlite3.connect(self.path)) as connection, connection:
            arguments = {
                "client_id": self.order.client_id, "sent_ms": 1_050, "signal_ms": 900,
                "estimated_fee_rate": Decimal("0.004044"),
            }
            self.assertTrue(record_submission(connection, **arguments))
            self.assertFalse(record_submission(connection, **{**arguments, "sent_ms": 1_125}))
        row = self.report(self.order)["orders"][0]
        self.assertIsNone(row["send_to_fill_ms"])
        self.assertNotIn("abcdefg", row["message"])
        self.assertNotIn("signature=hidden", row["message"])

        record_execution_result(self.path, client_id=self.order.client_id, last_fill_ms=1_250, message="Late reason")
        record_execution_result(self.path, client_id=self.order.client_id, last_fill_ms=1_200)
        final = self.report(self.order)["orders"][0]
        self.assertEqual(final["send_to_fill_ms"], 200)
        self.assertEqual(final["message"], row["message"])

    def test_rejected_order_retains_codes_without_fill_economics(self):
        order = replace(
            self.order, status="rejected", order_id=None, executed_qty=Decimal(0), executed_quote=Decimal(0),
            commission_base=Decimal(0), commission_quote=Decimal(0), submission_http_status=400,
            submission_exchange_code=-1013,
        )
        record_execution_result(self.path, client_id=order.client_id, message="Filter kuantitas ditolak.")
        row = self.report(order)["orders"][0]
        self.assertEqual((row["message"], row["submission_http_status"], row["submission_exchange_code"]),
                         ("Filter kuantitas ditolak.", 400, -1013))
        for key in ("fill_price_usdt", "price_difference_bps", "actual_fee_usdt", "estimated_fee_usdt"):
            self.assertIsNone(row[key])
