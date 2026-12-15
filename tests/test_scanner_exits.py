import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

from bot.adaptive_model import train
from bot.market_scanner import _observe_once, _prepare
from bot.scanner_exits import _new_trade, _record_sell
from bot.scanner_feed import MARKETS
from bot.scanner_store import ScannerStore
from tests.test_adaptive_model import _START, _history
from tests.test_market_scanner import ETH
from tests.test_quote_paper import _quote
from tests.test_scanner_surge import _bars


class ScannerExitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = ScannerStore(Path(directory.name))
        models = dict.fromkeys(MARKETS, train(_history(113), _START))
        with (
            patch("bot.market_scanner._now_ms", return_value=_START),
            patch("bot.market_scanner.train_markets", AsyncMock(return_value=models)),
        ):
            self.scanner = await _prepare(None, self.store)
        await self.observe(1)

    async def observe(self, minutes, bid="109.99", *, spike=False, depth="1", stale=False):
        now = _START + int(minutes * 60_000)
        books = {name: _quote("109.99", "110", now) for name in MARKETS}
        books[ETH] = replace(
            _quote(bid, str(Decimal(bid) + Decimal("0.01")), now - (10_000 if stale else 0)),
            bid_quantity=Decimal(depth),
        )
        candles = {name: _bars(now, "spike" if spike and name == ETH else "flat") for name in MARKETS}
        feed = AsyncMock()
        feed.snapshot.return_value = books, candles
        with patch("bot.market_scanner._now_ms", return_value=now):
            await _observe_once(None, feed, self.scanner, self.store)
        self.surge = self.store.report(now)["surge"]
        return self.surge["exits"]

    async def test_rejected_buy_does_not_start_a_pair(self):
        await self.observe(5, spike=True, depth="0")
        trial = await self.observe(6, "112")
        self.assertEqual((trial["buy_signals"], trial["buys"], trial["completed"]), (1, 0, 0))
        self.assertEqual(trial["trades"], [])
        self.assertIsNone(trial["delta_net_usdt"])

    async def test_first_executable_net_target_survives_restart_and_waits_for_actual_sell(self):
        trial = await self.observe(5, spike=True)
        self.assertEqual(Decimal(trial["target_usdt"]), Decimal("0.002"))
        buy, = [e for e in self.surge["decisions"] if e["action"] == "BUY"]
        pair, = trial["trades"]
        self.assertEqual((pair["market"], pair["opened_ms"]), (ETH, buy["observed_ms"]))
        self.assertEqual(Decimal(pair["buy_price"]), Decimal(buy["price"]))
        self.assertEqual(Decimal(pair["quantity"]), Decimal(buy["quantity"]))
        # Positive after both fees, but below the threshold. Later high bids lack depth or freshness.
        for result in (
            await self.observe(5.25, "110.90"),
            await self.observe(5.5, "112", depth="0.001"),
            await self.observe(5.75, "112", stale=True),
        ):
            self.assertIsNone(result["trades"][0]["fast_ms"])
        pending = await self.observe(6, "110.94")
        self.assertEqual(pending["completed"], 0)
        self.assertIsNone(pending["delta_net_usdt"])
        self.assertIsNone(pending["trades"][0]["current_ms"])
        self.assertEqual(self.surge["arms"]["surge"]["open_market"], ETH)
        self.scanner = await _prepare(None, self.store)
        await self.observe(7, "111.50")
        closed = await self.observe(8)
        self.assertEqual((closed["completed"], closed["early_exits"], closed["better"]), (1, 1, 1))
        trade, = closed["trades"]
        self.assertEqual(trade["fast_ms"], _START + 360_000)
        self.assertEqual(Decimal(trade["fast_price"]), Decimal("110.94"))
        sell, = [e for e in self.surge["decisions"] if e["action"] == "SELL"]
        factor = 1 - self.scanner.config.fee_rate
        net = Decimal(sell["quantity"]) * (Decimal("110.94") * factor - Decimal(110) / factor)
        self.assertAlmostEqual(Decimal(closed["fast"]["net_usdt"]), net, places=12)
        self.assertEqual(Decimal(closed["current"]["net_usdt"]), Decimal(sell["realized_usdt"]))
        self.assertAlmostEqual(Decimal(closed["delta_net_usdt"]), net - Decimal(sell["realized_usdt"]), places=12)

    async def test_missed_upside_then_identical_fallback_and_daily_cap(self):
        await self.observe(5, spike=True)
        await self.observe(6, "111")
        first = await self.observe(20, "112")
        self.assertLess(Decimal(first["delta_net_usdt"]), 0)
        await self.observe(25, spike=True)
        waiting = await self.observe(40, depth="0")
        self.assertEqual(waiting["completed"], 1)
        self.assertIsNone(waiting["trades"][0]["fast_ms"])
        await self.observe(40.25)
        result = await self.observe(45, spike=True)
        self.assertEqual((result["buys"], result["completed"], result["early_exits"]), (2, 2, 1))
        self.assertEqual((result["better"], result["worse"], result["tied"]), (0, 1, 1))
        self.assertAlmostEqual(Decimal(result["delta_net_usdt"]), Decimal(first["delta_net_usdt"]), places=12)
        tied = result["trades"][0]
        self.assertEqual(tied["fast_ms"], tied["current_ms"])
        self.assertEqual(Decimal(tied["fast_net_usdt"]), Decimal(tied["current_net_usdt"]))
        self.assertAlmostEqual(Decimal(result["current"]["net_usdt"]),
                               Decimal(self.surge["arms"]["surge"]["realized_usdt"]), places=12)

    async def test_stop_loss_is_never_deferred_to_wait_for_a_profit(self):
        await self.observe(5, spike=True)
        report = await self.observe(5.25, "104")
        trade, = report["trades"]
        self.assertEqual(trade["current_ms"], _START + 315_000)
        self.assertEqual(trade["fast_ms"], trade["current_ms"])
        self.assertLess(Decimal(trade["current_net_usdt"]), 0)
        self.assertEqual((report["tied"], report["early_exits"]), (1, 0))


class ExitFillTests(unittest.TestCase):
    def test_multi_fill_sell_uses_weighted_price_and_matches_only_equal_lots(self):
        buy = dict(market=ETH, observed_ms=_START, price="10", quantity="1.01")
        first = dict(observed_ms=_START+1000, price="11", quantity="0.8", realized_usdt="0.63", reason="a")
        last = dict(observed_ms=_START+2000, price="12", quantity="0.2", realized_usdt="0.33", reason="b")
        for size, expected in (("1", Decimal("0.04")), ("0.9", None)):
            trade = _new_trade(buy)
            trade.update(fast_ms=_START+500, fast_quantity=size, fast_net_usdt="1")
            _record_sell(trade, first, False)
            self.assertIsNone(trade["current_ms"])
            self.assertIsNone(trade["delta_net_usdt"])
            _record_sell(trade, last, True)
            self.assertEqual(Decimal(trade["current_price"]), Decimal("11.2"))
            self.assertEqual(Decimal(trade["current_net_usdt"]), Decimal("0.96"))
            self.assertEqual(trade["current_ms"], last["observed_ms"])
            self.assertEqual(trade["delta_net_usdt"], str(expected) if expected is not None else None)
