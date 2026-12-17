import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot.full_feed import Public
from bot.full_models import ModelBank, _fit, fit_horizons, freeze
from bot.full_scanner_store import FullScannerStore
from bot.horizon_scan import HorizonScan
from bot.multi_signals import opportunity_report, pick
from bot.paper180_bank import PaperBank, read_models, save_model
from bot.scanner_readiness import Readiness
from bot.scanner_strategy import Scanner
from bot.training_strategy import BAR_MS
from tests.test_adaptive_model import _START, _history
from tests.test_full_universe import _pairs, _row
from tests.test_horizon_model import _bars, _BOOK, _candles
from tests.test_multi_signals import _BARS, _NAME, _NOW


class ReadinessTests(unittest.TestCase):
    def test_entry_window_is_one_real_observation_and_not_a_union(self):
        watch = Readiness()
        feed = SimpleNamespace(cached=5, cache_ok=True, standby=["C"])
        candles = _candles()
        end = candles[-1].close_time + 1
        book = replace(_BOOK, bid_quantity=Decimal(5), ask_quantity=Decimal(5), quote_expires_ms=end + 200_000)
        names = ["A", "B"]
        models = {"A": {30: 1, 60: 1, 120: 1}, "B": {}}

        def measure(now, fresh):
            rows = [dict(market=n, status="ready") for n in fresh]
            return watch.measure(feed, names, rows, models, models, dict.fromkeys(fresh, book),
                                 dict.fromkeys(names, candles), now)

        self.assertEqual(measure(end, ["B"])["window_complete"], 0)
        second = measure(end + 30_000, ["A"])
        self.assertEqual((second["window_ready"], second["window_complete"], second["window_total"]), (1, 1, 2))
        self.assertEqual((second["missing_quotes"], second["missing_horizons"], second["missing_candles"]), (1, 1, 0))
        late = measure(end + 60_000, names)
        self.assertEqual((late["window_ready"], late["window_samples"]), (1, 2))
        next_tick = measure(end + BAR_MS, names)
        self.assertEqual((next_tick["window_ready"], next_tick["window_samples"]), (0, 1))
        self.assertEqual((next_tick["missing_candles"], next_tick["missing_quotes"]), (2, 2))


class PaperScannerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = FullScannerStore(self.root)
        self.config = self.store.initialize(_START)
        self.cutoff = freeze(self.root, self.config.model_generated_ms)
        self.pair = _pairs(_row("0G"))[_NAME]
        self.bank = ModelBank(self.root, self.cutoff, Public(AsyncMock()), Scanner(self.config, {}))

    async def test_training_reuses_latest_page_and_loads_only_same_venue_and_cutoff(self):
        trial = PaperBank(self.root, self.bank)
        bars = _bars(2000)
        key = (_NAME, self.pair.kind)
        self.bank.recent[key] = bars[-1000:]
        with patch("bot.paper180_bank._history", new=AsyncMock(return_value=bars[:1000])) as fetch:
            model = await trial._train(self.pair)
            fetch.assert_awaited_once_with(self.bank.api, self.pair, bars[-1000].open_ms)
        self.assertGreater(len(model[180].normalized_examples), 25)
        self.assertFalse(read_models(trial.path, [(_NAME, 3)], self.cutoff))
        self.assertFalse(read_models(trial.path, [key], self.cutoff + BAR_MS))
        restart = PaperBank(self.root, self.bank)
        self.assertIn(_NAME, await restart.sync({_NAME: self.pair}, [_NAME], _NOW))
        self.assertIsNone(restart.job)
        self.bank.api.client.get.assert_not_awaited()

    async def test_shared_snapshot_publishes_experiment_only_to_paper_database(self):
        bank = self.bank
        model = _fit(bank.path, self.pair, _history(111), self.cutoff)
        bank.scanner = Scanner(self.config, {_NAME: model})
        bank.active[_NAME] = self.pair.kind
        fit_horizons(bank.path, self.pair, _bars(), self.cutoff)
        scan = HorizonScan(self.root, bank)
        save_model(scan.experimental.path, self.pair, _bars(2000), self.cutoff)
        feed = SimpleNamespace(pairs={_NAME: self.pair}, dynamic_selected=[_NAME], config=self.config,
                               cached=1, cache_ok=True, standby=[])
        snapshot = replace(_BOOK, bid_quantity=Decimal(5), ask_quantity=Decimal(5), quote_expires_ms=_NOW + 5000)
        books, candles = {_NAME: snapshot}, {_NAME: _BARS}
        stats = dict(ready=1, eight_ready=0, shortlisted=1, ticker_ms=_NOW, reason=None, cutoff_ms=self.cutoff)
        self.store.observe(self.config, _NOW, books, [], [], stats)
        await scan.observe(feed, _NOW, books, candles, [], stats)
        source = opportunity_report(self.root, _NOW)
        trial = scan.trial.report(_NOW)
        self.assertEqual(source["coverage"]["readiness"]["complete"], 1)
        self.assertEqual(trial["coverage"]["model180_ready"], 1)
        self.assertEqual([x["minutes"] for x in source["markets"][0]["forecasts"]], [15, 30, 60, 120])
        self.assertEqual(trial["markets"][0]["forecasts"][-1]["minutes"], 180)
        self.assertIsNone(pick(dict(source, markets=[dict(source["markets"][0], horizon_minutes=180)]), _NOW))
        with patch.object(scan.trial, "observe", side_effect=OSError):
            await scan.observe(feed, _NOW + 1, books, candles, [], stats)
        self.assertEqual(scan.paper.report(_NOW + 1)["last_observed_ms"], _NOW + 1)
        self.assertEqual(scan.trial.report(_NOW + 1)["last_observed_ms"], _NOW)
