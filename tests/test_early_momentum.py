"""No exchange or order API. Exercise both sides of the normal cost cap."""

import os
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

import httpx

from bot import api, continuation_report, early_momentum, early_report, market_radar
from bot.continuation_model import ContinuationModel
from tests.test_horizon_model import _CONFIG, _BOOK
from tests.test_market_radar import _END, _NOW, _feed

_FLAGS = dict(LIVE_MULTI_COMBINED="on", LIVE_CONTINUATION="on", LIVE_MARKET_RADAR="on",
              LIVE_EARLY_MOMENTUM="on", LIVE_SURGE_MAX_RISE_BPS="135")


def _market():
    feed = _feed()
    name = "NEW/USDT"
    feed.tickers[name] = replace(feed.tickers[name], bid=D("109.74"))
    bars = feed.candles[name]
    bars[-1] = replace(bars[-1], quote_volume=D(800))
    return feed, name, bars


@patch.dict(os.environ, _FLAGS)
class EarlyMomentumTests(unittest.IsolatedAsyncioTestCase):
    def test_adaptive_limit_defaults_and_profit_cushion(self):
        score = dict(wins=15, neighbors=25, probability=.60, median_net_usdt=.016, estimated_net_usdt=.08)
        self.assertEqual(early_momentum.adaptive_limit(_CONFIG, score), 130)
        self.assertEqual(early_momentum.adaptive_limit(_CONFIG, dict(score, median_net_usdt=.08)), 135)
        self.assertEqual(early_momentum.adaptive_limit(_CONFIG, dict(score, wins=14, probability=.56)), 120)
        self.assertEqual(early_momentum.adaptive_limit(_CONFIG, dict(score, estimated_net_usdt=0)), 120)
        self.assertEqual(early_momentum.adaptive_limit(replace(_CONFIG, max_rise_bps=D(115)), score), 115)
        with patch.dict(os.environ, LIVE_SURGE_MAX_RISE_BPS="999"):
            self.assertEqual(early_momentum.ceiling(_CONFIG), 120)

    def test_wider_preselection_cannot_bypass_jump_filter_or_volume(self):
        feed, name, bars = _market()
        def selected():
            feed._scan_crossovers(_END, _NOW)
            return name in feed.breakouts
        self.assertTrue(selected())
        with patch.dict(os.environ, LIVE_EARLY_MOMENTUM="off"):
            self.assertFalse(selected())
        tick = feed.tickers[name]
        for change in (dict(change_pct=D(41)), dict(bid=D("109.50")), dict(ask_qty=D(0))):
            feed.tickers[name] = replace(tick, **change)
            self.assertFalse(selected())
        feed.tickers[name] = tick
        bars[-1] = replace(bars[-1], quote_volume=D(200))
        feed.candles[name] = bars
        self.assertFalse(selected())

    async def test_early_never_admitted_and_snapshot_is_private(self):
        feed, name, bars = _market()
        bars[-2] = replace(bars[-2], high=D(111))
        radar = market_radar.snapshot(feed, _NOW, [])
        book = replace(_BOOK, bid=D("109.74"), bid_quantity=D(5), ask_quantity=D(5), quote_expires_ms=_NOW+9000)
        coverage = dict(continuous_scan=True, renew_at_ms=_CONFIG.ends_ms - 10000)
        view = early_report.snapshot(feed, _NOW, radar, [], {name: book}, ContinuationModel(), coverage)
        event = next(r for r in view["active"] if r["market"] == name)
        self.assertEqual(event["stage"], "early")
        self.assertFalse(event["admitted"])
        self.assertGreater(event["required_bps"], event["allowed_bps"])
        self.assertEqual((view["base_bps"], view["max_bps"]), (120, 135))
        self.assertTrue(view["continuous_scan"])
        bars[-2] = replace(bars[-2], high=D(101))
        radar = market_radar.snapshot(feed, _NOW, [])
        confirmed = early_report.snapshot(feed, _NOW, radar, [], {name: book}, ContinuationModel(), coverage)
        event = next(r for r in confirmed["active"] if r["market"] == name)
        self.assertEqual(event["stage"], "confirmed")
        self.assertEqual(event["allowed_bps"], 120)
        self.assertFalse(event["admitted"])
        base = "/api/trading/live/"
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, RESEARCH_DIR=tmp), \
                patch.dict(api.app.dependency_overrides, {api.require_login: lambda: True}):
            path = Path(tmp)
            continuation_report.publish(path, view, early_report.FILE)
            self.assertEqual(continuation_report.read_report(path, _NOW)["status"], "waiting")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="https://bot.test") as c:
                with patch("bot.api.time.time_ns", return_value=_NOW*1_000_000):
                    for route in ("early-momentum", "sell-evaluation"):
                        self.assertTrue(any(r.path == base+route and any(
                            d.call == api.require_login for d in r.dependant.dependencies)
                            for r in api.app.routes if hasattr(r, "dependant")))
                    response = await c.get(base+"early-momentum")
                    self.assertEqual(response.json()["active"], view["active"])
                    self.assertIn("no-store", response.headers["cache-control"])
            self.assertEqual(continuation_report.read_report(path, _NOW+26000, early_report.FILE)["status"], "stale")
            extended = dict(view, observed_ms=_NOW+70000, ends_ms=view["ends_ms"]+864000000, active=[])
            continuation_report.publish(path, extended, early_report.FILE)
            history = continuation_report.read_report(path, _NOW+70000, early_report.FILE)
            self.assertEqual(history["recent"], view["active"])
