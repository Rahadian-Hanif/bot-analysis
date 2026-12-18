"""Read fee-final, round-trip labels from the single-position spot ledger."""

import sqlite3
from contextlib import closing
from decimal import Decimal
from math import isfinite


def _index(cursor, tables, table, key):
    # Table and column names here are fixed by the ledger schema.
    if table not in tables:
        return {}
    return {r[key]: r for r in cursor.execute(f"SELECT * FROM {table}")}


def _amount(value):
    amount = Decimal(value)
    if not amount.is_finite() or not isfinite(float(amount)):
        raise ValueError("Invalid live amount")
    return amount


def _filled(row):
    if row["status"] == "pending":
        raise ValueError("Waiting for order reconciliation")
    qty = _amount(row["executed_qty"])
    if not qty and row["status"] in ("expired", "canceled", "rejected"):
        return False
    if (qty <= 0 or not row["filled_day"] or row["status"] not in ("filled", "expired", "canceled")
            or _amount(row["executed_quote"]) <= 0):
        raise ValueError("Incomplete live fill")
    return True


def _outcome(entry, sales, proof_ms, before_ms, deferred, confirmations, triggers, predictions):
    if not _filled(entry) or not sales:
        return None
    fee = deferred.get(entry["client_id"])
    if fee is not None and fee["active"] != 0:
        return None  # Finalization may rewrite every SELL in this position.
    signal = entry["signal_ms"]
    opened = entry["created_ms"]
    if not signal or not 0 < signal < opened:
        return None
    cost = _amount(entry["executed_quote"]) + _amount(entry["commission_quote"])
    if cost <= 0:
        return None
    total = Decimal(0)
    closed = None
    legacy = False
    last = None
    for sale in sales:
        if not _filled(sale):
            continue
        if (sale["market"], sale["kind"]) != (entry["market"], entry["kind"]):
            return None
        sent = max(sale["created_ms"], sale["submitted_ms"] or 0)
        confirmation = confirmations.get(sale["client_id"])
        closed = confirmation["confirmed_ms"] if confirmation else sent
        if not opened <= sent <= closed < before_ms:
            return None
        # Ledger realization already apportions lot cost and both commissions.
        # Unsold dust stays in multi_lots and is not counted as profit.
        total += _amount(sale["realized_usdt"])
        legacy = confirmation is None
        last = sale
    if last is None:
        return None

    # A legacy submission is not proof of settlement. Neither a late fee
    # correction nor close_dust has its own timestamp. A later BUY reservation
    # or a fresh flat equity mark bounds when those labels became available.
    available = closed
    if legacy or fee is not None or _amount(last["executed_qty"]) < _amount(last["quantity"]):
        if not proof_ms or not closed <= proof_ms < before_ms:
            return None
        available = proof_ms

    trigger = triggers.get(signal)
    forecast = predictions.get(signal)
    if forecast and not signal < forecast["observed_ms"] <= opened:
        forecast = None
    rate = float(100 * total / cost)
    if not isfinite(rate) or not isfinite(float(total)):
        return None
    return dict(market=entry["market"], signal_ms=signal, closed_ms=closed, available_ms=available,
                legacy_time=legacy, hold_minutes=(closed - opened) / 60_000,
                net_usdt=float(total), cost_usdt=float(cost), return_pct=rate,
                trigger=trigger["trigger"] if trigger else None,
                horizon_minutes=forecast["horizon_minutes"] if forecast else None,
                estimate_usdt=float(_amount(forecast["estimated_net_usdt"])) if forecast else None,
                wins=forecast["wins"] if forecast else None)


def settled(db: sqlite3.Connection, before_ms: int) -> list[dict]:
    """One sample per completed position strictly before the given time.

    Run on the caller's read snapshot. BUY reservations are sequence boundaries,
    even when an attempted BUY never filled. Only the ledger decides when a
    position has closed; a terminal SELL alone may still leave a tradable lot.
    """
    if type(before_ms) is not int or before_ms <= 0:
        return []
    with closing(db.cursor()) as cursor:
        cursor.row_factory = sqlite3.Row
        tables = {row[0] for row in cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"multi_orders", "multi_state"} <= tables:
            return []
        state = cursor.execute("SELECT market,marked_ms,equity FROM multi_state WHERE id=1").fetchone()
        if not state:
            return []
        indexes = (
            _index(cursor, tables, "multi_deferred", "client_id"),
            _index(cursor, tables, "multi_sell_confirmations", "client_id"),
            _index(cursor, tables, "multi_combined_entries", "signal_ms"),
            _index(cursor, tables, "multi_entry_predictions", "signal_ms"),
        )
        results = []
        entry = None
        sales = []

        def finish(proof_ms):
            if entry is None:
                return
            try:
                sample = _outcome(entry, sales, proof_ms, before_ms, *indexes)
            except (TypeError, ArithmeticError, ValueError):
                return  # Never train on a malformed or missing monetary value.
            if sample:
                results.append(sample)

        for order in cursor.execute("SELECT * FROM multi_orders ORDER BY rowid"):
            if order["side"] == "BUY":
                finish(order["created_ms"])
                entry, sales = order, []
            elif order["side"] == "SELL":
                sales.append(order)
        if state["market"] is None:
            finish(state["marked_ms"] if state["equity"] is not None else None)
        return sorted(results, key=lambda sample: sample["closed_ms"])
