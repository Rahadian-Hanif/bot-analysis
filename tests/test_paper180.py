"""Paper-only three-hour forecasts, execution and isolation from the live bridge."""

import json
import tempfile
import unittest
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path

from bot.adaptive_paper import trial_config
from bot.horizon_model import HORIZONS, decode_horizons
from bot.horizon_paper import HorizonPaper
from bot.multi_hold import STAGES
from bot.multi_signals import pick
from bot.paper180 import Paper180, decode_180, rank_180, train_180
from tests.test_horizon_model import _BOOK as MODEL_BOOK, _CONFIG, _START, _bars, _candles
from tests.test_horizon_paper import _BAR, _BOOK, _MINUTE, _NAME, _OPEN, _row, _up


class Paper180ForecastTests(unittest.TestCase):
    def test_labels_are_disjoint_and_cannot_be_loaded_as_live_models(self):
        saved = json.loads(json.dumps(train_180(_bars(), _START)))
        model = decode_180(saved, _START)[180]
        duration = 180 * _MINUTE
        labels = model.normalized_examples
        self.assertEqual(len(labels), 25)
        self.assertTrue(all(b.signal_ms - a.signal_ms == duration for a, b in zip(labels, labels[1:])))
        self.assertLess(labels[-1].signal_ms + duration, _START)
        self.assertEqual(decode_180(train_180(_bars(963), _START), _START), {})
        self.assertEqual(HORIZONS, (30, 60, 120))
        self.assertEqual(STAGES, (15, 30, 60, 120))
        with self.assertRaises(ValueError):
            decode_horizons(saved, _START)
        with self.assertRaises(ValueError):
            decode_180(saved, _START + 1)
        saved["models"]["180"]["estimator"]["normalized_examples"][-1]["signal_ms"] += duration
        with self.assertRaises(ValueError):
            decode_180(saved, _START)

    def test_rank_is_independent_and_keeps_the_short_forecast_priority(self):
        bars = _candles()
        models = {_NAME: decode_180(train_180(_bars(), _START), _START)}
        row = _row(bars[-1].close_time + 1, horizon_minutes=60, order_limit_usdt="6.1",
                   forecasts=[dict(minutes=15, admitted=False)])
        original = deepcopy(row)

        def rank(candidate, data=models, book=MODEL_BOOK):
            return rank_180([candidate], data, {_NAME: bars}, _CONFIG, {_NAME: book})[0]

        added = rank(row)
        self.assertEqual(row, original)
        self.assertEqual(added["horizon_minutes"], 180)
        self.assertTrue(added["forecasts"][-1]["admitted"])
        self.assertAlmostEqual(added["estimated_net_usdt"], 6.1 * (1.03 * 109.99 / 110 * .995956**2 * .999 / 1.001 - 1))
        self.assertEqual(rank(dict(row, horizon_minutes=15))["horizon_minutes"], 15)
        self.assertEqual(rank(dict(row, estimated_net_usdt=1))["horizon_minutes"], 60)
        self.assertEqual(rank(row, {})["horizon_minutes"], 60)
        self.assertEqual(rank(row, book=replace(MODEL_BOOK, bid=D("109.5")))["horizon_minutes"], 60)
        self.assertEqual(rank(dict(row, order_limit_usdt="0"))["horizon_minutes"], 60)
        self.assertEqual(rank(dict(row, signal="HOLD"))["horizon_minutes"], 60)

    def test_three_hour_deadline_must_precede_the_last_observation_boundary(self):
        bars = _candles()
        now = bars[-1].close_time + 20_001
        model = decode_180(train_180(_bars(2000), _START), _START)
        self.assertEqual(len(model[180].normalized_examples), 53)
        self.assertEqual(model[180].neighbors, 25)
        row = _row(now, horizon_minutes=60, order_limit_usdt="8", forecasts=[dict(minutes=15, admitted=False)])
        config = replace(_CONFIG, ends_ms=now + 180 * _MINUTE)

        def rank(at):
            return rank_180([row], {_NAME: model}, {_NAME: bars}, config, {_NAME: MODEL_BOOK}, now=at)[0]

        self.assertEqual(rank(now - 10_000)["horizon_minutes"], 180)
        for at in (now, now + 1000):
            candidate = rank(at)
            self.assertEqual(candidate["horizon_minutes"], 60)
            self.assertTrue(candidate["admitted"])
            self.assertFalse(candidate["forecasts"][-1]["admitted"])


