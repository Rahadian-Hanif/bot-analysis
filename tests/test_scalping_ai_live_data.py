import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from bot.live_exchange import MarketSnapshot
from bot.live_store import LiveStore
from bot.scalping_ai_live_data import (
    SCALPING_ORDER_SCHEMA, ScalpingFeatures, latest_scalping_entry,
    read_scalping_outcomes, record_scalping_order, record_scalping_settlement, scalping_features,
)


_BUY_SIGNAL = 1_800_000_000_000 - 1
_VALUES = (3.5, 7.1, 0.25, 0.1, 5.0)


class ScalpingLiveDataTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = LiveStore(Path(tmp.name) / "live.db")
        self.store.initialize()
        with self.store._write() as conn:
            conn.execute(SCALPING_ORDER_SCHEMA)

    def add_fill(
        self, client_id, side, signal_ms, qty, quote, base_fee, quote_fee, *, owner=None,
        tagged=True, settled_delay=100, verified=True,
    ):
        created = signal_ms + 1
        with self.store._write() as conn:
            conn.execute(
                """
                INSERT INTO live_orders (client_id,candle_close,created_ms,side,price,quantity,
                    order_id,status,executed_qty,executed_quote,commission_base,commission_quote)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (client_id, signal_ms, created, side, "47000", qty, str(signal_ms), "filled", qty, quote, base_fee, quote_fee),
            )
            if tagged:
                record_scalping_order(
                    conn, client_id=client_id, buy_client_id=owner,
                    features=ScalpingFeatures(signal_ms, created, _VALUES) if side == "BUY" else None,
                )
            conn.execute(
                "INSERT INTO live_order_execution (client_id,sent_ms,signal_ms) VALUES (?,?,?)",
                (client_id, created + 10, signal_ms),
            )
            record_scalping_settlement(conn, client_id, created + settled_delay,
                                       last_fill_ms=created + 50 if verified else None)

    def test_only_settled_matched_live_sell_gives_actual_net_after_both_fees(self):
        self.add_fill("b1", "BUY", _BUY_SIGNAL, "0.000170", "7.990", "0.000001", "0.010")
        self.add_fill("s1", "SELL", _BUY_SIGNAL + 300_000, "0.00005", "2.355", "0", "0.015", owner="b1")
        self.assertEqual(read_scalping_outcomes(self.store, cutoff_ms=_BUY_SIGNAL + 600_000), ())

        second_sell = _BUY_SIGNAL + 600_000
        self.add_fill("s2", "SELL", second_sell, "0.00011", "5.155", "0", "0.045", owner="b1", settled_delay=300)
        known = second_sell + 301
        self.assertEqual(read_scalping_outcomes(self.store, cutoff_ms=known), ())
        lesson, = read_scalping_outcomes(self.store, cutoff_ms=known + 1)
        basis = Decimal(8) * (Decimal("0.00016") / Decimal("0.000169"))
        net = Decimal("2.355") + Decimal("5.155") - Decimal("0.015") - Decimal("0.045") - basis
        self.assertEqual((lesson.signal_ms, lesson.closed_ms, lesson.net_usdt, lesson.features),
                         (_BUY_SIGNAL, known, net, _VALUES))
        self.assertEqual(lesson.net_return_bps, net * 10_000 / basis)

    def test_unknown_fill_time_never_creates_a_label(self):
        self.add_fill("b1", "BUY", _BUY_SIGNAL, "0.000170", "7.990", "0", "0.010")
        self.add_fill("s1", "SELL", _BUY_SIGNAL + 300_000, "0.00016", "7.560", "0", "0.030",
                      owner="b1", verified=False)
        self.assertEqual(read_scalping_outcomes(self.store, cutoff_ms=_BUY_SIGNAL + 600_000), ())

    def test_fill_timestamp_ahead_of_worker_clock_is_resolved_before_training(self):
        self.add_fill("b1", "BUY", _BUY_SIGNAL, "0.000170", "7.99", "0", "0.010")
        sell_signal = _BUY_SIGNAL + 300_000
        self.add_fill("s1", "SELL", sell_signal, "0.00016", "7.60", "0", "0.030", owner="b1", settled_delay=40)
        self.assertEqual(read_scalping_outcomes(self.store, cutoff_ms=sell_signal + 51), ())
        lesson, = read_scalping_outcomes(self.store, cutoff_ms=sell_signal + 52)
        self.assertEqual(lesson.closed_ms, sell_signal + 51)

    def test_sma_buy_replaces_scalping_owner_and_never_becomes_a_scalp_label(self):
        self.add_fill("b1", "BUY", _BUY_SIGNAL, "0.000170", "7.990", "0.000001", "0.010")
        self.add_fill("s1", "SELL", _BUY_SIGNAL + 300_000, "0.00016", "7.560", "0.000001", "0.030", owner="b1")
        with self.store._write() as conn:
            owner = latest_scalping_entry(conn)
            self.assertEqual((owner.client_id, owner.executed_qty, owner.remaining_qty, owner.has_sell),
                             ("b1", Decimal("0.000170"), Decimal("0.000008"), True))
        self.add_fill("b2", "BUY", _BUY_SIGNAL + 600_000, "0.000170", "7.990", "0.000001", "0.010", tagged=False)
        self.add_fill("s2", "SELL", _BUY_SIGNAL + 900_000, "0.00016", "7.550", "0", "0.030", tagged=False)
        with self.store._write() as conn:
            self.assertIsNone(latest_scalping_entry(conn))
        self.assertEqual(len(read_scalping_outcomes(self.store, cutoff_ms=_BUY_SIGNAL + 1_200_000)), 1)

    def test_features_require_a_fresh_quote_before_order(self):
        market = MarketSnapshot(
            bid=Decimal("47000"), ask=Decimal("47001"), free_base=Decimal(0), free_quote=Decimal(8),
            price_tick=Decimal("0.01"), quantity_min=Decimal("0.00001"), quantity_max=None,
            quantity_step=Decimal("0.00001"), min_notional=Decimal(5), max_notional=None,
            quote_expires_ms=_BUY_SIGNAL + 1_000, bid_quantity=Decimal("0.002"), ask_quantity=Decimal("0.003"),
        )
        snapshot = scalping_features(_BUY_SIGNAL, _BUY_SIGNAL + 7, market, Decimal(5), Decimal(9))
        self.assertEqual(snapshot.values[:2], (5.0, 9.0))
        self.assertLess(snapshot.values[3], 0)
        with self.assertRaises(ValueError):
            scalping_features(_BUY_SIGNAL, _BUY_SIGNAL + 1_000, market, Decimal(5), Decimal(9))
