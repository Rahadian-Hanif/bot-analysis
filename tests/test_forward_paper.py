import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from bot import forward_paper
from bot.forward_paper import ForwardConfig, ForwardStore
from bot.live_exchange import MarketSnapshot
from bot.training_model import BuyScore


START = 1_790_000_000_000
END = START + 120_000
BUY_SIGNAL = START + 4_500
QUOTE = MarketSnapshot(
    bid=Decimal("49990"), ask=Decimal("50000"), free_base=Decimal(0), free_quote=Decimal(0),
    price_tick=Decimal("0.01"), quantity_min=Decimal("0.00001"), quantity_max=None,
    quantity_step=Decimal("0.00001"), min_notional=Decimal("5"), max_notional=None,
    bid_quantity=Decimal("1"), ask_quantity=Decimal("1"),
)


class ForwardPaperTest(unittest.TestCase):
    def setUp(self):
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.store = ForwardStore(Path(storage.name) / "forward-paper.db")
        self.config = ForwardConfig(
            started_ms=START, ends_ms=END, model_generated_ms=START - 1_000,
            fee_rate=Decimal("0.004044"), order_limit=Decimal("8"), stop_loss=Decimal("0.03"),
            max_daily_loss=Decimal("30"), max_position=Decimal("250"), max_rise_bps=Decimal("120"),
            cutoff=0.5, model=BuyScore((0.0,), (1.0,), (1.0,), 0.0),
        )
        self.assertIsNone(self.store.report())
        self.store.initialize(self.config)

    def test_frozen_config_survives_reopen(self):
        original = ForwardStore(self.store.path)
        with patch("bot.forward_paper.time.time_ns", return_value=START * 1_000_000):
            self.assertEqual(original.report()["status"], "waiting")
        self.assertFalse(original.has_position())
        self.assertIsNone(original.last_signal_ms())
        self.assertEqual(original.initialize(replace(self.config, order_limit=Decimal("11"))), self.config)
        self.assertEqual(original.configuration(), self.config)
        self.assertEqual(original.report()["order_limit_usdt"], "8")
        self.assertEqual([state["cash_usdt"] for state in original.report()["arms"].values()], ["1000", "1000"])

    def test_upgrade_existing_experiment_without_changing_state(self):
        legacy = ForwardStore(self.store.path.with_name("legacy.db"))
        old_schema = forward_paper._SCHEMA.split("CREATE TABLE IF NOT EXISTS forward_buy_decisions", 1)[0]
        with patch("bot.forward_paper._SCHEMA", old_schema):
            legacy.initialize(self.config)
        with closing(sqlite3.connect(legacy.path)) as connection, connection:
            connection.execute("UPDATE forward_run SET quote_samples = 7")
        before = legacy.report()
        self.assertEqual(before["recent_buy_decisions"], [])
        self.assertEqual(legacy.initialize(replace(self.config, order_limit=Decimal("12"))), self.config)
        self.assertEqual(legacy.report(), before)
        legacy.apply_market(QUOTE, START + 5_000, BUY_SIGNAL, "BUY", score=0.2)
        self.assertEqual(legacy.report()["quote_samples"], 8)
        self.assertEqual(len(legacy.report()["recent_buy_decisions"]), 2)

    def test_heartbeat_preserves_last_candle_and_is_shared_with_dashboard(self):
        self.store.apply_market(QUOTE, START + 5_000)
        self.store.record_heartbeat(START + 6_000, last_candle_ms=START - 2_000)
        self.store.record_heartbeat(START + 8_000, last_candle_ms=START - 4_000)
        self.store.record_heartbeat(START + 9_000)
        self.store.record_heartbeat(START + 7_000)
        with patch("bot.forward_paper.time.time_ns", return_value=(START + 10_000) * 1_000_000):
            health = self.store.health()
            self.assertEqual(self.store.report()["health"], health)
        self.assertEqual(health["status"], "healthy")
        self.assertEqual(health["last_candle_ms"], START - 2_000)
        self.assertEqual(health["heartbeat_ms"], START + 9_000)
        self.assertEqual(health["quote_ms"], START + 5_000)

    def test_rejected_buy_is_not_retried_and_stop_can_run_without_a_signal(self):
        self.store.apply_market(QUOTE, START + 5_000, BUY_SIGNAL, "BUY", score=0.2)
        original = ForwardStore(self.store.path)
        self.assertEqual(original.last_signal_ms(), BUY_SIGNAL)
        self.assertTrue(original.has_position())
        original.apply_market(QUOTE, START + 8_000, BUY_SIGNAL, "BUY", score=0.9)
        report = original.report()
        self.assertEqual(report["signals"], 1)
        self.assertEqual(report["quote_samples"], 2)
        self.assertEqual(report["arms"]["baseline"]["buys"], 1)
        self.assertEqual(report["arms"]["candidate"]["buys"], 0)
        self.assertEqual(report["arms"]["candidate"]["skipped_buys"], 1)
        self.assertEqual(report["filtered_outcomes"]["unresolved"], 1)
        self.assertEqual(
            [(row["code"], row["score"], row["cutoff"]) for row in report["recent_buy_decisions"]],
            [("filled", 0.2, 0.5), ("below_cutoff", 0.2, 0.5)],
        )
        buy, = report["recent_fills"]
        self.assertEqual((buy["side"], buy["price"], buy["fee_asset"]), ("BUY", str(QUOTE.ask), "BTC"))
        quantity = Decimal(buy["quantity"])
        fee = quantity * self.config.fee_rate
        self.assertEqual(Decimal(buy["fee"]), fee)
        self.assertEqual(Decimal(report["arms"]["baseline"]["btc"]), quantity - fee)

        fall = replace(QUOTE, bid=Decimal("45000"), ask=Decimal("45010"))
        original.apply_market(fall, START + 10_000)
        report = original.report()
        self.assertEqual(report["signals"], 1)
        sell = report["recent_fills"][0]
        self.assertEqual((sell["side"], sell["price"], sell["fee_asset"]), ("SELL", str(fall.bid), "USDT"))
        self.assertIsNone(sell["signal_ms"])
        sell_size = Decimal(sell["quantity"])
        sell_fee = sell_size * fall.bid * self.config.fee_rate
        self.assertEqual(Decimal(sell["fee"]), sell_fee)
        baseline = report["arms"]["baseline"]
        self.assertEqual(baseline["completed_trades"], 1)
        self.assertEqual(Decimal(baseline["spread_cost_usdt"]), (quantity + sell_size) * 5)
        self.assertEqual(Decimal(baseline["fees_usdt"]), fee * QUOTE.ask + sell_fee)
        self.assertLess(Decimal(baseline["avg_realized_usdt"]), 0)
        self.assertGreater(Decimal(baseline["drawdown_pct"]), 0)
        self.assertEqual(report["filtered_outcomes"], dict(avoided_losses=1, missed_gains=0, breakeven=0, unresolved=0))
        self.assertEqual(
            [row["baseline_outcome_usdt"] for row in report["recent_buy_decisions"]], [baseline["realized_usdt"]] * 2,
        )

    def test_missing_quote_remains_retryable_and_missing_score_is_not_a_rejection(self):
        self.store.record_unavailable_buy(BUY_SIGNAL, START + 5_000, score=0.7)
        report = self.store.report()
        self.assertIsNone(self.store.last_signal_ms())
        self.assertEqual(report["signals"], 0)
        self.assertTrue(all(row["code"] == "quote_missing" and row["ask"] is None for row in report["recent_buy_decisions"]))
        self.store.apply_market(QUOTE, START + 8_000, BUY_SIGNAL, "BUY")
        self.store.record_unavailable_buy(BUY_SIGNAL, START + 10_000, score=None)
        report = self.store.report()
        baseline, candidate = report["recent_buy_decisions"]
        self.assertEqual((baseline["code"], candidate["code"], candidate["score"]), ("filled", "score_missing", None))
        self.assertTrue(all(count == 0 for count in report["filtered_outcomes"].values()))

    def test_same_execution_with_buy_at_cutoff_and_sell_without_score(self):
        self.store.apply_market(QUOTE, START + 5_000, BUY_SIGNAL, "BUY", score=0.5)
        self.store.apply_market(QUOTE, START + 25_000, START + 22_000, "SELL")
        report = self.store.report()
        self.assertEqual(report["signals"], 2)
        self.assertEqual(report["arms"]["baseline"], report["arms"]["candidate"])
        self.assertEqual(report["arms"]["candidate"]["completed_trades"], 1)
        self.assertEqual(len(report["recent_fills"]), 4)

    def test_no_entry_when_cost_or_quote_size_exceeds_limits(self):
        wide = replace(QUOTE, bid=Decimal("49850"))
        limited = replace(QUOTE, ask_quantity=Decimal("0.00001"))
        self.store.apply_market(wide, START + 5_000, BUY_SIGNAL, "BUY", score=0.9)
        self.store.apply_market(limited, START + 15_000, START + 14_500, "BUY", score=0.9)
        report = self.store.report()
        self.assertFalse(report["recent_fills"])
        self.assertEqual(report["arms"]["baseline"]["skipped_buys"], 2)
        self.assertEqual(report["arms"]["baseline"], report["arms"]["candidate"])
        self.assertEqual([row["code"] for row in report["recent_buy_decisions"]], ["insufficient_depth"] * 2 + ["cost_limit"] * 2)

    def test_stale_signal_does_not_trade_and_ended_run_is_immutable(self):
        expired = replace(QUOTE, quote_expires_ms=START + 5_000)
        self.store.apply_market(expired, START + 5_000, BUY_SIGNAL, "BUY", score=0.9)
        self.store.apply_market(QUOTE, START + 100_000, BUY_SIGNAL, "BUY", score=0.9)
        self.store.apply_market(QUOTE, END, END - 1, "BUY", score=0.9)
        with patch("bot.forward_paper.time.time_ns", return_value=END * 1_000_000):
            report = self.store.report()
        self.assertEqual(report["status"], "ended")
        self.assertEqual(report["quote_samples"], 1)
        self.assertEqual(report["last_observed_ms"], START + 100_000)
        self.assertEqual(report["signals"], 0)
        self.assertFalse(report["recent_fills"])

    def test_signal_fills_and_metrics_commit_together(self):
        advance = forward_paper._advance

        def fail_candidate(portfolio, config, market, arm, *args):
            if arm == "candidate":
                raise RuntimeError("write interrupted")
            return advance(portfolio, config, market, arm, *args)

        with patch("bot.forward_paper._advance", side_effect=fail_candidate):
            with self.assertRaisesRegex(RuntimeError, "write interrupted"):
                self.store.apply_market(QUOTE, START + 5_000, BUY_SIGNAL, "BUY", score=0.9)
        report = self.store.report()
        self.assertEqual(report["signals"], 0)
        self.assertEqual(report["quote_samples"], 0)
        self.assertEqual(report["arms"]["baseline"]["buys"], 0)
        self.assertFalse(report["recent_fills"])
        self.assertFalse(report["recent_buy_decisions"])
