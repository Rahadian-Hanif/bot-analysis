import unittest
from datetime import datetime
from decimal import Decimal
from unittest.mock import patch

from bot.live_worker import JAKARTA
from bot.scalping_ai import ScalpingShadow, _evaluate, _fit, _score, read_scalping_ai_report
from bot.scalping_ai_live_data import ScalpingFeatures, ScalpingOutcome


MIDNIGHT = int(datetime(2027, 1, 4, tzinfo=JAKARTA).timestamp()) * 1000
DAY = 86_400_000
FIVE_MINUTES = 300_000
FEATURES = (2.0, 3.0, 0.1, 0.05, 8.0)


def _outcome(signal_end: int, closed_ms: int, bps: int, value: float = 2.0) -> ScalpingOutcome:
    return ScalpingOutcome(
        signal_end - 1, closed_ms, Decimal(bps), Decimal(bps) * Decimal("0.0008"), (value, *FEATURES[1:]),
    )


def _training() -> list[ScalpingOutcome]:
    rows = []
    for index in range(20):
        signal_end = MIDNIGHT - (index + 20) * FIVE_MINUTES
        # The closest cluster has six profitable closes and four losing closes.
        bps = 120 if index < 6 else -80
        rows.append(_outcome(signal_end, signal_end + FIVE_MINUTES, bps, 2.0 if index < 10 else 10.0))
    return rows


class ScalpingAITests(unittest.TestCase):
    def test_fit_excludes_a_win_at_the_freeze_time(self):
        rows = _training()
        rows[0] = _outcome(rows[0].signal_ms + 1, MIDNIGHT, 120)
        rows[1] = _outcome(rows[1].signal_ms + 1, MIDNIGHT - 1, -80)
        known, model = _fit(rows, MIDNIGHT)
        self.assertEqual(len(known), 19)
        self.assertIsNone(model)

    def test_shadow_explains_expected_net_and_risk_for_similar_closes(self):
        _, model = _fit(_training(), MIDNIGHT)
        self.assertIsNotNone(model)
        score = _score(model, FEATURES, MIDNIGHT, 20)
        self.assertTrue(score.would_buy)
        self.assertEqual((score.profit_rate_pct, score.loss_rate_pct), (60, 40))
        self.assertEqual(score.expected_net_usdt, Decimal("0.032"))
        self.assertEqual(score.mean_loss_usdt, Decimal("0.064"))
        self.assertEqual(score.worst_loss_usdt, Decimal("0.064"))

    def test_fit_reuses_wib_cutoff_and_refreshes_only_on_the_next_day(self):
        model = ScalpingShadow(None)
        with patch("bot.scalping_ai.read_scalping_outcomes", return_value=tuple(_training())) as read:
            for offset in (FIVE_MINUTES, 2 * FIVE_MINUTES, DAY + FIVE_MINUTES):
                boundary = MIDNIGHT + offset
                score = model.score(ScalpingFeatures(boundary - 1, boundary, FEATURES))
                self.assertEqual(score.status, "would_buy")
        self.assertEqual([call.kwargs["cutoff_ms"] for call in read.call_args_list], [MIDNIGHT, MIDNIGHT + DAY])

    def test_evaluation_scores_later_positions_against_earlier_confirmed_outcomes(self):
        rows = _training() + [
            _outcome(MIDNIGHT + FIVE_MINUTES, MIDNIGHT + 2 * FIVE_MINUTES, -55),
            _outcome(MIDNIGHT + 3 * FIVE_MINUTES, MIDNIGHT + 4 * FIVE_MINUTES, -75, 10.0),
        ]
        report = _evaluate(rows)
        self.assertEqual(report["scored_positions"], 2)
        self.assertEqual(report["would_buy"], 1)
        self.assertEqual(report["avoided_losses"], 1)
        self.assertEqual(Decimal(report["worst_baseline_loss_usdt"]), Decimal("0.060"))
        self.assertEqual(Decimal(report["worst_selected_loss_usdt"]), Decimal("0.044"))

    def test_report_keeps_daily_training_count_and_total_live_outcomes_distinct(self):
        rows = _training() + [_outcome(MIDNIGHT + FIVE_MINUTES, MIDNIGHT + 2 * FIVE_MINUTES, -500)]
        with patch("bot.scalping_ai.read_scalping_outcomes", return_value=tuple(rows)):
            report = read_scalping_ai_report(now_ms=MIDNIGHT + 3 * FIVE_MINUTES)
        self.assertEqual((report["closed_positions"], report["examples"]), (21, 20))
        self.assertEqual(Decimal(report["risk"]["worst_closed_loss_usdt"]), Decimal("0.4"))
        self.assertEqual(report["score_mode"], "shadow")
