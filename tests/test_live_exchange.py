import hashlib
import hmac
import os
import time
import unittest
from decimal import Decimal
from email.utils import formatdate
from urllib.parse import parse_qsl
from unittest.mock import patch

import httpx

from bot.live_exchange import (
    Credentials, OrderNotSent, OrderRejected, VenueError, _depth, find_order,
    probe_unknown_submission, read_market, submit_order,
)


CREDENTIALS = Credentials("test-key", "test-secret")
TIMESTAMP = 1700000000000
CLIENT_ID = "705001700000000000"
LEGACY_CLIENT_ID = "live-test-001"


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
                return _response(_order(clientId=int(CLIENT_ID), status=0, executedQty="0", executedQuoteQty="0"))
            if request.url.path.endswith("/detail"):
                self.assertEqual(request.url.params["orderId"], "55")
                return _response(_order(taxFee="0.015", taxFeeAsset="USDT"))
            self.assertTrue(request.url.path.endswith("/trades"))
            return _response({"list": [_trade(time=str(TIMESTAMP + 250))]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            result = await submit_order(
                client, CREDENTIALS, side="BUY", price=Decimal("50000.00000000"),
                quantity=Decimal("0.00015000"), client_id=CLIENT_ID,
            )
            self.assertEqual(result.status, "new")
            self.assertFalse(result.fees_complete)
            self.assertFalse(result.details_confirmed)
            result = await find_order(client, CREDENTIALS, client_id=CLIENT_ID, created_ms=TIMESTAMP, order_id=result.order_id)
        self.assertEqual(len(posted), 1)
        self.assertEqual(result.status, "expired")
        self.assertEqual(result.executed_qty, Decimal("0.00012"))
        self.assertEqual(result.executed_quote, Decimal("6"))
        self.assertTrue(result.fees_complete)
        self.assertEqual(result.commission_base, Decimal("0.00000018"))
        self.assertEqual(result.commission_quote, Decimal("0.015"))
        self.assertEqual(result.last_fill_ms, TIMESTAMP + 250)

    async def test_order_lookup_counts_exchange_fee_in_received_asset(self):
        for side, asset, commission, tax, cfx_fee, expected_fee in (
            (0, "BTC", "0.00000024", "0.00000034", "0.00000007", "0.00000065"),
            ("1", "USDT", "0.0114", "0.01596", "0.0033744", "0.0307344"),
        ):
            with self.subTest(side=side):
                def handle(request):
                    self.assertEqual(request.method, "GET")
                    if request.url.path.endswith("/time"):
                        return _time_response()
                    if request.url.path.endswith("/detail"):
                        return _response(_order(side=side, taxFee=tax, taxFeeAsset=asset, cfxFee=cfx_fee))
                    self.assertTrue(request.url.path.endswith("/trades"))
                    return _response({"list": [_trade(
                        commission=commission, commissionAsset=asset, taxAmount=tax, cfxFee=cfx_fee, cfxFeeAsset=None,
                    )]})

                async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                    result = await find_order(client, CREDENTIALS, client_id=CLIENT_ID, created_ms=TIMESTAMP, order_id="55")
                self.assertTrue(result.fees_complete)
                self.assertEqual(result.commission_base, Decimal(expected_fee) if asset == "BTC" else 0)
                self.assertEqual(result.commission_quote, Decimal(expected_fee) if asset == "USDT" else 0)

    async def test_order_lookup_requires_a_verified_exchange_fee_currency(self):
        for details, fill_fee, resolved in (
            ({"cfxFeeAsset": "USDT"}, {}, True),
            ({"side": 0, "taxFeeAsset": "USDT"}, {}, False),
            ({"taxFeeAsset": "BTC"}, {}, False),
            ({"side": 0, "taxFeeAsset": "BTC", "cfxFeeAsset": "BNB"}, {}, False),
            ({"side": 0, "taxFeeAsset": "BTC", "cfxFeeAsset": None}, {}, False),
            ({"side": 0, "taxFeeAsset": "BTC", "cfxFee": "NaN"}, {}, False),
            ({"cfxFeeAsset": "USDT"}, {"cfxFee": "0.0009"}, False),
            ({"cfxFeeAsset": "USDT"}, {"cfxFee": "0.001", "cfxFeeAsset": "BTC"}, False),
        ):
            with self.subTest(details=details, fill_fee=fill_fee):
                def handle(request):
                    if request.url.path.endswith("/time"):
                        return _time_response()
                    if request.url.path.endswith("/detail"):
                        return _response(_order(**({"taxFee": "0", "cfxFee": "0.001"} | details)))
                    return _response({"list": [_trade(**fill_fee)]})

                async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                    result = await find_order(client, CREDENTIALS, client_id=CLIENT_ID, created_ms=TIMESTAMP, order_id="55")
                self.assertEqual(result.fees_complete, resolved)
                self.assertEqual(result.commission_quote, Decimal("0.001") if resolved else 0)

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
                self.assertEqual(failure.exception.http_status, status)
                self.assertEqual(failure.exception.exchange_code, -2015)
                self.assertNotIn("permissions for action", str(failure.exception))

    async def test_invalid_success_payload_keeps_the_response_code_without_exposing_content(self):
        def handle(request):
            if request.method == "GET":
                return _time_response()
            return _response({"msg": "private response body"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            with self.assertRaises(VenueError) as failure:
                await submit_order(
                    client, CREDENTIALS, side="BUY", price=Decimal("50000"),
                    quantity=Decimal("0.00015"), client_id=CLIENT_ID,
                )
        self.assertNotIsInstance(failure.exception, OrderRejected)
        self.assertEqual(failure.exception.http_status, 200)
        self.assertEqual(failure.exception.exchange_code, 0)
        self.assertNotIn("private response body", str(failure.exception))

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
        self.assertEqual(rejected.exception.http_status, 400)
        self.assertEqual(rejected.exception.exchange_code, -2015)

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
        self.assertIsNone(failure.exception.http_status)
        self.assertIsNone(failure.exception.exchange_code)

    async def test_invalid_client_id_is_rejected_only_on_a_definitive_response(self):
        for status, code, message, rejected in (
            (200, 3703, "Invalid client ID.", True),
            (400, 3703, "Invalid client ID.", True),
            (200, 3703, "Other private message", False),
            (200, 3704, "Invalid client ID.", False),
            (307, 3703, "Invalid client ID.", False),
            (408, 3703, "Invalid client ID.", False),
            (429, 3703, "Invalid client ID.", False),
            (503, 3703, "Invalid client ID.", False),
        ):
            with self.subTest(status=status, code=code, message=message):
                requests = []

                def handle(request):
                    requests.append(request.method)
                    if request.method == "GET":
                        return _time_response()
                    return httpx.Response(status, json={"code": code, "message": message})

                async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                    with self.assertRaises(VenueError) as failure:
                        await submit_order(
                            client, CREDENTIALS, side="BUY", price=Decimal("50000"),
                            quantity=Decimal("0.00015"), client_id=CLIENT_ID,
                        )
                self.assertEqual(isinstance(failure.exception, OrderRejected), rejected)
                if rejected:
                    self.assertEqual(str(failure.exception), "Tokocrypto menolak format ID order.")
                    self.assertFalse(failure.exception.permission_denied)
                self.assertNotIn(message, str(failure.exception))
                self.assertEqual(failure.exception.http_status, status)
                self.assertEqual(failure.exception.exchange_code, code)
                self.assertEqual(requests, ["GET", "POST"])

    async def test_new_submissions_require_the_numeric_client_id_before_any_request(self):
        def handle(request):
            self.fail("Invalid IDs must be rejected before any network request")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            for client_id in (LEGACY_CLIENT_ID, f"0{CLIENT_ID[1:]}", CLIENT_ID[:-1], "٧" + CLIENT_ID[1:]):
                with self.subTest(client_id=client_id):
                    with self.assertRaises(OrderNotSent):
                        await submit_order(
                            client, CREDENTIALS, side="BUY", price=Decimal("50000"),
                            quantity=Decimal("0.00015"), client_id=client_id,
                        )

    async def test_stale_reservation_is_not_posted_using_exchange_time(self):
        def handle(request):
            self.assertEqual(request.method, "GET")
            self.assertTrue(request.url.path.endswith("/time"))
            return _time_response()

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            with self.assertRaisesRegex(OrderNotSent, "sudah berakhir"):
                await submit_order(
                    client, CREDENTIALS, side="BUY", price=Decimal("50000"),
                    quantity=Decimal("0.00015"), client_id=CLIENT_ID, latest_submission_ms=TIMESTAMP - 1,
                )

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
                        return _response({"list": [
                            _order(orderId="99", clientId=int(CLIENT_ID) + 1), _order(clientId=int(CLIENT_ID)),
                        ]})
                    if name == "detail":
                        return _response(_order(taxFee="0", taxFeeAsset="USDT"))
                    return _response({"list": [_trade(commissionAsset=fee_asset)]})

                async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                    result = await find_order(client, CREDENTIALS, client_id=CLIENT_ID, created_ms=TIMESTAMP)
                self.assertEqual(result.order_id, "55")
                self.assertEqual(result.fees_complete, fee_asset == "BTC")

    async def test_verified_fill_survives_fee_lookup_outage(self):
        for unavailable in (httpx.Response(503), httpx.Response(429, headers={"Retry-After": "37"})):
            with self.subTest(status=unavailable.status_code):
                def handle(request):
                    self.assertEqual(request.method, "GET")
                    if request.url.path.endswith("/time"):
                        return _time_response()
                    self.assertEqual(request.headers["X-MBX-APIKEY"], CREDENTIALS.api_key)
                    self.assertEqual(request.url.params["orderId"], "55")
                    if request.url.path.endswith("/detail"):
                        self.assertEqual(request.url.params["clientId"], CLIENT_ID)
                        return _response(_order(side=0, price="50000", origQty="0.00015"))
                    self.assertTrue(request.url.path.endswith("/trades"))
                    return unavailable

                async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                    report = await find_order(
                        client, CREDENTIALS, client_id=CLIENT_ID, created_ms=TIMESTAMP, order_id="55",
                        expected_side="BUY", expected_quantity=Decimal("0.00015"), expected_limit=Decimal("50000"),
                    )
                self.assertTrue(report.details_confirmed)
                self.assertEqual(report.executed_qty, Decimal("0.00012"))
                self.assertEqual(report.executed_quote, Decimal("6"))
                self.assertFalse(report.fees_complete)
                self.assertEqual(report.fees_retry_after, 37 if unavailable.status_code == 429 else None)

    async def test_conflicting_signed_detail_cannot_confirm_exposure(self):
        cases = (
            {"side": 1}, {"side": None}, {"price": "49999"}, {"origQty": "0.00016"},
            {"executedQty": "0.00016"}, {"executedQuoteQty": "6.00000001"}, {"status": 2}, {"status": 5},
            {"orderId": "56"}, {"symbol": "ETH_USDT"}, {"clientId": "other"},
        )
        for conflicting in cases:
            with self.subTest(conflicting=conflicting):
                def handle(request):
                    if request.url.path.endswith("/time"):
                        return _time_response()
                    self.assertTrue(request.url.path.endswith("/detail"), "Must verify order before reading fees")
                    return _response(_order(**({"side": 0, "price": "50000", "origQty": "0.00015"} | conflicting)))

                async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                    with self.assertRaises(VenueError):
                        await find_order(
                            client, CREDENTIALS, client_id=CLIENT_ID, created_ms=TIMESTAMP, order_id="55",
                            expected_side="BUY", expected_quantity=Decimal("0.00015"), expected_limit=Decimal("50000"),
                        )

    async def test_signed_sell_cannot_fill_for_less_than_its_limit(self):
        def handle(request):
            if request.url.path.endswith("/time"):
                return _time_response()
            self.assertTrue(request.url.path.endswith("/detail"))
            return _response(_order(side=1, price="50000", origQty="0.00015", executedQuoteQty="5.99999999"))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            with self.assertRaises(VenueError):
                await find_order(
                    client, CREDENTIALS, client_id=CLIENT_ID, created_ms=TIMESTAMP, order_id="55",
                    expected_side="SELL", expected_quantity=Decimal("0.00015"), expected_limit=Decimal("50000"),
                )

    async def test_order_lookup_checks_recent_history_for_legacy_ids_when_the_time_filter_misses(self):
        def handle(request):
            self.assertEqual(request.method, "GET")
            if request.url.path.endswith("/time"):
                return _time_response()
            record = _order(clientId=LEGACY_CLIENT_ID, executedQty="0", executedQuoteQty="0")
            if request.url.path.endswith("/orders"):
                return _response({"list": [] if "startTime" in request.url.params else [record]})
            self.assertTrue(request.url.path.endswith("/detail"))
            self.assertEqual(request.url.params["orderId"], "55")
            self.assertEqual(request.url.params["clientId"], LEGACY_CLIENT_ID)
            return _response(record)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            found = await find_order(client, CREDENTIALS, client_id=LEGACY_CLIENT_ID, created_ms=TIMESTAMP)
        self.assertEqual(found.order_id, "55")
        self.assertEqual(found.status, "expired")

    async def test_absence_probe_checks_authenticated_views_after_the_exchange_grace(self):
        requested = []

        def handle(request):
            self.assertEqual(request.method, "GET")
            name = request.url.path.rsplit("/", 1)[-1]
            if name == "time":
                return httpx.Response(200, json={"code": 0, "timestamp": TIMESTAMP + 601000})
            self.assertEqual(request.headers["X-MBX-APIKEY"], CREDENTIALS.api_key)
            kind = request.url.params.get("type", name)
            requested.append(kind)
            if kind == "spot":
                return _response({"canTrade": 1, "accountAssets": [{"asset": "USDT", "free": "8", "locked": "0"}]})
            self.assertEqual(request.url.params["symbol"], "BTC_USDT")
            if kind in {"2", "trades"}:
                self.assertEqual(request.url.params["startTime"], str(TIMESTAMP - 60000))
                self.assertEqual(request.url.params["endTime"], str(TIMESTAMP + 600000))
            if kind == "-1":
                return _response({"list": [_order(clientId="old-order", createTime=TIMESTAMP - 61000)]})
            return _response({"list": []})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            self.assertTrue(await probe_unknown_submission(client, CREDENTIALS, client_id=CLIENT_ID, created_ms=TIMESTAMP))
        self.assertEqual(requested, ["1", "2", "trades", "-1", "spot"])

    async def test_absence_probe_keeps_orders_pending_on_exchange_activity_or_incomplete_data(self):
        old = _order(clientId="old-order", createTime=TIMESTAMP - 61000)
        scenarios = [
            ("1", {"list": [_order()]}, False),
            ("2", {"list": [_order()]}, False),
            ("trades", {"list": [_trade()]}, False),
            ("-1", {"list": [_order(createTime=TIMESTAMP - 61000)]}, False),
            ("-1", {"list": [_order(clientId=int(CLIENT_ID), createTime=TIMESTAMP - 61000)]}, False),
            ("-1", {"list": [_order(clientId="another", createTime=TIMESTAMP)]}, False),
            ("spot", {"canTrade": 1, "accountAssets": [{"asset": "BTC", "free": "0", "locked": "0.0001"}]}, False),
            ("2", {"list": [], "total": 1}, None),
            ("2", {"list": None}, None),
            ("-1", {"list": [old] * 200}, None),
            ("-1", {"list": [_order(clientId="old-order")]}, None),
            ("spot", {"canTrade": 1, "accountAssets": [{"asset": "BTC", "free": "0"}]}, None),
        ]
        for affected, payload, expected in scenarios:
            with self.subTest(affected=affected, payload_type=type(payload)):
                def handle(request):
                    self.assertEqual(request.method, "GET")
                    name = request.url.path.rsplit("/", 1)[-1]
                    if name == "time":
                        return httpx.Response(200, json={"code": 0, "timestamp": TIMESTAMP + 601000})
                    kind = request.url.params.get("type", name)
                    self.assertEqual(request.headers["X-MBX-APIKEY"], CREDENTIALS.api_key)
                    if kind == affected:
                        return _response(payload)
                    return _response({"list": []})

                async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                    if expected is None:
                        with self.assertRaises(VenueError):
                            await probe_unknown_submission(client, CREDENTIALS, client_id=CLIENT_ID, created_ms=TIMESTAMP)
                    else:
                        self.assertFalse(await probe_unknown_submission(client, CREDENTIALS, client_id=CLIENT_ID, created_ms=TIMESTAMP))

    async def test_absence_probe_waits_when_the_exchange_clock_is_inside_the_grace(self):
        def handle(request):
            self.assertTrue(request.url.path.endswith("/time"))
            return _time_response()

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            self.assertFalse(await probe_unknown_submission(client, CREDENTIALS, client_id=CLIENT_ID, created_ms=TIMESTAMP))

    async def test_market_uses_free_balances_and_limit_order_lot(self):
        def handle(request):
            name = request.url.path.rsplit("/", 1)[-1]
            if name == "time":
                return _time_response()
            if name == "spot":
                return _response({"canTrade": 1, "accountAssets": [{"asset": "USDT", "free": "8", "locked": "2"}]})
            if name == "depth":
                return httpx.Response(200, headers={"Date": formatdate(usegmt=True)}, json={
                    "bids": [["50000", "1"]], "asks": [["50001", "1"]],
                })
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

    async def test_depth_rejects_old_or_unverifiable_response(self):
        current = time.time()
        for headers in (
            {}, {"Date": formatdate(current - 12, usegmt=True)},
            {"Date": formatdate(current, usegmt=True), "Age": "10"},
            {"Date": formatdate(current + 30, usegmt=True)},
        ):
            with self.subTest(headers=headers):
                def handle(request):
                    self.assertEqual(request.headers["cache-control"], "no-cache")
                    return httpx.Response(200, headers=headers, json={"bids": [], "asks": []})

                async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                    with self.assertRaisesRegex(VenueError, "kedaluwarsa"):
                        await _depth(client)

    async def test_signed_order_window_cannot_outlast_fresh_quote(self):
        def handle(request):
            if request.url.path.endswith("/time"):
                return _time_response()
            self.assertEqual(dict(parse_qsl(request.content.decode()))["recvWindow"], "1250")
            return _response(_order(status=0, executedQty="0", executedQuoteQty="0"))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            await submit_order(client, CREDENTIALS, side="SELL", price=Decimal("50000"),
                               quantity=Decimal("0.00015"), client_id=CLIENT_ID,
                               latest_submission_ms=TIMESTAMP + 1250)

    def test_trading_requires_a_complete_dedicated_pair(self):
        values = {"TOKOCRYPTO_TRADE_API_KEY": "only-one", "TOKOCRYPTO_API_KEY": "fallback", "TOKOCRYPTO_API_SECRET": "fallback"}
        with patch.dict(os.environ, values, clear=True):
            with self.assertRaises(VenueError):
                Credentials.from_env()
        del values["TOKOCRYPTO_TRADE_API_KEY"]
        with patch.dict(os.environ, values, clear=True):
            with self.assertRaises(VenueError):
                Credentials.from_env()
        values.update(TOKOCRYPTO_TRADE_API_KEY="trade-key", TOKOCRYPTO_TRADE_API_SECRET="trade-secret")
        with patch.dict(os.environ, values, clear=True):
            credentials = Credentials.from_env()
            self.assertEqual(credentials.api_key, "trade-key")
            self.assertNotIn("trade-key", repr(credentials))
            self.assertNotIn("trade-secret", repr(credentials))
