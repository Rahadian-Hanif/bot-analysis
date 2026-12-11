import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from bot.research import _publish_report, candidate_configuration, read_research_report, research_dashboard


class ResearchReportTests(unittest.TestCase):
    def test_ineligible_report_is_visible_without_starting_a_candidate(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"RESEARCH_DIR": directory}, clear=True):
            self.assertEqual(research_dashboard(), {"report": None, "paper_candidate": None})
            report = {"status": "ready", "candidate_eligible": False}
            _publish_report(Path(directory), report)
            self.assertEqual(read_research_report(), report)
            self.assertEqual(research_dashboard(), {"report": report, "paper_candidate": None})
            with self.assertRaisesRegex(ValueError, "no eligible candidate"):
                candidate_configuration(report)

    def test_candidate_preserves_test_assumptions_and_has_its_own_path(self):
        report = {
            "status": "ready", "candidate_eligible": True, "symbol": "BTC/USDT", "interval": "15m",
            "candidate": {"fast_ma": 7, "slow_ma": 26},
            "settings": {"starting_quote_per_period": "1000", "trade_quote": "8", "fee_bps": "40.44", "slippage_bps": "10"},
            "risk": {"max_position_quote": "250", "max_daily_loss_quote": "30", "stop_loss_pct": "3"},
        }
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"RESEARCH_DIR": directory}, clear=True):
            _publish_report(Path(directory), report)
            settings, path = candidate_configuration(report)
            self.assertEqual((settings.fast_ma, settings.slow_ma), (7, 26))
            self.assertEqual(settings.trade_quote, Decimal("8"))
            self.assertEqual(settings.fee_rate, Decimal("0.004044"))
            self.assertEqual(path.parent, Path(directory))
            self.assertTrue(path.name.startswith("candidate-"))
            self.assertEqual(research_dashboard()["paper_candidate"], {"status": "waiting"})
            self.assertFalse(path.exists())
