"""Exercise a candidate from frozen model through paper storage and the independent live recheck."""

import os
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from bot.full_models import _fit, fit_horizons, freeze
from bot.full_scanner_store import FullScannerStore
from bot.full_universe import Ticker, shortlist
from bot.horizon_paper import HorizonPaper
from bot.horizon_rules import safe_size, sized_limit
from bot.horizon_scan import ranked
from bot.multi_signals import confirm, opportunity_report, pick
from bot.scanner_strategy import Scanner
from tests.test_adaptive_model import _START, _history
from tests.test_full_universe import _pairs, _row
from tests.test_horizon_model import _bars
from tests.test_multi_signals import _BARS, _NAME, _NOW, _SETTINGS


class HorizonBridgeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        enable = patch.dict(os.environ, LIVE_MULTI_OPPORTUNITIES="on", LIVE_MULTI_HOLD="adaptive")
        enable.start()
        self.addCleanup(enable.stop)
        self.pair = _pairs(_row("0G"))[_NAME]
        self.book = replace(self.pair.rules, ask=D(110), bid=D("109.99"), bid_quantity=D(5),
                            ask_quantity=D(".06"), quote_expires_ms=_NOW + 9_000,
                            account_can_trade=True, free_quote=D(8))
        self.scanner = FullScannerStore(self.directory)
        self.cfg = self.scanner.initialize(_START)
        self.cutoff = freeze(self.directory, self.cfg.model_generated_ms)
        self.coverage = dict(ready=1, shortlisted=1, ticker_ms=_NOW, reason=None,
                             horizon_ready=1, cutoff_ms=self.cutoff)
        self.path = self.directory / "full-models.db"
        self.paper = HorizonPaper(self.directory)

    def scan(self, outcome=111):
        market = _fit(self.path, self.pair, _history(outcome), self.cutoff)
        extra = fit_horizons(self.path, self.pair, _bars(), self.cutoff)
        scanner = Scanner(self.cfg, {_NAME: market})
        books, candles = {_NAME: self.book}, {_NAME: _BARS}
        rows = ranked(scanner, {_NAME: extra}, [_NAME], books, candles, _NOW)
        _, old = scanner.scan(books, candles, _NOW, markets=(_NAME,))
        self.assertFalse(old[0]["admitted"])
        self.paper.observe(self.cfg, _NOW - 60_000, {}, {}, [], [], {})
        self.scanner.observe(self.cfg, _NOW, books, old, [], self.coverage)
        self.paper.observe(self.cfg, _NOW, books, candles, rows, old, self.coverage)
        return opportunity_report(self.directory, _NOW)

    def confirm(self, report, book=None, cap=8):
        return confirm(self.directory, _SETTINGS, report, report["markets"][0], self.pair,
                       book or self.book, _BARS, D(cap), _NOW)

    def test_frozen_longer_signal_reaches_both_paper_and_live_without_exceeding_depth(self):
        report = self.scan()
        row = pick(report, _NOW)
        self.assertIsNotNone(row)
        self.assertGreater(row["horizon_minutes"], 15)
        self.assertFalse(row["forecasts"][0]["admitted"])
        self.assertEqual(len(row["forecasts"]), 4)
        self.assertEqual(report["arms"]["candidate"]["buys"], 1)
        self.assertEqual(report["arms"]["baseline"]["buys"], 0)
        self.assertEqual(report["arms"]["candidate"]["resized_buys"], 1)
        self.assertEqual(D(row["order_limit_usdt"]), D("6.6"))
        quantity = self.confirm(report)
        self.assertEqual(quantity, D(".059"))
        self.assertLessEqual(quantity * self.book.ask * D("1.01"), D("6.6"))
        self.assertEqual(self.confirm(report, replace(self.book, ask_quantity=D(10))), quantity)
        self.assertLess(self.confirm(report, cap=6), quantity)
        self.assertEqual(self.confirm(report, replace(self.book, bid=D(109))), 0)
        self.assertEqual(self.confirm(report, replace(self.book, free_quote=D(6))), 0)
        self.assertEqual(self.confirm(report, replace(self.book, account_can_trade=False)), 0)

    def test_limits_and_recomputed_signal_cannot_be_overridden_by_paper(self):
        report = self.scan()
        row = report["markets"][0]
        for overrides in (dict(horizon_minutes=15), dict(horizon_minutes=9),
                          dict(order_limit_usdt="8.1"), dict(order_limit_usdt="NaN"), dict(admitted=False)):
            self.assertEqual(self.confirm(dict(report, markets=[dict(row, **overrides)])), 0)
        self.assertIsNone(pick(dict(report, ends_ms=_NOW + 16 * 60_000), _NOW))
        self.assertIsNone(pick(report, _NOW + 25_001))
        self.assertEqual(self.confirm(report, replace(self.book, quote_expires_ms=_NOW)), 0)
        self.assertEqual(self.confirm(report, replace(self.book, bid_quantity=D(".046"))), 0)
        with patch("bot.multi_signals.load_horizons", return_value=None):
            self.assertEqual(self.confirm(report), 0)

    def test_old_profitable_15m_has_priority_with_reduced_size(self):
        report = self.scan(112)
        self.assertEqual(pick(report, _NOW)["horizon_minutes"], 15)
        self.assertEqual(self.confirm(report), D(".059"))

    def test_thin_cannot_bypass_minimum_sell_at_stop(self):
        tick = Ticker(_NAME, D(110), D(3), D(500000), self.book.bid, self.book.ask, D(5), D(".06"))
        pairs = {_NAME: self.pair}
        self.assertEqual(shortlist({_NAME: tick}, pairs, self.cfg, {}), [])
        self.assertEqual(shortlist({_NAME: tick}, pairs, self.cfg, {}, dynamic=True), [_NAME])
        for qty in ["0", ".01", ".046", ".047"]:
            book = replace(self.book, ask_quantity=D(qty))
            self.assertEqual(sized_limit(book, D(8), D(".03")), 0)
        self.assertEqual(safe_size(self.book, D(9), D(".03")), 0)

    def test_coarse_steps_cannot_strand_an_unsellable_residual(self):
        book = replace(self.book, bid=D("1.14"), ask=D("1.14"), quantity_min=D(1),
                       quantity_step=D(1), ask_quantity=D(10), bid_quantity=D(10))
        self.assertEqual(sized_limit(book, D(8), D(".03")), 0)
