import unittest
from dataclasses import replace
from decimal import Decimal

from bot.forward_paper import _settings
from bot.live_opportunity import assess, train
from bot.training_market import TrainingBar
from bot.training_strategy import BAR_MS
from tests.test_hold_model import _CONFIG, _START, _candles
from tests.test_timed_exit_paper import _book


_LIMIT = Decimal(8)
_NOW = _START + 96 * BAR_MS + 1000
_BOOK = _book(_NOW, "49000")
_CANDLES = _candles([100] * 96)
# A different paper fee detects accidental use of the non-live rate.
_SETTINGS = replace(_settings(_CONFIG), fee_rate=Decimal("0.0002"), live_fee_rate=Decimal("0.004044"),
                    slippage=Decimal("0.001"))


def _bars(count=300, entry=100, end=_START):
    return [
        TrainingBar(end + (i - count) * BAR_MS, Decimal(entry), Decimal(200), Decimal(80), Decimal(100), Decimal(1))
        for i in range(count)
    ]


def _assess(model=None, candles=_CANDLES, book=_BOOK, limit=_LIMIT):
    return assess(model, candles, book, _SETTINGS, limit, _NOW)


class LiveOpportunityTests(unittest.TestCase):
    def test_regime_uses_closed_candles_and_keeps_sma_trend_separate(self):
        for last, regime in ((95, "bearish"), (100, "sideways"), (105, "bullish")):
            with self.subTest(regime=regime):
                bars = _candles([100] * 95 + [last, 999])
                market, _ = _assess(candles=bars)
                self.assertEqual(market["regime"], regime)
                self.assertEqual(market["candle_ms"], bars[-2].close_time)
                self.assertEqual(market["trend_up"], last > 100)
                self.assertAlmostEqual(float(market["hour_move_bps"]), (last - 100) * 100)
        # A reversal over the last hour can coexist with a rising fifteen-minute SMA pair.
        prices = [90] * 80 + [110] * 15 + [100]
        market, _ = _assess(candles=_candles(prices))
        self.assertEqual(market["regime"], "bearish")
        self.assertTrue(market["trend_up"])

    def test_rejects_stale_or_gapped_data_and_future_model(self):
        for bars in (_CANDLES[:-1], _CANDLES[-64:], _CANDLES[:-5] + _CANDLES[-4:]):
            with self.assertRaises(ValueError):
                _assess(candles=bars)
        with self.assertRaises(ValueError):
            _assess(book=replace(_BOOK, quote_expires_ms=_NOW))
        with self.assertRaises(ValueError):
            future = _START + 108 * BAR_MS
            _assess(train(_bars(end=future), future))

    def test_indicative_return_uses_rounded_order_and_both_trading_costs(self):
        for entry, wins in ((100, 0), (98, 25)):
            market, result = _assess(train(_bars(entry=entry), _START))
            self.assertEqual(market["signal"], "HOLD")
            self.assertEqual((result["neighbors"], result["wins"]), (25, wins))
            self.assertEqual(float(result["probability"]), wins / 25)
            net_factor = 0.995956 ** 2 * 0.999 / 1.001
            breakeven = 49000.01 / net_factor
            self.assertAlmostEqual(float(result["break_even_bid"]), breakeven)
            self.assertAlmostEqual(float(result["required_rise_bps"]), (breakeven / 49000 - 1) * 10000)
            notional = float(result["notional_usdt"])
            self.assertAlmostEqual(notional, 0.00016 * 49000.01)
            self.assertAlmostEqual(float(result["estimated_net_usdt"]), notional * (100 / entry * 49000 / breakeven - 1))

    def test_thin_book_or_below_minimum_has_no_executable_forecast(self):
        model = train(_bars(entry=98), _START)
        thin = replace(_BOOK, ask_quantity=Decimal("0.00001"))
        for result in (_assess(model, book=thin)[1], _assess(model, limit=Decimal(3))[1]):
            self.assertFalse(result["depth_ok"])
            self.assertIsNone(result["probability"])
            self.assertIsNone(result["estimated_net_usdt"])

    def test_does_not_fill_sample_quota_from_overlaps_other_regimes_or_future_bars(self):
        # After 65 warm-up bars only 61 bars remain, less than 25 independent 15m outcomes.
        past = _bars(126)
        future = _bars(180, entry=98, end=_START + 180 * BAR_MS)
        for result in (
            _assess()[1], _assess(train(past + future, _START))[1],
            _assess(train(_bars(), _START), _candles([100] * 95 + [105]))[1],
        ):
            self.assertIsNone(result["probability"])
            self.assertIsNone(result["estimated_net_usdt"])
