"""Synthetic public ticks for the isolated paired USDT portfolios."""

import json
import unittest
from dataclasses import replace
from decimal import Decimal as D

from bot.adaptive_aggressive_portfolio import portfolio, step
from bot.adaptive_paper import trial_config
from bot.live_exchange import MarketSnapshot
from bot.market import Candle


MIN = 60_000
BAR = 5 * MIN
DAY = 1440 * MIN
NOW = 1_798_304_402_000  # 00:00:02 WIB
CFG = trial_config(NOW - MIN)
PAIR = "AAA/USDT"


def _book(t, bid="99.95"):
    return MarketSnapshot(
        bid=D(bid), ask=D(bid) + D(".05"), free_base=D(0), free_quote=D(0),
        price_tick=D(".01"), quantity_min=D(".00001"), quantity_max=None, quantity_step=D(".00001"),
        min_notional=D(5), max_notional=None, quote_expires_ms=t + 10_000,
        ask_quantity=D(1), bid_quantity=D(1),
    )


def _row(t, **kwargs):
    return dict(dict(market=PAIR, signal_ms=t // BAR * BAR - 1, budget="8", minutes=120,
                     trigger="Breakout 5m", reason="Uji"), **kwargs)


def _history(t):
    end = t // BAR * BAR
    return [Candle(end - i * BAR, end - (i - 1) * BAR - 1, D(103) - D(".01") * i)
            for i in range(100, 0, -1)]


def _tick(s, t, bid="99.95", *, aggressive=True, rows=(), books=None, rising=False):
    if books is None:
        books = {PAIR: _book(t, bid)}
    step(s, t, CFG, books, {PAIR: _history(t)} if rising else {}, rows, aggressive=aggressive)


