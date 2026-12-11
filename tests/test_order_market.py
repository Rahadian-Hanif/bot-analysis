import unittest
from decimal import Decimal

import httpx

from bot.order_market import MarketRules, MarketRulesError, QuantityRule, fetch_market_rules


class MarketRulesTests(unittest.IsolatedAsyncioTestCase):
    async def test_market_quantity_limits_and_independent_notional_flags(self):
        def respond(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(str(request.url), "https://www.tokocrypto.site/api/v3/exchangeInfo?symbol=BTCUSDT")
            self.assertNotIn("X-MBX-APIKEY", request.headers)
            return httpx.Response(200, json={"symbols": [{
                "symbol": "BTCUSDT",
                "baseAsset": "BTC",
                "quoteAsset": "USDT",
                "status": "TRADING",
                "isSpotTradingAllowed": True,
                "orderTypes": ["LIMIT", "MARKET"],
                "filters": [
                    {"filterType": "LOT_SIZE", "minQty": "0.00001", "maxQty": "9000", "stepSize": "0.00001"},
                    {"filterType": "MARKET_LOT_SIZE", "minQty": "0", "maxQty": "170.58", "stepSize": "0"},
                    {"filterType": "NOTIONAL", "minNotional": "5", "maxNotional": "9000000",
                     "applyMinToMarket": True, "applyMaxToMarket": False},
                ],
            }]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            self.assertEqual(await fetch_market_rules(client, "BTC/USDT"), MarketRules((
                QuantityRule(Decimal("0.00001"), Decimal("9000"), Decimal("0.00001")),
                QuantityRule(Decimal("0"), Decimal("170.58"), Decimal("0")),
            ), Decimal("5"), None))

    async def test_invalid_quantity_or_halted_market_fails_closed(self):
        market = {
            "symbol": "BTCUSDT", "baseAsset": "BTC", "quoteAsset": "USDT",
            "isSpotTradingAllowed": True, "status": "TRADING", "orderTypes": ["MARKET"],
            "filters": [{"filterType": "LOT_SIZE", "minQty": "0.00001", "maxQty": "0", "stepSize": "NaN"}],
        }

        def respond(request):
            return httpx.Response(200, json={"symbols": [market]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with self.assertRaisesRegex(MarketRulesError, "tidak dapat diproses"):
                await fetch_market_rules(client, "BTC/USDT")
            market["status"] = "HALT"
            with self.assertRaisesRegex(MarketRulesError, "tidak mendukung order market"):
                await fetch_market_rules(client, "BTC/USDT")
