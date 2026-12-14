import tempfile
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from bot.config import INTERVAL_MS
from bot.live_worker import JAKARTA
from bot.market import Candle, MarketDataError
from bot.policy_paper import _write_json
from bot.scalping_paper import (
    _QUOTE_TRIAL, _SignalFeed, _config, _confirmed_analysis, _freeze_trial,
    _observe_once, read_scalping_paper_report,
)
from bot.strategy import Analysis
from tests.test_quote_paper import _quote


_START = 1_800_000_000_000
_CLOSE = _START + INTERVAL_MS["15m"] - 1
_BULLISH = Analysis("HOLD", Decimal(101), Decimal(100))
_BEARISH = Analysis("HOLD", Decimal(99), Decimal(100))
_BUY = Analysis("BUY", Decimal(101), Decimal(100))
_SELL = Analysis("SELL", Decimal(99), Decimal(100))


class ScalpingPaperTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.directory = Path(storage.name)
        _write_json(self.directory / _QUOTE_TRIAL, {"max_daily_loss_usdt": "5", "policy": {
            "slippage_bps": "10", "settings": {
                "symbol": "BTC/USDT", "interval": "15m", "fast_ma": 9, "slow_ma": 21,
                "trade_quote": "30", "fee_rate": "0.004044", "stop_loss": "0.03",
                "max_position_quote": "250", "live_max_entry_rise_bps": "120",
            },
        }})
        with patch("bot.scalping_paper._now_ms", return_value=_START - 1):
            self.trial = _freeze_trial(self.directory)
        starts, ends = self.trial["bounds_ms"][:2]
        self.config = _config(self.trial, starts, ends)

    def test_budget_and_dates_are_frozen_independently_of_source_budget(self):
        start, first_end, second_end, final_end = self.trial["bounds_ms"]
        self.assertEqual(start, _START)
        self.assertGreaterEqual(first_end - start, 10 * 86_400_000)
        self.assertLess(first_end - start, 11 * 86_400_000)
        self.assertEqual(second_end - first_end, 10 * 86_400_000)
        self.assertEqual(final_end - second_end, 10 * 86_400_000)
        for boundary in (first_end, second_end, final_end):
            local = datetime.fromtimestamp(boundary / 1000, JAKARTA)
            self.assertEqual((local.hour, local.minute, local.second), (0, 0, 0))
        self.assertEqual(self.config.order_limit, Decimal(8))
        self.assertEqual(self.config.max_daily_loss, Decimal(1))
        summary = read_scalping_paper_report(self.directory, now_ms=_START)
        self.assertEqual(summary["fee_bps"], "40.440000")
        self.assertEqual(summary["status"], "waiting")
        self.assertTrue(all(row["arms"] is None for row in summary["periods"]))

    def test_analysis_ignores_newer_candle_and_rejects_gaps(self):
        width = INTERVAL_MS["5m"]
        first = _CLOSE + 1 - 22 * width
        candles = [
            Candle(first + i * width, first + (i + 1) * width - 1,
                   Decimal(49050 if i == 21 else 40000 if i == 22 else 49000))
            for i in range(23)
        ]
        self.assertEqual(_confirmed_analysis(candles, "5m", _CLOSE).signal, "BUY")
        candles[4] = candles[3]
        with self.assertRaises(MarketDataError):
            _confirmed_analysis(candles, "5m", _CLOSE)

    def test_five_minute_buy_requires_exact_15m_trend_but_sell_does_not(self):
        previous = _CLOSE - INTERVAL_MS["15m"]
        feed = _SignalFeed({"5m": (_CLOSE, _BUY), "15m": (previous, _BULLISH)})
        result = feed.signals(_CLOSE + 1000, _START)
        self.assertEqual(result, ((None, "HOLD"), (_CLOSE, "HOLD"), "trend_unavailable"))
        feed.confirmed["15m"] = (_CLOSE, _BEARISH)
        self.assertEqual(feed.signals(_CLOSE + 1000, _START)[1:], ((_CLOSE, "HOLD"), "trend_down"))
        feed.confirmed["15m"] = (_CLOSE, _BULLISH)
        self.assertEqual(feed.signals(_CLOSE + 1000, _START)[1:], ((_CLOSE, "BUY"), None))
        feed.confirmed.pop("15m")
        feed.confirmed["5m"] = (_CLOSE, _SELL)
        self.assertEqual(feed.signals(_CLOSE + 1000, _START)[1:], ((_CLOSE, "SELL"), None))

    async def test_observation_sends_one_quote_and_both_timeframes_to_the_store(self):
        observed = _CLOSE + 1000
        store = Mock()
        feed = _SignalFeed({"15m": (_CLOSE, _BUY), "5m": (_CLOSE, _BUY)})
        market = _quote("48999.99", "49000.01", observed)
        with (
            patch("bot.scalping_paper._now_ms", return_value=observed),
            patch.object(_SignalFeed, "refresh", AsyncMock()),
            patch("bot.scalping_paper.read_public_market", AsyncMock(return_value=market)) as book,
        ):
            await _observe_once(None, store, self.config, feed)
        book.assert_awaited_once()
        store.observe.assert_called_once_with(
            self.config, market, observed, baseline=(_CLOSE, "BUY"), scalp=(_CLOSE, "BUY"), scalp_buy_block=None,
        )
