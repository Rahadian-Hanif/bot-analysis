"""Worker capture and outcome-independent matching without venue or order access."""

import json
import os
import sqlite3
import unittest
from dataclasses import replace
from decimal import Decimal as D
from math import log1p
from types import SimpleNamespace
from unittest.mock import patch

import test_live_aggressive as base
import test_turbo_pair as paired
from bot import buy_selection, live_turbo, turbo_pair as tp


class SurgeTests(unittest.TestCase):
    def verify(self, bars, *, fee_cap=120, minute=(1., 3.)):
        cfg = SimpleNamespace(live_fee_rate=D(".004044"), slippage=D(".001"),
                              live_max_entry_rise_bps=fee_cap)
        row = dict(signal_ms=base.SIGNAL, market=base.NAME, context_ms=base.SIGNAL, horizon_minutes=5)
        check = buy_selection.Check(base.SIGNAL, base.NAME, live_turbo.BREAKOUT, forecasts={"3m": {}})
        with patch.dict(os.environ, LIVE_TURBO_PAIRED="on"), patch.object(live_turbo, "enabled", return_value=True):
            qty = tp.confirm(tp.PairModel(base.SIGNAL, ()), row, base.PAIR, base.BOOK, bars, D(8), base.NOW, {},
                             minute_trigger=check.trigger, minute_features=minute, check=check, settings=cfg)
        self.assertEqual(qty, 0)
        self.assertEqual(check.status, "rejected")
        self.assertIn("3m", check.forecasts)
        return check

    def test_capture_even_on_trend_sell_and_fee_vetoes(self):
        falling = self.verify(base.fixtures._bars([100] * 99 + [99]))
        with patch.object(tp.combined_strategy, "_trigger", return_value=(None, "SELL")):
            sell = self.verify(base.fixtures._bars())
        cost = self.verify(base.fixtures._bars(), fee_cap=50)
        self.assertEqual((falling.stage, sell.stage, cost.stage), ("Konteks 5 menit", "Sinyal", "Biaya"))
        for check in (falling, sell, cost):
            self.assertNotIn("paired", check.forecasts)
            values = check.forecasts["pair_features"]
            change = -1 if check is falling else 1
            self.assertEqual(values[:5], (1., log1p(3), change, change, log1p(3)))
            self.assertGreater(values[5], 0)

    def test_never_capture_partial_future_invalid_or_unverified_windows(self):
        bars = base.fixtures._bars()
        future = replace(bars[-1], close_time=base.SIGNAL + tp.BAR_MS, open_time=base.SIGNAL + 1)
        invalid = replace(bars[0], quote_volume=D("NaN"))
        for window in (bars[1:], bars[:-1] + [future], [invalid] + bars[1:]):
            self.assertNotIn("pair_features", self.verify(window).forecasts)
        for minute in ((.1, 3.), (1., 1.9), (float("inf"), 3.)):
            self.assertNotIn("pair_features", self.verify(bars, minute=minute).forecasts)

    def test_matching_uses_features_not_returns_or_market_name(self):
        fallback = [paired.sample(i) for i in range(15)]
        matches = [replace(paired.sample(i, -.01, -.02), cost=100., features=paired.FEATURES)
                   for i in range(15, 30)]
        distant = [replace(paired.sample(i), features=(8.,) * 6) for i in range(30, 45)]
        rows = fallback + distant + matches
        verdict = paired.predict(rows)
        self.assertEqual(verdict["rich"], 15)
        self.assertFalse(verdict["passed"])
        self.assertEqual(verdict["neighbor_ids"], [(s.market, s.signal) for s in matches])
        reversed_pnl = [replace(s, net3=-s.net3, net5=-s.net5) for s in rows]
        self.assertEqual(paired.predict(reversed_pnl)["neighbor_ids"], verdict["neighbor_ids"])
        self.assertEqual(paired.predict(fallback + matches[:4])["rich"], 4)
        self.assertEqual(tp.PairModel(paired.T, tuple(rows)).summary["pattern"], dict(rich=30, legacy=15))

    def test_panel_distinguishes_capture_from_evaluation_and_training(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute(buy_selection.SCHEMA)
        for rank, limit in enumerate((50, 120), 1):
            check = self.verify(base.fixtures._bars(), fee_cap=limit)
            record = dict(check.forecasts, pair_training=tp.PairModel(base.SIGNAL, ()).summary)
            db.execute("INSERT INTO multi_buy_checks VALUES(?,?,?,?,?,?,?,?,?)",
                       (base.SIGNAL, f"T{rank}/USDT", rank, base.NOW, check.trigger, check.status,
                        check.stage, check.reason, json.dumps(record)))
        panel = tp.report(db, base.SIGNAL + 1, base.NOW)
        self.assertEqual(panel["pattern"], dict(rich=0, legacy=0, captured=2))
        self.assertEqual((panel["evaluated"], panel["qualified"]), (1, 0))
        last = panel["latest"]
        self.assertEqual((last["change_pct"], last["volume_ratio"], last["observed_ms"]), (1., 3., base.NOW))
        self.assertTrue(50 < last["cost_bps"] <= 120)
        self.assertEqual(last["cell"][:4], "2.1.")
        self.assertEqual(tp.report(db, base.SIGNAL + 2, base.NOW)["pattern"]["captured"], 0)
