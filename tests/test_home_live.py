"""Full Turbo path against synthetic quotes, disposable ledgers and mocked exchange I/O."""

import json
import os
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from unittest.mock import patch

import test_adaptive_aggressive_model as fixtures
import test_turbo_exit as exits
import test_turbo_paired_worker as base
from bot import home_live, home_model, home_quotes, live_exchange, profit_evaluation, profit_live
from bot.turbo_pair import fit as fit_paired


class HomeLiveTests(unittest.IsolatedAsyncioTestCase):
    use = base.PairedWorkerTests.use
    model = base.PairedWorkerTests.model
    summary = base.PairedWorkerTests.summary

    def setUp(self):
        self.use(patch.dict(os.environ, LIVE_HOME_CONTINUATION="additional", LIVE_HOME_EXIT="tighten",
                            LIVE_TURBO_ADAPTIVE_EXIT="on"))
        base.PairedWorkerTests.setUp(self)
        self.features = home_model.features(fixtures._bars(), 1., 3.)
        self.set_model()

    def set_model(self, *, count=48, aligned=True, value=.12, old=-.04, lag=0, delay=1000):
        rows = []
        for i in range(count):
            stamp = self.signal - (i+1)*600000 - lag
            x = dict(self.features, close_ms=(stamp+1)//300_000*300_000-1)
            rows.append(dict(market=f"P{i%18}/USDT", features=x, cost_bps=110., aligned=aligned,
                             signal=stamp, observed=stamp+delay, measured=stamp+delay+300_000, net3=value, net5=value))
        self.home = home_model.fit(rows, self.signal)
        self.fit.return_value = replace(self.model(old, old), home=self.home)

    def record(self):
        with closing(self.store._connect(read_only=True)) as db:
            row = db.execute("SELECT forecasts FROM multi_buy_checks ORDER BY signal DESC LIMIT 1").fetchone()
            return json.loads(row[0])

    async def test_strong_continuation_replaces_only_paired_veto(self):
        await self.worker.tick(None)
        self.ask.assert_awaited_once()
        self.arm.assert_awaited_once()
        self.submit.assert_awaited_once()
        self.assertEqual(self.read.await_count, 2)
        order = self.submit.await_args.kwargs
        self.assertLessEqual(order["price"] * order["quantity"] * Decimal("1.01"), 6)
        scores = self.record()
        self.assertFalse(scores["paired"]["passed"])
        self.assertTrue(scores["home"]["extra"])
        self.assertEqual(scores["home"]["features"]["phase"], "continuation")
        self.assertEqual(scores["home"]["observed_ms"], self.now)
        self.assertEqual(scores["home"]["ask"], str(self.book.ask))
        self.assertNotIn("free_quote", scores["home"])
        with closing(self.store._connect(read_only=True)) as db:
            self.assertEqual(tuple(db.execute("SELECT extra,adverse FROM multi_home_entries").fetchone()), (1,0))
        with patch.object(home_quotes, "live_database_path", return_value=self.store.path):
            batch = home_quotes.decisions(self.signal, self.now, self.worker.settings)
        self.assertEqual(len(batch), 1)
        self.assertTrue(batch[0]["extra"])

    async def test_gate_remains_closed_with_legacy_only_or_sparse_or_negative_samples(self):
        for cfg in (dict(aligned=False), dict(count=29), dict(value=-.04), dict(lag=1800000)):
            self.set_model(**cfg)
            candidate = self.fit.return_value
            self.assertFalse(home_live._strong(candidate.home.predict(self.names[0], self.features, 110.)))
        self.set_model(count=29)
        await self.worker.tick(None)
        self.submit.assert_not_awaited()
        self.ask.assert_not_awaited()
        self.assertFalse(self.record()["home"]["extra"])

    async def test_preserves_normal_buy_when_warming_up(self):
        self.set_model(count=0, old=.12)
        await self.worker.tick(None)
        self.submit.assert_awaited_once()
        self.assertFalse(self.record()["home"]["extra"])

    async def test_empty_history_collects_quotes_without_buying(self):
        profit_evaluation.initialize(self.signal, self.worker.settings)
        self.fit.side_effect = fit_paired
        await self.worker.tick(None)
        self.ask.assert_not_awaited()
        self.submit.assert_not_awaited()
        with patch.object(home_quotes, "live_database_path", return_value=self.store.path):
            quotes = home_quotes.decisions(self.signal, self.now, self.worker.settings)
        self.assertEqual(len(quotes), 1)
        self.assertEqual(self.record()["paired"]["n"], 0)
        self.assertFalse(quotes[0]["prediction"]["ready"])

    async def test_independent_veto_survives(self):
        self.frame["models"]["1m"]["cells"][self.cell].update(weak=True, confirmed=True)
        await self.worker.tick(None)
        self.ask.assert_not_awaited()
        self.submit.assert_not_awaited()
        self.assertFalse(self.record()["home"]["extra"])

    async def test_missing_second_model_prohibits_extra(self):
        self.frame["models"]["3m"]["validated"] = False
        await self.worker.tick(None)
        self.submit.assert_not_awaited()
        self.assertFalse(self.record()["home"]["extra"])

    async def test_deepseek_veto_remains_binding(self):
        self.ask.return_value = "veto"
        await self.worker.tick(None)
        self.ask.assert_awaited_once()
        self.submit.assert_not_awaited()
        self.assertTrue(self.record()["home"]["extra"])

    async def test_stale_ask_on_recheck_stops_buy(self):
        self.read.side_effect = [self.book, replace(self.book, quote_expires_ms=self.now)]
        await self.worker.tick(None)
        self.ask.assert_awaited_once()
        self.submit.assert_not_awaited()

    async def test_home_expires_between_signal_and_verification(self):
        self.set_model(lag=420_000)
        await self.worker.tick(None)
        self.assertIsNone(self.worker.ledger.snapshot().market)
        self.submit.assert_not_awaited()
        self.ask.assert_not_awaited()
        self.assertFalse(self.record()["home"]["extra"])

    async def test_fresh_distant_match_outside_selected_fifteen_cannot_buy(self):
        self.set_model(lag=48*3600000)
        rows = self.home.evidence(self.names[0], self.features, 110.)
        fresh = self.signal-600000
        rows.append(dict(rows[0], signal=fresh, observed=fresh+1000, measured=fresh+301000,
                         market="OTHER/USDT", features=dict(self.features, close_ms=fresh-60000, volume=4.)))
        self.fit.return_value = replace(self.fit.return_value, home=home_model.fit(rows, self.signal))
        await self.worker.tick(None)
        self.assertTrue(self.record()["home"]["prediction"]["ready"])
        self.assertFalse(self.record()["home"]["extra"])
        self.submit.assert_not_awaited()

    async def test_turbo_expires_during_authorization(self):
        self.set_model(count=0, old=.12)
        model = self.fit.return_value
        samples = tuple(replace(s, signal=s.signal-420000, observed=s.observed-418999,
                                measured=s.measured-418999) for s in model.samples)
        self.fit.return_value = replace(model, samples=samples)
        await self.check_delayed_authorization()

    async def test_home_still_valid_at_twelve_minutes(self):
        self.set_model(lag=420_000, delay=2001)
        await self.worker.tick(None)
        self.assertEqual(self.worker.ledger.snapshot().market, self.names[0])

    async def test_home_expires_during_authorization(self):
        self.set_model(lag=420_000, delay=2001)
        await self.check_delayed_authorization()

    async def test_home_expired_at_reservation_rolls_back(self):
        self.set_model(lag=420_000, delay=2001)
        reserve = self.worker.ledger.reserve

        def delayed(now, *args, **kwargs):
            return reserve(now+1, *args, **kwargs)

        with patch.object(self.worker.ledger, "reserve", side_effect=delayed), self.assertRaises(ValueError):
            await self.worker.tick(None)
        self.assertIsNone(self.worker.ledger.snapshot().last_signal_ms)
        self.submit.assert_not_awaited()

    async def test_delayed_commit_expires_model_before_post(self):
        self.frame["observed"] = self.now - 14999
        await self.check_delayed_authorization()

    async def check_delayed_authorization(self):
        authorize = self.worker.ledger.authorize
        def delayed(*args):
            result = authorize(*args)
            self.use(patch("bot.live_multi.now_ms", return_value=self.now+2))
            return result
        with patch.object(self.worker.ledger, "authorize", side_effect=delayed):
            await self.worker.tick(None)
        self.ask.assert_awaited_once()
        self.submit.assert_awaited_once()
        self.assertIsNone(self.worker.ledger.snapshot().market)
        self.assertIsNone(self.worker.ledger.snapshot().pending)
        self.arm.assert_awaited_once()
        with closing(self.store._connect(read_only=True)) as db:
            order = db.execute("SELECT client_id,status,submitted_ms FROM multi_orders").fetchone()
        report = self.summary()
        self.assertEqual(report["orders"], 0)
        self.assertEqual(report["recent"][0]["status"], "blocked")
        self.assertIn("sebelum dikirim", report["recent"][0]["reason"])
        self.assertEqual((order["status"], order["submitted_ms"]), ("rejected", None))
        self.assertEqual(self.worker.ledger.authorize(order["client_id"], self.now+2), "in_flight")

    async def test_exchange_rejection_still_counts_as_submitted(self):
        async def reject(*args, **order):
            order["before_post"]()
            raise live_exchange.OrderRejected("Ditolak bursa.")

        self.submit.side_effect = reject
        await self.worker.tick(None)
        report = self.summary()
        self.assertEqual(report["orders"], 1)
        self.assertEqual(report["recent"][0]["status"], "submitted")
        self.assertEqual(report["recent"][0]["order_status"], "rejected")

    async def test_failure_before_authorization_cannot_clear_another_senders_order(self):
        async def signing_failed(*args, **order):
            self.assertEqual(self.worker.ledger.authorize(order["client_id"], self.now), "allowed")
            raise live_exchange.OrderNotSent("Gagal menandatangani order.")

        self.submit.side_effect = signing_failed
        await self.worker.tick(None)
        pending = self.worker.ledger.snapshot().pending
        self.assertIsNotNone(pending)
        self.assertEqual(pending.submitted_ms, self.now)
        self.assertEqual(self.worker.ledger.authorize(pending.client_id, self.now), "in_flight")

    async def test_quote_is_replaced_with_final_decision_price(self):
        fresh = replace(self.book, ask=self.book.ask+Decimal(".0001"))
        self.read.side_effect = [self.book, fresh]
        await self.worker.tick(None)
        self.ask.assert_awaited_once()
        self.assertEqual(self.record()["home"]["ask"], str(fresh.ask))

    async def test_no_activation_when_legacy_downside_exceeds_limit(self):
        self.set_model(old=-.40)
        await self.worker.tick(None)
        self.submit.assert_not_awaited()
        self.assertFalse(self.record()["home"]["extra"])

    async def test_additional_route_does_not_bypass_trend_or_sell(self):
        bearish = fixtures._bars([100]*99+[99])
        with patch("bot.live_multi.candles", return_value=bearish):
            await self.worker.tick(None)
        self.submit.assert_not_awaited()
        self.assertFalse(self.record()["home"]["extra"])
        self.assertNotIn("paired", self.record())

    def test_bonus_never_bypasses_infeasible_market_or_veto(self):
        frame = self.frame
        frame["home_ranker"] = self.home
        rows = [dict(market=name, change_1m_pct=1., volume_1m_ratio=3.) for name in self.names[:2]]
        for row in rows:
            frame["quotes"]["1m"][row["market"]] = dict(signal=self.signal, stamp=self.now, expires=self.now+1000,
                feasible=True, cost=110., tick=0., score=dict(net=.02, veto=False))
        with patch.object(self.home, "priority", side_effect=lambda name,*_: int(name == self.names[1])):
            ordered = lambda: profit_live.order(rows, frame, "1m", self.signal, self.now)
            self.assertEqual(ordered(), rows[::-1])
            candidate = frame["quotes"]["1m"][self.names[1]]
            candidate["score"]["veto"] = True
            self.assertEqual(ordered(), rows)
            frame["quotes"]["1m"][self.names[0]]["score"] = None
            self.assertEqual(ordered(), rows)
            candidate["m3"] = candidate["score"]
            candidate["score"] = None
            self.assertEqual(ordered(), rows)
            candidate["score"] = candidate.pop("m3")
            candidate["score"]["veto"] = False
            candidate["feasible"] = False
            self.assertEqual(ordered(), rows)


class RecoveryFixture:
    buy = exits.ExitTests.buy
    enable = exits.ExitTests.enable
    quote = exits.ExitTests.quote

    def setUp(self):
        self.enable(patch.dict(os.environ, LIVE_HOME_CONTINUATION="additional", LIVE_HOME_EXIT="tighten"))
        def with_prediction(prediction):
            return exits.ExitTests.buy(self, dict(prediction, home=dict(ready=True, adverse=True,
                                                                        recovery_latest=self.now-self.age,
                                                                        recovery_n=40, recovery=.025)))
        self.buy = with_prediction
        exits.ExitTests.setUp(self)


class ExpiredRecoveryTests(RecoveryFixture, unittest.IsolatedAsyncioTestCase):
    age = 550000

    async def test_expired_recovery_evidence_reverts_to_original_wait(self):
        await self.quote(176, "1.001")
        self.assertTrue((await self.quote(180, "1.002"))["active"])


class HomeRecoveryTests(RecoveryFixture, unittest.IsolatedAsyncioTestCase):
    age = 300000

    async def test_adverse_prediction_can_only_shorten_a_valid_wait(self):
        await self.quote(176, "1.001")
        result = await self.quote(180, "1.002", fail=True)
        self.assertEqual(self.ledger.snapshot().exit_reason, home_live.SHORT)
        self.assertFalse(result["active"])
        with closing(self.store._connect(read_only=True)) as db:
            self.assertEqual(db.execute("SELECT shortened_ms FROM multi_home_entries").fetchone()[0], self.now)

    async def test_underpowered_prediction_reverts_to_original_wait(self):
        with self.store._write() as db:
            db.execute("UPDATE multi_home_entries SET recovery_n=29")
        await self.quote(176, "1.001")
        self.assertTrue((await self.quote(180, "1.002"))["active"])

    async def test_stop_takes_priority_even_with_bad_forecast(self):
        await self.quote(176, "1.001")
        await self.quote(180, ".94", fail=True)
        self.assertIn("Stop-loss", self.ledger.snapshot().exit_reason)
