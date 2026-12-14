import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from bot.forward_paper import ForwardConfig
from bot.live_exchange import MarketSnapshot
from bot.scalping_store import ScalpingStore


_START = 1_800_000_000_000
_BUY = _START + 5 * 60_000 + 1_000
_DEADLINE = _BUY + 15 * 60_000
_DAY_MS = 86_400_000


def _book(at: int, bid: str = "49000", *, depth: str = "1") -> MarketSnapshot:
    return MarketSnapshot(
        bid=Decimal(bid), ask=Decimal(bid) + Decimal("0.01"),
        free_base=Decimal(0), free_quote=Decimal(0),
        price_tick=Decimal("0.01"), quantity_min=Decimal("0.00001"), quantity_max=None,
        quantity_step=Decimal("0.00001"), min_notional=Decimal(5), max_notional=None,
        bid_quantity=Decimal(depth), ask_quantity=Decimal(1), quote_expires_ms=at + 5_000,
    )


class ScalpingStoreTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "scalping.db"
        self.store = ScalpingStore(self.path)
        self.store.initialize()
        self.config = ForwardConfig(
            started_ms=_START, ends_ms=_START + 2 * _DAY_MS, model_generated_ms=_START - 1,
            fee_rate=Decimal("0.004044"), order_limit=Decimal(8), stop_loss=Decimal("0.03"),
            max_daily_loss=Decimal(1), max_position=Decimal(250), max_rise_bps=Decimal(120),
            cutoff=0, model=None,
        )

    def event(self, at: int, book: MarketSnapshot | None = None, **signals):
        return self.store.observe(self.config, _book(at) if book is None else book, at, **signals)

    def period(self) -> dict:
        return self.store.report()[_START]

    def test_independent_entries_reuse_one_quote_and_expire_at_fifteen_minutes(self):
        self.assertEqual(self.event(_BUY, scalp=(_BUY - 1, "BUY")), _DEADLINE)
        first = self.period()["arms"]
        self.assertEqual(first["baseline"]["buys"], 0)
        self.assertEqual(first["scalp"]["buys"], 1)

        self.event(_DEADLINE - 1, baseline=(_DEADLINE - 2, "BUY"))
        self.assertEqual(self.period()["arms"]["scalp"]["sells"], 0)
        self.assertIsNone(self.event(_DEADLINE))
        period = self.period()
        baseline, scalp = (period["arms"][name] for name in ("baseline", "scalp"))
        self.assertEqual(period["quote_samples"], 3)
        self.assertEqual(baseline["buys"], 1)
        self.assertEqual(baseline["sells"], 0)
        self.assertEqual(scalp["time_exits"], 1)
        self.assertEqual(scalp["max_hold_seconds"], 900)
        self.assertLess(Decimal(scalp["realized_usdt"]), 0)
        self.assertGreater(Decimal(scalp["fees_usdt"]), 0)

    def test_blocked_timeout_survives_restart_and_never_reopens_on_the_same_quote(self):
        self.event(_BUY, scalp=(_BUY - 1, "BUY"))
        insufficient = _book(_DEADLINE, depth="0.00001")
        self.assertEqual(self.event(_DEADLINE, insufficient), _DEADLINE)
        self.store = ScalpingStore(self.path)
        self.store.initialize()
        self.assertEqual(self.event(_DEADLINE), _DEADLINE)
        self.assertEqual(self.period()["arms"]["scalp"]["sells"], 0)

        exit_at = _DEADLINE + 40_000
        self.assertIsNone(self.event(exit_at, scalp=(exit_at - 1, "BUY")))
        self.event(exit_at + 1, scalp=(exit_at - 1, "BUY"))
        scalp = self.period()["arms"]["scalp"]
        self.assertEqual(scalp["buys"], 1)
        self.assertEqual(scalp["sells"], 1)
        self.assertEqual(scalp["blocked_time_exits"], 1)
        self.assertEqual(scalp["late_time_exits"], 1)
        self.assertEqual(scalp["max_exit_delay_seconds"], 40)
        self.assertEqual(scalp["open_deadline_ms"], None)

    def test_trend_blocks_and_duplicate_signals_are_counted_once_per_arm(self):
        self.event(_BUY, baseline=(_BUY - 1, "BUY"), scalp=(_BUY - 1, "HOLD"), scalp_buy_block="trend_down")
        self.event(_BUY + 1, scalp=(_BUY - 1, "HOLD"), scalp_buy_block="trend_down")
        self.event(_BUY + 2, scalp=(_BUY + 1, "HOLD"), scalp_buy_block="trend_unavailable")
        self.event(_BUY + 90_000, scalp=(_BUY + 10, "BUY"))
        baseline, scalp = (self.period()["arms"][name] for name in ("baseline", "scalp"))
        self.assertEqual(baseline["buy_signals"], 1)
        self.assertEqual(baseline["buys"], 1)
        self.assertEqual(scalp["buy_signals"], 2)
        self.assertEqual(scalp["trend_filtered_buys"], 1)
        self.assertEqual(scalp["trend_unavailable_buys"], 1)
        self.assertEqual(scalp["buys"], 0)

    def test_timeout_stays_active_for_a_tradable_remainder_after_size_limited_sale(self):
        self.event(_BUY, scalp=(_BUY - 1, "BUY"))
        capped = replace(_book(_DEADLINE), quantity_max=Decimal("0.00004"), min_notional=Decimal(1))
        self.assertEqual(self.event(_DEADLINE, capped), _DEADLINE)
        self.assertEqual(self.period()["arms"]["scalp"]["time_exits"], 0)
        self.assertIsNone(self.event(_DEADLINE + 1_000))
        scalp = self.period()["arms"]["scalp"]
        self.assertEqual(scalp["sells"], 2)
        self.assertEqual(scalp["time_exits"], 1)
        self.assertEqual(scalp["blocked_time_exits"], 1)
        self.assertEqual(scalp["late_time_exits"], 0)
        self.assertEqual(scalp["max_exit_delay_seconds"], 1)

    def test_daily_loss_halts_each_arm_at_most_once_until_next_wib_day(self):
        self.event(_BUY, baseline=(_BUY - 1, "BUY"), scalp=(_BUY - 1, "BUY"))
        self.event(_BUY + 5_000, _book(_BUY + 5_000, "41000"))
        self.event(_BUY + 10_000, scalp=(_BUY + 9_999, "BUY"), baseline=(_BUY + 9_999, "BUY"))
        for arm in self.period()["arms"].values():
            self.assertEqual(arm["daily_loss_halts"], 1)
            self.assertEqual(arm["buys"], 1)
            self.assertLess(Decimal(arm["realized_usdt"]), -1)
        next_day = _BUY + _DAY_MS
        self.event(next_day, scalp=(next_day - 1, "BUY"), baseline=(next_day - 1, "BUY"))
        for arm in self.period()["arms"].values():
            self.assertEqual(arm["daily_loss_halts"], 1)
            self.assertEqual(arm["buys"], 2)

    def test_expired_quote_never_touches_either_portfolio(self):
        expired = replace(_book(_BUY), quote_expires_ms=_BUY)
        self.event(_BUY, expired, scalp=(_BUY - 1, "BUY"), baseline=(_BUY - 1, "BUY"))
        self.assertEqual(self.store.report(), {})

    def test_period_cutoff_blocks_late_entries_without_suppressing_signals(self):
        near_end = self.config.ends_ms - 15 * 60_000
        self.event(near_end, scalp=(near_end - 1, "BUY"), baseline=(near_end - 1, "BUY"))
        for arm in self.period()["arms"].values():
            self.assertEqual(arm["buy_signals"], 1)
            self.assertEqual(arm["buys"], 0)
            self.assertEqual(arm["skipped_buys"], 1)
