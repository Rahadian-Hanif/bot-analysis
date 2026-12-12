import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from email.utils import formatdate
from pathlib import Path
from unittest.mock import patch

import httpx

from bot.config import INTERVAL_MS, Settings
from bot.store import initialize, load_state, read_status, record_decision
from bot.training_observer import initialize_observations, observation_summary, observe_once


class TrainingObserverTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.paper = str(Path(self.directory.name) / "paper.db")
        self.quotes = Path(self.directory.name) / "observations.db"
        self.opened_ms = 1_800_000_000_000
        self.closed_ms = self.opened_ms + INTERVAL_MS["15m"] - 1
        self.observed_ms = self.closed_ms + 1_001
        with patch.dict(os.environ, clear=True):
            self.settings = Settings.from_env()
        initialize(self.paper, Decimal(1000), "BTC/USDT", "15m")
        state = replace(load_state(self.paper), last_candle_open=self.opened_ms)
        record_decision(
            self.paper, None, state, candle_close=self.closed_ms, price=Decimal(10_000),
            signal="BUY", action="HOLD", reason="position_already_open", equity=Decimal(1000),
            fill_price=None, fill_quantity=None, fee=None,
        )
        initialize_observations(self.quotes)

    async def test_captures_missed_buy_signal_once_without_editing_source(self):
        expected_status = read_status(self.paper)
        calls = []

        def respond(request):
            calls.append(request)
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.params["symbol"], "BTCUSDT")
            self.assertNotIn("X-MBX-APIKEY", request.headers)
            return httpx.Response(200, headers={"Date": formatdate(self.observed_ms / 1000, usegmt=True)}, json={
                "bids": [["10000", "0.2"]], "asks": [["10001", "0.2"]],
            })

        with patch("bot.training_observer.time.time_ns", return_value=self.observed_ms * 1_000_000):
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                self.assertTrue(await observe_once(client, self.settings, self.paper, self.quotes))
                self.assertFalse(await observe_once(client, self.settings, self.paper, self.quotes))

        self.assertEqual(len(calls), 1)
        self.assertEqual(read_status(self.paper), expected_status)
        self.assertEqual(observation_summary(self.quotes), {
            "observations": 1, "latest_signal_ms": self.closed_ms, "latest_observed_ms": self.observed_ms,
        })
        with closing(sqlite3.connect(self.quotes)) as connection:
            row = connection.execute(
                "SELECT bid, ask, spread_bps, paper_action, paper_reason FROM signal_quotes"
            ).fetchone()
            self.assertEqual(row, ("10000", "10001", "1.0000", "HOLD", "position_already_open"))

    async def test_skips_stale_signals_without_a_public_request(self):
        def respond(request):
            self.fail(f"Unexpected request for a stale paper signal: {request.url}")

        stale_ms = self.closed_ms + self.settings.poll_seconds * 2_000 + 1
        with patch("bot.training_observer.time.time_ns", return_value=stale_ms * 1_000_000):
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                self.assertFalse(await observe_once(client, self.settings, self.paper, self.quotes))
        self.assertEqual(observation_summary(self.quotes)["observations"], 0)

    def test_summary_does_not_create_database(self):
        absent = self.quotes.with_name("missing.db")
        self.assertEqual(observation_summary(absent)["observations"], 0)
        self.assertFalse(absent.exists())
