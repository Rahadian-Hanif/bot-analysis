"""Synthetic closed streams, real shared market filters, and a temporary dashboard publication."""

import json
import os
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from bot import api, market_radar
from bot.full_feed import Feed, Public, _alternate_minutes
from bot.full_stream import _subscribe
from bot.full_universe import Ticker
from bot.training_strategy import BAR_MS
from tests.test_combined_strategy import _breakout_bars
from tests.test_full_stream import _bar
from tests.test_full_universe import _pairs, _row
from tests.test_horizon_model import _CONFIG, _START


_END = _START + 100 * BAR_MS
_NOW = _END + 2000


def _feed():
    feed = Feed(Public(AsyncMock()), _CONFIG)
    feed.radar = feed.combined = feed.dynamic = feed.stream.minutes_enabled = True
    feed.end = feed.ticker_ms = _END
    feed.pairs = _pairs(_row("BTC"), _row("HOME"), _row("ATH", 3), _row("NEW"),
                        dict(_row("OFF"), spotTradingEnable=0))
    feed.stream.configure(feed.pairs)
    feed.tickers = {n: Ticker(n, D(110), D(145 if n.startswith("HOME/") else 8), D(50000),
                              D("109.99"), D(110), D(10), D(10)) for n in feed.pairs}
    feed.stream.tickers = lambda now: {n: v for n, v in feed.tickers.items() if n != "ATH/USDT"}
    feed.candles = {n: _breakout_bars() for n in feed.pairs if n != "BTC/USDT"}
    return feed


def _minute(end, **overrides):
    result = _bar(end, i="1m", t=end - 60_000, q="100", **overrides)
    result["stream"] = "btcusdt@kline_1m"
    return result