class PortfolioTests(unittest.TestCase):
    def test_eligibility_and_single_slot(self):
        for row, book in [
            (_row(NOW, budget="9"), _book(NOW)), (_row(NOW, risk="medium"), _book(NOW)),
            (_row(NOW, risk="high"), _book(NOW)), (_row(NOW, admitted=False), _book(NOW)),
            (_row(NOW - BAR), _book(NOW)), (_row(NOW), _book(NOW - 10_000)),
            (_row(NOW), _book(NOW - 5_000)), (_row(NOW), _book(NOW + 1)),
            (_row(NOW), replace(_book(NOW), ask_quantity=D(".001"))),
            (_row(NOW), replace(_book(NOW), bid_quantity=D(".001"))),
        ]:
            s = portfolio()
            _tick(s, NOW, rows=[row], books={PAIR: book})
            self.assertEqual(s["buys"], 0)
        s = portfolio()
        _tick(s, NOW + MIN, rows=[_row(NOW)])
        self.assertEqual(s["buys"], 0)
        t = NOW + BAR
        _tick(s, t, rows=[_row(t, risk="medium", budget="6"), _row(t)])
        self.assertLessEqual(D(s["position"]["cost"]), 6)
        _tick(s, t + BAR, rows=[_row(t + BAR)])
        self.assertEqual(s["buys"], 1)

    def test_fees_slippage_residual_and_idempotency(self):
        s = portfolio()
        _tick(s, NOW, rows=[_row(NOW)])
        p = s["position"]
        self.assertLess(D(s["open_net"]), 0)
        self.assertGreater(D(s["drawdown"]), 0)
        s = json.loads(json.dumps(s))
        t = NOW + BAR
        _tick(s, t, "103", rows=[_row(t)])
        sale = s["last"]
        q = D(sale["sold"])
        unit = D(100) * (1 + CFG.slippage) / (1 - CFG.fee_rate)
        expected = q * (D(103) * (1 - CFG.slippage) * (1 - CFG.fee_rate) - unit)
        self.assertAlmostEqual(D(s["net"]), expected, places=16)
        self.assertEqual(D(s["today"]), D(s["net"]))
        self.assertEqual(D(sale["basis"]) + D(s["dust"][PAIR]["cost"]), D(p["cost"]))
        self.assertEqual(q + D(s["dust"][PAIR]["quantity"]), D(p["quantity"]))
        self.assertAlmostEqual(sale["return_pct"], 100 * float(expected / D(sale["basis"])))
        self.assertEqual(sale["horizon_minutes"], 120)
        for tick in (t, t - 1, t + 1):
            _tick(s, tick, rows=[_row(t)])
        self.assertEqual((s["buys"], s["sells"], s["wins"]), (1, 1, 1))

    def test_control_takes_profit_aggressive_trails_and_respects_120(self):
        base, variant = portfolio(), portfolio()
        for s, mode in ((base, False), (variant, True)):
            _tick(s, NOW, rows=[_row(NOW, minutes=240)], aggressive=mode)
            _tick(s, NOW + BAR, "103", aggressive=mode, rising=True)
        self.assertEqual(base["wins"], 1)
        self.assertIsNotNone(variant["position"])
        copy = json.loads(json.dumps(variant))
        _tick(copy, NOW + BAR + 1, "102.80", rising=True)
        self.assertIn("puncak", copy["last"]["reason"])
        for elapsed, stage in [(15, 30), (30, 60), (60, 120)]:
            _tick(variant, NOW + elapsed * MIN, "103", rising=True)
            self.assertEqual(variant["position"]["minutes"], stage)
        _tick(variant, NOW + 120 * MIN, "103", rising=True)
        self.assertEqual(variant["last"]["hold_minutes"], 120)
        self.assertEqual(variant["sells"], 1)

    def test_no_fabricated_sale_after_missing_deadline_quote(self):
        s = portfolio()
        _tick(s, NOW, rows=[_row(NOW)])
        t = NOW + 15 * MIN
        _tick(s, t, books={PAIR: _book(NOW)})
        self.assertIsNone(s["open_net"])
        self.assertIsNotNone(s["position"]["pending"])
        self.assertEqual(s["sells"], 0)
        _tick(s, t + 1000, "103", rising=True)
        self.assertIn("tanpa bid", s["last"]["reason"])
        self.assertGreater(s["last"]["hold_minutes"], 15)

    def test_stop_latches_when_bid_thin_then_pair_cools_down(self):
        s = portfolio()
        _tick(s, NOW, rows=[_row(NOW)])
        t = NOW + MIN
        _tick(s, t, books={PAIR: replace(_book(t, "96"), bid_quantity=D(".0001"))})
        self.assertEqual(s["sells"], 0)
        self.assertIn("Stop-loss", s["position"]["pending"])
        _tick(s, t + 2000)
        self.assertLess(D(s["net"]), 0)
        self.assertIn("Stop-loss", s["last"]["reason"])
        _tick(s, NOW + BAR, rows=[_row(NOW + BAR)])
        self.assertEqual(s["buys"], 1)
        _tick(s, NOW + 7 * BAR, rows=[_row(NOW + 7 * BAR)])
        self.assertEqual(s["buys"], 2)

    def test_daily_loss_blocks_until_wib_midnight(self):
        s = portfolio()
        _tick(s, NOW, rows=[_row(NOW)])
        _tick(s, NOW + MIN, "82")
        self.assertTrue(s["halted"])
        self.assertLess(D(s["today"]), -1)
        self.assertIn("harian", s["last"]["reason"])
        _tick(s, NOW + DAY - BAR, rows=[_row(NOW + DAY - BAR)])
        self.assertEqual(s["buys"], 1)
        _tick(s, NOW + DAY, rows=[_row(NOW + DAY)])
        self.assertEqual(s["today"], "0")
        self.assertEqual(s["buys"], 2)
        self.assertLess(D(s["net"]), -1)

    def test_previous_days_gain_does_not_hide_loss_after_midnight(self):
        s = portfolio()
        t = NOW + DAY - BAR
        _tick(s, t, rows=[_row(t)])
        _tick(s, t + MIN, "118", rising=True)
        self.assertGreater(D(s["open_net"]), 1)
        _tick(s, NOW + DAY, "102", rising=True)
        self.assertTrue(s["halted"])
        self.assertIn("harian", s["last"]["reason"])
