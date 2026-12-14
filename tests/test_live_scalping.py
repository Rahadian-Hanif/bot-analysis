import os
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

from bot.config import INTERVAL_MS, Settings
from bot.live_exchange import MarketSnapshot
from bot.live_scalping import ScalpingLiveWorker, _day
from bot.live_store import LiveDecision, LiveStore
from bot.live_worker import _position
from bot.scalping_ai_live_data import ScalpingFeatures
from bot.scalping_store import MAX_HOLD_MINUTES


_CLOSE = 1_700_001_000_000 // INTERVAL_MS["5m"] * INTERVAL_MS["5m"] - 1
_ZERO = Decimal(0)


class LiveScalpingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = LiveStore(Path(directory.name) / "live.db")
        self.store.initialize()
        self.store.set_settings(True, Decimal(20), _CLOSE - 1_000, max_daily_buy_orders=15)
        self.store.start_day(_day(_CLOSE + 1_000), _ZERO)
        with patch.dict(os.environ, {}, clear=True):
            self.settings = Settings.from_env()
        self.market = MarketSnapshot(
            bid=Decimal("49999.99"), ask=Decimal("50000"), free_base=_ZERO, free_quote=Decimal(200),
            price_tick=Decimal("0.01"), quantity_min=Decimal("0.00001"), quantity_max=None,
            quantity_step=Decimal("0.00001"), min_notional=Decimal(5), max_notional=None,
            quote_expires_ms=_CLOSE + 2_000_000, bid_quantity=Decimal(1), ask_quantity=Decimal(1),
        )

    def _claim_buy(self, close=_CLOSE, *, quantity=Decimal("0.00015"), scalp=True):
        state = self.store.snapshot()
        return self.store.claim_order(
            side="BUY", candle_close=close, created_ms=close + 1000, price=self.market.ask, quantity=quantity,
            expected_revision=state.revision, expected_position=_position(state),
            decision=LiveDecision(close, "BUY", "BUY", "Fixture"),
            scalping_features=ScalpingFeatures(close, close + 500, (1., 2., 3., 0., 5.)) if scalp else None,
        )

    def _fill(self, order, *, executed=None, venue_id=None):
        filled = order.quantity if executed is None else executed
        self.store.settle_order(
            order.client_id, order_id=(venue_id or order.client_id) if filled else None,
            status="filled" if filled == order.quantity else "expired",
            executed_qty=filled, executed_quote=filled * order.price, commission_base=_ZERO, commission_quote=_ZERO,
            last_fill_ms=order.created_ms + 500 if filled else None,
        )

    def _close(self, after):
        state = self.store.snapshot()
        close = after + 2_000
        sale = self.store.claim_order(
            side="SELL", candle_close=close, created_ms=close, price=self.market.ask, quantity=state.quantity,
            expected_revision=state.revision, expected_position=_position(state),
        )
        self._fill(sale)

    def test_scalp_reservation_enforces_eight_usdt_one_position_and_two_filled_buys(self):
        self.assertIsNone(self._claim_buy(quantity=Decimal("0.00016")))
        first = self._claim_buy()
        self.assertIsNotNone(first)
        self._fill(first)
        self.assertIsNone(self._claim_buy(_CLOSE + INTERVAL_MS["5m"]))
        self._close(_CLOSE)
        second = self._claim_buy(_CLOSE + INTERVAL_MS["5m"])
        self.assertIsNotNone(second)
        self._fill(second)
        self._close(_CLOSE + INTERVAL_MS["5m"])
        self.assertIsNone(self._claim_buy(_CLOSE + 2 * INTERVAL_MS["5m"]))

    async def test_legacy_open_position_uses_only_sma_executor(self):
        self._fill(self._claim_buy(scalp=False))
        state = self.store.snapshot()
        market = replace(self.market, free_base=state.quantity)
        worker = ScalpingLiveWorker(self.store, self.settings, collect=True)
        with patch("bot.live_scalping.LiveWorker.trade_candle", new_callable=AsyncMock) as baseline:
            await worker.trade_candle(None, None, state, market)
        baseline.assert_awaited_once_with(None, None, state, market)
        self.assertIsNone(self.store.scalping_entry())

    async def test_disabling_pilot_keeps_owned_overdue_exit_and_retries_after_zero_fill(self):
        buy = self._claim_buy()
        self._fill(buy)
        state = self.store.snapshot()
        self.assertEqual(self.store.scalping_entry().opened_ms, buy.created_ms + 500)
        clock = buy.created_ms + 500 + MAX_HOLD_MINUTES * 60_000
        worker = ScalpingLiveWorker(self.store, self.settings, collect=False)
        market = replace(self.market, free_base=state.quantity)
        with (
            patch("bot.live_scalping.now_ms", side_effect=lambda: clock),
            patch("bot.live_worker.now_ms", side_effect=lambda: clock),
            patch.object(worker, "send", new_callable=AsyncMock) as send,
        ):
            await worker.trade_candle(None, None, state, market)
            first_sell = self.store.pending_order()
            self.assertIsNotNone(first_sell)
            self.assertEqual(first_sell.side, "SELL")
            self._fill(first_sell, executed=_ZERO)
            clock += 15_000
            await worker.trade_candle(None, None, self.store.snapshot(), market)
            second_sell = self.store.pending_order()
            self.assertNotEqual(first_sell.client_id, second_sell.client_id)
            self._fill(second_sell)
        self.assertEqual(send.await_count, 2)
        self.assertTrue(self.store.scalping_entry().has_sell)
        self.assertEqual(self.store.scalping_entry().remaining_qty, Decimal("0.00001"))
        self.assertIn("15 menit", self.store.recent_decisions()[0].reason)

    async def test_overdue_exit_does_not_reserve_from_expired_book(self):
        buy = self._claim_buy()
        self._fill(buy)
        state = self.store.snapshot()
        clock = buy.created_ms + 500 + MAX_HOLD_MINUTES * 60_000
        worker = ScalpingLiveWorker(self.store, self.settings, collect=False)
        market = replace(self.market, free_base=state.quantity, quote_expires_ms=clock)
        with (
            patch("bot.live_scalping.now_ms", return_value=clock),
            patch("bot.live_worker.now_ms", return_value=clock),
            patch.object(worker, "send", new_callable=AsyncMock) as send,
        ):
            await worker.trade_candle(None, None, state, market)
        send.assert_not_called()
        self.assertIsNone(self.store.pending_order())
