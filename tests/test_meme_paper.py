import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import httpx

from bot.historical_candles import HistoricalDataError
from bot.meme_paper import (
    _FINALIZATION_DELAY_MS, _MARKETS, _Market, _Trial, _load_trial, _spread_bps,
    read_meme_paper_report, refresh_meme_paper,
)
from bot.training_strategy import HOUR_MS


_START = 1_800_000_000_000


class MemePaperTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        storage = tempfile.TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.directory = Path(storage.name)
        self.trial = _Trial(
            _START - 1, _START, _START + 2 * HOUR_MS, Decimal(8), Decimal("40.44"), Decimal(10), 5,
            (_Market(_MARKETS[0], Decimal(2), Decimal(1)), _Market(_MARKETS[1], Decimal(27), Decimal(1))),
        )

    async def test_start_and_costs_are_frozen_after_five_pretrial_snapshots(self):
        rules = Mock(min_notional=Decimal(1))
        spreads = [23, 26, 1, 27, 2, 28, 3, 29, 4, 30]
        with (
            patch("bot.meme_paper.fetch_market_rules", AsyncMock(return_value=rules)),
            patch("bot.meme_paper._spread_bps", AsyncMock(side_effect=list(map(Decimal, spreads)))) as sample,
            patch("bot.meme_paper._SPREAD_SAMPLE_INTERVAL_SECONDS", 0),
            patch("bot.meme_paper._now_ms", return_value=_START - 1),
        ):
            frozen = await _load_trial(None, self.directory)
        self.assertEqual(sample.await_count, 10)
        self.assertEqual(frozen.start_ms, _START)
        self.assertEqual(tuple(market.spread_bps for market in frozen.markets), (Decimal(3), Decimal(28)))
        with patch("bot.meme_paper._spread_bps", side_effect=AssertionError("must stay frozen")):
            self.assertEqual(await _load_trial(None, self.directory), frozen)

    async def test_public_depth_parses_bids_and_asks_without_an_api_wrapper(self):
        def depth(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.params["symbol"], "PEPEUSDT")
            return httpx.Response(200, json={"bids": [["0.00000364", "100"]], "asks": [["0.00000365", "100"]]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(depth)) as client:
            result = await _spread_bps(client, "PEPE/USDT")
        self.assertEqual(result.quantize(Decimal("0.0001")), Decimal("27.4348"))

    async def test_waits_for_both_markets_and_keeps_one_hour_to_settle_last_signals(self):
        waiting = await refresh_meme_paper(None, self.directory, self.trial, None, now_ms=_START)
        self.assertEqual(waiting["status"], "waiting")
        self.assertIsNone(waiting["markets"][0]["horizons"][0]["median_net_usdt"])

        async def fail_pepe(_client, _directory, market, *_args):
            if market == "PEPE/USDT":
                raise HistoricalDataError("missing bar")
            return []

        with patch("bot.meme_paper._get_bars", side_effect=fail_pepe):
            with self.assertRaises(HistoricalDataError):
                await refresh_meme_paper(
                    None, self.directory, self.trial, waiting, now_ms=_START + HOUR_MS + _FINALIZATION_DELAY_MS,
                )
        self.assertEqual(read_meme_paper_report(self.directory)["observed_until_ms"], _START)

        with patch("bot.meme_paper._get_bars", AsyncMock(return_value=[])) as load:
            settling = await refresh_meme_paper(
                None, self.directory, self.trial, waiting, now_ms=self.trial.end_ms + _FINALIZATION_DELAY_MS,
            )
            final = await refresh_meme_paper(
                None, self.directory, self.trial, settling,
                now_ms=self.trial.final_coverage_ms + _FINALIZATION_DELAY_MS,
            )
        self.assertEqual(settling["status"], "settling")
        self.assertEqual(final["status"], "complete")
        self.assertEqual(final["observed_until_ms"], self.trial.end_ms + HOUR_MS)
        self.assertEqual(load.await_count, 4)
