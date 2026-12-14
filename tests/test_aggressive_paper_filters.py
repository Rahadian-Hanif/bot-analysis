import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from bot.aggressive_paper_filters import decode_filter_specs, freeze_filter_specs
from bot.training_strategy import FEATURE_NAMES


_FEATURES = tuple(0.0 for _ in FEATURE_NAMES)
_WIDTH = len(_FEATURES)
_CUTOFF = 1_800_000_000_000
_SETTINGS = {
    "symbol": "BTC/USDT", "interval": "15m", "initial_quote": "1000", "trade_quote": "8",
    "max_position_quote": "8", "max_daily_loss_quote": "1",
    "stop_loss": "0.03", "fee_rate": "0.004044", "slippage": "0.001",
    "poll_seconds": 30, "fast_ma": 9, "slow_ma": 21,
}


def _spec(kind, model, threshold):
    return {
        "status": "ready", "kind": kind, "settings": _SETTINGS,
        "threshold": threshold, "model": model, "model_cutoff_ms": _CUTOFF,
    }


def _analogs(returns):
    return {
        "centers": _FEATURES,
        "scales": [1.0] * _WIDTH,
        "neighbors": len(returns),
        "normalized_examples": [
            {"signal_ms": _CUTOFF - (index + 1) * 900_000, "features": _FEATURES, "move_bps": value}
            for index, value in enumerate(returns)
        ],
    }


class AggressivePaperFiltersTests(unittest.TestCase):
    def test_logistic_retains_frozen_model_and_only_lowers_the_admission_cutoff(self):
        model = {"means": _FEATURES, "scales": [1.0] * _WIDTH, "weights": _FEATURES, "intercept": math.log(1.5)}
        result = decode_filter_specs({"forward": _spec("logistic", model, "65")})["forward"]
        self.assertEqual(result.status, "ready")
        self.assertEqual(result.admit(_FEATURES), (False, True))
        self.assertEqual(result.admit(None), (False, False))

    def test_policy_and_live_learning_relax_hit_rate_without_accepting_negative_expectation(self):
        positives = ["25"] * 3 + ["-3"] * 7
        negatives = ["25"] * 3 + ["-30"] * 7
        for name, kind in (("policy", "break-even"), ("live-learning", "profitable")):
            for returns, expected in ((positives, (False, True)), (negatives, (False, False))):
                with self.subTest(name=name, returns=returns):
                    spec = decode_filter_specs({name: _spec(kind, _analogs(returns), "40")})[name]
                    self.assertEqual(spec.admit(_FEATURES), expected)

    def test_quote_preserves_hit_rate_and_tolerates_only_a_small_expected_loss(self):
        cases = [
            (["20"] * 6 + ["-50"] * 4, (False, True)),
            (["20"] * 6 + ["-70"] * 4, (False, False)),
            (["20"] * 5 + ["-25"] * 5, (False, False)),
        ]
        for returns, expected in cases:
            with self.subTest(returns=returns):
                spec = decode_filter_specs({"quote": _spec("quote", _analogs(returns), "60")})["quote"]
                self.assertEqual(spec.admit(_FEATURES), expected)

    def test_two_hour_relaxes_only_the_forecast_hurdle(self):
        spec = decode_filter_specs({"two-hour": _spec("two-hour", _analogs(["95"] * 10), "100")})["two-hour"]
        self.assertEqual(spec.admit(_FEATURES), (False, True))

    def test_missing_sources_are_reported_and_never_created(self):
        with TemporaryDirectory() as root:
            directory = Path(root)
            policies = decode_filter_specs(freeze_filter_specs(directory, cutoff_ms=_CUTOFF))
            self.assertEqual(set(policies), {"forward", "two-hour", "policy", "quote", "live-learning"})
            self.assertTrue(all(policy.status == "model_unavailable" for policy in policies.values()))
            self.assertEqual(list(directory.iterdir()), [])

    def test_future_fit_examples_fail_closed(self):
        model = _analogs(["95"] * 10)
        model["normalized_examples"][0]["signal_ms"] = _CUTOFF + 1
        spec = decode_filter_specs({"two-hour": _spec("two-hour", model, "100")})["two-hour"]
        self.assertEqual(spec.status, "model_unavailable")
        self.assertEqual(spec.admit(_FEATURES), (False, False))
