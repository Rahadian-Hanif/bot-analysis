"""Isolated scanner receipts and quotes only. No trading database or network."""

import hashlib
import json
import os
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi import Response

from bot.api import app, live_buy_diagnostics, require_login
from bot.buy_diagnostics import HORIZONS, MINUTE, Observations, _outcome, read_report
from bot.combined_scan import publish
from bot.diagnostic_monitor import _ingest, _quotes
from bot.forward_paper import _json
from tests.test_horizon_model import _CONFIG, _START, _BOOK
from bot.training_strategy import BAR_MS


_OPEN = _START + BAR_MS + 10_000
_CLOSE = _START + BAR_MS - 1
_NAME = "DEMO/USDT"
_BUY = dict(market=_NAME, status="ready", signal="BUY", trigger="SMA 5/13", kind=1, reason="Tren",
            observed_ms=_OPEN, signal_ms=_CLOSE, admitted=False, order_limit_usdt="8",
            bid="99.99", ask="100", quantity=".079", ask_volume_usdt=200, bid_volume_usdt=200, horizons=[])
_DUE = _OPEN + 15 * MINUTE


def _bid(stamp, price=103, depth=5):
    book = replace(_BOOK, bid=D(price), ask=D(price)+1, bid_quantity=D(depth), ask_quantity=D(5),
                   quote_expires_ms=stamp + 10_000)
    return {(_NAME, 1): (stamp, book, "stream")}


class DiagnosticTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "isolated" / "observations.db"
        self.store = Observations(self.path)
        self.source = Path(tmp.name) / "source"
        self.source.mkdir()

    def report(self, now=_DUE):
        return read_report(self.path, now)

    def observe(self, stamp, rows):
        publish(self.source, _CONFIG, stamp, rows, dict(cutoff_ms=_START))
        self.store.record(_CONFIG, stamp, rows, self.source)

    def reject(self):
        self.observe(_OPEN, [_BUY])
        self.observe(_OPEN+MINUTE, [])

    def test_first_quote_is_frozen_after_window_restart_and_no_replay(self):
        self.observe(_OPEN, [_BUY])
        self.assertEqual(self.report()["rejected_count"], 0)
        self.observe(_OPEN+9000, [dict(_BUY, observed_ms=_OPEN+9000, ask="1")])
        self.store = Observations(self.path)
        self.observe(_OPEN+MINUTE, [])
        self.observe(_OPEN, [_BUY])
        self.assertEqual(self.store.previous(), _OPEN+MINUTE)
        report = self.report()
        self.assertEqual((report["rejected_count"], report["pending_count"]), (1, 1))
        self.assertEqual(report["rejected"][0]["ask"], "100")
        self.assertEqual(self.store.watching(_DUE - MINUTE), {(_NAME, 1)})
        self.assertEqual([h["minutes"] for h in report["summary"]], list(HORIZONS))
        self.assertEqual([h["due_ms"] for h in report["rejected"][0]["results"]],
                         [_OPEN + m * MINUTE for m in HORIZONS])

    def test_busy_commit_keeps_first_bid_and_allows_another_reader(self):
        self.reject()
        with closing(self.store.connect()) as reader, ThreadPoolExecutor(1) as pool:
            reader.execute("BEGIN")
            reader.execute("SELECT * FROM monitor").fetchone()
            pending = pool.submit(self.store.mark, _DUE, _bid(_DUE))
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=.05)) as peer:
                time.sleep(.15)
                self.assertEqual(peer.execute("SELECT count(*) FROM observations").fetchone()[0], 1)
                time.sleep(.6)
            reader.rollback()
            pending.result(timeout=3)
        self.store.mark(_DUE + 1000, _bid(_DUE + 1000, price=999))
        result = self.report()["rejected"][0]["results"][0]
        self.assertEqual((result["status"], result["observed_ms"], result["bid"]), ("measured", _DUE, "103"))

    def test_busy_record_commits_one_receipt_and_one_set_of_horizons(self):
        self.observe(_OPEN, [_BUY])
        with closing(self.store.connect()) as reader, ThreadPoolExecutor(1) as pool:
            reader.execute("BEGIN")
            reader.execute("SELECT * FROM observations").fetchone()
            pending = pool.submit(self.observe, _OPEN + MINUTE, [])
            time.sleep(.75)
            reader.rollback()
            pending.result(timeout=3)
        self.observe(_OPEN + MINUTE + 1, [])
        report = self.report()
        self.assertEqual(report["rejected_count"], 1)
        self.assertEqual([r["minutes"] for r in report["rejected"][0]["results"]], list(HORIZONS))

    def test_scanner_read_across_two_poll_cycles_preserves_the_original_quote(self):
        self.reject()
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as scanner:
            with ThreadPoolExecutor(1) as pool:
                scanner.execute("BEGIN")
                scanner.execute("SELECT * FROM monitor").fetchone()
                pending = pool.submit(self.store.mark, _DUE, _bid(_DUE))
                time.sleep(4)
                scanner.rollback()
                pending.result(timeout=4)
        result = self.report()["rejected"][0]["results"][0]
        self.assertEqual((result["observed_ms"], result["bid"]), (_DUE, "103"))

    def test_permanent_sql_error_is_not_retried_or_partially_committed(self):
        self.reject()
        calls = []

        def invalid(db):
            calls.append(1)
            db.execute("UPDATE outcomes SET status='missing'")
            db.execute("SELECT * FROM absent_table")

        with self.assertRaises(sqlite3.OperationalError) as err:
            self.store.write(invalid)
        self.assertEqual(err.exception.sqlite_errorname, "SQLITE_ERROR")
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.report()["summary"][0]["pending"], 1)

    def test_admitted_later_is_excluded_even_if_monitor_missed_that_tick(self):
        self.observe(_OPEN, [_BUY])
        publish(self.source, _CONFIG, _OPEN+1000, [dict(_BUY, admitted=True)], dict(cutoff_ms=_START))
        self.observe(_OPEN+MINUTE, [])
        self.assertEqual(self.report()["rejected_count"], 0)

    def test_stale_quotes_or_gaps_are_never_valued_as_zero_or_backfilled(self):
        self.reject()
        self.store.mark(_DUE, _bid(_DUE-1))
        self.store.mark(_DUE+10000, _bid(_DUE))
        self.store.mark(_DUE+15000, _bid(_DUE+15001))
        self.assertEqual(self.report()["summary"][0]["pending"], 1)
        self.store.mark(_DUE+MINUTE+1, _bid(_DUE+MINUTE+1))
        self.store.mark(_DUE+1, _bid(_DUE+1))
        stats = self.report()["summary"][0]
        self.assertEqual((stats["missing"], stats["measured"], stats["median_net_usdt"]), (1, 0, None))

    def test_depth_and_lot_failures_are_not_reported_as_trades(self):
        self.reject()
        self.store.mark(_DUE, _bid(_DUE, depth=0))
        self.store.mark(_DUE+5000, _bid(_DUE+5000))
        first = self.report()["rejected"][0]["results"][0]
        self.assertEqual((first["net_usdt"], first["status"]), (None, "missing"))
        self.assertIn("volume", first["reason"].lower())
        for bad in (dict(ask_volume_usdt=1), dict(order_limit_usdt="0"), dict(ask="NaN")):
            self.assertIsNone(_outcome(dict(_BUY, **bad), _BOOK, _CONFIG.fee_rate, _CONFIG.slippage)[0])

    def test_exit_lot_change_and_legacy_quantity(self):
        book = replace(_BOOK, bid=D("103"), bid_quantity=D(2), quantity_step=D(".01"))
        expected = D(".071") * (D(103)*D(".999")*D(".995956") - D("100.1")/D(".995956"))
        self.assertEqual(_outcome(_BUY, book, _CONFIG.fee_rate, _CONFIG.slippage)[0], expected)
        for value in (None, ".08", "NaN", 1):
            invalid = dict(_BUY, quantity=value)
            self.assertIsNone(_outcome(invalid, book, _CONFIG.fee_rate, _CONFIG.slippage)[0])

    def test_after_fees_both_sides_and_first_valid_bid_not_best_future_price(self):
        self.reject()
        self.store.mark(_DUE, _bid(_DUE))
        self.store.mark(_DUE+1000, _bid(_DUE+1000, price=999))
        stats = self.report()["summary"][0]
        # 0.079 gross -> 0.0786805 after commission -> sell 0.077 after reserve & step.
        expected = D(".077") * (D(103)*D(".999")*D(".995956") - D("100.1")/D(".995956"))
        self.assertAlmostEqual(stats["median_net_usdt"], float(expected))
        self.assertEqual((stats["measured"], stats["profitable"], stats["breakeven"]), (1, 1, 1))
        self.store.mark(_DUE+15*MINUTE, _bid(_DUE+15*MINUTE, price=100))
        self.assertLess(self.report()["summary"][1]["median_net_usdt"], 0)
        self.store.mark(_OPEN+242*MINUTE, {})
        self.assertEqual(self.report()["pending_count"], 0)
        self.assertEqual(self.report()["summary"][-1]["missing"], 1)

    def test_read_only_source_snapshot_and_authenticated_report(self):
        with closing(sqlite3.connect(self.source / "full-scanner.db")) as db, db:
            db.execute("CREATE TABLE trial(id INTEGER PRIMARY KEY,config TEXT)")
            db.execute("INSERT INTO trial VALUES(1,?)", (_json(_CONFIG),))
        publish(self.source, _CONFIG, _OPEN, [_BUY], dict(cutoff_ms=_START))
        def files():
            return {p.name:hashlib.sha256(p.read_bytes()).digest() for p in self.source.iterdir()}
        before = files()
        self.assertIsNone(_ingest(self.store, self.source, 0, _OPEN + 25_001))
        stamp, rows = _ingest(self.store, self.source, 0, _OPEN+1)
        self.assertEqual(stamp, _OPEN)
        self.assertEqual(len(rows[0]["horizons"]), 6)
        self.assertEqual(files(), before)
        self.assertEqual(self.report(_OPEN)["status"], "running")
        self.assertEqual(self.report(_OPEN+36_000)["status"], "stale")
        self.assertEqual(self.report(_CONFIG.ends_ms)["status"], "finished")
        route = next(r for r in app.routes if r.path == "/api/trading/live/diagnostics")
        self.assertIn(require_login, [dep.call for dep in route.dependant.dependencies])
        with patch.dict(os.environ, DIAGNOSTICS_DIR=str(self.path.parent)):
            response = Response()
            self.assertEqual(live_buy_diagnostics(response)["candidates"], rows)
            self.assertIn("no-store", response.headers["Cache-Control"])

    def test_type3_scanner_book_never_replaces_stream_or_uses_expired_snapshot(self):
        feed = Mock()
        feed.books.return_value = _bid(_DUE)
        feed.rules.return_value = _BOOK
        quotes = _quotes(feed, _DUE, [dict(_BUY, kind=3)], _DUE)
        self.assertEqual(quotes[_NAME, 1][2], "stream")
        self.assertEqual(quotes[_NAME, 3][2], "scanner")
        self.assertNotIn((_NAME, 3), _quotes(feed, _DUE, [dict(_BUY, kind=3)], _DUE+10000))
