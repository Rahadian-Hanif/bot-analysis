import json
import os
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

import test_live_aggressive as base
import test_live_turbo
from bot import buy_selection, dahono, live_turbo, profit_live
from bot.config import Settings
from bot.live_exchange import OrderReport
from bot.live_multi import MultiWorker
from bot.live_store import LiveStore


class SelectionTests(unittest.IsolatedAsyncioTestCase):
    use = base.LiveAggressiveTests.use

    def setUp(self):
        test_live_turbo.TurboTests.setUp(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.use(patch.dict(os.environ, LIVE_MULTI_CANDIDATES="on", LIVE_DAHONO_MODE="veto",
                            DAHONO_API_KEY="test", DAHONO_NEAR_LIMIT="20", LIVE_PROFIT_LEARNING="on",
                            PROFIT_DIR=tmp.name))
        self.store = LiveStore(Path(tmp.name) / "live.db")
        self.store.initialize()
        self.store.set_settings(True, D(8), base.NOW-300000)
        for key in ("bot.live_multi.now_ms", "bot.live_worker.now_ms"):
            self.use(patch(key, return_value=self.now))
        self.names = [f"T{i}/USDT" for i in range(7)]
        self.radar["signals"] = [dict(self.radar["signals"][0], market=m) for m in self.names]
        self.use(patch("bot.live_multi.opportunity_report", return_value=self.report))
        self.use(patch.object(base.aa, "fit", return_value=self.fitted))
        self.use(patch("bot.live_multi.directory", return_value={
            m: replace(base.PAIR, market=m) for m in self.names}))
        self.use(patch("bot.live_multi.candles", return_value=base.fixtures._bars()))
        bars = [replace(b, close_time=self.signal-i*60000, open_time=self.signal-i*60000-59999,
                        high=b.close) for i,b in zip(range(5,-1,-1),base.fixtures._bars()[-6:])]
        self.minutes = self.use(patch.object(live_turbo, "_alternate_minutes", return_value=bars))
        self.book = replace(base.BOOK, quote_expires_ms=self.now+9000)
        self.read = self.use(patch("bot.live_multi.venue.read_market", return_value=self.book))
        self.ask = self.use(patch.object(dahono, "ask", return_value="approved"))
        self.worker = MultiWorker(self.store, Settings.from_env())
        self.worker.start = base.NOW-300000
        self.addAsyncCleanup(self.worker.close)
        self.arm = self.use(patch.object(self.worker.stops, "arm"))

        async def send(*args, **order):
            order["before_post"]()
            qty = order["quantity"]
            self.assertLessEqual(qty * order["price"] * D("1.01"), 6)
            return OrderReport("1", "filled", qty, qty * order["price"], D(0), D(".03"), True, True)
        self.submit = self.use(patch("bot.live_multi.venue.submit_order", side_effect=send))

    def summary(self):
        return buy_selection.report(self.store, self.now)

    def test_interrupted_check_is_not_shown_as_pending_or_offered_forever(self):
        check = buy_selection.Check(self.signal, self.names[0], "Turbo Momentum")
        self.assertTrue(check.begin(self.store, self.now, set()))
        self.assertEqual(self.summary()["recent"][0]["status"], "checking")
        later = buy_selection.report(self.store, self.now + 60_000)
        self.assertEqual(later["recent"][0]["status"], "blocked")
        self.assertEqual((later["rejected"], later["offered"], later["orders"]), (1, 0, 0))

    async def test_first_fails_second_rechecked_after_api_and_only_one_order(self):
        self.read.side_effect = [replace(self.book, free_quote=D(1)), self.book, self.book]
        await self.worker.tick(None)
        self.assertIn("USDT", self.summary()["recent"][0]["reason"])
        self.submit.assert_not_awaited()
        await self.worker.tick(None)
        self.submit.assert_awaited_once()
        self.arm.assert_awaited_once()
        self.assertEqual(self.submit.await_args.kwargs["pair"], self.names[1])
        self.assertEqual([r.kwargs["pair"] for r in self.read.await_args_list], self.names[:2]+self.names[1:2])
        self.ask.assert_awaited_once()
        s = self.summary()
        self.assertEqual([s[k] for k in ("checked","extra","orders","passed","rejected")], [2,1,1,1,1])
        self.assertIsNone(buy_selection.exclusions(self.store, self.signal))

    async def test_new_scanner_veto_during_signing_blocks_post(self):
        post = self.submit.side_effect

        async def sign(*args, **order):
            self.report["markets"] = [dict(market=self.names[0], signal="SELL")]
            return await post(*args, **order)

        self.submit.side_effect = sign
        await self.worker.tick(None)
        self.submit.assert_awaited_once()
        self.assertEqual(self.summary()["orders"], 0)
        self.assertIsNone(self.worker.ledger.snapshot().market)
        self.assertIsNone(self.worker.ledger.snapshot().pending)

    async def test_veto_during_authorization_counts_as_blocked_without_a_post(self):
        authorize = self.worker.ledger.authorize

        def change(*args):
            result = authorize(*args)
            self.report["markets"] = [dict(market=self.names[0], signal="SELL")]
            return result

        with patch.object(self.worker.ledger, "authorize", side_effect=change):
            await self.worker.tick(None)
        summary = self.summary()
        self.assertEqual([summary[k] for k in ("orders", "passed", "rejected")], [0, 0, 1])
        self.assertIsNone(self.worker.ledger.snapshot().pending)

    async def test_buy_pause_while_rechecking_scanner_blocks_post(self):
        def latest(*args):
            order = self.worker.ledger.snapshot().pending
            if order and order.submitted_ms is not None:
                self.store.set_settings(True, D(8), self.now, buy_paused=True, multi=True)
            return self.report

        with patch("bot.live_multi.opportunity_report", side_effect=latest):
            await self.worker.tick(None)
        self.assertTrue(self.store.snapshot(multi=True).buy_paused)
        self.assertEqual(self.summary()["orders"], 0)
        self.assertIsNone(self.worker.ledger.snapshot().pending)

    async def test_at_most_five_distinct_markets_preserving_sell_veto(self):
        self.minutes.return_value = []
        self.report["markets"] = [dict(market=self.names[0], signal="SELL")]
        for _ in range(7):
            await self.worker.tick(None)
        s = self.summary()
        self.assertEqual([s[k] for k in ("checked","extra","rejected","minutes")], [5,4,5,1])
        self.assertEqual([r["market"] for r in reversed(s["recent"])], self.names[1:6])
        self.assertEqual(self.minutes.await_count, 5)
        self.assertIsNone(buy_selection.exclusions(self.store, self.signal))
        self.assertEqual(buy_selection.exclusions(self.store, self.signal+60000), set())
        self.ask.assert_not_awaited()
        self.submit.assert_not_awaited()

    async def test_advisory_cannot_override_a_local_rejection(self):
        verdict = dict(admitted=False, reason=base.aa.model.EDGE_REJECTION, neighbors=15, wins=2,
                       estimate=-.003, minutes=15)
        with patch.object(base.aa.model.AdaptiveModel, "predict", return_value=verdict):
            await self.worker.tick(None)
        await self.worker.advisory
        self.submit.assert_not_awaited()
        self.assertEqual(self.summary()["recent"][0]["opinion"], "approved")
        self.assertEqual(self.summary()["recent"][0]["status"], "rejected")
        self.assertEqual(dahono.report(self.store, self.now)["local"], 0)

    async def test_weak_comparisons_can_be_sampled_but_never_buy_or_bypass_pacing(self):
        for wins, estimate in ((0, -.094), (1, -.018), (2, -.02), (4, -.06)):
            verdict = dict(admitted=False, reason=base.aa.model.EDGE_REJECTION, neighbors=15,
                           wins=wins, estimate=estimate, minutes=60)
            with patch.object(base.aa.model.AdaptiveModel, "predict", return_value=verdict):
                await self.worker.tick(None)
            await self.worker.advisory
            with closing(self.store._connect(read_only=True)) as db:
                row = db.execute("SELECT forecasts FROM multi_buy_checks ORDER BY rank DESC LIMIT 1").fetchone()
            evidence = json.loads(row[0])["advisory"]
            self.assertEqual((evidence["wins"], evidence["estimate"]), (wins, estimate))
        self.ask.assert_awaited_once()
        self.assertTrue(self.ask.await_args.kwargs["advisory"])
        data = self.ask.await_args.args[1]
        self.assertFalse(set(data) & {"estimate", "wins", "neighbors", "free_quote", "advisory"})
        self.assertEqual(self.summary()["offered"], 4)
        self.assertEqual(self.summary()["rejected"], 4)
        self.assertEqual(dahono.report(self.store, self.now)["calls"], 1)
        self.assertEqual(self.summary()["orders"], 0)
        self.submit.assert_not_awaited()

    async def test_advisory_still_requires_complete_valid_edge_rejection_and_low_cost(self):
        base_verdict = dict(admitted=False, reason=base.aa.model.EDGE_REJECTION,
                            neighbors=15, wins=1, estimate=-.09, minutes=30)
        for changes in (dict(neighbors=14), dict(estimate=float("nan")), dict(wins=-1),
                        dict(reason="Veto SELL"), {}):
            if not changes:
                self.read.return_value = replace(self.book, bid=D(".95"))
            with patch.object(base.aa.model.AdaptiveModel, "predict", return_value=dict(base_verdict, **changes)):
                await self.worker.tick(None)
        self.assertEqual(self.summary()["checked"], 5)
        self.assertEqual(self.summary()["offered"], 0)
        self.assertIsNone(self.worker.advisory)
        self.ask.assert_not_awaited()
        self.submit.assert_not_awaited()

    async def test_second_pass_failure_after_final_timeout_excluded_from_advisory(self):
        self.ask.side_effect = TimeoutError
        original = base.aa.model.AdaptiveModel.predict
        def decide(estimator, *args, **kwargs):
            if self.ask.await_count:
                return dict(admitted=False, reason=base.aa.model.EDGE_REJECTION,
                            neighbors=15, wins=0, estimate=-.1, minutes=30)
            return original(estimator, *args, **kwargs)
        with patch.object(base.aa.model.AdaptiveModel, "predict", new=decide):
            await self.worker.tick(None)
        self.ask.assert_awaited_once()
        self.assertIsNone(self.worker.advisory)
        self.assertEqual(self.summary()["offered"], 0)
        self.assertEqual(self.summary()["rejected"], 1)
        self.submit.assert_not_awaited()

    async def test_approved_candidate_removed_during_review_is_never_replaced_on_same_call(self):
        async def change(*args):
            self.radar["signals"].pop(0)
            return "approved"
        self.ask.side_effect = change
        await self.worker.tick(None)
        self.submit.assert_not_awaited()
        self.assertEqual(self.summary()["recent"][0]["stage"], "Verifikasi ulang")

    async def test_pending_verdict_stops_minute_even_when_more_pairs_available(self):
        with patch.object(dahono, "review", return_value="pending"):
            for _ in range(3):
                await self.worker.tick(None)
        self.assertEqual(self.summary()["checked"], 1)
        self.assertEqual(self.summary()["recent"][0]["status"], "blocked")
        self.submit.assert_not_awaited()

    async def test_validated_three_minute_veto_does_not_call_final_review(self):
        frame = dict(observed=self.now, quotes={"1m": {}, "5m": {}}, models={"1m":dict(cutoff=self.signal)})
        weak = dict(n=100, p=.01, net=-.01, validated=True, veto=True)
        with (patch.object(profit_live, "load", return_value=frame),
              patch.object(profit_live, "estimate", return_value=None),
              patch.object(profit_live.turbo_forecast, "score", return_value={"m3":weak,"m5":None})):
            await self.worker.tick(None)
        self.ask.assert_not_awaited()
        self.submit.assert_not_awaited()
        self.assertEqual(self.summary()["recent"][0]["m3"], weak)
        self.assertEqual(self.summary()["recent"][0]["stage"], "Prediksi")
