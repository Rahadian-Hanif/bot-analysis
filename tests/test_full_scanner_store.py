import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from bot.adaptive_strategy import HOLD_MS
from bot.full_scanner_store import FullScannerStore
from bot.live_worker import FEE_RESERVE
from bot.scanner_feed import MARKETS
from bot.scanner_strategy import Portfolio
from tests.test_quote_paper import _START, _quote


_ALT = "ALT/USDT"
_NEXT = "NEXT/USDT"
_BTC = "BTC/USDT"
_BAR = 300_000
_NOW = _START + _BAR


def _row(market, now, buy):
    return dict(
        market=market, signal="BUY" if buy else "HOLD", signal_ms=now // _BAR * _BAR - 1,
        status="ready", trend_up=True, admitted=buy, probability=0.6, estimated_net_usdt=0.012,
        regime="bullish", momentum_bps=0.1, reason="Lolos." if buy else "Menunggu sinyal.",
    )


class FullScannerStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.store = FullScannerStore(self.path)
        self.assertIsNone(self.store.report(_START))
        self.assertFalse(self.store.path.exists())
        self.config = self.store.initialize(_START)

    def observe(self, now, *, names=(_ALT,), buys=(), benchmark=False, missing=(), overrides=None, reason=None):
        full = [_row(name, now, name in buys) for name in names]
        eight = [_row(name, now, benchmark and name == _BTC) for name in MARKETS]
        symbols = set(names).union(MARKETS, self.store.required())
        books = {name: _quote("109.99", "110", now) for name in symbols if name not in missing}
        books.update(overrides or {})
        self.store.observe(self.config, now, books, full, eight, {
            "total": 500, "shortlisted": len(names), "ready": len(names), "eight_ready": 8, "reason": reason,
        })
        return self.store.report(now)

    def test_new_period_persists_two_wallets_and_uses_equity_after_both_fees(self):
        self.assertEqual(self.store.report(_START)["status"], "scheduled")
        self.observe(_START, buys=(_ALT,), benchmark=True)
        self.assertEqual(self.store.report(self.config.started_ms)["status"], "waiting")
        report = self.observe(_NOW, buys=(_ALT,), benchmark=True)
        self.assertEqual(report["status"], "running")
        self.assertEqual(report["order_limit_usdt"], "8")
        self.assertEqual(report["max_daily_loss_usdt"], "1")
        self.assertEqual(self.store.required(), {_ALT, _BTC})
        self.assertEqual({e["arm"] for e in report["decisions"]}, {"full", "eight"})
        for fill in report["decisions"]:
            self.assertEqual(fill["action"], "BUY")
            self.assertLessEqual(Decimal(fill["price"]) * Decimal(fill["quantity"]), 8)
        self.assertLess(Decimal(report["arms"]["full"]["net_usdt"]), 0)
        self.assertEqual(Decimal(report["delta_net_usdt"]), 0)

        self.store = FullScannerStore(self.path)
        self.assertEqual(self.store.initialize(_NOW + 1), self.config)
        self.observe(_NOW, buys=(_ALT,), benchmark=True)
        repeated = self.observe(_NOW + 15_000, buys=(_ALT,), benchmark=True)
        self.assertEqual(repeated["paired_samples"], 2)
        self.assertEqual(len(repeated["decisions"]), 2)
        # ALT drops off the list. Its exit still uses the ALT bid, never another token's quote.
        end = _NOW + HOLD_MS
        result = self.observe(end, names=(_NEXT,), overrides={_ALT: _quote("112", "112.01", end)})
        self.assertEqual([r["market"] for r in result["markets"]], [_NEXT])
        full, eight = result["arms"]["full"], result["arms"]["eight"]
        self.assertEqual((full["sells"], eight["sells"]), (1, 1))
        self.assertGreater(Decimal(full["fees_usdt"]), 0)
        self.assertGreater(Decimal(full["net_usdt"]), 0)
        self.assertLess(Decimal(eight["net_usdt"]), 0)
        self.assertEqual(Decimal(result["delta_net_usdt"]), Decimal(full["net_usdt"]) - Decimal(eight["net_usdt"]))

    def test_daily_loss_halt_is_shared_across_all_tokens_only_within_one_wallet(self):
        self.observe(_NOW, buys=(_ALT,))
        stamp = _NOW + 15_000
        self.observe(stamp, overrides={_ALT: _quote("89", "89.01", stamp)})
        result = self.observe(_NOW + _BAR, names=(_NEXT,), buys=(_NEXT,), benchmark=True)
        full, eight = result["arms"]["full"], result["arms"]["eight"]
        self.assertEqual((full["buys"], full["sells"], full["daily_loss_halts"]), (1, 1, 1))
        self.assertEqual((eight["buys"], eight["daily_loss_halts"]), (1, 0))
        self.assertLess(Decimal(full["net_usdt"]), -1)
        next_day = self.observe(_NOW + 86_400_000, names=(_NEXT,), buys=(_NEXT,))
        self.assertEqual(next_day["arms"]["full"]["open_market"], _NEXT)

    def test_no_switch_when_unpriced_and_exit_can_proceed_without_other_books(self):
        self.observe(_NOW, buys=(_ALT,))
        end = _NOW + HOLD_MS
        partial = self.observe(end, names=(_NEXT,), buys=(_NEXT,), benchmark=True, missing=(_ALT,))
        self.assertEqual(partial["status"], "partial")
        self.assertEqual(partial["arms"]["full"]["open_market"], _ALT)
        self.assertEqual(partial["arms"]["eight"]["open_market"], _BTC)
        self.assertIsNone(partial["arms"]["full"]["net_usdt"])
        self.assertIsNone(partial["delta_net_usdt"])
        closed = self.observe(end + 15_000, names=(), missing=MARKETS, reason="Data tidak tersedia.")
        self.assertEqual(closed["arms"]["full"]["sells"], 1)
        self.assertIsNone(closed["delta_net_usdt"])
        # The unsellable residual still needs a mark before entering another asset.
        self.assertIn(_ALT, self.store.required())
        held = self.observe(end + _BAR, names=(_NEXT,), buys=(_NEXT,), missing=(_ALT,))
        self.assertEqual(held["arms"]["full"]["buys"], 1)

    def test_missing_dust_mark_defers_wib_reference_but_does_not_delay_an_open_exit(self):
        def wallet():
            with closing(self.store._connect(read_only=True)) as db:
                return Portfolio.decode(db.execute("SELECT full FROM progress").fetchone()[0])

        self.observe(_NOW, buys=(_ALT,))
        self.observe(_NOW + HOLD_MS)
        previous = wallet().arm.portfolio
        tomorrow = _NOW + 86_400_000
        for stamp in (tomorrow, tomorrow + 5_000):
            result = self.observe(stamp, names=(_NEXT,), buys=(_NEXT,), missing=(_ALT,))
            self.assertEqual(wallet().arm.portfolio, previous)
            self.assertIsNone(result["arms"]["full"]["net_usdt"])
            self.assertEqual(sum(e["action"] == "SKIP" for e in result["decisions"]), 1)
            self.assertEqual(result["decisions"][0]["reason"], "Menunggu harga sisa aset.")
        fresh = tomorrow + 15_000
        self.observe(fresh, names=(_NEXT,), buys=(_NEXT,), overrides={_ALT: _quote("150", "150.01", fresh)})
        marked = wallet()
        self.assertIsNone(marked.open_market)
        lot = marked.holdings[_ALT]
        self.assertNotEqual(marked.arm.portfolio.day, previous.day)
        self.assertEqual(marked.arm.portfolio.daily_reference,
                         previous.realized + (lot.quantity * Decimal(150) * (1 - FEE_RESERVE) - lot.cost))
        self.observe(tomorrow + _BAR, names=(_NEXT,), buys=(_NEXT,))
        self.assertEqual(wallet().open_market, _NEXT)
        self.observe(tomorrow + _BAR + HOLD_MS, names=(_NEXT,), missing=(_ALT,))
        self.assertIsNone(wallet().open_market)
        self.assertEqual(wallet().arm.portfolio.sells, 2)

    def test_global_failure_stale_quotes_and_obsolete_signals_cannot_trigger_orders(self):
        blocked = self.observe(_NOW, buys=(_ALT,), reason="Harga terlambat.")
        self.assertIsNone(blocked["delta_net_usdt"])
        self.assertEqual(blocked["arms"]["full"]["buys"], 0)
        old = _quote("109.99", "110", _NOW - 10_000)
        report = self.observe(_NOW + 1, buys=(_ALT,), overrides={_ALT: old})
        self.assertEqual(report["arms"]["full"]["buys"], 0)
        report = self.observe(_NOW + 61_000, buys=(_ALT,))
        self.assertEqual(report["arms"]["full"]["buys"], 0)
        mixed = self.observe(_NOW + _BAR, names=(_ALT, _NEXT), buys=(_ALT, _NEXT), missing=(_ALT,))
        self.assertEqual(mixed["status"], "partial")
        self.assertEqual(mixed["arms"]["full"]["open_market"], _NEXT)
        stale = self.store.report(_NOW + _BAR + 46_000)
        self.assertEqual(stale["status"], "stale")
        self.assertIsNone(stale["delta_net_usdt"])
        self.assertFalse(any(row["admitted"] for row in stale["markets"]))
        self.assertEqual(self.store.report(self.config.ends_ms)["status"], "finished")

    def test_guard_config_and_keep_tracking_only_and_baseline_assets_out_of_selection(self):
        with self.assertRaises(ValueError):
            self.store.observe(replace(self.config, order_limit=Decimal(15)), _NOW, {}, [], [], {})
        with self.assertRaises(ValueError):
            self.store.observe(self.config, _NOW, {}, [], [_row(_ALT, _NOW, True)], {})
        rows = [dict(_row(_ALT, _NOW, True), tracking_only=True)]
        self.store.observe(self.config, _NOW, {_ALT: _quote("109.99", "110", _NOW)}, rows, [], {})
        report = self.store.report(_NOW)
        self.assertEqual(report["markets"], [])
        self.assertEqual(report["arms"]["full"]["buys"], 0)
        self.assertIsNone(report["delta_net_usdt"])
