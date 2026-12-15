"""Paired paper wallets for the original and activity-aware eight-market scanners."""

import json
import sqlite3
from dataclasses import replace
from decimal import Decimal

from .adaptive_strategy import HOLD_MS
from .forward_paper import ForwardConfig, _json
from .live_exchange import MarketSnapshot
from .scalping_store import QUOTE_INTERVAL_SECONDS
from .scanner_activity import THRESHOLDS
from .scanner_exits import SCHEMA as EXIT_SCHEMA, exit_report, observe_exits
from .scanner_strategy import Portfolio


SCHEMA = """
CREATE TABLE IF NOT EXISTS surge_progress (
    id INTEGER PRIMARY KEY CHECK(id=1),
    started_ms INTEGER NOT NULL,
    observed_ms INTEGER NOT NULL,
    samples INTEGER NOT NULL,
    complete_samples INTEGER NOT NULL,
    baseline TEXT NOT NULL,
    surge TEXT NOT NULL,
    markets TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS surge_decisions (id INTEGER PRIMARY KEY, event TEXT NOT NULL);
""" + EXIT_SCHEMA
_INTERVAL = QUOTE_INTERVAL_SECONDS * 1000


def trial_status(
    now: int, start: int, end: int, observed: int | None, complete: int, partial: bool, occupied: bool,
) -> tuple[str, bool]:
    stale = not observed or min(now, end) - observed > 3 * _INTERVAL
    if now >= end:
        gaps = complete * _INTERVAL < (end - start) * 0.9
        return ("incomplete" if stale or partial or gaps or occupied else "complete"), stale
    if not observed and now < start + 3 * _INTERVAL:
        return "waiting", True
    if stale:
        return "stale", True
    return ("partial" if partial else "running"), False


def _complete(row: dict) -> bool:
    return row["status"] == "ready" and row["volume_ratio"] is not None and row["volatility_ratio"] is not None


def observe_pair(
    db: sqlite3.Connection, config: ForwardConfig, now: int, books: dict[str, MarketSnapshot],
    rows: list[dict], enhanced: list[dict],
) -> int | None:
    """Persist both fresh wallets in the same transaction as the historical scanner."""
    previous = db.execute("SELECT * FROM surge_progress").fetchone()
    start = previous["started_ms"] if previous else now
    config = replace(config, started_ms=start)
    past = {r["market"]: r for r in json.loads(previous["markets"])} if previous else {}
    # Portfolio.step annotates duplicate decisions. Never share mutable rows with the original trial.
    baseline_rows = [r.copy() for r in rows]
    for row in baseline_rows + enhanced:
        if row.get("signal_ms") is not None and row["signal_ms"] < start:
            row.update(signal="HOLD", admitted=False, early=False, reason="Candle ditutup sebelum awal uji.")
    for row in enhanced:
        old = past.get(row["market"], {})
        stamp = row.get("signal_ms")
        last = old.get("last_spike_ms", 0)
        counted = bool(row["spike"] and stamp is not None and stamp >= start and stamp > last)
        row.update(
            spike_count=old.get("spike_count", 0) + counted,
            last_spike_ms=stamp if counted else last,
            extra_signals=old.get("extra_signals", 0) + (counted and row["early"]),
        )
    wallets = {}
    deadlines = []
    for name, candidates in (("baseline", baseline_rows), ("surge", enhanced)):
        wallet = Portfolio.decode(previous[name]) if previous else Portfolio()
        previous_signals = wallet.arm.buy_signals
        events = wallet.step(config, books, candidates, now)
        if name == "surge":
            observe_exits(db, config, now, books, wallet, previous_signals, events)
        for event in events:
            event["arm"] = name
            db.execute("INSERT INTO surge_decisions(event) VALUES(?)", (json.dumps(event, allow_nan=False),))
        wallets[name] = _json(wallet)
        if wallet.arm.opened_ms:
            deadlines.append(wallet.arm.opened_ms + HOLD_MS)
    db.execute(
        """
        INSERT INTO surge_progress VALUES (1,?,?,1,?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET observed_ms=excluded.observed_ms, samples=samples+1,
            complete_samples=complete_samples+excluded.complete_samples,
            baseline=excluded.baseline, surge=excluded.surge, markets=excluded.markets
        """,
        (start, now, int(all(map(_complete, enhanced))), wallets["baseline"], wallets["surge"],
         json.dumps(enhanced, allow_nan=False)),
    )
    return min(deadlines, default=None)


def pair_report(db: sqlite3.Connection, config: ForwardConfig, now: int) -> dict | None:
    # Old paper databases are still readable before the upgraded scanner starts.
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='surge_progress'").fetchone():
        return None
    state = db.execute("SELECT * FROM surge_progress").fetchone()
    if not state:
        return None
    rows = json.loads(state["markets"])
    wallets = {name: Portfolio.decode(state[name]) for name in ("baseline", "surge")}
    arms = {name: wallet.report() for name, wallet in wallets.items()}
    status, stale = trial_status(
        now, state["started_ms"], config.ends_ms, state["observed_ms"], state["complete_samples"],
        not all(map(_complete, rows)), any(w.open_market for w in wallets.values()),
    )
    missing = {row["market"] for row in rows if row["status"] == "no_quote"}
    outdated = stale or any(missing.intersection(w.holdings) for w in wallets.values())
    if stale or now >= config.ends_ms:
        for row in rows:
            row.update(admitted=False, signal=None, reason="Periode selesai." if now >= config.ends_ms else "Kutipan terlambat.")
    delta = Decimal(arms["surge"]["net_usdt"]) - Decimal(arms["baseline"]["net_usdt"])
    return {
        "status": status, "started_ms": state["started_ms"], "ends_ms": config.ends_ms,
        "last_observed_ms": state["observed_ms"], "quote_samples": state["samples"],
        "complete_samples": state["complete_samples"], "thresholds": THRESHOLDS,
        "arms": arms, "markets": rows, "delta_net_usdt": None if outdated else str(delta),
        "exits": exit_report(db, config, state["observed_ms"], status, arms["surge"]["buy_signals"]),
        "decisions": [json.loads(r[0]) for r in db.execute("SELECT event FROM surge_decisions ORDER BY id DESC LIMIT 48")],
    }