class MarketRadarTests(unittest.IsolatedAsyncioTestCase):
    def test_minute_momentum_on_a_cold_pair_and_no_unfinished_or_conflicting_volume(self):
        feed = _feed()
        stream = feed.stream
        for i in range(5, 0, -1):
            end = _END - i * 60_000
            stream._accept(_minute(end), stream._symbols, end + 1)
        stream._accept(_minute(_END, x=False), stream._symbols, _NOW)
        self.assertEqual(len(stream.minutes("BTC/USDT")), 5)
        self.assertEqual(stream.closed("BTC/USDT"), [])
        msg = _minute(_END, c="101")
        msg["data"]["k"]["q"] = "250"
        stream._accept(msg, stream._symbols, _NOW)
        report = market_radar.snapshot(feed, _NOW, [])
        row = next(r for r in report["signals"] if r["market"] == "BTC/USDT")
        self.assertEqual(row["volume_1m_ratio"], 2.5)
        self.assertEqual(row["change_1m_pct"], 1)
        self.assertEqual(row["flags"], ["momentum", "volume", "gainer"])
        self.assertFalse(row["admitted"])
        self.assertEqual(report["minute_ready"], 1)
        self.assertIn("100 candle", row["reason"])
        stream._accept(_minute(_END), stream._symbols, _NOW)
        self.assertEqual(market_radar.snapshot(feed, _NOW, [])["minute_ready"], 0)
        self.assertEqual(stream.closed("BTC/USDT"), [])

    async def test_separate_subscription_and_secondary_venue_minutes(self):
        sock = AsyncMock()
        await _subscribe(sock, ["homeusdt"], minutes=True)
        self.assertEqual(json.loads(sock.send.await_args.args[0])["params"], ["homeusdt@kline_1m"])
        feed = _feed()
        alt = feed.pairs["ATH/USDT"]
        rows = [[t, "99", "101", "97", "99", "2", t + 59_999, "100"]
                for t in range(_END - 360_000, _END, 60_000)]
        rows[-1][4], rows[-1][7] = "101", "400"
        mock = AsyncMock()
        mock.get.return_value = httpx.Response(200, json=rows)
        feed.alternate_minutes[alt.market] = await _alternate_minutes(mock, alt, _END)
        self.assertEqual(mock.get.call_args.kwargs["endTime"], _END - 1)
        data = market_radar.snapshot(feed, _NOW, [])
        self.assertEqual(data["minute_ready"], 1)
        row = next(r for r in data["signals"] if r["market"] == alt.market)
        self.assertEqual(row["volume_1m_ratio"], 4)
        rows[-1][6] = _END
        mock.get.return_value = httpx.Response(200, json=rows)
        self.assertFalse(await _alternate_minutes(mock, alt, _END))

    def test_breakout_outside_top_20_and_gainers_keep_price_and_depth_limits(self):
        feed = _feed()
        feed._scan_crossovers(_END, _NOW)
        self.assertEqual(set(feed.breakouts), {"NEW/USDT", "ATH/USDT"})
        self.assertEqual(feed.crossovers, [])
        self.assertEqual(feed.crossover_stats["detected"], 0)
        self.assertEqual(feed.dynamic_selected, [])
        self.assertEqual(feed.selected, [])
        name = "NEW/USDT"
        row = dict(market=name, signal="BUY", trigger="Breakout 5m", admitted=False,
                   signal_ms=_END - 1, reason="Ditolak AI")
        data = market_radar.snapshot(feed, _NOW, [row])
        self.assertEqual((data["total"], data["quoted"], data["five_ready"]), (4, 4, 3))
        self.assertEqual(data["top"][0]["market"], "HOME/USDT")
        self.assertIn("40%", data["top"][0]["reason"])
        self.assertEqual(data["counts"]["breakout"], 3)
        self.assertFalse(any(x["admitted"] for x in data["signals"]))
        self.assertEqual(next(x for x in data["signals"] if x["market"] == name)["reason"], "Ditolak AI")
        feed.tickers[name] = replace(feed.tickers[name], bid_qty=D(".001"))
        feed._scan_crossovers(_END, _NOW)
        self.assertNotIn(name, feed.breakouts)
        feed.radar = False
        feed._scan_crossovers(_END, _NOW)
        self.assertFalse(feed.breakouts)

    def test_old_breakout_and_sell_veto_cannot_join_the_live_list(self):
        feed = _feed()
        name = "NEW/USDT"
        feed.candles[name] = _breakout_bars([90] * 78 + [70] + [103] * 11 + [108] + [100] * 8 + [110])
        feed._scan_crossovers(_END, _NOW)
        self.assertNotIn(name, feed.breakouts)
        item = next(v for v in market_radar.snapshot(feed, _NOW, [])["signals"] if v["market"] == name)
        self.assertIn("SELL", item["reason"])
        feed.candles[name] = feed.candles[name][:-1]
        item = next(v for v in market_radar.snapshot(feed, _NOW, [])["signals"] if v["market"] == name)
        self.assertIsNone(item["breakout_level"])
        self.assertIsNone(market_radar.snapshot(feed, _NOW + BAR_MS, []))
        feed.reason = "waiting"
        self.assertIsNone(market_radar.snapshot(feed, _NOW, []))

    async def test_authenticated_endpoint_recency_and_history(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(
            os.environ, RESEARCH_DIR=tmp, LIVE_MULTI_COMBINED="on", LIVE_MARKET_RADAR="on"
        ):
            directory = Path(tmp)
            self.assertEqual(market_radar.read_report(directory, _NOW)["status"], "waiting")
            feed = _feed()
            report = market_radar.snapshot(feed, _NOW, [])
            market_radar.publish(directory, report)
            market_radar.publish(directory, market_radar.snapshot(feed, _NOW + 60_000, []))
            market_radar.publish(directory, report)
            latest = market_radar.read_report(directory, _NOW + 60_001)
            self.assertEqual(latest["status"], "running")
            self.assertTrue(latest["recent"])
            self.assertEqual(market_radar.read_report(directory, _NOW + 86000)["status"], "stale")
            self.assertEqual(market_radar.read_report(directory, _CONFIG.ends_ms)["status"], "finished")
            path = "/api/trading/live/radar"
            transport = httpx.ASGITransport(app=api.app)
            async with httpx.AsyncClient(transport=transport, base_url="https://bot.test") as client:
                with patch.dict(api.app.dependency_overrides, {api.require_login: lambda: True}), \
                        patch("bot.api.time.time_ns", return_value=(_NOW + 61_000) * 1_000_000):
                    response = await client.get(path)
                    self.assertEqual(response.json(), latest)
                    self.assertIn("no-store", response.headers["cache-control"])
            self.assertTrue(any(r.path == path and any(d.call == api.require_login for d in r.dependant.dependencies)
                                for r in api.app.routes if hasattr(r, "dependant")))
