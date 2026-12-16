import json
import unittest
from dataclasses import replace
from decimal import Decimal
from unittest.mock import AsyncMock

from bot import hold_model
from bot.exit_forecasts import ExitFeed, assess, train
from bot.training_strategy import BAR_MS
from tests.test_hold_model import _CONFIG, _START, _candles, _history
from tests.test_quote_paper import _quote


_BUY = _candles([100] * 119 + [105])
_BOOK = _quote("101.99", "102", _BUY[-1].close_time + 1)


class ExitForecastTests(unittest.IsolatedAsyncioTestCase):
    def test_extending_the_caps_preserves_the_original_forecasts(self):
        bars = _history()
        control = hold_model.train(bars, _START)
        frozen = json.loads(json.dumps(train(bars, _START), allow_nan=False))
        self.assertEqual((frozen["samples"], frozen["long_samples"]), (28, 27))
        expected = hold_model.assess(control, _BUY[-100:], _CONFIG, _BOOK)
        result = assess(frozen, _BUY, _CONFIG, _BOOK)
        self.assertEqual(set(result["horizons"]), {"15", "30", "60", "120", "180", "240"})
        for key in ("180", "240"):
            score = result["horizons"].pop(key)
            self.assertEqual(score["neighbors"], 25)
            samples = frozen["models"][key]["normalized_examples"]
            self.assertTrue(all(row["signal_ms"] + 48 * BAR_MS < _START for row in samples))
        self.assertEqual(result, expected)
        # Adding market data from after the cutoff cannot change a forecast.
        later = replace(bars[-1], open_ms=_START, close=Decimal(190))
        self.assertEqual(frozen, json.loads(json.dumps(train(bars + [later], _START))))

    def test_long_labels_use_their_own_cap_or_an_earlier_sell(self):
        bars = _history()
        entry = len(bars) - 81
        for i in range(48):
            bars[entry + i] = replace(bars[entry + i], close=Decimal(103 + i))
        model = train(bars, _START)
        for key, value in (("180", 138), ("240", 150)):
            last = model["models"][key]["normalized_examples"][-1]
            self.assertEqual(last["signal_ms"], bars[entry].open_ms - 1)
            self.assertAlmostEqual(float(last["move_bps"]), (value / 102 - 1) * 10_000)

        for i in range(36, 48):
            bars[entry + i] = replace(bars[entry + i], close=Decimal(85))
        falling = train(bars, _START)
        self.assertEqual(falling["models"]["180"], model["models"]["180"])
        last = falling["models"]["240"]["normalized_examples"][-1]
        self.assertAlmostEqual(float(last["move_bps"]), (85 / 102 - 1) * 10_000)

    def test_insufficient_long_samples_do_not_borrow_short_labels(self):
        frozen = train(_history()[3 * 56:], _START)
        self.assertEqual((frozen["status"], frozen["long_status"]), ("ready", "insufficient_samples"))
        rows = assess(frozen, _BUY, _CONFIG, _BOOK)["horizons"]
        self.assertEqual(rows["120"]["neighbors"], 25)
        for key in ("180", "240"):
            self.assertFalse(rows[key]["admitted"])
            self.assertIsNone(rows[key]["expected_net_usdt"])
        with self.assertRaises(ValueError):
            assess(frozen, _BUY[-117:], _CONFIG, _BOOK)

    async def test_feed_uses_completed_quarters_and_retries_incomplete_data(self):
        feed = ExitFeed()
        bars = _candles([100] * 120 + [105])[-120:]
        now = bars[-1].close_time + 1
        fetch = AsyncMock(side_effect=[bars[1:], bars])
        await feed.refresh(None, now, fetch=fetch)
        self.assertFalse(feed.candles)
        await feed.refresh(None, now, fetch=fetch)
        await feed.refresh(None, now + 1000, fetch=fetch)
        self.assertEqual(fetch.await_count, 2)
        fetch.assert_awaited_with(None, "BTC/USDT", "5m", 120)
        _, signal, block = feed.pilot.signals(now, _START)
        self.assertEqual((signal, block), ((now - 1, "HOLD"), "trend_down"))
        self.assertEqual(feed.pilot.confirmed["15m"][0], now - BAR_MS - 1)
        prediction = assess(train([], _START), feed.candles, _CONFIG, _BOOK)
        self.assertEqual(prediction["trend_gap_bps"], 0)
