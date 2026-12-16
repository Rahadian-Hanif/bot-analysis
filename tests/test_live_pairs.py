"""All exchange interactions are confined to in-memory mock transports."""

import time
import unittest
from decimal import Decimal
from email.utils import formatdate
from urllib.parse import parse_qsl

import httpx

from bot.live_exchange import (
    OrderNotSent, OrderRejected, VenueError, find_order, probe_unknown_submission,
    read_market, read_public_market, submit_order,
)
from tests.test_full_universe import _row
from tests.test_live_exchange import CLIENT_ID, CREDENTIALS, TIMESTAMP, _order, _response, _time_response, _trade


def _receipt(**changes):
    return _order(**{
        "symbol": "0G_USDT", "symbolType": 1, "side": 0, "type": 1, "timeInForce": 3,
        "price": "0.8", "origQty": "9", "status": 2, "executedQty": "9", "executedQuoteQty": "7.2",
        **changes,
    })


_SUBMIT = dict(pair="0G/USDT", client_id=CLIENT_ID, side="BUY", price=Decimal("0.8"),
               quantity=Decimal(9), fill_or_kill=True)
_FIND = dict(pair="0G/USDT", client_id=CLIENT_ID, created_ms=TIMESTAMP, expected_side="BUY",
             expected_quantity=Decimal(9), expected_limit=Decimal("0.8"), fill_or_kill=True)


