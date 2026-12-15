import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

from bot.adaptive_model import train
from bot.market_scanner import _observe_once, _prepare
from bot.scanner_activity import ActivityCandle
from bot.scanner_feed import MARKETS
from bot.scanner_store import ScannerStore
from bot.scanner_strategy import Scanner
from tests.test_adaptive_model import _START, _history
from tests.test_market_scanner import ETH, _candles
from tests.test_quote_paper import _quote


def _bars(now, mode):
    bars = _candles(now, mode != "flat")
    if mode == "spike":
        # The averages already crossed on the previous bar. The latest
        # breakout is therefore HOLD for the original scanner.
        bars[-2] = replace(bars[-2], close=Decimal(101))
    result = [
        ActivityCandle(b.open_time, b.close_time, b.close, high=b.close + 1, low=b.close - 1,
                       quote_volume=Decimal(100))
        for b in bars
    ]
    if mode == "spike":
        result[-1] = replace(result[-1], low=Decimal(100), quote_volume=Decimal(300))
    return result


class SurgeComparisonTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = ScannerStore(Path(directory.name))
        model = train(_history(113), _START)
        with (
            patch("bot.market_scanner._now_ms", return_value=_START),
            patch("bot.market_scanner.train_markets", AsyncMock(return_value=dict.fromkeys(MARKETS, model))),
        ):
            self.scanner = await _prepare(None, self.store)

    async def observe(self, minutes, mode="flat", *, missing=False, shallow=False):
        now = _START + int(minutes * 60_000)
        books = {name: _quote("109.99", "110", now) for name in MARKETS}
        if missing:
            del books[ETH]
        elif shallow:
            books[ETH] = replace(books[ETH], ask_quantity=Decimal(0))
        candles = {name: _bars(now, mode if name == ETH else "flat") for name in MARKETS}
        feed = AsyncMock()
        feed.snapshot.return_value = books, candles
        with patch("bot.market_scanner._now_ms", return_value=now):
            await _observe_once(None, feed, self.scanner, self.store)
        return self.store.report(now)

    async def test_new_window_never_backfills_original_position(self):
        report = await self.observe(5, "cross")
        self.assertEqual(report["arms"]["scanner"]["buys"], 1)
        pair = report["surge"]
        self.assertEqual(pair["started_ms"], _START + 300_000)
        for arm in pair["arms"].values():
            self.assertEqual(arm["buys"], 0)
        pair = (await self.observe(10, "cross"))["surge"]
        self.assertEqual(pair["arms"]["baseline"]["buys"], 1)
        self.assertEqual(pair["arms"]["surge"]["buys"], 1)
        self.assertEqual(Decimal(pair["delta_net_usdt"]), 0)

    async def test_extra_buy_is_isolated_persistent_and_net_of_both_fees(self):
        await self.observe(1)
        report = await self.observe(5, "spike")
        self.assertEqual(report["arms"]["scanner"]["buy_signals"], 0)
        pair = report["surge"]
        self.assertEqual(pair["arms"]["baseline"]["buys"], 0)
        self.assertEqual(pair["arms"]["surge"]["open_market"], ETH)
        self.scanner = await _prepare(None, self.store)
        pair = (await self.observe(5.25, "spike"))["surge"]
        self.assertEqual(pair["started_ms"], _START + 60_000)
        coin = next(row for row in pair["markets"] if row["market"] == ETH)
        self.assertEqual((coin["spike_count"], coin["extra_signals"]), (1, 1))
        self.assertEqual(pair["arms"]["surge"]["buy_signals"], 1)
        self.assertEqual(pair["complete_samples"], 3)
        self.assertIsNone((await self.observe(20, missing=True))["surge"]["delta_net_usdt"])
        closed = (await self.observe(20.25))["surge"]
        self.assertEqual(closed["arms"]["surge"]["sells"], 1)
        buy, = [e for e in closed["decisions"] if e["action"] == "BUY"]
        qty = Decimal(buy["quantity"])
        self.assertLessEqual(qty * 110, 8)
        expected = qty * (Decimal("109.99") * (1 - self.scanner.config.fee_rate) ** 2 - 110)
        self.assertAlmostEqual(Decimal(closed["delta_net_usdt"]), expected, places=10)

    async def test_spike_requires_depth_and_fresh_signal(self):
        await self.observe(1)
        pair = (await self.observe(5, "spike", shallow=True))["surge"]
        self.assertEqual(pair["arms"]["surge"]["buys"], 0)
        coin = next(row for row in pair["markets"] if row["market"] == ETH)
        self.assertTrue(coin["spike"])
        self.assertFalse(coin["admitted"])
        late = (await self.observe(12, "spike"))["surge"]
        self.assertEqual(late["arms"]["surge"]["buys"], 0)
        stale = self.store.report(_START + 13 * 60_000)["surge"]
        self.assertEqual(stale["status"], "stale")
        self.assertIsNone(stale["delta_net_usdt"])

    async def test_volume_alone_and_unprofitable_breakouts_do_not_bypass_filters(self):
        now = _START + 300_000
        bars = _bars(now, "spike")
        books = {ETH: _quote("109.99", "110", now)}

        def candidate():
            _, _, rows = self.scanner.scan_pair(books, {ETH: bars}, now)
            return next(r for r in rows if r["market"] == ETH)

        peak = bars[-1]
        bars[-1] = replace(peak, low=peak.close - 1)
        self.assertFalse(candidate()["early"])
        bars[-1] = peak
        bars[-2] = replace(bars[-2], high=peak.close)
        self.assertFalse(candidate()["early"])
        bars[-2] = replace(bars[-2], high=Decimal(102))
        books[ETH] = _quote("108", "110", now)
        wide = candidate()
        self.assertTrue(wide["early"])
        self.assertFalse(wide["admitted"])
        self.assertIn("biaya", wide["reason"])
        books[ETH] = _quote("109.99", "110", now)
        self.scanner = Scanner(self.scanner.config, dict.fromkeys(MARKETS, train(_history(111), _START)))
        loss = candidate()
        self.assertTrue(loss["early"])
        self.assertLess(loss["estimated_net_usdt"], 0)
        self.assertFalse(loss["admitted"])
