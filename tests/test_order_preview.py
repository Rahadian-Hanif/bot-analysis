import os
import time
import unittest
from dataclasses import replace
from decimal import Decimal
from unittest.mock import patch

import httpx

from bot.config import Settings
from bot.order_market import MarketRules, QuantityRule
from bot.order_preview import preview_spot_order


class SpotOrderPreviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        with patch.dict(os.environ, {}, clear=True):
            self.settings = replace(Settings.from_env(), fee_rate=Decimal("0.01"))
        self.decision = {
            "action": "BUY", "signal": "BUY", "reason": "bullish_crossover",
            "candle_close": time.time_ns() // 1_000_000, "fill_price": "10", "fill_quantity": "9.33",
        }
        self.state = {"symbol": "BTC/USDT", "interval": "15m", "latest_decision": self.decision}
        self.account = {
            "status": "connected",
            "balances": [
                {"asset": "USDT", "free": "37.5", "locked": "999"},
                {"asset": "BTC", "free": "40", "locked": "9"},
            ],
        }
        self.rules = MarketRules(
            quantity_rules=(QuantityRule(minimum=Decimal("0.05"), maximum=None, step=Decimal("0.01")),),
            min_notional=Decimal("5"), max_notional=None,
        )

    async def simulate(self, *, repeat=False):
        def unexpected_request(request):
            self.fail(f"Preview unit tests must not contact {request.url.host}")

        with (
            patch("bot.order_preview.spot_account", return_value=self.account),
            patch("bot.order_preview.fetch_market_rules", return_value=self.rules),
        ):
            async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected_request)) as client:
                result = await preview_spot_order(client, self.state, self.settings)
            if repeat:
                async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected_request)) as client:
                    self.assertEqual(await preview_spot_order(client, self.state, self.settings), result)
        return result

    async def test_buy_caps_order_to_free_quote_including_fee_and_rounds_down(self):
        result = await self.simulate(repeat=True)
        self.assertEqual(result["status"], "eligible")
        self.assertEqual(result["estimate"]["quantity"], "3.71")
        self.assertEqual(Decimal(result["estimate"]["total"]), Decimal("37.471"))
        self.assertEqual(result["estimate"]["available_asset"], "USDT")

    async def test_sell_caps_order_to_the_strategy_quantity_even_with_larger_live_balance(self):
        self.decision.update(action="SELL", fill_quantity="1.639")
        result = await self.simulate()
        self.assertEqual(result["status"], "eligible")
        self.assertEqual(result["estimate"]["quantity"], "1.63")
        self.assertEqual(Decimal(result["estimate"]["total"]), Decimal("16.137"))
        self.assertEqual(result["estimate"]["available_asset"], "BTC")

    async def test_quantity_rounds_from_exchange_minimum_and_checks_notional(self):
        self.rules = replace(
            self.rules,
            quantity_rules=(QuantityRule(minimum=Decimal("0.03"), maximum=None, step=Decimal("0.05")),),
            min_notional=Decimal("38"),
        )
        result = await self.simulate()
        self.assertEqual(result["status"], "blocked")
        self.assertIn("38 USDT", result["message"])
        self.rules = replace(self.rules, min_notional=Decimal("5"))
        self.assertEqual((await self.simulate())["estimate"]["quantity"], "3.68")

    async def test_hold_and_stale_decisions_skip_exchange_requests(self):
        async with httpx.AsyncClient() as client:
            with patch("bot.order_preview.spot_account", side_effect=AssertionError("unexpected account request")):
                self.decision.update(action="HOLD", reason="daily_loss_limit")
                hold = await preview_spot_order(client, self.state, self.settings)
                self.assertEqual(hold["status"], "no_candidate")
                self.assertIn("rugi harian", hold["message"])
                self.decision.update(action="BUY", candle_close=0)
                stale = await preview_spot_order(client, self.state, self.settings)
                self.assertEqual(stale["status"], "no_candidate")
                self.assertIsNone(stale["action"])
