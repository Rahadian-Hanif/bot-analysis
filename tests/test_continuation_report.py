"""Read-only scoring of live breakouts and bounded dashboard history."""

import os
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from bot import api, continuation_report as report, market_radar
from bot.continuation_model import ContinuationModel
from tests.test_horizon_model import _BOOK, _CONFIG
from tests.test_market_radar import _END, _NOW, _feed


_QUOTE = replace(_BOOK, bid_quantity=D(5), ask_quantity=D(5), quote_expires_ms=_END + 60_000)
_ROW = dict(market="NEW/USDT", signal="BUY", signal_ms=_END - 1, order_limit_usdt="6", admitted=True,
            continuation=True, horizon_minutes=60, reason="Lolos jalur tambahan")


def _snapshot(now=_NOW, model=ContinuationModel()):
    feed = _feed()
    radar = market_radar.snapshot(feed, now, [_ROW])
    return report.snapshot(feed, now, radar, [_ROW], {"NEW/USDT": _QUOTE}, model)


class ContinuationEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def test_login_cache_and_feature_flag(self):
        path = "/api/trading/live/continuation"
        self.assertTrue(any(r.path == path and any(d.call == api.require_login for d in r.dependant.dependencies)
                            for r in api.app.routes if hasattr(r, "dependant")))
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, RESEARCH_DIR=tmp, LIVE_MULTI_COMBINED="on", LIVE_MARKET_RADAR="on", LIVE_CONTINUATION="on"
        ), patch.dict(api.app.dependency_overrides, {api.require_login: lambda: True}):
            report.publish(Path(tmp), _snapshot())
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="https://bot.test") as c:
                with patch("bot.api.time.time_ns", return_value=(_NOW + 1) * 1_000_000):
                    response = await c.get(path)
                    self.assertEqual(response.json()["status"], "running")
                    self.assertIn("no-store", response.headers["cache-control"])
                with patch.dict(os.environ, LIVE_CONTINUATION="off"):
                    self.assertEqual((await c.get(path)).json(), {"status": "off"})


class ContinuationReportTests(unittest.TestCase):
    def test_excluded_and_promoted_markets_use_shared_books_and_actual_sizes(self):
        feed = _feed()
        feed._scan_crossovers(_END, _NOW)
        radar = market_radar.snapshot(feed, _NOW, [_ROW])
        model = Mock(trained=80)
        model.predict.return_value = [
            dict(minutes=m, wins=16, neighbors=25, estimated_net_usdt=m / 1000, qualified=True)
            for m in (30, 60, 120)
        ]
        fallback = feed.candles.pop("HOME/USDT")
        with patch.object(feed.stream, "books", return_value={"HOME/USDT": _QUOTE}) as books, \
                patch.object(feed.stream, "closed", return_value=fallback) as closed:
            data = report.snapshot(feed, _NOW, radar, [_ROW], {"NEW/USDT": _QUOTE}, model)
        books.assert_called_once_with({"HOME/USDT", "ATH/USDT"}, _NOW)
        closed.assert_called_once_with("HOME/USDT")
        self.assertEqual((data["mode"], data["total"], data["ready"], data["trained"]), ("entry", 4, 3, 80))
        self.assertCountEqual([c.args[1] for c in model.predict.call_args_list], [D(6), D(8)])
        cases = {r["market"]: r for r in data["active"]}
        self.assertEqual(set(cases), {"NEW/USDT", "HOME/USDT", "ATH/USDT"})
        new = cases["NEW/USDT"]
        self.assertTrue(new["promoted"] and new["admitted"])
        self.assertEqual(new["reason"], _ROW["reason"])
        self.assertEqual(new["horizon_minutes"], 60)
        self.assertEqual(new["volume_ratio"], 2)
        blocked = cases["HOME/USDT"]
        self.assertTrue(blocked["qualified"])
        self.assertIn("40%", blocked["reason"])
        self.assertFalse(blocked["admitted"] or blocked["promoted"])
        self.assertEqual(cases["ATH/USDT"]["horizons"], [])
        self.assertFalse(cases["ATH/USDT"]["admitted"])

    def test_unavailable_inputs_never_advertise_a_new_buy(self):
        feed = _feed()
        for row, book in [
            (dict(_ROW, order_limit_usdt="0"), _QUOTE),
            (dict(_ROW, signal="SELL"), _QUOTE),
            (dict(_ROW, signal_ms=_END - 300_001), _QUOTE),
            (_ROW, replace(_QUOTE, quote_expires_ms=_NOW)),
        ]:
            radar = market_radar.snapshot(feed, _NOW, [row])
            data = report.snapshot(feed, _NOW, radar, [row], {"NEW/USDT": book}, ContinuationModel())
            self.assertTrue(data["active"])
            self.assertFalse(any(r["admitted"] or r["promoted"] for r in data["active"]))
        self.assertEqual(_snapshot(now=_END + 60_000)["active"], [])

    def test_snapshot_expires_before_poll_and_history_is_distinct(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            self.assertEqual(report.read_report(directory, _NOW)["status"], "waiting")
            first = _snapshot()
            last = _snapshot(now=_END + 59_999)
            report.publish(directory, first)
            report.publish(directory, last)
            report.publish(directory, first)
            self.assertEqual(report.read_report(directory, _END + 59_999)["active"], last["active"])
            expired = report.read_report(directory, _END + 60_000)
            self.assertEqual(expired["active"], [])
            self.assertEqual(expired["recent"], last["active"])
            self.assertEqual(report.read_report(directory, _END + 85_000)["status"], "stale")
            report.publish(directory, _snapshot(now=_END + 90_000, model=None))
            waiting = report.read_report(directory, _END + 90_000)
            self.assertEqual(waiting["status"], "waiting")
            self.assertNotIn("active", waiting)
            self.assertEqual(report.read_report(directory, _CONFIG.ends_ms)["status"], "finished")

    def test_bound_history_by_time_size_and_period(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            first = _snapshot()
            first["active"] = [dict(first["active"][0], market=f"P{i}/USDT") for i in range(130)]
            report.publish(directory, first)
            latest = _snapshot(now=_END + 90_000)
            report.publish(directory, latest)
            self.assertEqual(len(report.read_report(directory, latest["observed_ms"])["recent"]), 120)
            late = _NOW + 3_600_001
            report.publish(directory, dict(latest, observed_ms=late))
            self.assertEqual(report.read_report(directory, late)["recent"], [])
            report.publish(directory, dict(first, observed_ms=late + 1))
            report.publish(directory, dict(latest, started_ms=late + 2, observed_ms=late + 3))
            self.assertEqual(report.read_report(directory, late + 3)["recent"], [])
