"""Advisory opinions use no exchange credentials and cannot authorize a BUY."""

import asyncio
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from bot import dahono
from bot.live_store import LiveStore
from bot.live_turbo import MOMENTUM
from test_adaptive_aggressive_model import _BOOK, _bars


MIDNIGHT = 20_900 * 86_400_000 - 25_200_000
NOW = MIDNIGHT + 2_000


class SecondOpinionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        env = patch.dict(os.environ, LIVE_DAHONO_MODE="veto", DAHONO_API_KEY="test-only",
                         DAHONO_DAILY_LIMIT="100", DAHONO_NEAR_LIMIT="20")
        env.start()
        self.addCleanup(env.stop)
        self.store = LiveStore(Path(folder.name) / "test.db")
        self.store.initialize()
        with self.store._write() as db:
            dahono.initialize(db)
        mock = patch.object(dahono, "ask", return_value="approved")
        self.ask = mock.start()
        self.addCleanup(mock.stop)

    async def near(self, now=NOW, name="AAA/USDT", features=(.3, 3), age=2001):
        row = dict(market=name, signal_ms=now-age, probability=.999, wins=24,
                   estimated_net_usdt=.12, account="private")
        return await dahono.second_opinion(self.store, row, MOMENTUM, _bars(),
                                           replace(_BOOK, quote_expires_ms=now+5000), features, 109.5, now)

    async def final(self, name, now=NOW):
        row = dict(market=name, signal_ms=now-2001)
        return await dahono.review(self.store, row, 1, MOMENTUM, {}, now)

    async def test_advisory_approval_is_blind_and_never_an_order_receipt(self):
        self.assertEqual(await self.near(), "approved")
        self.assertTrue(self.ask.await_args.kwargs["advisory"])
        payload = self.ask.await_args.args[1]
        self.assertEqual(set(payload), {"change_pct", "volume_ratios", "spread_bps", "break_even_bps",
                                        "momentum_1m_pct", "volume_ratio_1m", "horizon_minutes"})
        self.assertEqual(payload["horizon_minutes"], 5)
        with closing(self.store._connect(read_only=True)) as db:
            with self.assertRaises(ValueError):
                dahono.check(db, NOW-2001, "AAA/USDT", 1, MOMENTUM, NOW)
            result = dahono.near_results(db, NOW)[NOW-2001, "AAA/USDT"]
            self.assertEqual((result["result"], result["requested"]), ("approved", NOW))
        self.ask.return_value = "veto"
        self.assertEqual(await self.final("AAA/USDT"), "veto")
        stats = dahono.report(self.store, NOW)
        self.assertEqual((stats["calls"], stats["near"]["approved"], stats["veto"]), (2, 1, 1))
        self.assertEqual(stats["approved"]["total"], 0)

    async def test_ordinary_quota_is_shared_and_priority_is_reserved(self):
        with patch.dict(os.environ, DAHONO_DAILY_LIMIT="2"):
            self.assertEqual(dahono.near_limit(), 1)
            self.assertEqual(await self.near(), "approved")
            self.assertEqual(await self.near(NOW + 7_200_000, "BBB/USDT"), "quota")
            self.assertEqual(await self.final("CCC/USDT"), "approved")
            self.assertEqual(await self.final("DDD/USDT"), "quota")
            self.assertEqual(dahono.report(self.store, NOW)["calls"], 2)
            self.assertEqual(await self.near(NOW + 86_400_000), "approved")
            self.assertEqual(self.ask.await_count, 3)
            self.assertEqual(dahono.report(self.store, NOW + 86_400_000)["calls"], 1)

    async def test_only_background_advice_can_wait_longer_than_five_seconds(self):
        deadlines = []
        async def wait_for(call, *, timeout):
            deadlines.append(timeout)
            return await call
        with patch.object(dahono.asyncio, "wait_for", new=wait_for):
            self.assertEqual(await self.near(), "approved")
            self.assertEqual(await self.final("BBB/USDT"), "approved")
        self.assertEqual(deadlines, [20, 5])
        self.assertEqual(self.ask.await_count, 2)

    async def test_atomic_reservations_and_wib_pacing(self):
        results = await asyncio.gather(self.near(), self.near(name="BBB/USDT"))
        self.assertCountEqual(results, ["approved", "paced"])
        self.assertEqual(await self.near(NOW + 60_000), "paced")
        self.assertEqual(await self.near(NOW + 4_320_000), "approved")
        self.assertEqual(self.ask.await_count, 2)
        self.assertEqual(dahono.report(self.store, NOW + 4_320_000)["near"]["latest"]["market"], "AAA/USDT")

    async def test_charge_request_day_even_if_signal_crossed_midnight(self):
        self.assertEqual(await self.near(NOW - 62_000, "FIRST/USDT"), "approved")
        self.assertEqual(await self.near(NOW, "SECOND/USDT"), "approved")
        prior = dahono.report(self.store, MIDNIGHT - 1)
        current = dahono.report(self.store, NOW)
        self.assertEqual((prior["calls"], current["calls"]), (1, 1))
        self.assertEqual(current["near"]["latest"]["signal"], MIDNIGHT - 1)
        self.assertEqual(prior["near"]["latest"]["market"], "FIRST/USDT")
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute(dahono.SCHEMA)
            self.assertEqual(dahono.near_results(db, NOW), {})

    async def test_pending_reservation_survives_failure_and_duplicate(self):
        self.ask.side_effect = asyncio.TimeoutError
        self.assertEqual(await self.near(), "timeout")
        self.assertEqual(await self.near(), "timeout")
        self.ask.assert_awaited_once()
        stats = dahono.report(self.store, NOW)
        self.assertEqual((stats["near"]["failed"], stats["near"]["pending"], stats["local"]), (1, 0, 0))
        with closing(self.store._connect(read_only=True)) as db, self.assertRaises(ValueError):
            dahono.check(db, NOW-2001, "AAA/USDT", 1, MOMENTUM, NOW)

    async def test_no_advisory_call_on_stale_disabled_malformed_or_already_final(self):
        with patch.dict(os.environ, DAHONO_NEAR_LIMIT="0"):
            self.assertEqual(await self.near(), "disabled")
        with patch.dict(os.environ, DAHONO_API_KEY=""):
            self.assertEqual(await self.near(), "no_key")
        self.assertEqual(await self.near(age=60_001), "stale")
        self.assertEqual(await self.near(features=(float("nan"), 2)), "invalid")
        self.ask.assert_not_awaited()
        self.assertEqual(await self.final("AAA/USDT"), "approved")
        self.assertEqual(await self.near(), "skipped")
        self.ask.assert_awaited_once()
