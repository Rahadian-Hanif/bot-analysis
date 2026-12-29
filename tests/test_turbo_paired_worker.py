"""Turbo decisions with a disposable ledger, simulated quotes and no network."""

import os
import unittest
from dataclasses import replace
from decimal import Decimal
from unittest.mock import patch

import test_buy_selection
import test_live_aggressive as base
from bot import live_turbo, profit_live, turbo_pair
from bot.profit_model import bucket


class PairedWorkerTests(unittest.IsolatedAsyncioTestCase):
    use = base.LiveAggressiveTests.use
    summary = test_buy_selection.SelectionTests.summary

    def setUp(self):
        self.use(patch.dict(os.environ, LIVE_TURBO_PAIRED="on"))
        test_buy_selection.SelectionTests.setUp(self)
        # Isolate final reviews. A rejected candidate may otherwise get an advisory call.
        self.use(patch.dict(os.environ, DAHONO_NEAR_LIMIT="0"))
        self.legacy = self.use(patch.object(base.aa, "fit", side_effect=AssertionError("Legacy Turbo gate")))
        self.cell = bucket(1., 3., float(10000 * (self.book.ask / self.book.bid - 1)))
        models = {
            key: dict(cutoff=self.signal, ready=True, validated=True, prior=.02,
                      cells={self.cell: dict(n=90, p=.6, net=.01, weak=False, confirmed=True)})
            for key in ("3m", "1m")
        }
        self.frame = dict(observed=self.now, fitted=self.signal, models=models, quotes={"1m": {}, "5m": {}})
        self.use(patch.object(profit_live, "load", return_value=self.frame))
        self.fit = self.use(patch.object(turbo_pair, "fit", return_value=self.model()))

    def model(self, net3=.12, net5=.16, count=15):
        # Same 1m momentum, volume and spread as the verified test candle and book.
        samples = tuple(
            turbo_pair.Sample(f"PAST{i}/USDT", self.signal - (10 + i) * 60000, live_turbo.BREAKOUT,
                              self.cell, 110., net3, net5, True, observed=self.signal-(10+i)*60000+1000,
                              measured=self.signal-(5+i)*60000+1000)
            for i in range(count)
        )
        return turbo_pair.PairModel(self.signal, samples)

    async def test_paired_entry_rechecks_and_respects_risk_cap(self):
        await self.worker.tick(None)
        self.legacy.assert_not_called()
        self.fit.assert_called()
        self.ask.assert_awaited_once()
        self.assertEqual(self.ask.await_args.args[1]["forecast_minutes"], 5)
        self.assertEqual(self.read.await_count, 2)
        self.submit.assert_awaited_once()
        self.arm.assert_awaited_once()
        order = self.submit.await_args.kwargs
        self.assertLessEqual(order["price"] * order["quantity"] * Decimal("1.01"), 6)
        report = self.worker.ledger.report(self.now)
        self.assertEqual(report["max_hold_minutes"], 5)
        self.assertEqual(report["orders"][0]["prediction"]["horizon_minutes"], 5)
        self.assertEqual(self.summary()["orders"], 1)

    async def assert_no_entry(self, fitted):
        self.fit.return_value = fitted
        await self.worker.tick(None)
        self.fit.assert_called()
        self.legacy.assert_not_called()
        self.ask.assert_not_awaited()
        self.submit.assert_not_awaited()

    async def test_stale_feed_does_not_fall_back(self):
        await self.assert_no_entry(None)

    async def test_expired_comparables_never_reach_final_review(self):
        model = self.model()
        samples = tuple(replace(s, signal=s.signal-420000, observed=s.observed-420000,
                                measured=s.measured-420000) for s in model.samples)
        await self.assert_no_entry(replace(model, samples=samples))

    async def test_insufficient_pairs_do_not_fall_back(self):
        await self.assert_no_entry(self.model(count=14))

    async def test_negative_three_minute_prediction_cannot_buy(self):
        await self.assert_no_entry(self.model(net3=-.05))

    async def test_negative_five_minute_prediction_cannot_buy(self):
        await self.assert_no_entry(self.model(net5=-.05))

    async def test_stale_profit_frame_never_reaches_final_review(self):
        self.frame["observed"] = self.now - 15001
        await self.worker.tick(None)
        self.ask.assert_not_awaited()
        self.submit.assert_not_awaited()

    async def test_validated_veto_remains_in_force(self):
        self.frame["models"]["3m"]["cells"][self.cell].update(weak=True, net=-.02, p=.01)
        await self.worker.tick(None)
        self.ask.assert_not_awaited()
        self.submit.assert_not_awaited()

    async def test_paired_model_cannot_override_sell_or_negative_trend(self):
        self.report["markets"] = [dict(market=self.names[0], signal="SELL")]
        falling = base.fixtures._bars([110] * 65 + [100] * 34 + [101])
        with patch("bot.live_multi.candles", return_value=falling):
            await self.worker.tick(None)
        self.assertEqual(self.read.await_args.kwargs["pair"], self.names[1])
        self.ask.assert_not_awaited()
        self.submit.assert_not_awaited()

    async def test_spot_permission_lost_during_review(self):
        self.read.side_effect = [self.book, replace(self.book, account_can_trade=False)]
        await self.worker.tick(None)
        self.ask.assert_awaited_once()
        self.assertEqual(self.read.await_count, 2)
        self.submit.assert_not_awaited()

    async def test_pause_during_review_prevents_reservation(self):
        async def pause(*args, **kwargs):
            self.store.set_settings(True, Decimal(8), self.now, buy_paused=True, multi=True)
            return "approved"

        self.ask.side_effect = pause
        await self.worker.tick(None)
        self.ask.assert_awaited_once()
        self.assertTrue(self.store.snapshot(multi=True).buy_paused)
        self.assertEqual(self.summary()["orders"], 0)
        self.submit.assert_not_awaited()

    async def test_final_veto_survives_positive_paired_model(self):
        self.ask.return_value = "veto"
        await self.worker.tick(None)
        self.ask.assert_awaited_once()
        self.assertEqual(self.summary()["recent"][0]["stage"], "DeepSeek")
        self.submit.assert_not_awaited()
