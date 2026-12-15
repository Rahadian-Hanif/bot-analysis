import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

from bot.adaptive_model import train
from bot.market import Candle
from bot.market_scanner import _observe_once, _prepare
from bot.scanner_feed import MARKETS
from bot.scanner_store import ScannerStore
from bot.scanner_strategy import BTC, Scanner
from tests.test_adaptive_model import _SIGNAL, _START, _history
from tests.test_quote_paper import _quote


ETH = "ETH/USDT"
SOL = "SOL/USDT"
_STEP = 300_000


def _candles(now, buy):
    close = now // _STEP * _STEP
    prices = [90] * 35 + _SIGNAL if buy else [110] * 100
    return [
        Candle(close + (i - 100) * _STEP, close + (i - 99) * _STEP - 1, Decimal(p))
        for i, p in enumerate(prices)
    ]


class ScannerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = ScannerStore(Path(temp.name))
        self.models = {name: train(_history(113 if name == ETH else 112), _START) for name in MARKETS}
        with (
            patch("bot.market_scanner._now_ms", return_value=_START),
            patch("bot.market_scanner.train_markets", AsyncMock(return_value=self.models)),
        ):
            self.scanner = await _prepare(None, self.store)

    async def observe(self, minutes, buys=(), *, overrides=None, missing=(), missing_candles=()):
        now = _START + int(minutes * 60_000)
        books = {name: _quote("109.99", "110", now) for name in MARKETS if name not in missing}
        books.update(overrides or {})
        candles = {name: _candles(now, name in buys) for name in MARKETS if name not in missing_candles}
        feed = AsyncMock()
        feed.snapshot.return_value = books, candles
        with patch("bot.market_scanner._now_ms", return_value=now):
            await _observe_once(None, feed, self.scanner, self.store)
        return self.store.report(now)

    async def test_best_in_shared_wallet_and_separate_same_quote_btc_control(self):
        report = await self.observe(5, [BTC, SOL, ETH])
        self.assertEqual(report["status"], "running")
        self.assertEqual(report["markets"][0]["market"], ETH)
        self.assertEqual(report["arms"]["scanner"]["open_market"], ETH)
        self.assertEqual(report["arms"]["scanner"]["buy_signals"], 3)
        self.assertEqual(report["arms"]["scanner"]["skipped_buys"], 2)
        self.assertEqual(report["arms"]["btc"]["open_market"], BTC)
        fills = [e for e in report["decisions"] if e["action"] == "BUY"]
        self.assertEqual(len(fills), 2)
        for event in fills:
            self.assertLessEqual(Decimal(event["price"]) * Decimal(event["quantity"]), 8)
            self.assertEqual(event["fee_asset"], event["market"].split("/")[0])
        self.assertEqual(Decimal(report["delta_net_usdt"]), 0)
        self.assertEqual(report["order_limit_usdt"], "8")
        self.assertEqual(report["max_daily_loss_usdt"], "1")
        self.assertEqual(report["max_daily_buys"], 2)
        await self.observe(5, [BTC, ETH])
        self.scanner = await _prepare(None, self.store)
        sampled = await self.observe(5.25, [BTC, SOL, ETH])
        self.assertEqual(sampled["quote_samples"], 2)
        self.assertEqual(sampled["arms"]["scanner"]["buy_signals"], 3)
        self.assertEqual(sum(r["buy_signals"] for r in sampled["markets"]), 3)
        self.assertEqual(len(sampled["decisions"]), len(report["decisions"]))
        report = await self.observe(20, overrides={ETH: _quote("112", "112.01", _START + 20 * 60_000)})
        self.assertGreater(Decimal(report["arms"]["scanner"]["net_usdt"]), 0)
        self.assertLess(Decimal(report["arms"]["btc"]["net_usdt"]), 0)
        self.assertGreater(Decimal(report["delta_net_usdt"]), 0)
        self.assertEqual(report["arms"]["scanner"]["sells"], 1)

    async def test_bad_depth_and_expired_books_never_win_and_missing_asset_cannot_switch(self):
        now = _START + _STEP
        report = await self.observe(5, [BTC, SOL, ETH], overrides={
            ETH: replace(_quote("109.99", "110", now), ask_quantity=Decimal(0)),
            BTC: _quote("109.99", "110", now - 10_000),
        })
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["arms"]["scanner"]["open_market"], SOL)
        self.assertEqual(report["arms"]["btc"]["buys"], 0)
        report = await self.observe(20, [ETH], missing=[SOL])
        self.assertEqual(report["arms"]["scanner"]["open_market"], SOL)
        self.assertIsNone(report["delta_net_usdt"])
        report = await self.observe(21, missing_candles=[SOL])
        self.assertEqual(report["arms"]["scanner"]["sells"], 1)
        self.assertIsNone(report["arms"]["scanner"]["open_market"])
        self.assertEqual(report["complete_samples"], 0)

    async def test_daily_buy_limit_and_residuals_across_symbols_and_restarts(self):
        await self.observe(5, [BTC])
        first = await self.observe(20)
        first_net = Decimal(first["arms"]["scanner"]["net_usdt"])
        self.scanner = await _prepare(None, self.store)
        # A hundredfold price difference exposes accidental reuse of BTC dust as ETH.
        await self.observe(25, [ETH], overrides={
            ETH: replace(_quote("1.0999", "1.10", _START + 25 * 60_000), price_tick=Decimal("0.0001"),
                         bid_quantity=Decimal(50), ask_quantity=Decimal(50)),
        })
        second = await self.observe(40, overrides={
            ETH: replace(_quote("1.0999", "1.10", _START + 40 * 60_000), price_tick=Decimal("0.0001"),
                         bid_quantity=Decimal(50), ask_quantity=Decimal(50)),
        })
        net = Decimal(second["arms"]["scanner"]["net_usdt"])
        self.assertLess(net, first_net)
        self.assertGreater(net, first_net - Decimal("0.09"))
        third = await self.observe(45, [SOL], overrides={
            ETH: replace(_quote("1.0999", "1.10", _START + 45 * 60_000), price_tick=Decimal("0.0001")),
        })
        self.assertEqual(third["arms"]["scanner"]["daily_buys"], 2)
        self.assertEqual(third["arms"]["scanner"]["buys"], 2)
        self.assertEqual(third["arms"]["btc"]["buys"], 1)
        self.assertEqual(Decimal(third["arms"]["scanner"]["net_usdt"]), net)
        self.assertEqual(sum(Decimal(r["realized_usdt"]) for r in third["markets"]),
                         Decimal(third["arms"]["scanner"]["realized_usdt"]))

    async def test_shared_daily_loss_stops_all_symbols_but_not_btc_control(self):
        await self.observe(5, [ETH])
        await self.observe(6, overrides={ETH: _quote("89", "89.01", _START + 360_000)})
        report = await self.observe(10, [BTC, SOL])
        self.assertEqual(report["arms"]["scanner"]["daily_loss_halts"], 1)
        self.assertEqual(report["arms"]["scanner"]["buys"], 1)
        self.assertEqual(report["arms"]["btc"]["buys"], 1)
        self.assertIsNone(report["arms"]["scanner"]["open_market"])
        self.assertEqual(self.store.report(self.scanner.config.ends_ms)["status"], "incomplete")

    async def test_training_cutoff_must_match_for_every_coin(self):
        self.assertIsInstance(self.scanner, Scanner)
        self.models[ETH]["cutoff_ms"] -= 3600000
        with self.assertRaises(ValueError):
            self.store.freeze(self.scanner.config, self.models)

    async def test_old_book_never_looks_like_a_current_buy(self):
        await self.observe(5, [SOL])
        stale = self.store.report(_START + 6 * 60_000)
        self.assertEqual(stale["status"], "stale")
        self.assertIsNone(stale["delta_net_usdt"])
        self.assertFalse(any(r["admitted"] for r in stale["markets"]))
