import json
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

from bot.aggressive_paper_market import PaperMarkets
from bot.exit_forecasts import ExitFeed, train
from bot.exit_policy import MINUTES
from bot.exit_store import ExitStore
from bot.exit_trial import _observe_once, _prepare, read_exit_report
from tests.test_hold_model import _CONFIG, _START, _candles, _history
from tests.test_quote_paper import _quote


_NOW = _START + 300000
_MODEL = {"status": "ready", "long_status": "ready", "samples": 600, "long_samples": 590, "cutoff_ms": _START}


class ExitTrialTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = ExitStore(self.root)
        self.store.initialize()

    def tick(self, t, signal="HOLD", *, p="49000", trend=True, block=None, stamp=None, data=None, book=None):
        return self.store.observe(_CONFIG, book or _quote(p, p, t), t,
                                  (t - 1 if stamp is None else stamp, signal), block, data, trend)

    def shadow(self, t):
        return self.store.report(t)["shadow"]["rows"][0]

    def test_rejected_buy_has_one_shadow_independent_of_48_accounts_and_restart(self):
        self.assertIsNone(read_exit_report(self.root))
        self.store.freeze(_CONFIG, _MODEL)
        self.tick(_NOW, block="trend_down", trend=False)
        self.tick(_NOW, block="trend_down", trend=False)
        self.tick(_NOW + 15000, stamp=_NOW - 1, block="trend_down", trend=False)
        self.store = ExitStore(self.root)
        self.assertEqual(self.store.initialize(), (_CONFIG, _MODEL))
        self.tick(_NOW + 30000, "SELL")
        r = read_exit_report(self.root, now_ms=_NOW + 30000)
        self.assertEqual((r["quote_samples"], r["buy_signals"], len(r["arms"])), (3, 1, 48))
        self.assertTrue(all(a["blocked_trend"] == 1 and not a["buys"] and a["net_usdt"] is None for a in r["arms"]))
        self.assertEqual((r["shadow"]["total"], r["shadow"]["entered"]), (1, 1))
        row, = r["shadow"]["rows"]
        self.assertEqual((row["skipped"], row["samples"]), (48, 3))
        self.assertTrue(Decimal(row["quantity_btc"]) * Decimal(row["ask"]) <= 8)
        self.assertEqual([h["hold_minutes"] for h in row["results"]], list(MINUTES))
        for h in row["results"]:
            self.assertLess(Decimal(h["sma"]["net_usdt"]), 0)
            self.assertEqual(h["adaptive"]["status"], "pending")
        self.tick(_NOW + 45000, p="50000")
        simulated = self.shadow(_NOW + 45000)["results"][0]
        self.assertGreater(Decimal(simulated["adaptive"]["net_usdt"]), 0)
        self.assertEqual(simulated["fixed"]["status"], "pending")
        self.assertEqual(simulated["sma"], row["results"][0]["sma"])

    def test_fixed_mark_requires_volume_and_never_overwrites_a_saved_price(self):
        self.store.freeze(_CONFIG, _MODEL)
        self.tick(_NOW, block="trend_down", trend=False)
        due = _NOW + 15 * 60000
        shallow = replace(_quote("52000", "52000", due), bid_quantity=Decimal("0.00001"))
        self.tick(due, book=shallow)
        self.assertEqual(self.shadow(due)["results"][0]["fixed"]["status"], "pending")
        self.tick(due + 15000, p="50000")
        row = self.shadow(due + 15000)
        sample = row["results"][0]
        self.assertEqual((sample["fixed"]["bid"], sample["fixed"]["at_ms"]), ("50000", due + 15000))
        expected = Decimal(row["quantity_btc"]) * (50000 * (1 - _CONFIG.fee_rate) ** 2 - 49000)
        self.assertEqual(Decimal(sample["fixed"]["net_usdt"]), expected)
        self.assertEqual(row["best_bid"], "50000")
        self.assertEqual(sample["sma"]["status"], "missing")
        self.assertEqual(sample["adaptive"]["status"], "missing")
        self.tick(_NOW + 30 * 60000 + 45001, p="51000")
        after = self.shadow(_NOW + 31 * 60000)
        self.assertEqual(after["results"][0], sample)
        self.assertEqual(after["results"][1]["fixed"]["status"], "missing")
        self.assertEqual(after["best_bid"], "51000")
        for duration in (60, 120, 180, 240):
            self.tick(_NOW + duration * 60000, p="49500")
        final = self.store.report(_NOW + 240 * 60000)
        self.assertEqual(final["shadow"]["outstanding"], 0)
        self.assertEqual(final["shadow"]["rows"][0]["results"][-1]["fixed"]["bid"], "49500")

    def test_thin_ask_stale_and_independent_portfolios(self):
        self.store.freeze(_CONFIG, _MODEL)
        thin = replace(_quote("49000", "49001", _NOW), ask_quantity=Decimal("0.00001"))
        self.tick(_NOW, "BUY", book=thin)
        self.tick(_NOW + 20000, "BUY", book=thin)
        row = self.shadow(_NOW)
        self.assertFalse(row["entered"])
        self.assertEqual(row["results"][0]["sma"]["status"], "blocked")
        self.assertIsNone(row["best_net_usdt"])
        self.assertEqual(self.store.report(_NOW + 20000)["quote_samples"], 1)
        next_buy = _NOW + 300000
        self.tick(next_buy, "BUY")
        self.tick(next_buy + 15000, "SELL")
        self.tick(next_buy + 30000, p="50000")
        r = self.store.report(next_buy + 30000)
        standard, adaptive = r["arms"][:2]
        self.assertEqual((standard["completed_trades"], adaptive["completed_trades"], adaptive["deferred"]), (1, 1, 1))
        self.assertLess(Decimal(standard["net_usdt"]), 0)
        self.assertGreater(Decimal(adaptive["net_usdt"]), 0)
        self.assertEqual(Decimal(adaptive["paired_delta_usdt"]),
                         Decimal(adaptive["net_usdt"]) - Decimal(standard["net_usdt"]))
        self.assertEqual(r["shadow"]["rows"][0]["skipped"], 24)
        self.assertEqual(self.store.report(_CONFIG.ends_ms)["status"], "incomplete")

    def test_time_and_cost_limits_do_not_create_real_paper_fills(self):
        self.store.freeze(_CONFIG, _MODEL)
        expensive = _quote("49000", "49200", _NOW)
        self.tick(_NOW, "BUY", book=expensive)
        self.assertTrue(self.shadow(_NOW)["entered"])
        self.assertTrue(all(a["buys"] == 0 for a in self.store.report(_NOW)["arms"]))
        at = _CONFIG.ends_ms - 239 * 60000
        self.tick(at, "BUY")
        self.assertFalse(self.shadow(at)["entered"])
        self.assertEqual(self.store.report(at)["shadow"]["total"], 2)

    async def test_full_feed_deduplicates_and_persists_the_original_quote(self):
        model = train(_history(), _START)
        self.store.freeze(_CONFIG, model)
        self.assertEqual((await _prepare(None, self.root, self.store))[0], _CONFIG)
        feed = ExitFeed()
        bars = _candles([100] * 120 + [105])[-120:]
        at = bars[-1].close_time + 1
        await feed.refresh(None, at, fetch=AsyncMock(return_value=bars))
        books = AsyncMock(spec=PaperMarkets)
        books.quote.return_value = _quote("104.99", "105", at)
        with patch("bot.exit_trial._now_ms", return_value=at):
            await _observe_once(None, feed, books, self.store, _CONFIG, model)
        report = read_exit_report(self.root, now_ms=at)
        self.assertEqual((report["status"], report["buy_signals"], report["shadow"]["total"]), ("running", 1, 1))
        self.assertNotIn("normalized_examples", json.dumps(report, allow_nan=False))
        db = sqlite3.connect(self.store.path.resolve().as_uri() + "?mode=ro", uri=True)
        self.addCleanup(db.close)
        bid, ask, assessment = db.execute("SELECT bid,ask,assessment FROM quotes").fetchone()
        self.assertEqual((bid, ask), ("104.99", "105"))
        self.assertEqual(len(json.loads(assessment)["horizons"]), 6)
