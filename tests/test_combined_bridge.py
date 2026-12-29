import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from bot.combined_models import FILENAME, load_models, save_models
from bot.buy_diagnostics import _SCHEMA, Observations
from bot.diagnostic_monitor import _ingest
from bot.profit_evaluation import history
from bot.surge_model import signal_features
from bot.exit_learning import save_paths
from bot.combined_scan import CombinedScan, publish, read_report
from bot.full_feed import Public
from bot.full_models import ModelBank, _fit, freeze, fit_horizons
from bot.full_scanner_store import FullScannerStore
from bot.live_exchange import OrderReport
from bot.live_multi import MultiWorker
from bot.live_store import LiveStore
from bot.multi_signals import candles, confirm, display, opportunity_report, pick
from bot.scanner_strategy import Scanner
from bot.training_strategy import BAR_MS
from tests.test_adaptive_model import _START, _history
from tests.test_combined_strategy import _breakout_bars
from tests.test_full_universe import _pairs, _row
from tests.test_full_crossover import _quarter
from tests.test_horizon_model import _bars
from tests.test_multi_signals import _NAME, _NOW, _SETTINGS, _BARS


class CombinedBridgeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = FullScannerStore(self.root)
        self.config = self.store.initialize(_START)
        self.cutoff = freeze(self.root, self.config.model_generated_ms)
        self.pair = _pairs(_row("0G"))[_NAME]
        self.feed = SimpleNamespace(pairs={_NAME: self.pair}, config=self.config, standby=[], cached=1, cache_ok=True)
        self.stats = dict(ready=1, eight_ready=0, shortlisted=1, ticker_ms=_NOW, reason=None, cutoff_ms=self.cutoff)
        self.book = replace(self.pair.rules, ask=D(110), bid=D("109.99"), bid_quantity=D(5),
                            ask_quantity=D(5), quote_expires_ms=_NOW + 9_000, account_can_trade=True, free_quote=D(8))
        flags = patch.dict(os.environ, LIVE_MULTI_COMBINED="on", LIVE_MULTI_OPPORTUNITIES="on",
                           LIVE_MULTI_HOLD="adaptive", LIVE_MULTI_PILOT="on")
        flags.start()
        self.addCleanup(flags.stop)

    async def report(self, outcome=111, bars=_BARS, *, now=_NOW, negative_horizons=False):
        model = _fit(self.root / "full-models.db", self.pair, _history(outcome), self.cutoff)
        bank = ModelBank(self.root, self.cutoff, Public(AsyncMock()), Scanner(self.config, {_NAME: model}))
        history = _bars(2000)
        extra = {}
        if negative_horizons:
            history = [replace(b, close=D(99)) for b in history]
            extra[_NAME] = fit_horizons(self.root / "full-models.db", self.pair, history[-1000:], self.cutoff)
        save_models(self.root / FILENAME, self.pair, history, self.cutoff)
        # No adverse low in this positive-control fixture. A drop to 80
        # would trigger the protective stop before the profitable close.
        save_paths(self.root, self.pair, [replace(b, low=D(100)) for b in _bars()], self.cutoff)
        scanner = CombinedScan(self.root, bank)
        books = {_NAME: self.book}
        self.store.observe(self.config, now, books, [], [], self.stats)
        await scanner.observe(self.feed, now, [_NAME], books, {_NAME: bars}, extra, self.stats)
        bank.api.client.get.assert_not_awaited()
        return opportunity_report(self.root, now)

    def verify(self, report, *, book=None, bars=_BARS, now=_NOW):
        return confirm(self.root, _SETTINGS, report, report["markets"][0], self.pair, book or self.book,
                       bars, D(8), now)

    def _seed_continuation(self, bars):
        signal = bars[-1].close_time
        x = signal_features(bars, dict(bid=self.book.bid, ask=self.book.ask, signal_ms=signal,
                                       trigger="Breakout 5m"))
        path = self.root / "observations.db"
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(_SCHEMA)
            db.execute("INSERT INTO monitor VALUES(1,?,?,?,?,?,?,?)",
                       (self.config.started_ms, self.config.started_ms, self.config.ends_ms,
                        str(self.config.fee_rate), str(self.config.slippage), _NOW, "{}"))
            stamp = signal - 30 * BAR_MS
            for i in range(25):
                db.execute("INSERT INTO observations VALUES(?,?,?,?,?,?,?,?)",
                           (i, self.config.started_ms, stamp, f"A{i}/USDT", 1, stamp + 1,
                            json.dumps(dict(trigger="Breakout 5m", order_limit_usdt="8")), "rejected"))
                db.execute("INSERT INTO momentum_cases VALUES(?,?,NULL,0,?)",
                           (i, json.dumps(x), stamp + 65_000))
                due = stamp + 1 + 120 * 60_000
                db.execute("""INSERT INTO outcomes(observation,minutes,due,status,observed,net)
                              VALUES(?,120,?,'measured',?,'0.08')""", (i, due, due + 1))
        return path

    async def test_adaptive_cost_requires_confirmed_acceleration_and_worker_agreement(self):
        bars = _breakout_bars()
        bars[-1] = replace(bars[-1], quote_volume=D(800))
        self.book = replace(self.book, bid=D("109.74"))
        path = self._seed_continuation(bars)
        with patch.dict(os.environ, LIVE_CONTINUATION="on", LIVE_MARKET_RADAR="on",
                        LIVE_EARLY_MOMENTUM="on", LIVE_SURGE_MAX_RISE_BPS="135", DIAGNOSTICS_DIR=str(self.root)):
            report = await self.report(110, bars, negative_horizons=True)
            row = report["markets"][0]
            self.assertTrue(row.get("adaptive_cost"), row["reason"])
            self.assertGreater(row["required_rise_bps"], 120)
            self.assertLessEqual(row["required_rise_bps"], row["allowed_bps"])
            self.assertLessEqual(row["allowed_bps"], 135)
            self.assertTrue(row["exit_trained"])
            self.assertGreater(self.verify(report, bars=bars), 0)
            qty = confirm(self.root, _SETTINGS, report, row, self.pair, self.book, bars, D(6), _NOW)
            self.assertGreater(qty, 0)
            self.assertLessEqual(qty * self.book.ask * D("1.01"), 6)
            self.assertEqual(self.verify(report, bars=_breakout_bars()), 0)
            self.assertEqual(self.verify(report, bars=bars, book=replace(self.book, bid=D("109.50"))), 0)
            for key, value in (("LIVE_EARLY_MOMENTUM", "off"), ("LIVE_SURGE_MAX_RISE_BPS", "120"),
                               ("LIVE_SURGE_MAX_RISE_BPS", "136"), ("LIVE_MARKET_RADAR", "off")):
                with patch.dict(os.environ, {key: value}):
                    self.assertEqual(self.verify(report, bars=bars), 0)
            with patch("bot.exit_learning.load_paths", return_value={}):
                self.assertEqual(self.verify(report, bars=bars), 0)
            for field in (dict(adaptive_cost=None), dict(allowed_bps=136), dict(continuation=None)):
                self.assertEqual(self.verify(dict(report, markets=[dict(row, **field)]), bars=bars), 0)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE outcomes SET net='0.001'")
            self.assertEqual(self.verify(report, bars=bars), 0)

    async def test_continuation_needs_independent_history_and_valid_exit_model(self):
        bars = _breakout_bars()
        path = self._seed_continuation(bars)
        with patch.dict(os.environ, LIVE_CONTINUATION="on", LIVE_MARKET_RADAR="on",
                        DIAGNOSTICS_DIR=str(self.root)):
            report = await self.report(110, bars, negative_horizons=True)
            row = report["markets"][0]
            self.assertLess(row["forecasts"][0]["estimated_net_usdt"], 0)
            passed = [c for c in row["forecasts"] if c["admitted"]]
            self.assertEqual([c["minutes"] for c in passed], [120])
            self.assertLess(passed[0]["original_estimated_net_usdt"], 0)
            self.assertEqual(passed[0]["reason"], row["reason"])
            self.assertTrue(row.get("continuation"), row["reason"])
            self.assertEqual(pick(report, _NOW)["horizon_minutes"], 120)
            self.assertGreater(self.verify(report, bars=bars), 0)
            self.assertEqual(self.verify(report, bars=bars, book=replace(self.book, bid=D(105))), 0)
            self.assertEqual(self.verify(report, bars=bars[:-1] + [replace(bars[-1], quote_volume=D(99))]), 0)
            for changes in (dict(horizon_minutes=60), dict(continuation=None), dict(trigger="SMA 9/21")):
                self.assertEqual(self.verify(dict(report, markets=[dict(row, **changes)]), bars=bars), 0)
            with patch.dict(os.environ, LIVE_CONTINUATION="off"):
                self.assertIsNone(pick(report, _NOW))
                self.assertEqual(self.verify(report, bars=bars), 0)
            with patch("bot.exit_learning.load_paths", return_value={}):
                self.assertEqual(self.verify(report, bars=bars), 0)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE monitor SET observed=?", (_NOW - 45_001,))
            self.assertEqual(self.verify(report, bars=bars), 0)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE monitor SET observed=?, fee='0.001'", (_NOW,))
            self.assertEqual(self.verify(report, bars=bars), 0)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("UPDATE monitor SET fee=?", (str(self.config.fee_rate),))
                db.execute("UPDATE outcomes SET net='-0.3'")
            self.assertEqual(self.verify(report, bars=bars), 0)

    async def test_new_quarter_market_must_pass_independent_worker_recheck(self):
        bars = _quarter(end=_START + 102 * BAR_MS)
        now = bars[-1].close_time + 2001
        self.stats["ticker_ms"] = now
        self.book = replace(self.book, quote_expires_ms=now + 9000)
        report = await self.report(112, bars, now=now)
        self.assertEqual(pick(report, now)["trigger"], "SMA 9/21 15m")
        self.assertGreater(self.verify(report, bars=bars, now=now), 0)
        changed = bars[:-1] + [replace(bars[-1], close=D(100))]
        self.assertEqual(self.verify(report, bars=changed, now=now), 0)
        self.assertEqual(self.verify(report, bars=bars, now=now + 60000), 0)

    async def test_breakout_rechecked_with_fresh_worker_activity_and_flag(self):
        bars = _breakout_bars()
        close = bars[-1].close_time

        def response(request):
            self.assertEqual(dict(request.url.params), {
                "symbol": self.pair.symbol, "interval": "5m", "limit": "100", "endTime": str(close),
            })
            return httpx.Response(200, json=[
                [b.open_time, str(b.close), str(b.high), str(b.low), str(b.close), "1", b.close_time,
                 str(b.quote_volume)] for b in bars
            ])

        with patch.dict(os.environ, LIVE_MARKET_RADAR="on"):
            report = await self.report(112, bars)
            self.assertEqual(pick(report, _NOW)["trigger"], "Breakout 5m")
            async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
                fresh = await candles(client, self.pair, close)
            self.assertEqual(fresh, bars)
            self.assertGreater(self.verify(report, bars=fresh), 0)
            self.assertEqual(self.verify(report, bars=fresh[:-1] + [replace(fresh[-1], quote_volume=D(199))]), 0)
            self.assertEqual(self.verify(report, bars=fresh[:-2] + [replace(fresh[-2], high=D(110)), fresh[-1]]), 0)
            self.assertEqual(self.verify(report, bars=fresh[:-1] + [_BARS[-1]]), 0)
            with patch("bot.exit_learning.load_paths", return_value={}):
                self.assertEqual(self.verify(report, bars=fresh), 0)
        with patch.dict(os.environ, LIVE_MARKET_RADAR="off"):
            self.assertIsNone(pick(report, _NOW))
            self.assertEqual(self.verify(report, bars=fresh), 0)

    async def test_rejected_buy_carries_entry_lot_through_diagnostics_and_training(self):
        report = await self.report(110, negative_horizons=True)
        self.assertFalse(report["markets"][0]["admitted"])
        tracker = Observations(self.root / "observations.db")
        stamp, rows = _ingest(tracker, self.root, 0, _NOW)
        self.assertEqual(D(rows[0]["quantity"]), D(".072"))
        tracker.record(self.config, stamp+60000, [], self.root)
        due = stamp + 900000
        book = replace(self.book, bid=D(113), ask=D(114), quantity_step=D(".009"), quote_expires_ms=due+1000)
        tracker.mark(due, {(_NAME, 1): (due, book, "stream")})
        with closing(tracker.connect()) as db, db:
            db.execute("""INSERT INTO missed_samples SELECT id,
                       '{"spread_pct":0.1,"momentum_5_pct":1,"volume_ratio":3}',NULL FROM observations""")
        with patch.dict(os.environ, DIAGNOSTICS_DIR=str(self.root)):
            example, = history(due+60000, _SETTINGS)
            expected = D(".064") * (D(113)*D(".999")*D(".995956") - D("110.11")/D(".995956"))
            self.assertAlmostEqual(example.net_per_usdt, float(expected/8))
            with closing(tracker.connect()) as db, db:
                db.execute("UPDATE observations SET candidate=json_remove(candidate,'$.quantity')")
            self.assertEqual(list(history(due+60000, _SETTINGS)), [])

    async def test_recompute_long_model_and_never_replay_when_signal_or_model_changes(self):
        report = await self.report()
        row = pick(report, _NOW)
        self.assertIn(row["horizon_minutes"], (180, 240))
        self.assertEqual(row["trigger"], "SMA 9/21")
        quantity = self.verify(report)
        self.assertGreater(quantity, 0)
        self.assertLessEqual(quantity * self.book.ask * D("1.01"), 8)
        self.assertEqual(self.verify(report, book=replace(self.book, free_quote=D("7"))), 0)
        self.assertEqual(self.verify(report, book=replace(self.book, bid_quantity=D(".001"))), 0)
        self.assertEqual(self.verify(report, book=replace(self.book, bid=D(100))), 0)
        self.assertEqual(self.verify(report, now=_NOW + 26000), 0)
        self.assertEqual(self.verify(report, bars=_BARS[:-1]), 0)
        with patch("bot.combined_models.load_models", return_value={}):
            self.assertEqual(self.verify(report), 0)
        with patch("bot.exit_learning.load_paths", return_value={}):
            self.assertEqual(self.verify(report), 0)
        self.assertIsNone(pick(report, _NOW, cooldowns={_NAME: _NOW + 1000}))
        other = dict(row, market="NEW/USDT")
        self.assertEqual(pick(dict(report, markets=[row, other]), _NOW,
                              cooldowns={_NAME: _NOW + 1000}), other)
        for change in (dict(wins=14, probability=.56), dict(exit_trained=False), dict(median_net_usdt=0)):
            self.assertIsNone(pick(dict(report, markets=[dict(row, **change)]), _NOW))
        for change in (dict(trigger="SMA 5/13"), dict(kind=3), dict(horizon_minutes=120),
                       dict(dynamic_trend=True), dict(estimated_net_usdt=0), dict(order_limit_usdt="8.01")):
            self.assertEqual(self.verify(dict(report, markets=[dict(row, **change)])), 0)
        self.assertEqual(self.verify(dict(report, mode="paper")), 0)
        self.assertIsNone(pick(report, report["ends_ms"]))
        self.assertFalse(load_models(self.root / FILENAME, [(_NAME, 3)], self.cutoff))
        self.assertFalse(load_models(self.root / FILENAME, [(_NAME, 1)], self.cutoff + 1))
        with patch.dict(os.environ, LIVE_MULTI_COMBINED="off"):
            self.assertIsNone(pick(report, _NOW))
            self.assertEqual(self.verify(report), 0)

    async def test_fast_signal_confirmation_requires_matching_trigger_and_same_candle(self):
        bars = [replace(b, close=D(v)) for b, v in zip(_BARS, [90] * 79 + [100] * 20 + [110])]
        report = await self.report(112, bars)
        self.assertEqual(pick(report, _NOW)["trigger"], "SMA 5/13")
        self.assertGreater(self.verify(report, bars=bars), 0)
        self.assertEqual(self.verify(report), 0)
        view = display(self.root, _NOW)
        self.assertTrue(view["strategies"])
        self.assertEqual(view["last_decisions"][0]["trigger"], "SMA 5/13")
        self.assertEqual(view["coverage"]["model240_ready"], 1)

    async def test_newer_empty_snapshot_never_selects_historical_buy(self):
        report = await self.report()
        self.assertIsNotNone(pick(report, _NOW))
        self.store.observe(self.config, _NOW + 1, {_NAME: self.book}, [], [], self.stats)
        self.assertIsNone(opportunity_report(self.root, _NOW + 1))
        publish(self.root, self.config, _NOW + 1, [], dict(report["coverage"], ready=0))
        publish(self.root, self.config, _NOW, report["markets"], report["coverage"])
        view = display(self.root, _NOW + 1)
        self.assertIsNone(view["candidate"])
        self.assertEqual(len(view["last_decisions"]), 1)
        self.assertEqual(read_report(self.root, _NOW + 26000)["status"], "stale")

    async def _run_worker(self, *, replace_signal, max_buy=8):
        report = await self.report(112)
        self.assertTrue(pick(report, _NOW))
        store = LiveStore(self.root / "live.db")
        store.initialize()
        store.set_settings(True, D(8), _NOW - 300_000)

        async def read(*args, **kwargs):
            if replace_signal:
                publish(self.root, self.config, _NOW + 1, [], dict(report["coverage"], ready=0))
            return self.book

        async def send(*args, **order):
            order["before_post"]()
            self.assertTrue(order["fill_or_kill"])
            self.assertEqual((order["pair"], order["side"]), (_NAME, "BUY"))
            qty = order["quantity"]
            self.assertLessEqual(qty * order["price"] * D("1.01"), max_buy)
            return OrderReport("345", "filled", qty, qty * order["price"], D(0), D(".03"), True, True)

        with (patch.dict(os.environ, RESEARCH_DIR=str(self.root), LIVE_SCALPING_PILOT="collect",
                         TOKOCRYPTO_TRADE_API_KEY="local", TOKOCRYPTO_TRADE_API_SECRET="local"),
              patch("bot.live_multi.now_ms", return_value=_NOW),
              patch("bot.live_worker.now_ms", return_value=_NOW),
              patch("bot.live_multi.directory", return_value={_NAME: self.pair}),
              patch("bot.live_multi.candles", return_value=_BARS),
              patch("bot.live_multi.venue.read_market", side_effect=read),
              patch("bot.live_multi.venue.submit_order", side_effect=send) as submit):
            worker = MultiWorker(store, _SETTINGS)
            worker.start = _NOW - 300_000
            await worker.tick(None)
            self.assertEqual(submit.await_count, 0 if replace_signal else 1)
            return worker.ledger.report(_NOW)

    async def test_only_one_combined_buy_reaches_mock_exchange(self):
        status = await self._run_worker(replace_signal=False)
        self.assertEqual(status["market"], _NAME)
        self.assertEqual(status["max_hold_minutes"], 240)
        self.assertEqual(status["trigger"], "SMA 9/21")
        self.assertEqual(status["exit_policy"], "adaptive")
        self.assertTrue(status["profit_lock"])
        saved = status["orders"][0]["prediction"]
        self.assertEqual(saved["wins"], 25)
        self.assertEqual(saved["observed_ms"], _NOW)
        self.assertEqual(saved["horizon_minutes"], status["entry_horizon_minutes"])

    async def test_new_pair_confirms_under_reduced_budget_with_combined_scanner(self):
        from bot.multi_risk import report

        with patch.dict(os.environ, LIVE_MULTI_AI_RISK="tiered"):
            status = await self._run_worker(replace_signal=False, max_buy=6)
            self.assertEqual(status["market"], _NAME)
            risk = report(LiveStore(self.root / "live.db"), _SETTINGS, _NOW)["risk"]["latest"]
            self.assertEqual((risk["level"], risk["cap_usdt"]), ("medium", "6"))

    async def test_replaced_snapshot_blocks_order_even_if_price_is_unchanged(self):
        status = await self._run_worker(replace_signal=True)
        self.assertFalse(status["orders"])
