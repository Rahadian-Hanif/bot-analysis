import csv
import sqlite3
import tempfile
import unittest
from contextlib import closing
from math import exp
from pathlib import Path

from bot.execution_stress_inputs import load_stress_inputs
from bot.training_market import _SCHEMA
from bot.training_strategy import BAR_MS, FEATURE_NAMES, HOUR_MS, SIGNAL_MS


_TEST = 1_800_000_000_000
_VALIDATION = _TEST - 3 * 24 * HOUR_MS
_START = _TEST - 7 * 24 * HOUR_MS
_END = _TEST + HOUR_MS
_GENERATED = _END + 1


class ExecutionStressInputsTests(unittest.TestCase):
    def setUp(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.directory = Path(storage.name)
        self.dataset_name = f"buy-filter-dataset-{_GENERATED}.csv"
        self.cache = self.directory / "buy-filter-bars.db"
        self.report = {
            "market": "BTC/USDT", "interval": "15m", "generated_ms": _GENERATED,
            "split": {"start_ms": _START, "validation_start_ms": _VALIDATION, "test_start_ms": _TEST, "end_ms": _END},
            "dataset": {"csv": self.dataset_name, "signals": 4}, "features": FEATURE_NAMES, "cutoff": 0.6,
            "model": {"means": [0] * 5, "scales": [1] * 5, "weights": [1, 0, 0, 0, 0], "intercept": 0},
        }

    def write_dataset(self, *, bad_score=False, duplicate=False):
        with (self.directory / self.dataset_name).open("w", encoding="utf-8", newline="") as destination:
            rows = csv.writer(destination)
            rows.writerow(("signal_ms", "entry_ms", "period", *FEATURE_NAMES, "score", "selected_by_model", "policy_net_bps"))
            for entry, period, first in (
                (_START, "train", 1), (_VALIDATION, "validation", 1), (_TEST, "test", 1),
                (_TEST if duplicate else _TEST + SIGNAL_MS, "test", -1),
            ):
                score = 0.99 if bad_score and entry == _TEST else 1 / (1 + exp(-first))
                rows.writerow((entry - 1, entry, period, first, 0, 0, 0, 0, score, int(first > 0), "unused label"))

    def write_cache(self, *, gap=False):
        with closing(sqlite3.connect(self.cache)) as connection, connection:
            connection.execute(_SCHEMA)
            connection.executemany(
                "INSERT INTO training_bars_5m VALUES (?, '100', '100', '100', '100', '1')",
                ((opened,) for opened in range(_TEST - 51 * HOUR_MS, _END, BAR_MS) if not gap or opened != _TEST),
            )

    def test_loads_exact_test_and_warmup_and_only_selects_test_buy_signals(self):
        self.write_dataset()
        self.write_cache()
        bars, start, end, accepted = load_stress_inputs(self.directory, self.report)
        self.assertEqual((start, end, accepted), (_TEST, _END, frozenset({_TEST - 1})))
        self.assertEqual([bar.open_ms for bar in bars], list(range(_TEST - 51 * HOUR_MS, _END, BAR_MS)))

    def test_missing_read_only_cache_is_not_created_and_gaps_are_rejected(self):
        self.write_dataset()
        with self.assertRaises(sqlite3.OperationalError):
            load_stress_inputs(self.directory, self.report)
        self.assertFalse(self.cache.exists())
        self.write_cache(gap=True)
        with self.assertRaisesRegex(ValueError, "missing"):
            load_stress_inputs(self.directory, self.report)

    def test_rejects_a_mismatched_score_or_repeated_signal(self):
        self.write_dataset(bad_score=True)
        with self.assertRaisesRegex(ValueError, "does not match the frozen BUY model"):
            load_stress_inputs(self.directory, self.report)
        self.write_dataset(duplicate=True)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            load_stress_inputs(self.directory, self.report)

    def test_requires_lineage_and_finite_calibration(self):
        wrong_file = {**self.report, "dataset": {"csv": "other-version.csv"}}
        with self.assertRaisesRegex(ValueError, "filename"):
            load_stress_inputs(self.directory, wrong_file)
        broken_model = {**self.report, "model": {**self.report["model"], "scales": [0, 1, 1, 1, 1]}}
        with self.assertRaisesRegex(ValueError, "positive scales"):
            load_stress_inputs(self.directory, broken_model)
