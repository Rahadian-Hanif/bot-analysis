import unittest
from dataclasses import replace
from decimal import Decimal

from bot.adaptive_strategy import Arm
from bot.exit_policy import GRACE_MS, MINUTES, VARIANTS, advance_exit
from bot.forward_paper import _json
from bot.hold_arms import VARIANTS as ORIGINAL
from bot.hold_arms import advance_variant
from tests.test_adaptive_model import _CONFIG, _START
from tests.test_quote_paper import _quote


_ENTRY = _START + 300_000
_ADAPTIVE = (240, "strict", False, True)


def _tick(
    arm, elapsed, signal="HOLD", price="49000", *, variant=_ADAPTIVE, trend=True,
    depth="1", candle=None, block=None, score=None,
):
    now = _ENTRY + elapsed
    market = replace(_quote(price, price, now), bid_quantity=Decimal(depth))
    return advance_exit(
        arm, variant, _CONFIG, market, now, now - 1 if candle is None else candle, signal, block, score, trend,
    )


class ExitPolicyTests(unittest.TestCase):
    def test_controls_match_existing_strategies(self):
        self.assertEqual(VARIANTS[0], (15, "strict", False, False))
        self.assertEqual(len(set(VARIANTS)), 48)
        for variant in ORIGINAL:
            control, replay = Arm(), Arm()
            for delta, signal in ((0, "BUY"), (300_000, "SELL"), (600_000, "BUY"), (900_000, "HOLD")):
                now = _ENTRY + delta
                score = {"signal_ms": now - 1, "horizons": {str(variant[0]): {"admitted": True}}}
                advance_variant(control, variant, _CONFIG, _quote("49000", "49000", now),
                                now, now - 1, signal, None, score)
                _tick(replay, delta, signal, variant=(*variant, False), score=score)
                self.assertEqual(control, replay)

    def test_new_horizons_preserve_all_entry_filters_and_common_cutoff(self):
        score = {"signal_ms": _ENTRY - 1, "recovering": True,
                 "horizons": {str(n): {"admitted": n == 240} for n in MINUTES}}
        for variant in VARIANTS:
            minutes, trend, ai, adaptive = variant
            event = _tick(Arm(), 0, variant=variant, block="trend_down", score=score)
            buy = trend == "dynamic" and (not ai or minutes == 240)
            self.assertEqual((event["action"], event["adaptive_sell"]), ("BUY" if buy else "SKIP", adaptive))
            at = _CONFIG.ends_ms - _ENTRY - 240 * 60_000 - 15000
            self.assertEqual(_tick(Arm(), at, "BUY", variant=variant)["block"], "risk")

    def test_one_deferral_survives_restart_and_takes_first_profit(self):
        arm = Arm()
        _tick(arm, 0, "BUY")
        self.assertEqual(_tick(arm, 300_000, "SELL")["action"], "DEFER")
        arm = Arm.decode(_json(arm))
        self.assertIsNone(_tick(arm, 600_000, "SELL"))
        self.assertEqual(arm.defer_until_ms, _ENTRY + 300_000 + GRACE_MS)
        event = _tick(arm, 650_000, price="49700")
        self.assertEqual(event["action"], "SELL")
        self.assertGreater(Decimal(event["realized_usdt"]), 0)
        self.assertIsNone(arm.defer_until_ms)

    def test_unavailable_or_negative_trend_and_stale_signal(self):
        for trend in (False, None):
            arm = Arm()
            _tick(arm, 0, "BUY")
            self.assertIsNone(_tick(arm, 300_000, "SELL", candle=_ENTRY + 200_000))
            self.assertIsNone(arm.defer_until_ms)
            self.assertEqual(_tick(arm, 300_001, "SELL", trend=trend)["action"], "SELL")
            arm = Arm()
            _tick(arm, 0, "BUY")
            _tick(arm, 300_000, "SELL")
            self.assertEqual(_tick(arm, 310_000, trend=trend)["action"], "SELL")

    def test_hard_cap_grace_expiry_and_stop_loss_override_trend(self):
        for minutes, delta, price, reason in (
            (15, 900_000, "49000", "Batas pegang"),
            (180, 300_000 + GRACE_MS, "49000", "Batas tunda"),
            (240, 320_000, "47000", "stop loss"),
        ):
            variant = (minutes, "strict", False, True)
            arm = Arm()
            _tick(arm, 0, "BUY", variant=variant)
            self.assertEqual(_tick(arm, 300_000, "SELL", variant=variant)["action"], "DEFER")
            event = _tick(arm, delta, price=price, variant=variant)
            self.assertEqual(event["action"], "SELL")
            self.assertIn(reason.lower(), event["reason"].lower())
            self.assertIsNone(arm.defer_until_ms)

    def test_trail_uses_executable_peaks_and_waits_for_sell_depth(self):
        arm = Arm()
        _tick(arm, 0, "BUY")
        self.assertIsNone(_tick(arm, 15_000, price="51000", depth="0.00001"))
        self.assertIsNone(arm.peak_bid)
        self.assertIsNone(_tick(arm, 30_000, price="50000"))
        arm = Arm.decode(_json(arm))
        self.assertEqual(arm.peak_bid, Decimal("50000"))
        self.assertIsNone(_tick(arm, 45_000, price="49926"))
        waiting = _tick(arm, 60_000, price="49925", depth="0.00001")
        self.assertEqual(waiting["action"], "WAIT")
        self.assertIsNotNone(arm.pending_exit)
        sold = _tick(Arm.decode(_json(arm)), 75_000, price="49975")
        self.assertEqual(sold["action"], "SELL")
        self.assertIn("0,15%", sold["reason"])

    def test_daily_loss_overrides_grace_even_when_sell_must_wait(self):
        arm = Arm()
        _tick(arm, 0, "BUY")
        self.assertEqual(_tick(arm, 300_000, "SELL")["action"], "DEFER")
        # Earlier positions used 0.94 USDT of the same day's 1 USDT budget.
        arm.portfolio = replace(arm.portfolio, realized=Decimal("-0.94"))
        waiting = _tick(arm, 315_000, depth="0.00001")
        self.assertEqual(waiting["action"], "WAIT")
        self.assertTrue(arm.portfolio.daily_halted)
        self.assertIsNone(arm.defer_until_ms)
        self.assertIn("rugi harian", arm.pending_exit)
        self.assertEqual(_tick(arm, 330_000)["action"], "SELL")
