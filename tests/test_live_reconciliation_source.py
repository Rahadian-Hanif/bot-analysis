import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from bot.live_reconciliation_source import load_reconciliation
from bot.live_store import LiveStore
from bot.live_worker import FEE_RESERVE


class LiveReconciliationSourceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = LiveStore(Path(directory.name) / "live-fixture.db")
        self.store.initialize()
        self.store.set_settings(True, Decimal(8), 100)
        self.order = self.store.claim_order(
            side="BUY", candle_close=101, price=Decimal(50_000), quantity=Decimal("0.00015"),
            expected_revision=self.store.snapshot().revision, created_ms=200,
        )
        self.store.remember_order_id(self.order.client_id, "123")

    async def test_order_detail_is_manual_uses_only_read_credentials_and_preserves_ledger(self):
        paths = []

        def respond(request):
            self.assertEqual(request.method, "GET")
            path = request.url.path
            paths.append(path)
            if path.endswith("/time"):
                return httpx.Response(200, json={"code": 0, "timestamp": 1_800_000_000_000})
            self.assertEqual(request.headers.get("X-MBX-APIKEY"), "read-fixture")
            if path.endswith("/account/spot"):
                data = {"accountAssets": []}
            else:
                self.assertTrue(path.endswith("/orders/detail"))
                self.assertEqual(request.url.params["clientId"], self.order.client_id)
                self.assertEqual(request.url.params["orderId"], "123")
                data = {
                    "orderId": "123", "clientId": self.order.client_id, "symbol": "BTC_USDT", "status": "0",
                    "side": "0", "price": "50000", "origQty": "0.00015", "executedQty": "0", "executedQuoteQty": "0",
                }
            return httpx.Response(200, json={"code": 0, "data": data})

        variables = {
            "TOKOCRYPTO_API_KEY": "read-fixture", "TOKOCRYPTO_API_SECRET": "read-secret",
            "TOKOCRYPTO_TRADE_API_KEY": "other-key", "TOKOCRYPTO_TRADE_API_SECRET": "other-secret",
        }
        before = self.store.reconciliation_snapshot(fee_reserve=FEE_RESERVE)
        with patch.dict("os.environ", variables), patch("bot.live_reconciliation_source._market", AsyncMock(return_value=None)):
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                automatic = await load_reconciliation(client, self.store)
                self.assertFalse(any(path.endswith("/orders/detail") for path in paths))
                manual = await load_reconciliation(client, self.store, verify_order=True)
        self.assertNotIn("exchange", automatic["orders"][0])
        self.assertEqual(manual["account"]["free_btc"], "0")
        self.assertEqual(manual["orders"][0]["status"], "pending")
        self.assertEqual(manual["orders"][0]["exchange"]["status"], "new")
        self.assertEqual(self.store.reconciliation_snapshot(fee_reserve=FEE_RESERVE), before)

    def test_snapshot_contains_fee_pending_buy_and_protective_quantity(self):
        self.store.defer_buy_fees(
            self.order.client_id, order_id="123", status="filled",
            executed_qty=Decimal("0.00015"), executed_quote=Decimal("7.5"),
        )
        state, orders, protective = self.store.reconciliation_snapshot(fee_reserve=FEE_RESERVE)
        self.assertEqual(state.quantity, 0)
        self.assertEqual(len(orders), 1)
        self.assertTrue(orders[0].fee_accounting_pending)
        self.assertEqual(protective, Decimal("0.0001485"))
