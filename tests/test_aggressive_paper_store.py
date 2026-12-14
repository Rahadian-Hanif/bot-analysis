import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from bot.aggressive_paper_store import AggressivePaperStore, ArmObservation
from bot.forward_paper import ForwardConfig
from bot.live_exchange import MarketSnapshot


START = 1_800_000_000_000
BUY = START + 300_000
MINUTE = 60_000


def _quote(at: int, bid: str = "49000", *, depth: str = "1") -> MarketSnapshot:
    return MarketSnapshot(
        bid=Decimal(bid), ask=Decimal(bid) + Decimal("0.01"),
        free_base=Decimal(0), free_quote=Decimal(0),
        price_tick=Decimal("0.01"), quantity_min=Decimal("0.00001"), quantity_max=None,
        quantity_step=Decimal("0.00001"), min_notional=Decimal(5), max_notional=None,
        bid_quantity=Decimal(depth), ask_quantity=Decimal(1), quote_expires_ms=at + 5_000,
    )


class AggressivePaperStoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "aggressive.db"
        self.store = AggressivePaperStore(self.path)
        self.store.initialize()
        self.config = ForwardConfig(
            started_ms=START, ends_ms=START + 86_400_000, model_generated_ms=START - 1,
            fee_rate=Decimal("0.004044"), order_limit=Decimal(8), stop_loss=Decimal("0.03"),
            max_daily_loss=Decimal(1), max_position=Decimal(250), max_rise_bps=Decimal(120),
            cutoff=0, model=None,
        )

    def observe(self, at, current, aggressive, quote=None):
        self.store.observe(self.config, quote or _quote(at), at, {"test": (current, aggressive)})

    def period(self):
        return self.store.report()[START]["test"]

    def test_only_admitted_arm_buys_and_both_arms_use_after_fee_mark(self):
        buy = ArmObservation(BUY - 1, "BUY")
        self.observe(BUY, replace(buy, admitted=False), buy)
        self.observe(BUY, buy, buy)
        period = self.period()
        self.assertEqual(period["quote_samples"], 1)
        self.assertEqual(period["arms"]["current"]["blocked_buys"], 1)
        self.assertEqual(period["arms"]["current"]["buys"], 0)
        self.assertEqual(period["arms"]["aggressive"]["buys"], 1)
        self.assertLess(Decimal(period["arms"]["aggressive"]["net_usdt"]), 0)

    def test_shorter_exit_retries_executable_bid_and_preserves_competitor(self):
        current = ArmObservation(exit_policy="time", hold_minutes=15)
        aggressive = ArmObservation(exit_policy="time", hold_minutes=10)
        buy = {"signal_ms": BUY - 1, "signal": "BUY"}
        self.observe(BUY, replace(current, **buy), replace(aggressive, **buy))

        deadline = BUY + 10 * MINUTE
        self.observe(deadline, current, aggressive, _quote(deadline, depth="0.00001"))
        self.store = AggressivePaperStore(self.path)
        self.observe(deadline + 10_000, current, aggressive)
        arms = self.period()["arms"]
        self.assertEqual(arms["current"]["sells"], 0)
        self.assertEqual(arms["aggressive"]["sells"], 1)
        self.assertEqual(arms["aggressive"]["time_exits"], 1)

    def test_loss_cut_waits_once_if_first_executable_bid_is_profitable(self):
        current = ArmObservation(exit_policy="loss", hold_minutes=45)
        aggressive = ArmObservation(exit_policy="loss", hold_minutes=30)
        buy = {"signal_ms": BUY - 1, "signal": "BUY"}
        self.observe(BUY, replace(current, **buy), replace(aggressive, **buy))
        earlier = BUY + 30 * MINUTE
        self.observe(earlier, current, aggressive, _quote(earlier, "49800"))
        self.observe(earlier + MINUTE, current, aggressive, _quote(earlier + MINUTE))
        later = BUY + 45 * MINUTE
        self.observe(later, current, aggressive)
        arms = self.period()["arms"]
        self.assertEqual(arms["current"]["time_exits"], 1)
        self.assertEqual(arms["aggressive"]["time_exits"], 0)

    def test_both_arms_block_entries_before_the_longest_deadline(self):
        near_end = self.config.ends_ms - 14 * MINUTE
        buy = ArmObservation(near_end - 1, "BUY", exit_policy="time", hold_minutes=15)
        self.observe(near_end, buy, replace(buy, hold_minutes=10))
        for arm in self.period()["arms"].values():
            self.assertEqual(arm["buy_signals"], 1)
            self.assertEqual(arm["buys"], 0)