class Paper180WalletTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.config = trial_config(_OPEN - 4 * _BAR)
        self.coverage = dict(ready=1, shortlisted=1, horizon_ready=1, model180_ready=1, ticker_ms=_OPEN - 1000)
        self.store = Paper180(self.directory)
        self.start = _OPEN - 10_000
        self.store.observe(self.config, self.start, {}, {}, [], [], self.coverage)

    def enter(self, *, horizon=180, coverage=None):
        baseline = _row(_OPEN, order_limit_usdt="8", horizon_minutes=60)
        row = dict(baseline, horizon_minutes=horizon)
        self.store.observe(self.config, _OPEN, {_NAME: _BOOK}, {_NAME: _up(_OPEN, "1")},
                           [row], [baseline], coverage or self.coverage)
        return self.store.report(_OPEN)

    def tick(self, minutes, price, *, candles=True):
        now = _OPEN + minutes * _MINUTE
        book = replace(_BOOK, bid=D(price), ask=D(price) + D(".0001"), quote_expires_ms=now + 5000)
        history = {_NAME: _up(now, price)} if candles else {}
        self.store.observe(self.config, now, {_NAME: book}, history, [], [], self.coverage)
        return self.store.report(now)

    def to_120(self, horizon=180):
        result = self.enter(horizon=horizon)
        self.assertEqual(result["started_ms"], self.start)
        self.assertEqual(self.store.required(), {_NAME})
        self.assertIsNone(HorizonPaper(self.directory).report(_OPEN))
        if horizon == 180:
            self.assertIsNone(pick(result, _OPEN))
        self.assertEqual([a["buys"] for a in result["arms"].values()], [1, 1])
        for minutes, price in ((15, "1.006"), (30, "1.03"), (60, "1.04")):
            result = self.tick(minutes, price)
        for arm in result["arms"].values():
            self.assertEqual(arm["recoveries"], 1)
            self.assertEqual(arm["hold_minutes"], 120)

    def test_only_a_180_admission_can_extend_and_it_survives_restart(self):
        self.to_120()
        result = self.tick(120, "1.05")
        self.assertEqual(result["arms"]["baseline"]["sells"], 1)
        self.assertEqual(result["arms"]["candidate"]["hold_minutes"], 180)
        self.store = Paper180(self.directory)
        result = self.tick(180, "1.06")
        arm = result["arms"]["candidate"]
        self.assertEqual((arm["sells"], arm["buys_180"], arm["extensions_180"]), (1, 1, 1))
        self.assertGreater(D(arm["fees_usdt"]), 0)
        self.assertGreater(D(result["delta_net_usdt"]), 0)
        self.assertEqual(result["decisions"][0]["duration_ms"], 180 * _MINUTE)

    def test_common_signals_keep_existing_ceiling(self):
        self.to_120(horizon=60)
        result = self.tick(120, "1.05")
        self.assertEqual(result["arms"]["candidate"], result["arms"]["baseline"])
        self.assertEqual(result["arms"]["candidate"]["sells"], 1)

    def test_missing_history_blocks_extension(self):
        self.to_120()
        result = self.tick(120, "1.05", candles=False)
        self.assertEqual(result["arms"]["candidate"]["extensions_180"], 0)
        self.assertEqual(result["arms"]["candidate"]["sells"], 1)

    def test_no_buy_on_expired_signal_or_if_180_does_not_fit(self):
        result = self.enter(coverage=dict(self.coverage, ticker_ms=_OPEN - _BAR))
        self.assertEqual(result["arms"]["candidate"]["buys"], 0)
        self.assertEqual(result["arms"]["baseline"]["buys"], 0)
        now = self.config.ends_ms // _BAR * _BAR - 130 * _MINUTE + 4000
        baseline = _row(now, order_limit_usdt="8", horizon_minutes=60)
        self.store.observe(self.config, now, {_NAME: replace(_BOOK, quote_expires_ms=now + 5000)}, {},
                           [dict(baseline, horizon_minutes=180)], [baseline], dict(self.coverage, ticker_ms=now))
        arms = self.store.report(now)["arms"]
        self.assertEqual(arms["candidate"]["buys"], 0)
        self.assertEqual(arms["baseline"]["buys"], 1)

    def test_late_losses_still_trigger_risk_guards(self):
        self.to_120()
        self.tick(120, "1.05")
        arm = self.tick(129, ".80")["arms"]["candidate"]
        self.assertTrue(arm["daily_halted"])
        self.assertEqual(arm["sells"], 1)
        self.assertLess(D(arm["realized_usdt"]), -1)

    def test_exact_end_cannot_admit_an_unclosable_180_position(self):
        self.store = Paper180(self.directory / "short")
        self.config = replace(self.config, ends_ms=_OPEN + 180 * _MINUTE)
        self.store.observe(self.config, self.start, {}, {}, [], [], self.coverage)
        arms = self.enter()["arms"]
        self.assertEqual(arms["candidate"]["buys"], 0)
        self.assertEqual(arms["baseline"]["buys"], 1)
