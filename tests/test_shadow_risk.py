import json
import os
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from bot.live_entry_cost import estimate_entry_cost
from bot.live_store import LiveDecision, LiveStore
from bot.live_worker import ENTRY_COST_LIMIT
from bot.scalping_ai import ScalpScore, ScalpingShadow, _cutoff
from bot.scalping_ai_live_data import ScalpingFeatures, record_scalping_order, record_scalping_settlement
from bot.shadow_risk import SCHEMA, observe_risk, risk_report


_SIGNAL = 1_800_000_000_000 - 1
_FEATURES = ScalpingFeatures(_SIGNAL, _SIGNAL + 20, (3.5, 7.1, 0.25, 0.1, 5.0))
_NEXT = _SIGNAL + 300_000
_DAY = 86_400_000


class ShadowRiskTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.live = LiveStore(Path(folder.name) / "live.db")
        self.live.initialize()
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def reserve(self):
        with self.live._write() as conn:
            conn.execute(
                """INSERT INTO live_orders (client_id, candle_close, created_ms, side, price, quantity)
                   VALUES ('private-buy', ?, ?, 'BUY', '80000', '0.0001')""", (_SIGNAL, _SIGNAL + 30),
            )
            record_scalping_order(conn, client_id="private-buy", buy_client_id=None, features=_FEATURES)

    def settle(self):
        with self.live._write() as conn:
            conn.execute(
                """UPDATE live_orders SET status = 'filled', order_id = 'private-exchange-buy',
                   executed_qty = quantity, executed_quote = '8', commission_quote = '0.01'
                   WHERE client_id = 'private-buy'""",
            )
            conn.execute(
                """INSERT INTO live_orders (client_id, candle_close, created_ms, side, price, quantity, status,
                        order_id, executed_qty, executed_quote, commission_quote)
                   VALUES ('private-sell', ?, ?, 'SELL', '81000', '0.0001', 'filled',
                           'private-exchange-sell', '0.0001', '8.10', '0.02')""", (_NEXT, _NEXT + 30),
            )
            record_scalping_order(conn, client_id="private-sell", buy_client_id="private-buy", features=None)
            for client_id, signal in (("private-buy", _SIGNAL), ("private-sell", _NEXT)):
                conn.execute("INSERT INTO live_order_execution (client_id, signal_ms, sent_ms) VALUES (?, ?, ?)",
                             (client_id, signal, signal + 40))
                record_scalping_settlement(conn, client_id, signal + 60, last_fill_ms=signal + 50)

    def test_restart_preserves_score_and_waits_for_confirmed_after_fee_outcome(self):
        self.reserve()
        model = Mock(spec=ScalpingShadow)
        model.score.return_value = ScalpScore(
            "below_profit_rate", _cutoff(_FEATURES.observed_ms), 24, False, 10, loss_rate_pct=Decimal(70),
        )
        observe_risk(self.db, self.live, model, _SIGNAL, _SIGNAL + 100)
        model.score.assert_called_once_with(_FEATURES)
        report = risk_report(self.db)
        self.assertEqual((report["total"], report["scored"]), (1, 1))
        pending, = report["signals"]
        self.assertEqual((pending["order_status"], pending["spread_bps"]), ("pending", "0.25"))
        self.assertIsNone(pending["actual_net_usdt"])
        self.settle()
        restarted = Mock(spec=ScalpingShadow)
        observe_risk(self.db, self.live, restarted, _SIGNAL, _NEXT + 60)
        self.assertIsNone(risk_report(self.db)["signals"][0]["actual_net_usdt"])
        observe_risk(self.db, self.live, restarted, _SIGNAL, _NEXT + 61)
        completed, = risk_report(self.db)["signals"]
        restarted.score.assert_not_called()
        self.assertEqual(completed["score"], pending["score"])
        self.assertEqual(completed["score"]["loss_rate_pct"], "70")
        self.assertEqual((completed["order_status"], completed["actual_net_usdt"]), ("filled", "0.07"))
        self.assertNotIn("private", json.dumps(completed))

    def test_delayed_observation_uses_entry_day_without_training_on_own_sell(self):
        self.reserve()
        self.settle()
        observe_risk(self.db, self.live, ScalpingShadow(self.live), _SIGNAL, _NEXT + _DAY)
        report = risk_report(self.db)
        self.assertEqual(report["scored"], 0)
        row, = report["signals"]
        self.assertEqual(row["score"]["status"], "insufficient_samples")
        self.assertEqual(row["score"]["cutoff_ms"], _cutoff(_FEATURES.observed_ms))
        self.assertEqual(row["score"]["examples"], 0)
        self.assertIsNone(row["score"]["loss_rate_pct"])
        self.assertEqual(row["actual_net_usdt"], "0.07")

    def test_unfilled_order_is_scored_but_never_counted_as_a_realized_zero(self):
        self.reserve()
        model = ScalpingShadow(self.live)
        observe_risk(self.db, self.live, model, _SIGNAL, _SIGNAL + 29)
        self.assertEqual(risk_report(self.db)["total"], 0)
        with self.live._write() as conn:
            conn.execute("UPDATE live_orders SET status = 'expired' WHERE client_id = 'private-buy'")
        observe_risk(self.db, self.live, model, _SIGNAL, _NEXT)
        row, = risk_report(self.db)["signals"]
        self.assertEqual(row["order_status"], "expired")
        self.assertFalse(row["has_fill"])
        self.assertIsNone(row["actual_net_usdt"])
        self.assertEqual(row["score"]["status"], "insufficient_samples")

    @patch.dict(os.environ, LIVE_SCALPING_PILOT="collect")
    def test_pilot_skips_expose_costs_without_scores_and_exclude_sma(self):
        cost = estimate_entry_cost(bid=Decimal(100), ask=Decimal(101), fee_rate=Decimal("0.001"),
                                   slippage=Decimal("0.001"), max_rise_bps=Decimal(30))
        for signal, reason in ((_SIGNAL - 300_000, ENTRY_COST_LIMIT), (_SIGNAL, ENTRY_COST_LIMIT),
                               (_NEXT, "Volume ask tidak cukup untuk BUY pilot."), (_NEXT + 300_000, "SMA")):
            self.live.record_decision(LiveDecision(signal, "BUY", "SKIP", reason, cost))
        with self.live._write() as conn:
            conn.execute(
                """INSERT INTO live_orders (client_id, candle_close, created_ms, side, price, quantity)
                   VALUES ('sma', ?, ?, 'BUY', '80000', '0.0001')""", (_NEXT + 600_000, _NEXT + 600_010),
            )
        model = Mock(spec=ScalpingShadow)
        for delay in (_DAY, 2 * _DAY):
            observe_risk(self.db, self.live, model, _SIGNAL, _SIGNAL + delay)
        model.score.assert_not_called()
        report = risk_report(self.db)
        self.assertEqual((report["total"], report["scored"]), (2, 0))
        self.assertEqual([row["signal_ms"] for row in report["signals"]], [_NEXT, _SIGNAL])
        for row in report["signals"]:
            self.assertEqual(row["observed_ms"], _SIGNAL + _DAY)
            self.assertEqual(row["action"], "SKIP")
            self.assertEqual(row["score"]["status"], "missing_features")
            self.assertIsNone(row["score"]["would_buy"])
            self.assertIsNone(row["order_status"])
            self.assertIsNone(row["actual_net_usdt"])
            self.assertEqual(row["required_rise_bps"], str(cost.required_rise_bps))
            self.assertEqual(row["spread_bps"], str(cost.spread_bps))
