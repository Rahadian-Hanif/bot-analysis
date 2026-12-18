import json
import tempfile
import unittest
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from bot.candle_cache import CandleCache
from bot.exit_learning import save_paths
from bot.full_universe import Pair
from bot.market import Candle
from bot.parallel_scoring import HORIZONS, score_rows
from bot.training_strategy import BAR_MS
from tests.test_horizon_model import _bars, _CONFIG, _START


_END = _START + BAR_MS
_PAIR = Pair("EXAMPLE/USDT", 1, None)


def _window(end):
    return [Candle(stamp, stamp + BAR_MS - 1, D(100)) for stamp in range(end - 100 * BAR_MS, end, BAR_MS)]


class ParallelScoringTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cache = CandleCache(self.root)
        self.cache.save([(_PAIR, _window(_END))], _END)
        save_paths(self.root, _PAIR, [replace(b, low=D(100)) for b in _bars(500)], _START)
        self.row = dict(
            market=_PAIR.market, kind=1, status="ready", signal="BUY", trigger="SMA 5/13",
            signal_ms=_END - 1, admitted=False, reason="Tren SMA 15 menit belum naik.",
            bid="109.99", ask="110", bid_volume_usdt=50, ask_volume_usdt=55, order_limit_usdt="8",
            forecasts=[dict(minutes=m, admitted=False, reason=f"Gerbang live {m} menit.",
                            estimated_net_usdt=-m / 1000) for m in reversed(HORIZONS)],
        )
        self.snapshot = dict(coverage=dict(cutoff_ms=_START), last_observed_ms=_END + 2000,
                             markets=[self.row])

    def run_score(self):
        rows = score_rows(self.root, self.snapshot, _CONFIG)
        json.dumps(rows, allow_nan=False)
        self.assertEqual(len(rows), len(self.snapshot["markets"]))
        return rows

    def test_trend_rejected_market_gets_independent_scores_and_original_reasons(self):
        before = deepcopy(self.snapshot)
        row, = self.run_score()
        self.assertEqual(self.snapshot, before)
        self.assertFalse(row["admitted"])
        self.assertEqual([h["minutes"] for h in row["horizons"]], [15, 30, 60, 120, 180, 240])
        for h in row["horizons"]:
            self.assertEqual(h["live_reason"], f"Gerbang live {h['minutes']} menit.")
            self.assertFalse(h["live_admitted"])
            self.assertEqual(h["live_estimate_usdt"], -h["minutes"] / 1000)
            self.assertIsNone(h["score_reason"])
            self.assertTrue(h["confident"])
            self.assertEqual(h["wins"], 25)
            self.assertGreater(h["estimated_net_usdt"], 0)
            self.assertLess(h["median_net_usdt"], .24)

    def test_hold_and_smaller_size_are_scored_without_inventing_live_forecasts(self):
        self.row.update(signal="HOLD", trigger=None, forecasts=self.row["forecasts"][-1:])
        self.snapshot["markets"].append(dict(self.row, order_limit_usdt="4"))
        full, half = self.run_score()
        for a, b in zip(full["horizons"], half["horizons"]):
            self.assertAlmostEqual(a["estimated_net_usdt"], 2 * b["estimated_net_usdt"])
            if a["minutes"] > 15:
                self.assertIsNone(a["live_admitted"])
                self.assertIsNone(a["live_estimate_usdt"])
                self.assertTrue(a["live_reason"])

    def test_future_or_previous_candle_is_not_reused(self):
        self.cache.save([(_PAIR, _window(_END + BAR_MS))], _END + BAR_MS)
        for end in (_END, _END + 2 * BAR_MS):
            self.row["signal_ms"] = end - 1
            self.snapshot["last_observed_ms"] = end + 1000
            row, = self.run_score()
            for h in row["horizons"]:
                self.assertIn("candle", h["score_reason"])
                self.assertIsNone(h["wins"])

    def test_missing_and_invalid_inputs_never_become_zero_or_poison_other_markets(self):
        self.snapshot["markets"].extend([
            dict(self.row, kind=3), dict(self.row, order_limit_usdt="0"),
            dict(self.row, bid="111"), dict(self.row, ask="NaN", bid_volume_usdt=float("inf")),
            dict(self.row, signal_ms=_END + BAR_MS - 1), dict(self.row, forecasts=[], status="no_quote"),
            dict(self.row, market="OTHER/USDT"), None,
        ])
        rows = self.run_score()
        self.assertTrue(rows[0]["horizons"][0]["confident"])
        for row in rows[1:]:
            for h in row["horizons"]:
                self.assertTrue(h["score_reason"])
                self.assertIsNone(h["confident"])
                self.assertIsNone(h["estimated_net_usdt"])

    def test_no_winning_analogues_is_a_real_score_with_the_original_live_receipt(self):
        # The adverse low in the first five minutes triggers every simulated stop.
        pair = Pair("LOSS/USDT", 1, None)
        self.cache.save([(pair, _window(_END))], _END)
        save_paths(self.root, pair, _bars(500), _START)
        self.row.update(market=pair.market, admitted=True, order_limit_usdt="12")
        self.row["forecasts"][-1]["admitted"] = True
        row, = self.run_score()
        self.assertEqual(row["order_limit_usdt"], "8")
        self.assertTrue(row["admitted"])
        h = row["horizons"][0]
        self.assertTrue(h["live_admitted"])
        self.assertEqual(h["wins"], 0)
        self.assertIs(h["confident"], False)
        self.assertLess(h["estimated_net_usdt"], 0)
        self.assertIsNone(h["score_reason"])

    def test_wrong_cutoff_and_unavailable_model_do_not_fallback_to_live_score(self):
        for cutoff in (_START - BAR_MS, _START + BAR_MS, None):
            self.snapshot["coverage"]["cutoff_ms"] = cutoff
            row, = self.run_score()
            h = row["horizons"][0]
            self.assertEqual(h["live_estimate_usdt"], -.015)
            self.assertIsNone(h["wins"])
            self.assertIsNone(h["estimated_net_usdt"])
        self.snapshot["coverage"]["cutoff_ms"] = _START
        with patch("bot.parallel_scoring.load_paths", side_effect=OSError):
            row, = self.run_score()
        self.assertIsNone(row["horizons"][0]["wins"])

    def test_no_creation_of_scanner_or_model_files(self):
        directory = self.root / "missing"
        row, = score_rows(directory, self.snapshot, _CONFIG)
        self.assertFalse(directory.exists())
        self.assertIsNone(row["horizons"][0]["wins"])
