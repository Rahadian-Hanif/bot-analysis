import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

from bot.live_exchange import MarketSnapshot
from bot.live_journal import JournalFill
from bot.live_store import LiveOrder, LiveState, LiveStore, _with_fill
from bot.sell_timing import _Bid, _FILE, _initialize, _record, observe_once, read_sell_timing_report


def _fill(side: str, created: int, quantity: str, quote: str, base_fee: str, quote_fee: str) -> JournalFill:
    size = Decimal(quantity)
    order = LiveOrder(
        client_id=side, candle_close=created - 500, created_ms=created, side=side,
        price=Decimal(quote) / size, quantity=size, order_id=side, status="filled",
        executed_qty=size, executed_quote=Decimal(quote),
        commission_base=Decimal(base_fee), commission_quote=Decimal(quote_fee),
    )
    return JournalFill(order, filled_ms=created + 100)


def _bid(observed: int, price: str, *, depth: str = "0.001", max_size: str = "0.00019") -> _Bid:
    return _Bid(observed, Decimal(price), Decimal(depth), Decimal(max_size), Decimal("0.00001"),
                Decimal("0.00001"), Decimal(5))


class SellTimingAuditTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name)
        self.path = self.directory / _FILE
        _initialize(self.path, 50_000)
        start = LiveState(
            enabled=True, order_limit=Decimal(8), revision=1, enabled_since_ms=1,
            quantity=Decimal(0), entry_cost=Decimal(0), realized_pnl=Decimal(0),
            day=None, day_start_equity=None, daily_halted=False, activity_state="watching",
            activity_message="", heartbeat_ms=None,
        )
        self.buy = _fill("BUY", 60_000, "0.00020", "9.80", "0.000002", "0.01")
        self.sell = _fill("SELL", 120_000, "0.00018", "8.82", "0.000001", "0.03528")
        state = start
        for fill in (self.buy, self.sell):
            order = fill.order
            state = _with_fill(state, order.side, order.executed_qty, order.executed_quote,
                               order.commission_base, order.commission_quote)
            if fill is self.buy:
                self.open_state = state
        live = patch.object(LiveStore, "journal_snapshot", return_value=(
            state, [(fill.order, fill.reason, fill.filled_ms) for fill in (self.buy, self.sell)],
        ))
        live.start()
        self.addCleanup(live.stop)
        self.state = state

    def test_old_sale_shows_actual_realized_pnl_without_an_estimated_peak(self):
        report = read_sell_timing_report(self.directory, now_ms=140_000)
        row, = report["rows"]
        self.assertEqual(Decimal(row["actual_realized_usdt"]), self.state.realized_pnl)
        self.assertIsNone(row["best_net_usdt"])
        self.assertEqual(row["coverage"], "none")

    def test_peak_uses_only_pre_sell_bids_with_volume_for_the_same_executed_quantity(self):
        samples = (
            _bid(60_099, "60000"),  # One millisecond before the BUY filled.
            _bid(75_000, "53000", depth="0.00010"),
            _bid(85_000, "51000"),
            _bid(90_000, "55000", max_size="0.00017"),
            _bid(120_000, "60000"),  # Excluded at the SELL order timestamp.
        )
        for sample in samples:
            _record(self.path, sample.observed_ms, "sampling", self.buy.order.client_id, sample)
        report = read_sell_timing_report(self.directory, now_ms=140_000)
        row, = report["rows"]
        self.assertEqual(row["sample_count"], 3)
        self.assertEqual(row["executable_count"], 1)
        self.assertEqual(row["best_bid_usdt"], "51000")
        self.assertEqual(row["best_observed_ms"], 85_000)
        self.assertEqual(Decimal(row["delta_usdt"]), Decimal("0.35856"))
        self.assertEqual(report["summary"]["audited_sells"], 1)

    async def test_capture_skips_the_quote_when_inventory_changes_during_the_request(self):
        market = MarketSnapshot(
            bid=Decimal("50000"), ask=Decimal("50000.01"), free_base=Decimal(0), free_quote=Decimal(0),
            price_tick=Decimal("0.01"), quantity_min=Decimal("0.00001"), quantity_max=None,
            quantity_step=Decimal("0.00001"), min_notional=Decimal(5), max_notional=None,
            bid_quantity=Decimal(1), quote_expires_ms=100_000,
        )
        with (
            patch("bot.sell_timing._tracked_position", side_effect=[
                ("sampling", (self.buy, Decimal("0.000198"), Decimal("9.81"))), ("settling", None),
            ]),
            patch("bot.sell_timing.read_public_market", AsyncMock(return_value=market)),
            patch("bot.sell_timing._now_ms", return_value=95_000),
        ):
            await observe_once(None, LiveStore("unused"), self.path)
        report = read_sell_timing_report(self.directory, now_ms=100_000)
        self.assertEqual(report["status"], "settling")
        self.assertEqual(report["summary"]["capture_count"], 0)

    def test_open_position_uses_only_the_quantity_available_as_of_the_report(self):
        for sample in (_bid(75_000, "51000"), _bid(85_000, "54000", max_size="0.00015")):
            _record(self.path, sample.observed_ms, "sampling", self.buy.order.client_id, sample)
        with patch.object(LiveStore, "journal_snapshot", return_value=(
            self.open_state, [(self.buy.order, self.buy.reason, self.buy.filled_ms)],
        )):
            report = read_sell_timing_report(self.directory, now_ms=80_000)
        row, = report["rows"]
        self.assertEqual(row["status"], "open")
        self.assertEqual(row["quantity_btc"], "0.00019")
        self.assertEqual(row["best_bid_usdt"], "51000")
