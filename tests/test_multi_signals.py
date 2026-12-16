"""Exercise the live admission bridge using local, synthetic market data only."""

import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from bot.config import Settings
from bot.full_feed import Feed
from bot.full_models import _fit, freeze
from bot.full_scanner import _compare, read_full_report
from bot.full_scanner_store import FullScannerStore
from bot.live_worker import FEE_RESERVE
from bot.multi_signals import HOLD_MS, candles, confirm, exit_reason, pick
from bot.scanner_strategy import Scanner
from bot.training_strategy import BAR_MS
from tests.test_adaptive_model import _SIGNAL, _START, _candles, _history
from tests.test_full_universe import _pairs, _row


_NAME = "0G/USDT"
_BARS = _candles([90] * 35 + _SIGNAL)
_END = _BARS[-1].close_time + 1
_NOW = _END + 2_000
_SETTINGS = Settings(
    "BTC/USDT", "15m", Decimal(100), Decimal(8), Decimal(250), Decimal(1),
    Decimal("0.03"), Decimal("0.004044"), Decimal("0.001"), 10, 9, 21,
)


class MultiSignalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = FullScannerStore(self.root)
        self.config = self.store.initialize(_START)
        cutoff = freeze(self.root, self.config.model_generated_ms)
        feed = Feed(AsyncMock(), self.config)
        feed.pairs = _pairs(_row("0G"))
        self.pair = feed.pairs[_NAME]
        feed.universe_ms = _END
        feed.stream.configure(feed.pairs)
        feed.candles[_NAME] = _BARS[:-1]
        for channel, data in (
            ("ticker", dict(e="24hrTicker", C=_NOW, P="3", c="110", b="109.99", B="5", a="110", A="5", q="500000")),
            ("kline_5m", dict(e="kline", k={
                "t": _END - BAR_MS, "T": _END - 1, "s": "0GUSDT", "i": "5m", "o": "100",
                "h": "111", "l": "99", "c": "110", "v": "5", "q": "520", "x": True,
            })),
        ):
            feed.stream._accept(
                {"stream": "0gusdt@" + channel, "data": dict(data, s="0GUSDT", E=_NOW)},
                {"0gusdt": _NAME}, _NOW,
            )
        with patch("bot.full_feed._now_ms", return_value=_NOW):
            self.books, history, self.coverage = await feed.snapshot(set())
        feed.api.get.assert_not_awaited()
        self.assertEqual(feed.selected, [_NAME])
        model = _fit(self.root / "full-models.db", self.pair, _history(112), cutoff)
        self.full, self.eight = _compare(
            Scanner(self.config, {_NAME: model}), self.books, history, _NOW,
            feed.selected, set(), feed.tickers, self.coverage, cutoff,
        )
        self.store.observe(self.config, _NOW, self.books, self.full, self.eight, self.coverage)
        self.report = read_full_report(self.root, now_ms=_NOW)
        self.row = self.report["markets"][0]
        self.book = replace(self.books[_NAME], free_quote=Decimal(8), account_can_trade=True)

    def _confirm(self, *, history=_BARS, book=None, pair=None, budget=Decimal(8), report=None):
        return confirm(
            self.root, _SETTINGS, report or self.report, self.row, pair or self.pair,
            book or self.book, history, budget, _NOW,
        )

    async def test_stream_to_persisted_scan_and_independent_recheck(self):
        self.assertEqual(self.report["status"], "partial")
        self.assertEqual(self.report["coverage"]["ticker_ms"], _NOW)
        self.assertEqual(self.row["signal_ms"], _END - 1)
        self.assertIs(pick(self.report, _NOW + 6_000), self.row)

        def response(request):
            self.assertEqual(dict(request.url.params), {
                "symbol": "0GUSDT", "interval": "5m", "limit": "100", "endTime": str(_END - 1),
            })
            return httpx.Response(200, json=[
                [b.open_time, "100", "111", "89", str(b.close), "5", b.close_time, "500"] for b in _BARS
            ])

        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            history = await candles(client, self.pair, self.row["signal_ms"])
        qty = self._confirm(history=history)
        self.assertEqual(qty, Decimal("0.072"))
        self.assertLessEqual(qty * self.book.ask * (1 + FEE_RESERVE), Decimal(8))
        self.assertEqual(self._confirm(history=history[:-1]), 0)
        changed = history[:-1] + [replace(history[-1], close=Decimal(100))]
        self.assertEqual(self._confirm(history=changed), 0)

    def test_no_repeat_or_stale_admission(self):
        later = _NOW + 15_000
        fresh = {_NAME: replace(self.books[_NAME], quote_expires_ms=later + 5_000)}
        self.store.observe(self.config, later, fresh, self.full, self.eight, self.coverage)
        self.assertIsNone(pick(read_full_report(self.root, now_ms=later), later))
        self.assertIsNone(pick(self.report, _NOW + 25_001))
        self.assertIsNone(pick(dict(self.report, last_observed_ms=_END + 60_000), _END + 60_000))
        for delta in (dict(ticker_ms=_END - 1), dict(ticker_ms=_NOW + 1), dict(reason="stale"), dict(ready=0)):
            self.assertIsNone(pick(dict(self.report, coverage=dict(self.coverage, **delta)), _NOW))
        for delta in (dict(tracking_only=True), dict(admitted=False), dict(signal="HOLD"),
                      dict(probability=True), dict(estimated_net_usdt=True), dict(estimated_net_usdt=-1)):
            self.assertIsNone(pick(dict(self.report, markets=[dict(self.row, **delta)]), _NOW))

    def test_order_budget_market_identity_and_model_cutoff(self):
        self.assertEqual(self._confirm(pair=_pairs(_row("AAA"))["AAA/USDT"]), 0)
        self.assertEqual(self._confirm(pair=_pairs(_row("0G", kind=3))[_NAME]), 0)
        self.assertEqual(self._confirm(pair=_pairs(_row("0G", minimum="8"))[_NAME]), 0)
        self.assertEqual(self._confirm(budget=Decimal("8.01"), book=replace(self.book, free_quote=Decimal(9))), 0)
        for cutoff in (None, _START - 1, self.report["started_ms"] + 1):
            self.assertEqual(self._confirm(report=dict(self.report, coverage=dict(self.coverage, cutoff_ms=cutoff))), 0)

    def test_rejects_inadequate_depth_and_unsellable_lot_at_stop(self):
        # 0.070 units at the next tick below 109.99 * 0.97 yield exactly 7.46830.
        for change in (
            dict(quote_expires_ms=_NOW), dict(account_can_trade=False), dict(free_quote=Decimal("7.99")),
            dict(ask_quantity=Decimal("0.071")), dict(bid_quantity=Decimal("0.071")),
            dict(bid=Decimal("109")), dict(price_min=Decimal("108")),
            dict(min_notional=Decimal("7.46831")),
        ):
            with self.subTest(change=change):
                self.assertEqual(self._confirm(book=replace(self.book, **change)), 0)
        self.assertGreater(self._confirm(book=replace(self.book, min_notional=Decimal("7.46830"))), 0)

    def test_exit_prioritizes_latched_and_daily_risk_then_stop_and_hold(self):
        lot = SimpleNamespace(quantity=Decimal("0.072"), cost=Decimal("7.92"))
        state = SimpleNamespace(
            holdings={_NAME: lot}, market=_NAME, opened_ms=_NOW, peak_bid=None, halted=False, exit_reason=None,
        )
        stop = replace(self.book, bid=Decimal("107.77"))
        self.assertIsNone(exit_reason(state, self.book, _SETTINGS, _NOW, []))
        self.assertIn("15 menit", exit_reason(state, self.book, _SETTINGS, _NOW + HOLD_MS, []))
        self.assertIn("Stop-loss", exit_reason(state, stop, _SETTINGS, _NOW, []))
        state.halted = True
        self.assertIn("harian", exit_reason(state, stop, _SETTINGS, _NOW, []))
        state.exit_reason = "SELL"
        self.assertEqual(exit_reason(state, self.book, _SETTINGS, _NOW, []), "SELL")
