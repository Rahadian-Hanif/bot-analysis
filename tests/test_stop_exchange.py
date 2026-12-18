"""Only MockTransport sees the signed fake stop requests."""

import hmac
import unittest
from decimal import Decimal as D
from urllib.parse import parse_qsl

import httpx

from bot import live_exchange as venue
from bot.stop_exchange import cancel_stop, find_stop, submit_stop, supported

_AUTH = venue.Credentials("dummy-key", "dummy-secret")
_NOW = 1797567299999
_ID = "707000000000000001"
_ARGS = dict(pair="AAA/USDT", kind=1, client_id=_ID, quantity=D("5.000"), price=D("1.490"), stop_price=D("1.5"))


def _row(**change):
    return dict({"clientId": int(_ID), "orderId": "95", "symbol": "AAA_USDT", "symbolType": 1,
                 "status": 0, "side": 1, "type": 4, "timeInForce": 1, "origQty": "5", "price": "1.49",
                 "stopPrice": "1.50", "executedQty": "0", "executedQuoteQty": "0", "createTime": _NOW}, **change)


def _ok(data):
    return httpx.Response(200, json={"code": 0, "data": data})


class StopExchangeTests(unittest.IsolatedAsyncioTestCase):
    def client(self, handler):
        def transport(request):
            self.assertEqual(request.url.host, "www.tokocrypto.com")
            if request.url.path.endswith("/time"):
                return httpx.Response(200, json={"code": 0, "timestamp": _NOW})
            if not request.url.path.endswith("/common/symbols"):
                self.assertEqual(request.headers["X-MBX-APIKEY"], _AUTH.api_key)
                wire = request.content if request.method == "POST" else request.url.query
                form, signature = wire.rsplit(b"&signature=", 1)
                self.assertEqual(signature.decode(), hmac.digest(b"dummy-secret", form, "sha256").hex())
            return handler(request)
        return httpx.AsyncClient(transport=httpx.MockTransport(transport), follow_redirects=True)

    async def test_public_support_is_specific_to_one_enabled_spot_listing(self):
        row = dict(symbol="AAA_USDT", baseAsset="AAA", quoteAsset="USDT", type=1,
                   permissions=["SPOT"], spotTradingEnable=1, orderTypes=["LIMIT", "STOP_LOSS_LIMIT"])

        def handle(request):
            self.assertEqual(request.method, "GET")
            self.assertNotIn("X-MBX-APIKEY", request.headers)
            self.assertEqual(request.url.path, "/open/v1/common/symbols")
            return _ok({"list": rows})

        async with self.client(handle) as client:
            rows = [row]
            self.assertTrue(await supported(client, "AAA/USDT", 1))
            self.assertFalse(await supported(client, "AAA/USDT", 3))
            for rows in ([], [row, row], [dict(row, permissions=[])], [dict(row, spotTradingEnable=False)],
                         [dict(row, status="HALT")], [dict(row, orderTypes=["STOP_LOSS"])]):
                self.assertFalse(await supported(client, "AAA/USDT", 1))

    async def test_single_signed_stop_then_id_only_cancel_and_terminal_reconciliation(self):
        events = []

        def handle(request):
            path = request.url.path
            events.append(path)
            if request.method == "POST":
                fields = dict(parse_qsl(request.content.decode()))
                fields.pop("signature")
                self.assertEqual(fields.pop("timestamp"), str(_NOW))
                self.assertEqual(fields.pop("recvWindow"), "5000")
                if path.endswith("/cancel"):
                    self.assertEqual(fields, {"orderId": "95"})
                    return _ok(_row(status=0))  # Not proof of cancellation.
                self.assertEqual(events, ["authorize", "/open/v1/orders"])
                self.assertEqual(fields, dict(symbol="AAA_USDT", side="1", type="4", timeInForce="1",
                                              price="1.49", stopPrice="1.5", quantity="5", clientId=_ID))
                return _ok(_row())
            self.assertEqual(request.url.params["orderId"], "95")
            if path.endswith("/detail"):
                details = _row(status=3, executedQty="2", executedQuoteQty="3", taxFee=".01", taxFeeAsset="USDT")
                details.pop("stopPrice")
                details.pop("timeInForce")
                return _ok(details)
            self.assertTrue(path.endswith("/trades"))
            return _ok({"list": [dict(tradeId=7, orderId=95, qty="2", quoteQty="3", commission=".02",
                                     commissionAsset="USDT", time=_NOW)]})

        async with self.client(handle) as client:
            oid = await submit_stop(client, _AUTH, **_ARGS, authorize=lambda: events.append("authorize"))
            self.assertEqual(oid, "95")
            self.assertIsNone(await cancel_stop(client, _AUTH, order_id=oid))
            result = await find_stop(client, _AUTH, **_ARGS, order_id=oid, created_ms=_NOW)
        self.assertEqual(events.count("/open/v1/orders"), 1)
        self.assertEqual((result.status, result.executed_qty, result.commission_quote), ("canceled", D("2"), D(".03")))
        self.assertTrue(result.details_confirmed and result.fees_complete)

    async def test_preflight_and_authorization_fail_closed_before_post(self):
        def refuse():
            raise RuntimeError("reservation lost")
        async with self.client(lambda req: self.fail("Unexpected POST")) as client:
            with self.assertRaises(venue.OrderNotSent):
                await submit_stop(client, _AUTH, **dict(_ARGS, price=D("1.6")), authorize=refuse)
            with self.assertRaises(venue.OrderNotSent):
                await submit_stop(client, _AUTH, **dict(_ARGS, client_id="bad"), authorize=refuse)
            with self.assertRaisesRegex(RuntimeError, "reservation lost"):
                await submit_stop(client, _AUTH, **_ARGS, authorize=refuse)

    async def test_unknown_is_never_reclassified_as_definitely_unsent_or_retried(self):
        calls = []

        def handle(request):
            calls.append(request.method)
            if result is None:
                raise httpx.ReadTimeout("private payload")
            return result

        async with self.client(handle) as client:
            for result in (None, httpx.Response(429, headers={"Retry-After": "12"}),
                           httpx.Response(503, json={"code": -2015, "message": "private payload"}),
                           httpx.Response(307, headers={"location": "https://invalid.invalid"}),
                           _ok(_row(type=1)), _ok(_row(stopPrice="1.51")), _ok(_row(side=0))):
                calls.clear()
                with self.assertRaises(venue.VenueError) as err:
                    await submit_stop(client, _AUTH, **_ARGS, authorize=lambda: None)
                self.assertIs(type(err.exception), venue.VenueError)
                self.assertNotIn("private payload", str(err.exception))
                self.assertEqual(calls, ["POST"])
            result = httpx.Response(400, json={"code": -1013, "message": "private payload"})
            with self.assertRaises(venue.OrderRejected):
                await submit_stop(client, _AUTH, **_ARGS, authorize=lambda: None)
            with self.assertRaises(venue.VenueError) as err:
                await cancel_stop(client, _AUTH, order_id="95")
            self.assertIs(type(err.exception), venue.VenueError)

    async def test_no_id_checks_history_and_does_not_lose_partial_fills(self):
        def handle(request):
            self.assertEqual(request.method, "GET")
            if request.url.path.endswith("/orders"):
                self.assertEqual(request.url.params["symbol"], "AAA_USDT")
                return _ok({"list": history})
            self.assertEqual(request.url.params["orderId"], "95")
            return _ok(_row(status=1, executedQty="1", executedQuoteQty="1.5"))

        async with self.client(handle) as client:
            history = [_row(clientId="123")]
            self.assertIsNone(await find_stop(client, _AUTH, **_ARGS, order_id=None, created_ms=_NOW))
            history = [_row(), _row(orderId="96")]
            with self.assertRaises(venue.VenueError):
                await find_stop(client, _AUTH, **_ARGS, order_id=None, created_ms=_NOW)
            history = [_row()]
            found = await find_stop(client, _AUTH, **_ARGS, order_id=None, created_ms=_NOW)
            self.assertEqual((found.status, found.executed_qty), ("partial", D("1")))
            self.assertTrue(found.details_confirmed)
            self.assertFalse(found.fees_complete)

    async def test_conflicting_details_and_incomplete_fees(self):
        def handle(request):
            if request.url.path.endswith("/trades"):
                return httpx.Response(429, headers={"Retry-After": "15"})
            return _ok(details)

        async with self.client(handle) as client:
            for details in (_row(orderId="96"), _row(symbolType=3), _row(clientId="42"), _row(symbol="BBB_USDT"),
                            _row(type=1), _row(side=0), _row(timeInForce=2), _row(origQty="4"), _row(price="1"),
                            _row(stopPrice="1.6"), _row(status=2, executedQty="5", executedQuoteQty="7")):
                with self.assertRaises(venue.VenueError):
                    await find_stop(client, _AUTH, **_ARGS, order_id="95", created_ms=_NOW)
            details = _row(status=2, executedQty="5", executedQuoteQty="7.5")
            found = await find_stop(client, _AUTH, **_ARGS, order_id="95", created_ms=_NOW)
            self.assertTrue(found.details_confirmed)
            self.assertEqual((found.status, found.executed_qty), ("filled", D("5")))
            self.assertFalse(found.fees_complete)
            self.assertEqual(found.fees_retry_after, 15)
