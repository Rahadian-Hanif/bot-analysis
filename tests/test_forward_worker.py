import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch

from bot.config import INTERVAL_MS, Settings
from bot.forward_worker import _fresh_signal, observe_once
from bot.forward_paper import ForwardConfig
from bot.live_exchange import MarketSnapshot
from bot.training_model import BuyScore


_SIGNAL_CLOSE = (1_800_000_000_000 // INTERVAL_MS["15m"]) * INTERVAL_MS["15m"] - 1
_CONFIG = ForwardConfig(
    started_ms=_SIGNAL_CLOSE - 10_000, ends_ms=_SIGNAL_CLOSE + 120_000,
    model_generated_ms=_SIGNAL_CLOSE - 100_000, fee_rate=Decimal("0.004044"), order_limit=Decimal("8"),
    stop_loss=Decimal("0.03"), max_daily_loss=Decimal("30"), max_position=Decimal("250"),
    max_rise_bps=Decimal("120"), cutoff=0.5, model=BuyScore((0.0,), (1.0,), (1.0,), 0.0),
)


def _source(signal="BUY"):
    return {"symbol": "BTC/USDT", "interval": "15m", "latest_decision": {"signal": signal, "candle_close": _SIGNAL_CLOSE}}


class ForwardWorkerTests(unittest.IsolatedAsyncioTestCase):
    def test_ignores_replayed_old_and_prestart_signals(self):
        for started, cursor, now in (
            (_SIGNAL_CLOSE + 1, None, _SIGNAL_CLOSE + 1),
            (_CONFIG.started_ms, _SIGNAL_CLOSE, _SIGNAL_CLOSE + 1),
            (_CONFIG.started_ms, None, _SIGNAL_CLOSE + 60_001),
        ):
            self.assertEqual(_fresh_signal(_source(), started_ms=started, last_signal_ms=cursor, now_ms=now), (None, "HOLD"))
        self.assertEqual(_fresh_signal(
            _source("SELL"), started_ms=_CONFIG.started_ms, last_signal_ms=None, now_ms=_SIGNAL_CLOSE + 1,
        ), (_SIGNAL_CLOSE, "SELL"))

    async def test_feature_failure_retains_shared_buy_opportunity_with_missing_candidate_score(self):
        now = _SIGNAL_CLOSE + 1_000
        store = Mock()
        store.last_signal_ms.return_value = None
        price = Decimal("100000")
        market = MarketSnapshot(
            bid=price, ask=price, free_base=Decimal(0), free_quote=Decimal(0), price_tick=Decimal("0.01"),
            quantity_min=Decimal("0.00001"), quantity_step=Decimal("0.00001"), min_notional=Decimal("1"),
            quantity_max=None, max_notional=None, quote_expires_ms=now + 1_000,
        )
        client = Mock()
        settings = Mock(spec=Settings)
        with (
            patch("bot.forward_worker._now_ms", return_value=now),
            patch("bot.forward_worker.read_status", return_value=_source()) as status,
            patch("bot.forward_worker.public_buy_features", AsyncMock(side_effect=ValueError)),
            patch("bot.forward_worker.read_public_market", AsyncMock(return_value=market)) as public_market,
            self.assertLogs("bot.forward_worker", level="WARNING"),
        ):
            self.assertTrue(await observe_once(client, settings, store, _CONFIG, paper_path="fixture.db"))
        status.assert_called_once_with("fixture.db")
        public_market.assert_awaited_once_with(client)
        store.apply_market.assert_called_once_with(market, now, signal_ms=_SIGNAL_CLOSE, signal="BUY", score=None)
