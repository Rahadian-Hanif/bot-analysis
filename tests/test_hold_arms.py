import unittest
from dataclasses import replace
from decimal import Decimal

from bot.adaptive_strategy import Arm, advance
from bot.hold_arms import VARIANTS, advance_variant
from tests.test_adaptive_model import _CONFIG, _START
from tests.test_quote_paper import _quote


_FIRST = _START + 300_000
_PILOT = (15, "strict", False)


def _assessment(signal_ms, admitted=(30, 120)):
    return {
        "signal_ms": signal_ms, "recovering": True, "trend_up": False,
        "horizons": {
            str(minutes): {
                "admitted": minutes in admitted, "reason": "Skor model",
                "probability": 0.6, "expected_net_usdt": 0.02 if minutes in admitted else -0.01, "neighbors": 25,
            }
            for minutes in (15, 30, 60, 120)
        },
    }


def _tick(state, variant, now, signal="HOLD", *, block=None, score=None, book=None, signal_ms=None):
    return advance_variant(
        state, variant, _CONFIG, book or _quote("49000", "49000.01", now), now,
        signal_ms if signal_ms is not None else now - 1, signal, block, score,
    )


class HoldArmTests(unittest.TestCase):
    def test_baseline_has_identical_fills_fees_and_risk_to_current_pilot(self):
        self.assertEqual(VARIANTS[0], _PILOT)
        control, trial = Arm(), Arm()
        for minute, signal in ((0, "BUY"), (15, "HOLD"), (20, "BUY"), (25, "SELL"), (30, "BUY")):
            now = _FIRST + minute * 60_000
            book = _quote("49000", "49000.01", now)
            advance(control, "current", _CONFIG, book, now, now - 1, signal, None, None)
            _tick(trial, _PILOT, now, signal, book=book)
            self.assertEqual(trial, control)
        self.assertEqual((trial.daily_buys, trial.portfolio.skipped_buys), (2, 1))
        self.assertLess(trial.portfolio.realized, 0)

    def test_shared_crossover_is_counted_once_and_filters_are_independent(self):
        self.assertEqual(len(set(VARIANTS)), 16)
        score = _assessment(_FIRST - 1)
        for variant in VARIANTS:
            minutes, trend, ai = variant
            state = Arm()
            event = _tick(state, variant, _FIRST, block="trend_down", score=score)
            accepted = trend == "dynamic" and (not ai or minutes in (30, 120))
            self.assertEqual(event["action"], "BUY" if accepted else "SKIP")
            self.assertNotIn("assessment", event)
            if not accepted:
                self.assertEqual(event["block"], "trend" if trend == "strict" else "ai")
            self.assertIsNone(_tick(state, variant, _FIRST, block="trend_down", score=score))
            self.assertEqual((state.buy_signals, state.portfolio.skipped_buys), (1, int(not accepted)))
            self.assertLessEqual(state.portfolio.cost, 8)

    def test_missing_or_mismatched_data_cannot_create_an_entry(self):
        variant = (30, "dynamic", True)
        score = _assessment(_FIRST - 1)
        for missing in (None, _assessment(_FIRST - 2), dict(score, horizons={})):
            self.assertEqual(_tick(Arm(), variant, _FIRST, "BUY", score=missing)["block"], "ai")
        self.assertEqual(_tick(Arm(), variant, _FIRST, block="trend_unavailable", score=score)["block"], "trend")
        self.assertIsNone(_tick(Arm(), variant, _FIRST, score=score))
        self.assertIsNone(_tick(Arm(), variant, _FIRST + 60_000, "BUY", signal_ms=_FIRST - 1, score=score))

    def test_hold_timing_is_per_variant_and_insufficient_bid_retries(self):
        for minutes in (15, 30, 60, 120):
            variant, state = (minutes, "strict", False), Arm()
            _tick(state, variant, _FIRST, "BUY")
            due = _FIRST + minutes * 60_000
            self.assertIsNone(_tick(state, variant, due - 1))
            shallow = replace(_quote("49000", "49000.01", due), bid_quantity=Decimal(0))
            self.assertEqual(_tick(state, variant, due, book=shallow)["action"], "WAIT")
            self.assertEqual(state.opened_ms, _FIRST)
            result = _tick(state, variant, due + 15_000)
            self.assertEqual((result["action"], result["reason"]), ("SELL", f"Batas pegang {minutes} menit."))
            self.assertIsNone(state.opened_ms)

    def test_common_cost_cap_takes_priority_over_ai_rejection(self):
        book = _quote("49000", "49150", _FIRST)
        for ai in (False, True):
            event = _tick(Arm(), (15, "strict", ai), _FIRST, "BUY", book=book, score=_assessment(_FIRST - 1))
            self.assertEqual((event["action"], event["block"]), ("SKIP", "risk"))

    def test_stop_and_sell_override_long_hold_and_no_score_is_required_to_close(self):
        variant = (120, "dynamic", True)
        for signal, price in (("SELL", "49000"), ("HOLD", "47000")):
            state = Arm()
            _tick(state, variant, _FIRST, block="trend_down", score=_assessment(_FIRST - 1))
            when = _FIRST + 300_000
            market = _quote(price, price, when)
            result = _tick(state, variant, when, signal, book=market)
            self.assertEqual(result["action"], "SELL")
            self.assertIsNone(state.opened_ms)

    def test_cutoff_reserves_the_whole_horizon(self):
        observed = _CONFIG.ends_ms - 60 * 60_000
        self.assertEqual(_tick(Arm(), _PILOT, observed, "BUY")["action"], "BUY")
        self.assertEqual(_tick(Arm(), (120, "strict", False), observed, "BUY")["block"], "risk")
