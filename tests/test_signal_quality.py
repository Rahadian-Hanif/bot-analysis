import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from bot.config import INTERVAL_MS
from bot.live_store import LiveDecision, LiveStore
from bot.signal_quality import signal_quality
from bot.store import PaperState, initialize, record_decision


WIDTH = INTERVAL_MS["15m"]
START = 1_750_000_000_000
ZERO = Decimal(0)
BALANCE = Decimal(100)


class SignalQualityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        directory = Path(temp.name)
        self.paper = str(directory / "paper.db")
        self.live = LiveStore(directory / "live.db")
        self.live.initialize()
        initialize(self.paper, BALANCE, "BTC/USDT", "15m")
        self.previous_open = None

    def candle(self, index, price, signal="HOLD", action="HOLD", reason="fixture"):
        opened = START + index * WIDTH
        closed = opened + WIDTH - 1
        self.assertTrue(record_decision(
            self.paper, self.previous_open, PaperState(BALANCE, ZERO, ZERO, opened, None, None),
            candle_close=closed, price=Decimal(price), signal=signal, action=action, reason=reason,
            equity=BALANCE, fill_price=None, fill_quantity=None, fee=None,
        ))
        self.previous_open = opened
        return closed

    def test_scores_gross_directional_returns_including_a_skipped_buy(self):
        buy_close = self.candle(0, "100", signal="BUY", reason="daily_loss")
        sell_close = self.candle(1, "110", signal="SELL", action="SELL")
        for index, price in enumerate(("100", "120", "99", "90", "106", "105"), start=2):
            self.candle(index, price)
        self.live.record_decision(LiveDecision(buy_close, "BUY", "SKIP", "Batas rugi harian tercapai."))

        report = signal_quality(self.paper, self.live)
        sell, buy = report["signals"]
        self.assertEqual((report["symbol"], report["interval"], report["horizons"]), ("BTC/USDT", "15m", [1, 3, 6]))
        self.assertEqual((report["window_start_ms"], report["window_end_ms"]), (buy_close, buy_close + 7 * WIDTH))
        self.assertEqual(report["signal_count"], 2)
        self.assertEqual((buy["paper_action"], buy["paper_reason"], buy["live_action"]), ("HOLD", "daily_loss", "SKIP"))
        self.assertEqual(buy["live_reason"], "Batas rugi harian tercapai.")
        self.assertEqual({key: item["return_pct"] for key, item in buy["outcomes"].items()}, {"1": "10", "3": "20", "6": "6"})
        self.assertEqual(sell["candle_close"], sell_close)
        self.assertIsNone(sell["live_action"])
        self.assertEqual(sell["outcomes"]["3"], {"status": "measured", "return_pct": "10"})
        self.assertEqual(report["stats"]["BUY"]["6"], {"samples": 1, "favorable": 1, "average_return_pct": "6"})

    def test_a_gap_is_ambiguous_even_when_the_target_price_is_recorded(self):
        self.candle(0, "100", signal="BUY")
        self.candle(1, "101")
        self.candle(3, "103", signal="SELL")

        report = signal_quality(self.paper, self.live)
        sell, buy = report["signals"]
        self.assertEqual(buy["outcomes"]["1"], {"status": "measured", "return_pct": "1"})
        self.assertEqual(buy["outcomes"]["3"], {"status": "gap", "return_pct": None})
        self.assertEqual(buy["outcomes"]["6"], {"status": "gap", "return_pct": None})
        self.assertEqual(sell["outcomes"]["1"], {"status": "pending", "return_pct": None})
        self.assertEqual(report["stats"]["BUY"]["3"], {"samples": 0, "favorable": 0, "average_return_pct": None})

    def test_invalid_price_keeps_horizon_unknown_and_flat_price_is_neutral(self):
        self.candle(0, "100", signal="BUY")
        self.candle(1, "NaN")
        self.candle(2, "103", signal="SELL")
        self.candle(3, "103")

        report = signal_quality(self.paper, self.live)
        sell, buy = report["signals"]
        self.assertEqual(buy["outcomes"]["1"], {"status": "unavailable", "return_pct": None})
        self.assertEqual(buy["outcomes"]["3"], {"status": "measured", "return_pct": "3"})
        self.assertEqual(Decimal(sell["outcomes"]["1"]["return_pct"]), ZERO)
        self.assertEqual(report["stats"]["SELL"]["1"], {"samples": 1, "favorable": 0, "average_return_pct": "0"})

    def test_empty_reports_and_truncated_windows_preserve_available_data(self):
        empty = signal_quality(self.paper, self.live)
        self.assertEqual(empty["signals"], [])
        self.assertIsNone(empty["window_start_ms"])
        self.assertIsNone(empty["window_end_ms"])
        self.candle(0, "100", signal="BUY")
        close = self.candle(1, "99", signal="SELL")
        latest = self.candle(2, "100", signal="BUY")
        missing = str(Path(self.paper).with_name("not-created.db"))

        with patch("bot.signal_quality._MAX_CANDLES", 2), patch("bot.signal_quality._MAX_SIGNAL_ROWS", 1):
            report = signal_quality(self.paper, LiveStore(missing))

        self.assertTrue(report["history_truncated"])
        self.assertFalse(report["live_history_available"])
        self.assertFalse(Path(missing).exists())
        self.assertEqual((report["window_start_ms"], report["window_end_ms"]), (close, latest))
        self.assertEqual(report["signal_count"], 2)
        self.assertEqual([signal["candle_close"] for signal in report["signals"]], [latest])
        self.assertLess(Decimal(report["stats"]["SELL"]["1"]["average_return_pct"]), ZERO)
