import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import httpx

from bot.adaptive_model import train
from bot.full_feed import Public
from bot.full_models import ModelBank, _history, freeze
from bot.full_scanner import _compare, read_full_report
from bot.full_scanner_store import FullScannerStore
from bot.scanner_feed import MARKETS
from bot.scanner_strategy import Scanner
from bot.training_strategy import BAR_MS
from tests.test_full_universe import _pairs, _row
from tests.test_live_opportunity import _BOOK, _CANDLES, _NOW, _bars


class FullComparisonTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = FullScannerStore(self.root)
        self.config = self.store.initialize(_NOW - 600_000)
        self.cutoff = self.config.model_generated_ms // 3_600_000 * 3_600_000
        self.pair = _pairs(_row("NEW"))["NEW/USDT"]

    async def test_single_request_and_frozen_candidate_on_restart(self):
        def response(request):
            params = request.url.params
            self.assertEqual(int(params["endTime"]), self.cutoff - 1)
            self.assertEqual(int(params["limit"]), 1000)
            self.assertEqual(params["symbol"], "NEWUSDT")
            rows = []
            for i in range(1000):
                stamp = self.cutoff - (1000 - i) * BAR_MS
                price = 100 + i
                rows.append([stamp, price, price, price, price, 10, stamp + BAR_MS - 1])
            return httpx.Response(200, json=rows)
        cutoff = freeze(self.root, self.config.model_generated_ms)
        self.assertEqual(cutoff, self.cutoff)
        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            api = Public(client, spacing=0)
            api.get = AsyncMock(wraps=api.get)
            for _ in range(2):
                bank = ModelBank(self.root, cutoff, api, Scanner(self.config, {}))
                meta, estimator = await bank._load(self.pair)
                self.assertEqual(meta["status"], "ready")
                self.assertIsNotNone(estimator)
            self.assertEqual(api.get.await_count, 1)
        self.assertEqual(freeze(self.root, _NOW + 3_600_000), cutoff)

    async def test_training_does_not_accept_future_or_missing_candles(self):
        for start in (self.cutoff, self.cutoff - 2 * BAR_MS):
            result = [[start, 10, 10, 10, 10, 10, start + BAR_MS - 1]]
            api = AsyncMock()
            api.get.return_value = httpx.Response(200, json=result)
            with self.assertRaises(ValueError):
                await _history(api, self.pair, self.cutoff)

    async def test_frozen_eight_matches_control_and_tracking_stays_out_of_ranking(self):
        bars = [replace(bar, close=bar.close + i, high=bar.high + i)
                for i, bar in enumerate(_bars(end=self.cutoff))]
        model = train(bars, self.cutoff)
        self.assertEqual(model["status"], "ready")
        models = dict.fromkeys(MARKETS, model)
        source = self.root / "market-scanner.db"
        with closing(sqlite3.connect(source)) as db, db:
            db.execute("CREATE TABLE trial(id,cutoff_ms,models)")
            db.execute("INSERT INTO trial VALUES(1,?,?)", (self.cutoff, json.dumps(models)))
        before = source.read_bytes()
        cutoff = freeze(self.root, self.config.model_generated_ms)
        self.assertEqual(source.read_bytes(), before)
        api = AsyncMock()
        bank = ModelBank(self.root, cutoff, api, Scanner(self.config, {}))
        pair = _pairs(_row("BTC"))["BTC/USDT"]
        meta, estimator = await bank._load(pair)
        self.assertEqual(meta["samples"], model["samples"])
        api.get.assert_not_awaited()
        scanner = Scanner(self.config, models)
        names = [*MARKETS, self.pair.market]
        books, candles = dict.fromkeys(names, _BOOK), dict.fromkeys(names, _CANDLES)
        _, original = scanner.scan(books, candles, _NOW)
        scanner.models[self.pair.market] = meta
        scanner.estimators[self.pair.market] = estimator
        coverage = dict(reason=None, shortlisted=2)
        full, eight = _compare(scanner, books, candles, _NOW, ["BTC/USDT", self.pair.market],
                               {"SHIB/USDT"}, {}, coverage, cutoff)
        self.assertEqual(eight, original)
        self.assertEqual((coverage["ready"], coverage["eight_ready"]), (2, 8))
        self.assertTrue(next(r for r in full if r["market"] == "SHIB/USDT")["tracking_only"])
        self.store.observe(self.config, _NOW, books, full, eight, coverage)
        report = read_full_report(self.root, now_ms=_NOW)
        self.assertEqual(report["status"], "running")
        self.assertEqual({r["market"] for r in report["markets"]}, {"BTC/USDT", self.pair.market})
        self.assertEqual(set(report["arms"]), {"eight", "full"})
        self.assertEqual(report["arms"]["eight"]["buys"], 0)
