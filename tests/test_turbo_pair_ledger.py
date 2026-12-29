"""Reservations use an isolated test ledger, without an exchange connection."""

import os
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from bot import live_aggressive, live_turbo, multi_risk
from bot.live_store import LiveStore
from bot.multi_ledger import Ledger, MINUTE, _check_paired_prediction
from tests.test_multi_ledger import _FIRST, _NOW, _receipt


_SIGNAL = _NOW // MINUTE * MINUTE - 1


class TurboPairLedgerTests(unittest.TestCase):
    def setUp(self):
        flags = patch.dict(os.environ, LIVE_TURBO="on", LIVE_TURBO_PAIRED="on",
                           LIVE_ADAPTIVE_AGGRESSIVE="on", LIVE_MULTI_PILOT="on",
                           LIVE_MULTI_HOLD="adaptive", LIVE_MULTI_COMBINED="on",
                           LIVE_MULTI_OPPORTUNITIES="on", LIVE_MULTI_NATIVE_STOP="on",
                           LIVE_MULTI_AI_RISK="tiered", LIVE_DAHONO_MODE="off")
        flags.start()
        self.addCleanup(flags.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = LiveStore(Path(tmp.name) / "isolated.db")
        self.store.initialize()
        self.revision = self.store.set_settings(True, D(8), _NOW - 10 * MINUTE, multi=True).revision
        self.ledger = Ledger(self.store.path)
        self.ledger.initialize()
        self.ledger.mark(_NOW, {}, D(1))
        multi_risk.score(self.store, dict(signal_ms=_SIGNAL, market=_FIRST), D(8), _NOW, self.revision)
        self.evidence = dict(market=_FIRST, signal=_SIGNAL, cutoff=_SIGNAL - MINUTE, n=15, passed=True,
                             wins3=6, wins5=5, net3=.03, net5=.04, median3=-.01, median5=-.02,
                             path_net=.02, edge=.01, downside=.02, budget=6, latest=_SIGNAL-5*MINUTE+1000,
                             neighbor_ids=[(f"T{i}/USDT", _SIGNAL-(10+i)*MINUTE) for i in range(15)])
        self.prediction = dict(observed_ms=_NOW, horizon_minutes=5, neighbors=15, wins=5,
                               estimated_net_usdt=.04, median_net_usdt=-.02, paired=self.evidence)

    def buy(self, prediction, trigger=live_turbo.BREAKOUT):
        return self.ledger.reserve(_NOW, _FIRST, 1, "BUY", D("5.9"), D(1), "Turbo", self.revision,
                                   signal_ms=_SIGNAL, bid=D(".999"), trigger=trigger,
                                   pilot_end_ms=_NOW + 60 * MINUTE, prediction=prediction)

    def test_five_minute_prediction_and_hold_survive_restart(self):
        order = self.buy(self.prediction)
        self.assertEqual(self.ledger.authorize(order.client_id, _NOW + 1), "allowed")
        self.ledger.settle(order.client_id, _receipt(1, "5.9", "5.9"), _NOW + 2)
        status = Ledger(self.store.path).report(_NOW + 3)
        self.assertEqual(status["entry_horizon_minutes"], 5)
        self.assertEqual(status["max_hold_minutes"], 5)
        self.assertEqual(status["orders"][0]["prediction"]["estimated_net_usdt"], .04)

    def test_restart_cannot_authorize_expired_paired_evidence(self):
        self.evidence.update(latest=_NOW-12*MINUTE,
                             neighbor_ids=[(m, t-7*MINUTE) for m, t in self.evidence["neighbor_ids"]])
        order = self.buy(self.prediction)
        self.assertEqual(Ledger(self.store.path).authorize(order.client_id, _NOW+1), "blocked")

    def test_restart_cannot_downgrade_pending_paired_reservation(self):
        order = self.buy(self.prediction)
        with patch.dict(os.environ, LIVE_TURBO_PAIRED="off"):
            self.assertEqual(Ledger(self.store.path).authorize(order.client_id, _NOW+1), "blocked")

    def test_stale_missing_and_unrelated_neighbor_evidence_cannot_reserve(self):
        for changes in (dict(latest=None), dict(latest=_NOW-12*MINUTE-1), dict(latest=_SIGNAL),
                        dict(neighbor_ids=[(m, t-48*60*MINUTE) for m, t in self.evidence["neighbor_ids"]])):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.buy(dict(self.prediction, paired=dict(self.evidence, **changes)))
            self.assertIsNone(self.ledger.snapshot().pending)

    def test_incomplete_or_unsafe_evidence_rolls_back_the_reservation(self):
        for key, value in (
            ("passed", False), ("market", "OTHER/USDT"), ("signal", _SIGNAL - MINUTE), ("cutoff", _SIGNAL + 1),
            ("cutoff", _SIGNAL - 12 * MINUTE - 1), ("n", 14), ("wins3", 2), ("wins5", 4),
            ("net3", 0), ("net5", .03), ("median5", .05), ("median3", float("nan")),
            ("edge", 0), ("downside", .031), ("path_net", -1), ("budget", 8),
        ):
            evidence = dict(self.evidence, **{key: value})
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                self.buy(dict(self.prediction, paired=evidence))
        for change in (dict(paired=None), dict(horizon_minutes=15), dict(neighbors=14)):
            with self.assertRaises(ValueError):
                self.buy(dict(self.prediction, **change), live_turbo.MOMENTUM)
        self.assertIsNone(self.ledger.snapshot().pending)
        self.assertIsNone(self.ledger.snapshot().last_signal_ms)

    def test_budget_requires_both_win_counts_and_includes_fee_reserve(self):
        with self.assertRaises(ValueError):
            _check_paired_prediction(self.prediction, _SIGNAL, _FIRST, D("6.01"))
        evidence = dict(self.evidence, wins3=8, wins5=8, downside=.015, budget=8)
        higher = dict(self.prediction, wins=8, paired=evidence)
        _check_paired_prediction(higher, _SIGNAL, _FIRST, D(8))
        for changes in (dict(wins3=7), dict(downside=.016)):
            with self.assertRaises(ValueError):
                _check_paired_prediction(dict(higher, paired=dict(evidence, **changes)), _SIGNAL, _FIRST, D(8))

    def test_upgrade_blocks_unsubmitted_legacy_turbo_reservation(self):
        legacy = dict(self.prediction, horizon_minutes=30)
        del legacy["paired"]
        with patch.dict(os.environ, LIVE_TURBO_PAIRED="off"):
            order = self.buy(legacy)
        self.assertEqual(self.ledger.authorize(order.client_id, _NOW + 1), "blocked")

    def test_standard_aggressive_still_needs_its_own_horizon(self):
        with self.assertRaises(ValueError):
            self.buy(self.prediction, live_aggressive.TRIGGER)
        legacy = dict(self.prediction, horizon_minutes=30)
        del legacy["paired"]
        order = self.buy(legacy, live_aggressive.TRIGGER)
        self.assertEqual(self.ledger.authorize(order.client_id, _NOW + 1), "allowed")
