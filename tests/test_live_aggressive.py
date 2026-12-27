import os
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from bot import live_aggressive as aa
from bot.config import Settings
from bot.full_universe import Pair
from bot.live_exchange import OrderReport
from bot.live_multi import MultiWorker
from bot.live_store import LiveStore
import test_adaptive_aggressive_model as fixtures


SIGNAL = fixtures._SIGNAL
NOW = SIGNAL + 2001
NAME = "TEST/USDT"
BOOK = fixtures._BOOK
PAIR = Pair(NAME, 1, BOOK)


class LiveAggressiveTests(unittest.IsolatedAsyncioTestCase):
    def use(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def setUp(self):
        self.use(patch.dict(os.environ, LIVE_ADAPTIVE_AGGRESSIVE="on", LIVE_MULTI_COMBINED="on",
                            LIVE_MULTI_OPPORTUNITIES="on", LIVE_MULTI_HOLD="adaptive", LIVE_MULTI_PILOT="on",
                            LIVE_MULTI_AI_RISK="tiered", LIVE_MULTI_NATIVE_STOP="on", LIVE_SCALPING_PILOT="collect",
                            TOKOCRYPTO_TRADE_API_KEY="test", TOKOCRYPTO_TRADE_API_SECRET="test"))
        self.report = dict(mode="combined", started_ms=SIGNAL-300000, ends_ms=NOW+86400000,
                           coverage=dict(ticker_ms=NOW, ready=1), status="running", last_observed_ms=NOW, markets=[])
        hint = dict(trigger=aa.TRIGGER, market=NAME, signal_ms=SIGNAL, minutes=60, admitted=True, neighbors=15, wins=4)
        self.data = dict(status="running", paired_ms=SIGNAL+1, observed_ms=NOW, latest=hint, ends_ms=NOW+86400000)
        self.use(patch.object(aa.adaptive_aggressive_store, "read_report", return_value=self.data))
        self.row = aa.candidate(self.report, NOW, {})
        case = fixtures.AdaptiveAggressiveModelTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        for i in range(15):
            case.add(i, net=.18 if i < 4 else -.01)
        self.fitted = fixtures._CONFIG, case.model()

    def test_veto_stale_cooldown_and_disabled(self):
        self.assertIsNotNone(self.row)
        self.assertIsNone(aa.candidate(self.report, NOW, {NAME: NOW+1}))
        self.assertIsNone(aa.candidate(self.report, NOW+60000, {}))
        with patch.dict(os.environ, LIVE_ADAPTIVE_AGGRESSIVE="off"):
            self.assertIsNone(aa.candidate(self.report, NOW, {}))
        self.report["markets"] = [dict(market=NAME, signal="SELL")]
        self.assertIsNone(aa.candidate(self.report, NOW, {}))

    def test_recheck_cost_depth_account_and_independent_model(self):
        for book in (replace(BOOK, bid=D(".98")), replace(BOOK, free_quote=D(5)),
                     replace(BOOK, ask_quantity=D(1)), replace(BOOK, account_can_trade=False),
                     replace(BOOK, quote_expires_ms=NOW)):
            self.assertFalse(aa.confirm(self.fitted, self.row, PAIR, book, fixtures._bars(), D(8), NOW, {}))
        self.assertFalse(aa.confirm(self.fitted, self.row, PAIR, BOOK, [], D(8), NOW, {}))
        self.assertFalse(aa.confirm(self.fitted, dict(self.row, horizon_minutes=15), PAIR, BOOK,
                                    fixtures._bars(), D(8), NOW, {}))

    async def run_worker(self, changed=False, blocked=False):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        store = LiveStore(Path(temp.name) / "test.db")
        store.initialize()
        store.set_settings(True, D(8), NOW-300000)
        for key in ("bot.live_multi.now_ms", "bot.live_worker.now_ms"):
            self.use(patch(key, return_value=NOW))
        self.use(patch("bot.live_multi.opportunity_report", return_value=self.report))
        self.use(patch.object(aa, "fit", return_value=self.fitted))
        self.use(patch("bot.live_multi.directory", return_value={NAME: PAIR}))
        self.use(patch("bot.live_multi.candles", return_value=fixtures._bars()))

        async def read(*args, **kwargs):
            if changed:
                self.data["latest"]["admitted"] = False
            return BOOK

        async def send(*args, **order):
            order["before_post"]()
            self.assertTrue(order["fill_or_kill"])
            qty = order["quantity"]
            self.assertLessEqual(qty * order["price"] * D("1.01"), 6)
            return OrderReport("1", "filled", qty, qty * order["price"], D(0), D(".03"), True, True)

        self.use(patch("bot.live_multi.venue.read_market", side_effect=read))
        submit = self.use(patch("bot.live_multi.venue.submit_order", side_effect=send))
        worker = MultiWorker(store, Settings.from_env())
        worker.start = NOW-300000
        arm = self.use(patch.object(worker.stops, "arm"))
        await worker.tick(None)
        self.assertEqual(submit.await_count, 0 if changed or blocked else 1)
        self.assertEqual(arm.await_count, submit.await_count)
        return worker.ledger.report(NOW)

    async def test_withdrawn_candidate_never_submits(self):
        await self.run_worker(True)

    async def test_real_ledger_with_mock_exchange(self):
        status = await self.run_worker()
        self.assertEqual(status["trigger"], aa.TRIGGER)
        p = status["orders"][0]["prediction"]
        self.assertEqual((p["wins"], p["neighbors"]), (4, 15))
        self.assertLess(p["median_net_usdt"], 0)
        self.assertGreater(p["estimated_net_usdt"], 0)
