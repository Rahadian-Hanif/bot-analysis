import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

from bot.breakeven_model import AnalogExample, fit_move_estimator
from bot.live_learning_labels import LiveOutcome, LiveOutcomeBatch
from bot.live_learning_paper import _config, _decode_model, _fit, _freeze_trial, _paths, _score, read_live_learning_report
from bot.policy_paper import _write_json
from bot.quote_paper import _TRIAL_FILE as _QUOTE_TRIAL
from bot.training_strategy import FEATURE_NAMES
from tests.test_quote_paper import _quote


_START = 1_800_000_000_000
_FEATURES = (1.0,) * len(FEATURE_NAMES)


class LiveLearningPaperTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.directory = Path(storage.name)
        _write_json(self.directory / _QUOTE_TRIAL, {
            "max_daily_loss_usdt": "1",
            "policy": {"slippage_bps": "10", "settings": {
                "symbol": "BTC/USDT", "interval": "15m", "fast_ma": 9, "slow_ma": 21,
                "fee_rate": "0.004044", "trade_quote": "8", "stop_loss": "0.03",
                "max_position_quote": "250", "live_max_entry_rise_bps": "120",
            }},
        })
        with patch("bot.live_learning_paper._now_ms", return_value=_START - 1):
            self.trial = _freeze_trial(self.directory)
        self.starts, self.ends = self.trial["bounds_ms"][:2]

    async def test_fit_ignores_outcomes_at_or_after_cutoff_and_requires_profitable_examples(self):
        cutoff = _START
        cases = tuple(
            LiveOutcome(cutoff - 1000 - i, cutoff - 1 if i < 20 else cutoff,
                        Decimal(80 if i >= 16 else -50), Decimal(0), Decimal("0.99"))
            for i in range(21)
        )
        with (
            patch("bot.live_learning_paper.read_live_outcomes", return_value=LiveOutcomeBatch(cases, {}, True)),
            patch("bot.live_learning_paper.public_buy_features", AsyncMock(return_value=_FEATURES)) as features,
        ):
            result = await _fit(None, None, None, cutoff, self.trial)
        self.assertEqual(result["training"]["examples"], 20)
        self.assertEqual(result["training"]["wins"], 4)
        self.assertEqual(result["training"]["excluded"], {"outside_cutoff": 1})
        self.assertEqual(result["training"]["state"], "insufficient_samples")
        self.assertEqual(features.await_count, 20)
        self.assertIsNone(result["model"])

    async def test_fit_learns_from_resolved_wins_and_losses(self):
        cutoff = _START
        winning_features = (5.0,) * len(FEATURE_NAMES)
        cases = tuple(
            LiveOutcome(cutoff - 1000 - i, cutoff - 1, Decimal(80 if i < 6 else -20), Decimal(0), Decimal("0.99"))
            for i in range(20)
        )
        with (
            patch("bot.live_learning_paper.read_live_outcomes", return_value=LiveOutcomeBatch(cases, {}, True)),
            patch("bot.live_learning_paper.public_buy_features", AsyncMock(
                side_effect=[*([_FEATURES] * 14), *([winning_features] * 6)],
            )),
        ):
            result = await _fit(None, None, None, cutoff, self.trial)
        self.assertEqual(result["training"]["state"], "ready")
        model = _decode_model(result["model"])
        self.assertEqual(_score(model, None), (None, None))
        self.assertEqual(_score(model, winning_features), (0.6, None))

    def test_six_profitable_analogs_with_negative_mean_still_reject_buy(self):
        model = fit_move_estimator(
            [AnalogExample(_START - i, _FEATURES, Decimal(20 if i < 6 else -80)) for i in range(10)],
            neighbors=10,
        )
        hits, rejection = _score(model, _FEATURES)
        self.assertEqual(hits, 0.6)
        self.assertIsNotNone(rejection)

    def test_insufficient_model_keeps_baseline_but_hides_candidate_pnl(self):
        path, store = _paths(self.directory, self.starts)
        config = _config(self.trial, self.starts, self.ends)
        store.initialize(config)
        _write_json(path, {
            "training": {"state": "insufficient_samples", "cutoff_ms": config.model_generated_ms, "examples": 6},
            "model": None,
        })
        observed = self.starts + 1000
        store.apply_market(_quote("48999.99", "49000.01", observed), observed, self.starts, "BUY")
        report = read_live_learning_report(self.directory, now_ms=observed)
        period = report["periods"][0]
        self.assertEqual(period["arms"]["baseline"]["buys"], 1)
        self.assertIsNone(period["arms"]["candidate"])
        self.assertIsNone(period["filtered_outcomes"])
        self.assertEqual(period["unscored_buys"], 1)
