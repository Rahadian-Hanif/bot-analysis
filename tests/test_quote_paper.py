import tempfile
import unittest
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

from bot.breakeven_model import AnalogExample, fit_move_estimator
from bot.config import Settings
from bot.forward_paper import ForwardConfig
from bot.live_exchange import MarketSnapshot
from bot.market import Candle
from bot.policy_paper import _TRIAL_FILE as _POLICY_FILE, _Trial as PolicyTrial, _write_json
from bot.quote_paper import _freeze_trial, _observe_once, _period_store, read_quote_paper_report
from bot.training_strategy import FEATURE_NAMES, SIGNAL_MS


_START = 1_800_000_000_000
_FEATURES = (1.0,) * len(FEATURE_NAMES)


def _candles(end_ms: int, last_price: str) -> list[Candle]:
    first = end_ms - 22 * SIGNAL_MS
    return [
        Candle(open_ms, open_ms + SIGNAL_MS - 1, Decimal(last_price if open_ms + SIGNAL_MS == end_ms else "49000"))
        for open_ms in range(first, end_ms, SIGNAL_MS)
    ]


def _quote(bid: str, ask: str, observed_ms: int) -> MarketSnapshot:
    return MarketSnapshot(
        bid=Decimal(bid), ask=Decimal(ask), free_base=Decimal(0), free_quote=Decimal(0),
        price_tick=Decimal("0.01"), quantity_min=Decimal("0.00001"), quantity_max=None,
        quantity_step=Decimal("0.00001"), min_notional=Decimal(5), max_notional=None,
        quote_expires_ms=observed_ms + 10_000, bid_quantity=Decimal(1), ask_quantity=Decimal(1),
    )


class QuotePaperTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.directory = Path(storage.name)
        settings = Settings(
            "BTC/USDT", "15m", Decimal(1000), Decimal(8), Decimal(250), Decimal(30), Decimal("0.03"),
            Decimal("0.004044"), Decimal("0.0011"), 30, 9, 21,
        )
        # Enough break-even examples to pass the probability gate, but losses dominate the mean.
        model = fit_move_estimator([
            AnalogExample(_START - 1000 - index, _FEATURES, Decimal(50 if index < 10 else -150))
            for index in range(25)
        ])
        self.policy = PolicyTrial(
            _START - 500, _START - 100, _START + SIGNAL_MS, _START - 10000, _START - 501,
            Decimal(2), Decimal(10), Decimal(20), settings, model,
        )
        _write_json(self.directory / _POLICY_FILE, asdict(self.policy))
        with patch("bot.quote_paper._now_ms", return_value=_START - 1):
            self.trial = _freeze_trial(self.directory)
        starts, ends = self.trial["bounds_ms"][:2]
        self.store = _period_store(self.directory, starts)
        self.config = self.store.initialize(ForwardConfig(
            starts, ends, self.policy.frozen_ms, settings.fee_rate, settings.trade_quote, settings.stop_loss,
            Decimal(1), settings.max_position_quote, settings.live_max_entry_rise_bps, 0.20, None,
        ))

    def test_frozen_periods_are_fixed_and_empty_periods_have_no_pnl(self):
        self.assertEqual(self.trial["bounds_ms"], [_START + day * 86_400_000 for day in (0, 10, 20, 30)])
        with patch("bot.quote_paper._now_ms", return_value=_START + SIGNAL_MS):
            self.assertEqual(_freeze_trial(self.directory), self.trial)
        report = read_quote_paper_report(self.directory, now_ms=_START)
        self.assertEqual(report["status"], "waiting")
        self.assertTrue(all(period["arms"] is None for period in report["periods"]))

    async def test_baseline_fills_on_bid_and_ask_while_negative_expected_net_blocks_candidate(self):
        buy = _START + SIGNAL_MS
        sell = buy + SIGNAL_MS
        buy_quote = _quote("48999.99", "49000.01", buy + 1000)
        sell_quote = _quote("48500.01", "48500.02", sell + 1000)
        with (
            patch("bot.quote_paper.fetch_candles", AsyncMock(side_effect=[_candles(buy, "49050"), _candles(sell, "48950")])),
            patch("bot.quote_paper.public_buy_features", AsyncMock(return_value=_FEATURES)),
            patch("bot.quote_paper._now_ms", side_effect=[buy + 1000, buy + 1000, sell + 1000, sell + 1000]),
            patch("bot.quote_paper.read_public_market", AsyncMock(side_effect=[buy_quote, sell_quote])),
        ):
            last = await _observe_once(None, self.store, self.config, self.policy, 0)
            await _observe_once(None, self.store, self.config, self.policy, last)

        report = self.store.report()
        fills = report["recent_fills"]
        self.assertEqual([(fill["side"], fill["price"]) for fill in fills], [
            ("SELL", "48500.01"), ("BUY", "49000.01"),
        ])
        self.assertEqual(report["arms"]["baseline"]["completed_trades"], 1)
        self.assertLess(Decimal(report["arms"]["baseline"]["realized_usdt"]), 0)
        self.assertEqual(report["arms"]["candidate"]["buys"], 0)
        self.assertEqual(report["filtered_buys"], 1)
        self.assertIn("Estimasi laba bersih", next(
            row["reason"] for row in report["recent_buy_decisions"] if row["arm"] == "candidate"
        ))
        summary = read_quote_paper_report(self.directory, now_ms=sell + 1001)
        self.assertEqual(summary["periods"][0]["quote_samples"], 2)
        self.assertIsNone(summary["periods"][1]["arms"])
        delayed = read_quote_paper_report(self.directory, now_ms=sell + 100_000)
        self.assertEqual(delayed["periods"][0]["status"], "stale")
        ended = read_quote_paper_report(self.directory, now_ms=self.config.ends_ms)
        self.assertEqual(ended["periods"][0]["status"], "incomplete")
