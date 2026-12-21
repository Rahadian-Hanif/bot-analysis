"""The combined pilot extends discovery without changing either paper shortlist."""

import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from bot.full_feed import Feed, Public
from bot.full_scanner import _observe
from bot.full_universe import Ticker, shortlist
from bot.horizon_scan import HorizonScan
from bot.market import Candle
from bot.scanner_strategy import Scanner
from bot.training_strategy import BAR_MS
from tests.test_full_universe import _CONFIG, _NOW, _pairs, _row


def _bars(prices, end=_NOW):
    return [Candle(end + i * BAR_MS, end + (i + 1) * BAR_MS - 1, D(price))
            for i, price in enumerate(prices, -len(prices))]


def _quarter(end=_NOW):
    prices = [100] * 99 + [110]
    for i in range(80, 93):
        if i % 3:
            prices[i] = 90
    return _bars(prices, end)


class FullCrossoverTests(unittest.IsolatedAsyncioTestCase):
    def feed(self, *rows):
        feed = Feed(Public(AsyncMock()), _CONFIG)
        feed.combined = feed.dynamic = True
        feed.end = feed.ticker_ms = _NOW
        feed.pairs = _pairs(*rows)
        feed.stream.configure(feed.pairs)
        feed.tickers = {n: Ticker(n, D(110), D(3), D(1000000), D("109.99"), D(110), D(5), D(6))
                        for n in feed.pairs}
        feed.candles = {n: _quarter() for n in feed.pairs}
        feed.selected = shortlist(feed.tickers, feed.pairs, _CONFIG, {})
        feed.dynamic_selected = shortlist(feed.tickers, feed.pairs, _CONFIG, {}, dynamic=True)
        return feed

    async def test_beyond_top_twenty_with_no_second_cap_and_no_model_or_paper_shortcut(self):
        feed = self.feed(*(_row(f"A{i:02}") for i in range(48)), _row("ZALT", 3))
        feed.focus = ["A00/USDT", "A45/USDT"]
        feed._books = AsyncMock(side_effect=lambda pairs: {p.market: p.rules for p in pairs})
        feed.candles["A46/USDT"] = _bars([90] * 79 + [100] * 20 + [110])
        feed.candles["A47/USDT"] = _bars([90] * 71 + [100] * 28 + [110])
        with patch("bot.full_feed._now_ms", return_value=_NOW + 2000):
            books, candles, coverage = await feed.snapshot(set())
        self.assertEqual(coverage["shortlisted"], 20)
        self.assertEqual(len(feed.dynamic_selected), 20)
        self.assertEqual(feed.crossover_stats, dict(total=49, scanned=49, detected=49,
                                                    qualified=49, added=28, active_ms=_NOW))
        self.assertFalse(set(feed.crossovers) & set(feed.dynamic_selected + feed.focus))
        self.assertTrue({"ZALT/USDT", "A46/USDT", "A47/USDT"} <= set(feed.crossovers))
        self.assertTrue(set(feed.crossovers) <= books.keys() & candles.keys())
        feed.api.client.get.assert_not_awaited()

    async def test_extra_pair_reaches_model_bank_and_only_live_combined_ranking(self):
        feed = self.feed(_row("TKO"))
        feed.selected = feed.dynamic_selected = []
        feed._books = AsyncMock(return_value={})
        bank = SimpleNamespace(scanner=Scanner(_CONFIG, {}), sync=Mock(), pending={}, cutoff=_NOW - BAR_MS)
        store = SimpleNamespace(required=set, observe=Mock(return_value=None))
        with TemporaryDirectory() as tmp, patch("bot.horizon_scan.combined_enabled", return_value=True):
            scan = HorizonScan(Path(tmp), bank)
            scan.required = set
            scan.sync = AsyncMock(return_value={})
            scan.experimental.sync = AsyncMock(return_value={})
            scan.combined.observe = AsyncMock()
            scan.paper.observe = Mock(return_value=None)
            scan.trial.observe = Mock(return_value=None)
            with patch("bot.full_feed._now_ms", return_value=_NOW + 2000), \
                    patch("bot.full_scanner._now_ms", return_value=_NOW + 2000):
                await _observe(feed, bank, store, scan)
        self.assertIn("TKO/USDT", bank.sync.call_args.args[1])
        self.assertIn("TKO/USDT", scan.sync.call_args.args[1])
        args = scan.combined.observe.await_args.args
        self.assertEqual(args[2], ["TKO/USDT"])
        self.assertEqual(args[-1]["crossover"]["added"], 1)
        self.assertEqual(store.observe.call_args.args[3], [])
        self.assertEqual(scan.paper.observe.call_args.args[4], [])
        self.assertEqual(scan.trial.observe.call_args.args[4], [])
        self.assertNotIn("crossover", scan.paper.observe.call_args.args[-1])

    def test_market_filters_keep_veto_even_for_new_buy_crossovers(self):
        feed = self.feed(*(_row(n) for n in ("OK", "SPREAD", "DAY", "JUMP", "DEPTH", "NOQUOTE")),
                         _row("BIG", minimum="10"), dict(_row("OFF"), spotTradingEnable=0))
        feed.dynamic_selected = []
        for base, values in (("SPREAD", dict(bid=D(102))), ("DAY", dict(change_pct=D(40))),
                             ("DEPTH", dict(bid_qty=D(".001")))):
            n = base + "/USDT"
            feed.tickers[n] = replace(feed.tickers[n], **values)
        feed.tickers.pop("NOQUOTE/USDT")
        feed.prior = {"JUMP/USDT": replace(feed.tickers["JUMP/USDT"], last=D(100))}
        feed._scan_crossovers(_NOW, _NOW + 2000)
        self.assertEqual(feed.crossovers, ["OK/USDT"])
        self.assertEqual(feed.crossover_stats["detected"], 7)
        self.assertEqual(feed.crossover_stats["qualified"], 1)

    def test_late_close_gap_rollover_and_disabled_pilot(self):
        feed = self.feed(_row("TKO"))
        feed.dynamic_selected = []
        name = "TKO/USDT"
        last = feed.candles[name].pop()
        self.assertEqual(feed._scan_crossovers(_NOW, _NOW + 1000), [name])
        self.assertEqual(feed.crossover_stats["scanned"], 0)
        feed.stream.closed = lambda _: [last]
        self.assertEqual(feed._scan_crossovers(_NOW, _NOW + 16000), [])
        self.assertEqual(feed.crossovers, [name])
        feed._scan_crossovers(_NOW + BAR_MS, _NOW + BAR_MS + 5000)
        self.assertEqual(feed.crossovers, [])
        feed.combined = False
        feed._scan_crossovers(_NOW, _NOW + 18000)
        self.assertEqual(feed.crossover_stats, {})
        self.assertEqual(feed.crossovers, [])

    def test_backfill_is_paced_and_behind_priority_markets(self):
        feed = self.feed(_row("AA"), _row("B"), _row("C"))
        work = [feed.pairs["AA/USDT"]]
        missing = list(feed.pairs)
        for offset in (1000, 60000, 240000):
            feed._warm_missing(missing, work, _NOW + offset, _NOW)
        self.assertEqual(len(work), 1)
        feed.api.resume_ms = _NOW + 120000
        feed._warm_missing(missing, work, _NOW + 100000, _NOW)
        self.assertEqual(len(work), 1)
        feed._warm_missing(missing, work, _NOW + 125000, _NOW)
        self.assertEqual([p.market for p in work], ["AA/USDT", "B/USDT"])