class LivePairTests(unittest.IsolatedAsyncioTestCase):
    async def test_pair_specific_depth_filters_and_free_balance(self):
        for base, kind in (("0G", 1), ("ATH", 3)):
            with self.subTest(base=base):
                def handle(request):
                    name = request.url.path.rsplit("/", 1)[-1]
                    self.assertEqual(request.method, "GET")
                    if name == "time":
                        return _time_response()
                    if name == "spot":
                        self.assertEqual(request.headers["X-MBX-APIKEY"], CREDENTIALS.api_key)
                        return _response({"canTrade": 1, "accountAssets": [
                            {"asset": base, "free": "7"}, {"asset": "BTC", "free": "99"},
                            {"asset": "USDT", "free": "12"},
                        ]})
                    self.assertNotIn("X-MBX-APIKEY", request.headers)
                    if name == "symbols":
                        self.assertEqual(kind, 3)
                        self.assertEqual(request.url.host, "www.tokocrypto.com")
                        return _response({"list": [_row(base, kind)]})
                    self.assertEqual(request.url.params["symbol"], base + "USDT")
                    if name == "exchangeInfo":
                        self.assertEqual(kind, 1)
                        row = dict(_row(base), symbol=base + "USDT", status="TRADING", isSpotTradingAllowed=True)
                        return httpx.Response(200, json={"symbols": [row]})
                    self.assertEqual(name, "depth")
                    self.assertEqual(request.url.host, "www.tokocrypto.site" if kind == 1 else "cloudme-toko.2meta.app")
                    return httpx.Response(200, headers={"Date": formatdate(usegmt=True)}, json={
                        "symbol": base + "USDT", "bids": [["0.79", "40"]], "asks": [["0.80", "20"]],
                    })

                async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                    snapshot = await read_market(client, CREDENTIALS, pair=base + "/USDT", kind=kind)
                self.assertEqual((snapshot.free_base, snapshot.free_quote), (7, 12))
                self.assertEqual((snapshot.bid_quantity, snapshot.ask_quantity), (40, 20))
                self.assertEqual(snapshot.min_notional, 5)

    async def test_rejects_invalid_pairs_and_sell_fok_without_network(self):
        def handle(request):
            self.fail("Invalid pair or order policy must fail before signing")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            for pair, kind in (("ETH/BTC", 1), ("eth/USDT", 1), ("USDT/USDT", 1), ("BTC_USDT", 1),
                               ("BTC&symbol=X/USDT", 1), ("../USDT", 1), ("X/USDT", 2), ("X/USDT", True)):
                with self.subTest(pair=pair, kind=kind):
                    with self.assertRaises(VenueError):
                        await read_market(client, CREDENTIALS, pair=pair, kind=kind)
                    with self.assertRaises(OrderNotSent):
                        await submit_order(client, CREDENTIALS, **dict(_SUBMIT, pair=pair, kind=kind))
            with self.assertRaises(OrderNotSent):
                await submit_order(client, CREDENTIALS, **dict(_SUBMIT, side="SELL"))

    async def test_next_market_rejects_foreign_stale_or_disabled_data(self):
        for row, overrides in (
            (_row("ATH", 1), {}), (dict(_row("ATH", 3), spotTradingEnable=0), {}),
            (_row("ATH", 3), {"symbol": "BTCUSDT"}), (_row("ATH", 3), {"E": int(time.time() * 1000) - 30_000}),
        ):
            def handle(request):
                if request.url.path.endswith("/symbols"):
                    return _response({"list": [row]})
                return httpx.Response(200, headers={"Date": formatdate(usegmt=True)}, json={
                    "symbol": "ATHUSDT", "bids": [["0.79", "40"]], "asks": [["0.80", "20"]], **overrides,
                })

            async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                with self.assertRaises(VenueError):
                    await read_public_market(client, pair="ATH/USDT", kind=3)

    async def test_buy_fok_reconciles_exact_pair_and_base_fees_without_resubmission(self):
        submitted = []

        def handle(request):
            self.assertEqual(request.url.host, "www.tokocrypto.com")
            if request.url.path.endswith("/time"):
                return _time_response()
            if request.method == "POST":
                submitted.append(dict(parse_qsl(request.content.decode())))
                return _response(_receipt())
            if request.url.path.endswith("/detail"):
                self.assertEqual(request.url.params["orderId"], "55")
                return _response(_receipt(taxFee="0.01", taxFeeAsset="0G", cfxFee="0.003"))
            self.assertEqual(request.url.params["symbol"], "0G_USDT")
            if request.url.path.endswith("/orders"):
                return _response({"list": [_receipt(symbol="0GUSDT")]})
            return _response({"list": [_trade(
                symbol="0G_USDT", qty="9", quoteQty="7.2", commissionAsset="0G", commission="0.002",
            )]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            receipt = await submit_order(client, CREDENTIALS, **_SUBMIT)
            self.assertFalse(receipt.fees_complete)
            result = await find_order(client, CREDENTIALS, **_FIND)
        self.assertEqual(len(submitted), 1)
        self.assertEqual((submitted[0]["symbol"], submitted[0]["timeInForce"]), ("0G_USDT", "3"))
        self.assertTrue(result.fees_complete and result.details_confirmed)
        self.assertEqual((result.commission_base, result.commission_quote), (Decimal("0.015"), 0))

    async def test_sell_is_ioc_for_next_market_and_uses_quote_fees(self):
        details = _receipt(symbol="ATH_USDT", symbolType=3, side=1, timeInForce=2)

        def handle(request):
            if request.url.path.endswith("/time"):
                return _time_response()
            if request.method == "POST":
                form = dict(parse_qsl(request.content.decode()))
                self.assertEqual((form["symbol"], form["side"], form["timeInForce"]), ("ATH_USDT", "1", "2"))
                return _response(details)
            if request.url.path.endswith("/detail"):
                return _response(dict(details, taxFee="0.01", taxFeeAsset="USDT", cfxFee="0.001"))
            self.assertEqual(request.url.params["symbol"], "ATH_USDT")
            return _response({"list": [_trade(qty="9", quoteQty="7.2", commissionAsset="USDT", commission="0.01")]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            await submit_order(client, CREDENTIALS, **dict(_SUBMIT, side="SELL", pair="ATH/USDT", kind=3,
                                                           fill_or_kill=False))
            report = await find_order(client, CREDENTIALS, **dict(
                _FIND, expected_side="SELL", pair="ATH/USDT", kind=3, fill_or_kill=False, order_id="55",
            ))
        self.assertEqual((report.commission_base, report.commission_quote), (0, Decimal("0.021")))

    async def test_conflicting_acknowledgement_and_detail_do_not_settle_or_trigger_retries(self):
        for conflict in (
            dict(symbol="BTC_USDT"), dict(symbolType=3), dict(side=1), dict(price="0.9"),
            dict(origQty="10"), dict(timeInForce=2), dict(type=2), dict(executedQuoteQty="7.21"),
        ):
            with self.subTest(conflict=conflict):
                posted = []

                def handle(request):
                    if request.url.path.endswith("/time"):
                        return _time_response()
                    if request.method == "POST":
                        posted.append(request)
                    else:
                        self.assertTrue(request.url.path.endswith("/detail"))
                    return _response(_receipt(**conflict))

                async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                    with self.assertRaises(VenueError) as ambiguous:
                        await submit_order(client, CREDENTIALS, **_SUBMIT)
                    self.assertNotIsInstance(ambiguous.exception, (OrderNotSent, OrderRejected))
                    with self.assertRaises(VenueError):
                        await find_order(client, CREDENTIALS, order_id="55", **_FIND)
                self.assertEqual(len(posted), 1)

    async def test_foreign_trade_or_fee_cannot_be_attributed_to_selected_market(self):
        for correction in (dict(commissionAsset="BTC"), dict(symbol="BTCUSDT"), dict(symbolType=3)):
            def handle(request):
                if request.url.path.endswith("/time"):
                    return _time_response()
                if request.url.path.endswith("/detail"):
                    return _response(_receipt(taxFee="0"))
                fill = dict(_trade(qty="9", quoteQty="7.2", commissionAsset="0G"), **correction)
                return _response({"list": [fill]})

            async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                report = await find_order(client, CREDENTIALS, order_id="55", **_FIND)
            self.assertFalse(report.fees_complete)

    async def test_probe_checks_locked_units_of_the_requested_asset_only(self):
        for asset, absent in (("0G", False), ("BTC", True)):
            def handle(request):
                if request.url.path.endswith("/time"):
                    return httpx.Response(200, json={"code": 0, "timestamp": TIMESTAMP + 601000})
                if request.url.path.endswith("/spot"):
                    return _response({"canTrade": 1, "accountAssets": [{"asset": asset, "free": "0", "locked": "1"}]})
                self.assertEqual(request.url.params["symbol"], "0G_USDT")
                return _response({"list": []})

            async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                result = await probe_unknown_submission(client, CREDENTIALS, client_id=CLIENT_ID,
                                                        created_ms=TIMESTAMP, pair="0G/USDT")
            self.assertEqual(result, absent)
