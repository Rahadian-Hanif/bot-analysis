import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import test_live_aggressive as base
from bot import dahono
from bot.live_store import LiveStore


class DahonoTests(unittest.IsolatedAsyncioTestCase):
    use = base.LiveAggressiveTests.use

    def setUp(self):
        base.LiveAggressiveTests.setUp(self)
        self.use(patch.dict(os.environ, LIVE_DAHONO_MODE="veto", DAHONO_API_KEY="unit-test",
                            DAHONO_DAILY_LIMIT="100"))

    run_worker = base.LiveAggressiveTests.run_worker

    async def test_approve_rechecks_and_no_private_data(self):
        ask = self.use(patch.object(dahono, "ask", return_value="approved"))
        result = await self.run_worker()
        ask.assert_awaited_once()
        payload = json.dumps(ask.await_args.args[1])
        for private in ("free_base", "free_quote", "quantity", "key", "unit-test", "revision", "holdings"):
            self.assertNotIn(private, payload)
        self.assertIn("DeepSeek setuju", result["orders"][0]["reason"])

    async def test_veto_never_reserves(self):
        self.use(patch.object(dahono, "ask", return_value="veto"))
        result = await self.run_worker(blocked=True)
        self.assertFalse(result["orders"])
        dahono.ask.assert_awaited_once()

    async def test_timeout_uses_local(self):
        self.use(patch.object(dahono, "ask", side_effect=asyncio.TimeoutError))
        result = await self.run_worker()
        self.assertIn("Cadangan AI lokal", result["orders"][0]["reason"])

    async def test_approval_cannot_restore_withdrawn_candidate(self):
        async def changed(*args):
            self.data["latest"]["admitted"] = False
            return "approved"
        self.use(patch.object(dahono, "ask", side_effect=changed))
        result = await self.run_worker(blocked=True)
        self.assertFalse(result["orders"])
        dahono.ask.assert_awaited_once()

    async def test_quota_rollover_duplicates_and_ledger_veto(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        store = LiveStore(Path(temp.name) / "live.db")
        store.initialize()
        with store._write() as db:
            dahono.initialize(db)
        ask = self.use(patch.object(dahono, "ask", return_value="veto"))
        with patch.dict(os.environ, DAHONO_DAILY_LIMIT="999"):
            self.assertEqual(dahono.limit(), 100)
        with patch.dict(os.environ, DAHONO_DAILY_LIMIT="1"):
            for _ in range(2):
                self.assertEqual(await dahono.review(store,self.row,1,"test",{},base.NOW), "veto")
            with store._write() as db, self.assertRaises(ValueError):
                dahono.check(db,base.SIGNAL,base.NAME,1,"test",base.NOW)
            other = dict(self.row, market="ALT/USDT")
            self.assertEqual(await dahono.review(store,other,1,"test",{},base.NOW), "quota")
            ask.assert_awaited_once()
            stats = dahono.report(store,base.NOW)
            self.assertEqual((stats["calls"],stats["veto"],stats["fallback"]["total"]), (1,1,1))
            later = 86_400_000
            await dahono.review(store,dict(other,signal_ms=base.SIGNAL+later),1,"test",{},base.NOW+later)
            self.assertEqual(ask.await_count,2)

    async def test_strict_gateway_contract(self):
        for raw, code in (("APPROVE","approved"), ("VETO","veto"), ("APPROVE or VETO","invalid")):
            def handle(request):
                self.assertEqual(str(request.url), dahono.URL)
                self.assertEqual(json.loads(request.content)["model"], dahono.MODEL)
                return httpx.Response(200,json={"choices":[{"message":{"content":raw},"finish_reason":"stop"}]})
            client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
            with patch.object(httpx, "AsyncClient", return_value=client):
                self.assertEqual(await dahono.ask("unit-test", {}),code)
