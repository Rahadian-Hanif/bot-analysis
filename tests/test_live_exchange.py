import hashlib
import hmac
import os
import unittest
from decimal import Decimal
from urllib.parse import parse_qsl
from unittest.mock import patch

import httpx

from bot.live_exchange import Credentials, OrderNotSent, OrderRejected, VenueError, find_order, read_market, submit_order


CREDENTIALS = Credentials("test-key", "test-secret")
TIMESTAMP = 1700000000000
CLIENT_ID = "live-test-001"


def _response(data):
    return httpx.Response(200, json={"code": 0, "data": data})


def _time_response():
    return httpx.Response(200, json={"code": 0, "timestamp": TIMESTAMP})


def _order(**changes):
    return {
        "orderId": "55", "clientId": CLIENT_ID, "symbol": "BTC_USDT", "status": 6,
        "executedQty": "0.00012", "executedQuoteQty": "6.0000", **changes,
    }


def _trade(**changes):
    return {
        "tradeId": "321", "orderId": "55", "qty": "0.00012", "quoteQty": "6.0000",
        "commission": "0.00000018", "commissionAsset": "BTC", "rebateStatus": 10,
        **changes,
    }


class LiveExchangeTests(unittest.IsolatedAsyncioTestCase):
    async def test_limit_ioc_post_is_signed_once_and_reconciled_using_confirmed_fees(self):
        posted = []

        def handle(request):
            self.assertEqual(request.url.host, "www.tokocrypto.com")
            if request.url.path.endswith("/time"):
                return _time_response()
            self.assertEqual(request.headers["X-MBX-APIKEY"], CREDENTIALS.api_key)
            if request.method == "POST":
                posted.append(request)
                self.assertEqual(request.url.path, "/open/v1/orders")
                self.assertEqual(request.headers["Content-Type"], "application/x-www-form-urlencoded")
                body, signature = request.content.rsplit(b"&signature=", 1)
                expected = hmac.new(b"test-secret", body, hashlib.sha256).hexdigest()
                self.assertEqual(signature.decode(), expected)
                self.assertEqual(dict(parse_qsl(body.decode())), {
                    "symbol": "BTC_USDT", "side": "0", "type": "1", "timeInForce": "2",
                    "quantity": "0.00015", "price": "50000", "clientId": CLIENT_ID,
                    "timestamp": str(TIMESTAMP), "recvWindow": "5000",
                })
                return _response(_order(status=0, executedQty="0", executedQuoteQty="0"))
            if request.url.path.endswith("/detail"):
                self.assertEqual(request.url.params["orderId"], "55")
                return _response(_order(taxFee="0.015", taxFeeAsset="USDT"))
            self.assertTrue(request.url.path.endswith("/trades"))
            return _response({"list": [_trade()]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            result = await submit_order(
                client, CREDENTIALS, side="BUY", price=Decimal("50000"), quantity=Decimal("0.00015"), client_id=CLIENT_ID,
            )
            self.assertEqual(result.status, "new")
            self.assertFalse(result.fees_complete)
            result = await find_order(client, CREDENTIALS, client_id=CLIENT_ID, created_ms=TIMESTAMP, order_id=result.order_id)
        self.assertEqual(len(posted), 1)
        self.assertEqual(result.status, "expired")
        self.assertEqual(result.executed_qty, Decimal("0.00012"))
        self.assertEqual(result.executed_quote, Decimal("6"))
        self.assertTrue(result.fees_complete)
        self.assertEqual(result.commission_base, Decimal("0.00000018"))
        self.assertEqual(result.commission_quote, Decimal("0.015"))

    async def test_unknown_post_outcome_does_not_retry_or_follow_redirect(self):
        for status in (307, 504):
            with self.subTest(status=status):
                requests = []

                def handle(request):
                    requests.append(request)
                    if request.method == "GET":
                        return _time_response()
                    return httpx.Response(
                        status, headers={"Location": "https://example.com/other"},
                        json={"code": -2015, "msg": "Invalid API-key, IP, or permissions for action."},
                    )

                async with httpx.AsyncClient(transport=httpx.MockTransport(handle), follow_redirects=True) as client:
                    with self.assertRaisesRegex(VenueError, "belum diketahui") as failure:
                        await submit_order(
                            client, CREDENTIALS, side="BUY", price=Decimal("50000"),
                            quantity=Decimal("0.00015"), client_id=CLIENT_ID,
                        )
                self.assertNotIsInstance(failure.exception, (OrderNotSent, OrderRejected))
                self.assertEqual([request.method for request in requests], ["GET", "POST"])

    async def test_definitive_rejection_is_distinct_from_preparation_failure(self):
        def handle(request):
            if request.url.path.endswith("/time"):
                return _time_response()
            return httpx.Response(400, json={"code": -2015, "msg": "Invalid API-key, IP, or permissions for action."})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            with self.assertRaises(OrderRejected) as rejected:
                await submit_order(
                    client, CREDENTIALS, side="SELL", price=Decimal("50000"),
                    quantity=Decimal("0.00015"), client_id=CLIENT_ID,
                )
        self.assertTrue(rejected.exception.permission_denied)

        def unavailable_time(request):
            self.assertEqual(request.method, "GET")
            return httpx.Response(429, headers={"Retry-After": "30"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(unavailable_time)) as client:
            with self.assertRaises(OrderNotSent) as failure:
                await submit_order(
                    client, CREDENTIALS, side="BUY", price=Decimal("50000"),
                    quantity=Decimal("0.00015"), client_id=CLIENT_ID,
                )
        self.assertEqual(failure.exception.retry_after, 30)

    async def test_unknown_order_reconciles_exact_id_and_waits_for_unpriced_fees(self):
        for fee_asset in ("BNB", "BTC"):
            with self.subTest(fee_asset=fee_asset):
                def handle(request):
                    self.assertEqual(request.method, "GET")
                    name = request.url.path.rsplit("/", 1)[-1]
                    if name == "time":
                        return _time_response()
                    if name == "orders":
                        self.assertEqual(request.url.params["startTime"], str(TIMESTAMP - 60000))
                        return _response({"list": [_order(orderId="99", clientId="another"), _order()]})
                    if name == "detail":
                        return _response(_order(taxFee="0", taxFeeAsset="USDT"))
                    return _response({"list": [_trade(commissionAsset=fee_asset)]})

                async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                    result = await find_order(client, CREDENTIALS, client_id=CLIENT_ID, created_ms=TIMESTAMP)
                self.assertEqual(result.order_id, "55")
                self.assertEqual(result.fees_complete, fee_asset == "BTC")

    async def test_market_uses_free_balances_and_limit_order_lot(self):
        def handle(request):
            name = request.url.path.rsplit("/", 1)[-1]
            if name == "time":
                return _time_response()
            if name == "spot":
                return _response({"canTrade": 1, "accountAssets": [{"asset": "USDT", "free": "8", "locked": "2"}]})
            if name == "depth":
                return httpx.Response(200, json={"bids": [["50000", "1"]], "asks": [["50001", "1"]]})
            return httpx.Response(200, json={"symbols": [{
                "symbol": "BTCUSDT", "baseAsset": "BTC", "quoteAsset": "USDT", "status": "TRADING",
                "isSpotTradingAllowed": True, "orderTypes": ["LIMIT", "MARKET"], "filters": [
                    {"filterType": "PRICE_FILTER", "minPrice": "0.01", "maxPrice": "1000000", "tickSize": "0.01"},
                    {"filterType": "LOT_SIZE", "minQty": "0.00001", "maxQty": "100", "stepSize": "0.00001"},
                    {"filterType": "MARKET_LOT_SIZE", "minQty": "1", "maxQty": "2", "stepSize": "1"},
                    {"filterType": "NOTIONAL", "minNotional": "5.00", "maxNotional": "9000000",
                     "applyMinToMarket": False, "applyMaxToMarket": False},
                ],
            }]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            result = await read_market(client, CREDENTIALS)
        self.assertEqual(result.bid, Decimal("50000"))
        self.assertEqual(result.ask, Decimal("50001"))
        self.assertEqual(result.free_base, Decimal(0))
        self.assertEqual(result.free_quote, Decimal(8))
        self.assertEqual(result.quantity_min, Decimal("0.00001"))
        self.assertEqual(result.min_notional, Decimal(5))
        self.assertTrue(result.account_can_trade)

    def test_partial_explicit_credentials_are_not_replaced_with_a_mixed_pair(self):
        values = {"TOKOCRYPTO_TRADE_API_KEY": "only-one", "TOKOCRYPTO_API_KEY": "fallback", "TOKOCRYPTO_API_SECRET": "fallback"}
        with patch.dict(os.environ, values, clear=True):
            with self.assertRaises(VenueError):
                Credentials.from_env()
        del values["TOKOCRYPTO_TRADE_API_KEY"]
        with patch.dict(os.environ, values, clear=True):
            credentials = Credentials.from_env()
            self.assertEqual(credentials.api_key, "fallback")
            self.assertNotIn("fallback", repr(credentials))
