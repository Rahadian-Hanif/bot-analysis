import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace

from bot.exit_learning import load_paths, rescore, save_paths, train, _simulate
from bot.training_strategy import BAR_MS
from tests.test_horizon_model import _bars, _START, _CONFIG, _BOOK


class ExitLearningTests(unittest.TestCase):
    def setUp(self):
        self.bars = [replace(b, low=D(100)) for b in _bars(500)]
        self.model = train(self.bars, _START)

    def test_only_closed_paths_before_cutoff(self):
        for row in self.model.estimator.normalized_examples:
            self.assertLess(row.signal_ms + 48 * BAR_MS, _START)
        with self.assertRaises(ValueError):
            train(self.bars, _START - BAR_MS)
        with self.assertRaises(ValueError):
            train(self.bars[:142] + self.bars[143:], _START)
        self.assertIsNone(train(self.bars[-180:], _START))

    def test_protective_low_before_profitable_close_and_costs(self):
        base = _simulate(self.model, 101, 180, _CONFIG, _BOOK, False)
        self.assertGreater(base, 0)
        self.assertLess(base, D(".03"))
        self.assertLess(_simulate(self.model, 101, 180, _CONFIG, replace(_BOOK, bid=D(109)), False), base)
        # The first bar's stop overrides the optimistic eventual close.
        stopped = train(_bars(500), _START)
        self.assertLess(_simulate(stopped, 101, 180, _CONFIG, _BOOK, False), D("-.2"))

    def test_exit_training_rejects_unavailable_or_wrong_market(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, pair = Path(tmp), SimpleNamespace(market="TEST/USDT", kind=1)
            key = pair.market, pair.kind
            save_paths(path, pair, self.bars, _START)
            self.assertFalse(load_paths(path, [(pair.market, 3)], _START))
            self.assertFalse(load_paths(path, [key], _START + BAR_MS))
            model = load_paths(path, [key], _START)[key]
            for item in (None, {}, replace(model, cutoff=_START + 1)):
                result = dict(minutes=30, admitted=True)
                rescore([result], item, self.model.prices[-100:], _START + BAR_MS - 1, _CONFIG, _BOOK)
                self.assertFalse(result["admitted"])

    def test_exit_outcomes_replace_the_terminal_move(self):
        failed = train(_bars(500), _START)
        for model, wins in ((self.model, 25), (failed, 0)):
            choices = [dict(minutes=m, admitted=True) for m in (15, 30, 60, 120, 180, 240)]
            rescore(choices, model, self.model.prices[-100:], _START + BAR_MS - 1, _CONFIG, _BOOK)
            for row in choices:
                self.assertTrue(row["exit_trained"])
                self.assertEqual(row["wins"], wins)
                self.assertEqual(row["median_net_usdt"] > 0, bool(wins))
                self.assertEqual(row["estimated_net_usdt"] > 0, bool(wins))
