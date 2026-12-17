"""A disposable forward comparison using synthetic books, candles and admissions."""

import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from decimal import Decimal as D
from pathlib import Path

from bot.adaptive_paper import trial_config
from bot.horizon_paper import HorizonPaper
from bot.live_exchange import MarketSnapshot
from bot.live_worker import JAKARTA
from bot.market import Candle


_OPEN = int(datetime(2026, 12, 17, 11, 0, 4, tzinfo=JAKARTA).timestamp()) * 1000
_MINUTE = 60_000
_BAR = 5 * _MINUTE
_NAME = "ENA/USDT"
_BOOK = MarketSnapshot(D(".9999"), D(1), D(0), D(0), D(".0001"), D(".01"), None, D(".01"),
                       D(5), None, bid_quantity=D(40), ask_quantity=D(40), quote_expires_ms=_OPEN + 5000)


def _row(now, **override):
    row = dict(market=_NAME, status="ready", signal="BUY", signal_ms=now // _BAR * _BAR - 1,
               admitted=True, trend_up=True, regime="bullish", volatility_ok=True, neighbors=25,
               probability=.6, estimated_net_usdt=.02, reason="BUY")
    return dict(row, **override)


def _up(now, price):
    end = now // _BAR * _BAR
    return [Candle(end - (i + 1) * _BAR, end - i * _BAR - 1, D(price) - D(".001") * i)
            for i in reversed(range(100))]


class HorizonPaperTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = HorizonPaper(self.root)
        self.config = trial_config(_OPEN - 4 * _BAR)
        self.assertIsNone(self.store.report(_OPEN))
        self.assertEqual(self.store.required(), set())
        self.coverage = dict(ready=1, horizon_ready=1, shortlisted=1, reason=None,
                             ticker_ms=_OPEN - 2000, cutoff_ms=self.config.model_generated_ms)
        # Installation during an existing trial never admits a pre-install signal.
        self.start = _OPEN - 10_000
        self.store.observe(self.config, self.start, {}, {}, [], [], self.coverage)

    def enter(self, now=_OPEN, *, depth="40", limit="8", horizon=60, coverage=None, expiry=None):
        book = replace(_BOOK, ask_quantity=D(depth), quote_expires_ms=expiry or now + 5000)
        rows = [_row(now, order_limit_usdt=limit, horizon_minutes=horizon)]
        ticker = coverage if coverage is not None else dict(self.coverage, ticker_ms=now - 1000)
        self.store.observe(self.config, now, {_NAME: book}, {_NAME: _up(now, "1")}, rows, [_row(now)], ticker)
        return self.store.report(now)

    def tick(self, minute, bid, *, depth="50", history=True, delay=0):
        now = _OPEN + minute * _MINUTE + delay
        books = {}
        if bid:
            books[_NAME] = replace(_BOOK, bid=D(bid), ask=D(bid) + D(".0001"), bid_quantity=D(depth),
                                   quote_expires_ms=now + 6000)
        candles = {_NAME: _up(now, bid)} if history and bid else {}
        self.store.observe(self.config, now, books, candles, [], [], self.coverage)
        return self.store.report(now)

    def test_smaller_order_only_when_executable_and_arms_are_independent(self):
        report = self.enter(depth="6.1", limit="6.1")
        self.assertEqual(report["started_ms"], self.start)
        self.assertEqual(report["ends_ms"], self.config.ends_ms)
        self.assertEqual(report["arms"]["baseline"]["buys"], 0)
        candidate = report["arms"]["candidate"]
        self.assertEqual(candidate["resized_buys"], 1)
        self.assertEqual(candidate["horizon_minutes"], 60)
        self.assertEqual(candidate["hold_minutes"], 15)
        self.assertEqual(candidate["open_market"], _NAME)
        self.assertEqual(self.store.required(), {_NAME})
        self.assertLess(D(candidate["net_usdt"]), 0)
        buy = next(e for e in report["decisions"] if e["action"] == "BUY")
        self.assertEqual(D(buy["quantity"]), D("6.03"))
        self.assertTrue(report["markets"][0]["admitted"])
        self.assertEqual(report["coverage"]["cutoff_ms"], self.config.model_generated_ms)
        # Identical timestamp and the same candle after a restart cannot replay a BUY.
        self.store = HorizonPaper(self.root)
        self.assertEqual(self.enter()["quote_samples"], 2)
        later = self.enter(_OPEN + 500)
        self.assertEqual(later["arms"]["candidate"]["buys"], 1)
        self.assertEqual(later["arms"]["candidate"]["buy_signals"], 1)
        self.assertTrue(later["markets"][0]["admitted"])
        self.assertEqual(self.store.report(_OPEN + 27_000)["status"], "stale")

    def test_small_loss_recovers_once_then_must_be_positive(self):
        self.enter()
        report = self.tick(15, "1.006")
        self.assertEqual(report["arms"]["baseline"]["sells"], 1)
        self.assertTrue(report["arms"]["candidate"]["recovery"])
        self.assertEqual(report["arms"]["candidate"]["hold_minutes"], 30)
        self.store = HorizonPaper(self.root)
        self.assertTrue(self.tick(20, "1.006")["arms"]["candidate"]["recovery"])
        report = self.tick(30, "1.006")
        self.assertEqual(report["arms"]["candidate"]["recoveries"], 1)
        self.assertEqual(report["arms"]["candidate"]["sells"], 1)
        self.assertFalse(report["arms"]["candidate"]["recovery"])
        self.assertEqual(self.store.required(), {_NAME})  # residuals remain valued
        self.assertEqual(D(report["delta_net_usdt"]), D(0))
        self.assertEqual(sum(e["action"] == "RECOVERY" for e in report["decisions"]), 1)

    def test_recovered_position_can_extend_and_sell_at_120(self):
        self.enter()
        self.tick(15, "1.006")
        for minute, bid, target in ((30, "1.03", 60), (60, "1.04", 120)):
            arm = self.tick(minute, bid)["arms"]["candidate"]
            self.assertFalse(arm["recovery"])
            self.assertEqual(arm["hold_minutes"], target)
        report = self.tick(120, "1.05")
        self.assertGreater(D(report["delta_net_usdt"]), 0)
        self.assertEqual(report["arms"]["candidate"]["sells"], 1)
        self.assertGreater(D(report["arms"]["candidate"]["fees_usdt"]), 0)
        self.assertGreater(D(report["arms"]["candidate"]["realized_usdt"]), 0)
        self.assertIsNone(report["arms"]["candidate"]["open_market"])

    def test_exit_latches_on_missing_quotes_during_recovery(self):
        self.enter()
        self.tick(15, "1.006")
        stale = self.tick(16, None)
        self.assertIsNone(stale["delta_net_usdt"])
        self.assertIsNone(stale["arms"]["candidate"]["net_usdt"])
        self.assertTrue(stale["arms"]["candidate"]["pending_exit"])
        self.assertEqual(self.tick(17, "1.02", depth="1")["arms"]["candidate"]["sells"], 0)
        self.assertEqual(self.tick(18, "1.02")["arms"]["candidate"]["sells"], 1)

    def test_recovery_does_not_override_protection(self):
        self.enter()
        self.tick(15, "1.006")
        arm = self.tick(16, "1.003")["arms"]["candidate"]
        self.assertEqual(arm["sells"], 1)
        self.assertFalse(arm["recovery"])

    def test_no_extension_without_history_or_after_checkpoint_grace(self):
        self.enter()
        report = self.tick(15, "1.02", history=False)
        self.assertEqual([a["sells"] for a in report["arms"].values()], [1, 1])
        self.enter(_OPEN + 20 * _MINUTE)
        report = self.tick(35, "1.02", delay=31_000)
        self.assertEqual([a["sells"] for a in report["arms"].values()], [2, 2])

    def test_protective_trailing_exit_and_no_daily_buy_quota(self):
        for minute in (0, 5, 10):
            self.enter(_OPEN + minute * _MINUTE)
            self.tick(minute + 1, "1.04")
            result = self.tick(minute + 2, "1.035")
        for arm in result["arms"].values():
            self.assertEqual(arm["daily_buys"], 3)
            self.assertEqual(arm["sells"], 3)

    def test_daily_loss_halt_and_midnight_wib_reset(self):
        self.enter()
        stopped = self.tick(1, ".80")
        self.assertTrue(stopped["arms"]["candidate"]["daily_halted"])
        self.assertEqual(stopped["arms"]["baseline"]["sells"], 1)
        later = self.enter(_OPEN + _BAR)
        self.assertEqual(later["arms"]["candidate"]["buys"], 1)
        tomorrow = self.enter(_OPEN + 13 * 60 * _MINUTE)
        for arm in tomorrow["arms"].values():
            self.assertEqual(arm["buys"], 2)
            self.assertEqual(arm["daily_buys"], 1)
            self.assertFalse(arm["daily_halted"])

    def test_invalid_market_conditions_do_not_buy_or_alter_frozen_period(self):
        self.enter(coverage=dict(self.coverage, ticker_ms=_OPEN - _BAR))
        self.enter(_OPEN + _BAR, expiry=_OPEN)
        self.enter(_OPEN + 2 * _BAR, coverage=dict(self.coverage, reason="blocked"))
        report = self.enter(_OPEN + 3 * _BAR, depth="4.9", limit="4.9")
        self.assertEqual([a["buys"] for a in report["arms"].values()], [0, 0])
        self.assertEqual(self.store.required(), set())
        self.config = replace(self.config, fee_rate=D(".003"))
        with self.assertRaises(ValueError):
            self.enter(_OPEN + 4 * _BAR)
        self.assertEqual(self.store.report(self.config.ends_ms)["status"], "finished")
