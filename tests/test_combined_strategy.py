"""Use synthetic, closed candles to exercise the scanner and worker's common decision."""

import os
import unittest
from dataclasses import replace
from decimal import Decimal as D
from unittest.mock import patch

from bot.adaptive_model import load_estimator, train
from bot.combined_strategy import FAST_TRIGGERS, breakout_level, crossover, enabled, evaluate, quarter_buy
from bot.horizon_model import decode_horizons, forecasts, train_horizons
from bot.horizon_rules import opportunity
from bot.scanner_activity import ActivityCandle
from bot.strategy import analyze
from bot.training_strategy import BAR_MS
from tests.test_adaptive_model import _history
from tests.test_horizon_model import _BOOK, _BUY, _CONFIG, _START, _bars, _candles


_FAST = [90] * 79 + [100] * 20 + [110]
_BREAKOUT = [90] * 82 + [99] * 9 + [100] * 8 + [110]
_DURATIONS = (30, 60, 120, 180, 240)


def _breakout_bars(prices=_BREAKOUT):
    bars = [ActivityCandle(b.open_time, b.close_time, b.close, b.close + 1, b.close - 1, D(100))
            for b in _candles(prices)]
    bars[-1] = replace(bars[-1], quote_volume=D(200))
    return bars


class CombinedStrategyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.models = {outcome: train(_history(outcome), _START) for outcome in (111, 112)}
        cls.estimators = {key: load_estimator(m) for key, m in cls.models.items()}
        payload = train_horizons(_bars(2000), _START, horizons=_DURATIONS)
        cls.longer = decode_horizons(payload, _START, horizons=_DURATIONS)

    def decide(self, bars, *, outcome=112, models=None, market="BTC/USDT", cfg=_CONFIG, age=1000, **changes):
        now = bars[-1].close_time + age
        book = replace(_BOOK, bid_quantity=D(5), ask_quantity=D(5), quote_expires_ms=now + 2000)
        return evaluate(self.models[outcome], self.estimators[outcome], self.longer if models is None else models,
                        bars, cfg, replace(book, **changes), market=market, now=now)

    def test_opt_in_and_original_priority(self):
        with patch.dict(os.environ, {"LIVE_MULTI_COMBINED": "off"}):
            self.assertFalse(enabled())
            os.environ["LIVE_MULTI_COMBINED"] = "on"
            self.assertTrue(enabled())
        row = self.decide(_candles(), ask_quantity=D(".06"))
        self.assertEqual(crossover(_BUY, row["signal_ms"], "BTC/USDT"), ("SMA 9/21", "BUY"))
        self.assertTrue(row["admitted"])
        self.assertEqual((row["trigger"], row["horizon_minutes"]), ("SMA 9/21", 15))
        self.assertEqual(D(row["order_limit_usdt"]), D("6.6"))
        self.assertEqual([r["minutes"] for r in row["forecasts"]], [15, *_DURATIONS])

    def test_extra_horizons_require_their_own_models_and_time(self):
        for minutes in (180, 240):
            models = {minutes: self.longer[minutes]}
            row = self.decide(_candles(), outcome=111, models=models)
            self.assertEqual(row["horizon_minutes"], minutes)
            self.assertTrue(row["admitted"])
            self.assertGreater(row["estimated_net_usdt"], 0)
            end = row["signal_ms"] + 1000 + minutes * 60_000
            late = self.decide(_candles(), outcome=111, models=models, cfg=replace(_CONFIG, ends_ms=end))
            self.assertFalse(late["admitted"])
        self.assertFalse(self.decide(_candles(), outcome=111, models={})["admitted"])

    def test_aggressive_cross_still_requires_cost_depth_and_freshness(self):
        bars = _candles(_FAST)
        self.assertEqual(analyze(_FAST, 9, 21).signal, "HOLD")
        row = self.decide(bars, market="DOGE/USDT")
        self.assertEqual(crossover(_FAST, row["signal_ms"], "DOGE/USDT"), ("SMA 5/13", "BUY"))
        self.assertEqual((row["signal"], row["trigger"]), ("BUY", "SMA 5/13"))
        self.assertTrue(row["admitted"])
        self.assertIn(row["trigger"], FAST_TRIGGERS)
        self.assertTrue(self.decide(bars, outcome=111, models={180: self.longer[180]})["admitted"])
        for options in (dict(outcome=111, models={}), dict(bid=D(108)), dict(bid_quantity=D(".01")),
                        dict(age=60_001), dict(age=0), dict(quote_expires_ms=bars[-1].close_time + 1000)):
            with self.subTest(options=options):
                self.assertFalse(self.decide(bars, **options)["admitted"])
        with self.assertRaises(ValueError):
            self.decide([bars[1], *bars[1:]])
        book = replace(_BOOK, bid_quantity=D(5), ask_quantity=D(5))
        old = opportunity(self.models[112], self.estimators[112], self.longer, bars, _CONFIG, book)
        self.assertFalse(old["admitted"])
        self.assertEqual(old["signal"], "HOLD")

    def test_opposing_sell_has_priority_over_fast_buy(self):
        prices = [90] * 78 + [80] + [103] * 7 + [100] * 4 + [120] + [100] * 8 + [113]
        self.assertEqual(analyze(prices, 9, 21).signal, "SELL")
        self.assertEqual(analyze(prices, 5, 13).signal, "BUY")
        row = self.decide(_candles(prices))
        self.assertEqual(crossover(prices, row["signal_ms"], "ETH/USDT"), (None, "SELL"))
        self.assertIsNone(row["trigger"])
        self.assertEqual(row["signal"], "SELL")
        self.assertFalse(row["admitted"])

    @patch.dict(os.environ, LIVE_MARKET_RADAR="off")
    def test_spike_needs_both_ratios_and_break_of_previous_high(self):
        base = _candles(_BREAKOUT)
        bars = [ActivityCandle(b.open_time, b.close_time, b.close, b.close + 1, b.close - 1, D(100))
                for b in base]
        bars[-1] = replace(bars[-1], low=D(99), quote_volume=D(300))
        row = self.decide(bars)
        self.assertEqual(row["trigger"], "Volume Spike")
        self.assertTrue(row["admitted"])
        self.assertIn(row["trigger"], FAST_TRIGGERS)
        for invalid in (base, bars[:-1] + [replace(bars[-1], quote_volume=D(100))],
                        bars[:-1] + [replace(bars[-1], low=D(109))],
                        bars[:-2] + [replace(bars[-2], high=D(110)), bars[-1]]):
            self.assertIsNone(self.decide(invalid)["trigger"])

    def test_spike_still_takes_precedence_over_fast_crossover(self):
        bars = [ActivityCandle(b.open_time, b.close_time, b.close, b.close + 1, b.close - 1, D(100))
                for b in _candles(_FAST)]
        bars[-1] = replace(bars[-1], low=D(99), quote_volume=D(300))
        self.assertEqual(crossover(_FAST, bars[-1].close_time, "ETH/USDT"), ("SMA 5/13", "BUY"))
        self.assertEqual(self.decide(bars, market="ETH/USDT")["trigger"], "Volume Spike")

    def test_breakout_requires_valid_contiguous_activity_and_strict_price_and_volume(self):
        bars = _breakout_bars()[-21:]
        self.assertEqual(breakout_level(bars), D(101))
        for index, changes in (
            (0, dict(high=D(110))), (-2, dict(quote_volume=D(200))),
            (-1, dict(quote_volume=D("199.99"))), (5, dict(quote_volume=D(-1))),
            (2, dict(quote_volume=D("NaN"))), (7, dict(high=D("Infinity"))),
            (-1, dict(low=D(111))), (4, dict(close_time=bars[4].close_time - 1)),
        ):
            with self.subTest(index=index, changes=changes):
                invalid = list(bars)
                invalid[index] = replace(bars[index], **changes)
                self.assertIsNone(breakout_level(invalid))
        self.assertIsNone(breakout_level(bars[1:]))
        self.assertIsNone(breakout_level([bars[1], *bars[1:]]))
        self.assertIsNone(breakout_level([_candles()[79], *bars[1:]]))
        self.assertIsNone(breakout_level([replace(b, quote_volume=D(0)) for b in bars[:-1]] + [bars[-1]]))

    def test_breakout_is_opt_in_and_requires_normal_admission(self):
        bars = _breakout_bars()
        with patch.dict(os.environ, LIVE_MARKET_RADAR="off"):
            self.assertIsNone(self.decide(bars)["trigger"])
        with patch.dict(os.environ, LIVE_MARKET_RADAR="on"):
            row = self.decide(bars)
            self.assertEqual((row["trigger"], row["signal"]), ("Breakout 5m", "BUY"))
            self.assertFalse(row["dynamic_trend"])
            self.assertTrue(row["admitted"])
            for options in (dict(age=60_001), dict(bid_quantity=D(".01")), dict(bid=D(108)),
                            dict(outcome=111, models={})):
                with self.subTest(options=options):
                    self.assertFalse(self.decide(bars, **options)["admitted"])

    @patch.dict(os.environ, LIVE_MARKET_RADAR="on")
    def test_breakout_never_supersedes_sell_or_an_existing_buy(self):
        sell = _breakout_bars([90] * 78 + [70] + [103] * 11 + [108] + [100] * 8 + [110])
        self.assertEqual(breakout_level(sell), D(109))
        veto = self.decide(sell)
        self.assertEqual((veto["signal"], veto["trigger"], veto["admitted"]), ("SELL", None, False))
        spike = _breakout_bars()
        spike[-1] = replace(spike[-1], low=D(99))
        for bars, expected in ((_breakout_bars(_FAST), "SMA 5/13"), (_breakout_bars(_BUY), "SMA 9/21"),
                               (spike, "Volume Spike")):
            self.assertIsNotNone(breakout_level(bars))
            self.assertEqual(self.decide(bars)["trigger"], expected)

    def test_quarter_buy_for_all_usdt_markets_only_on_the_new_quarter(self):
        prices = [100] * 99 + [110]
        for index in range(80, 93):
            if index % 3:
                prices[index] = 90
        bars = _candles([100, 100, *prices])[-100:]
        close = bars[-1].close_time
        for market in ("BTC/USDT", "DOGE/USDT", "PEPE/USDT", "ETH/USDT", "TKO/USDT", "1INCH/USDT"):
            with self.subTest(market=market):
                self.assertEqual(crossover(prices, close, market), ("SMA 9/21 15m", "BUY"))
                row = self.decide(bars, market=market)
                self.assertEqual(row["trigger"], "SMA 9/21 15m")
                self.assertTrue(row["admitted"])
        for market in (None, "ETH/IDR", "USDT/USDT", "/USDT", "ETH/BTC/USDT", "eth/USDT"):
            with self.subTest(market=market):
                self.assertIsNone(self.decide(bars, market=market)["trigger"])
        self.assertFalse(quarter_buy(prices[-63:], close, "ETH/USDT"))
        self.assertFalse(self.decide(bars, market="ETH/USDT", age=60_001)["admitted"])
        self.assertFalse(self.decide(bars, market="ETH/USDT", bid_quantity=D(".01"))["admitted"])
        for offset in (BAR_MS, 2 * BAR_MS):
            shifted = [replace(b, open_time=b.open_time + offset, close_time=b.close_time + offset) for b in bars]
            self.assertIsNone(self.decide(shifted, market="ETH/USDT")["trigger"])

    def test_dynamic_recovery_only_on_original_buy_and_longer_model(self):
        prices = [110] * 70 + [100] * 29 + [110]
        prices[68] = prices[71] = 95
        prices[97:99] = [99, 101]
        bars = _candles(prices)
        row = self.decide(bars)
        self.assertTrue(row["dynamic_trend"])
        self.assertFalse(row["trend_up"])
        self.assertTrue(row["admitted"])
        self.assertGreater(row["horizon_minutes"], 15)
        self.assertFalse(row["forecasts"][0]["admitted"])
        self.assertFalse(self.decide(bars, models={})["admitted"])
        self.assertFalse(any(f["admitted"] for f in forecasts(self.longer, bars, _CONFIG, _BOOK)))
        self.assertFalse(self.decide(_candles([120] * 71 + _BUY[71:]))["admitted"])
