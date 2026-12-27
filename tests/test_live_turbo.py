import os
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_live_aggressive as base
from bot import live_turbo as turbo
from bot.live_exchange import OrderReport
from bot.live_multi import MultiWorker
from bot.live_store import LiveStore
from bot.config import Settings


class TurboTests(unittest.IsolatedAsyncioTestCase):
    use = base.LiveAggressiveTests.use

    def setUp(self):
        base.LiveAggressiveTests.setUp(self)
        self.use(patch.dict(os.environ, LIVE_TURBO="on"))
        self.now = base.NOW + 60_000
        self.signal = base.SIGNAL + 60_000
        self.report.update(last_observed_ms=self.now)
        self.data["latest"] = None
        self.radar = dict(status="running", started_ms=self.report["started_ms"], ends_ms=self.report["ends_ms"],
                          observed_ms=self.now, signals=[dict(market=base.NAME, observed_ms=self.now,
                          flags=["volume"], change_1m_pct=.3, volume_1m_ratio=2.1)])
        self.use(patch.object(turbo.market_radar, "read_report", return_value=self.radar))

    def test_stale_radar_and_small_volume(self):
        self.assertTrue(turbo.shortlist(self.radar, self.now, {}))
        self.assertFalse(turbo.shortlist(self.radar, self.now + 26_000, {}))
        self.assertFalse(turbo.shortlist(self.radar, self.now, {base.NAME: self.now + 1}))
        self.radar["signals"][0]["volume_1m_ratio"] = 1.99
        self.assertFalse(turbo.shortlist(self.radar, self.now, {}))

    def test_reentry_only_after_new_full_bar_without_chaining(self):
        previous = dict(market=base.NAME, trigger=turbo.BREAKOUT, closed_ms=self.signal-70_000,
                        available_ms=self.signal-65_000, net_usdt=.01)
        with patch.object(turbo, "settled", return_value=[previous]):
            def select():
                return turbo.entry_type(None, base.NAME, self.signal, self.now)
            self.assertEqual(select(), turbo.REENTRY)
            previous["net_usdt"] = -.01
            self.assertIsNone(select())
            previous.update(net_usdt=.01, trigger=turbo.REENTRY)
            self.assertIsNone(select())
            previous.update(trigger=turbo.MOMENTUM, closed_ms=self.signal-1000)
            self.assertIsNone(select())

    def test_dynamic_protection_and_deadline(self):
        s = SimpleNamespace(market="X", holdings={"X": SimpleNamespace(cost=D(1), quantity=D(1))},
                            peak_bid=D("1.02"), opened_ms=0)
        self.assertTrue(turbo.protective_exit(s, D("1.0194"), 1000, D(".01")))
        self.assertIsNone(turbo.protective_exit(s, D("1.0196"), 1000, D(".01")))
        s.peak_bid = None
        self.assertIsNone(turbo.protective_exit(s, D(1), 179999, D(0)))
        self.assertTrue(turbo.protective_exit(s, D(1), 180000, D(0)))
        self.assertIsNone(turbo.protective_exit(s, D(1), 180000, D(".01")))
        self.assertTrue(turbo.protective_exit(s, D(1), 300000, D(".01")))

    async def test_minute_buy_persisted_fast_deadline_on_restart(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        store = LiveStore(Path(temp.name) / "test.db")
        store.initialize()
        store.set_settings(True, D(8), base.NOW-300000)
        for key in ("bot.live_multi.now_ms", "bot.live_worker.now_ms"):
            self.use(patch(key, return_value=self.now))
        self.use(patch("bot.live_multi.opportunity_report", return_value=self.report))
        self.use(patch.object(base.aa, "fit", return_value=self.fitted))
        self.use(patch("bot.live_multi.directory", return_value={base.NAME: base.PAIR}))
        five = self.use(patch("bot.live_multi.candles", return_value=base.fixtures._bars()))
        bars = [replace(b, close_time=self.signal-i*60000, open_time=self.signal-i*60000-59999,
                        high=b.close) for i,b in zip(range(5,-1,-1),base.fixtures._bars()[-6:])]
        self.use(patch.object(turbo, "_alternate_minutes", return_value=bars))
        book = replace(base.BOOK, quote_expires_ms=self.now+9000)
        self.use(patch("bot.live_multi.venue.read_market", return_value=book))

        async def send(*args, **order):
            order["before_post"]()
            qty = order["quantity"]
            self.assertLessEqual(qty * order["price"] * D("1.01"), 6)
            return OrderReport("1", "filled", qty, qty * order["price"], D(0), D(".03"), True, True)

        submit = self.use(patch("bot.live_multi.venue.submit_order", side_effect=send))
        worker = MultiWorker(store, Settings.from_env())
        worker.start = base.NOW-300000
        arm = self.use(patch.object(worker.stops, "arm"))
        await worker.tick(None)
        submit.assert_awaited_once()
        arm.assert_awaited_once()
        self.assertEqual(five.await_args.args[-1], base.SIGNAL)
        restarted = MultiWorker(store, Settings.from_env())
        status = restarted.ledger.report(self.now)
        self.assertEqual(status["trigger"], turbo.BREAKOUT)
        self.assertEqual(status["max_hold_minutes"], 5)
        self.assertEqual(status["hold_deadline_ms"], status["opened_ms"]+300000)
        self.assertTrue(status["orders"][0]["prediction"]["turbo"])
