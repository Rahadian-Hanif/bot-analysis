"""Network-isolated BTC pilot observer. Reads two ledgers, writes only its own research DB."""

import json
import logging
import os
import sqlite3
import time
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from . import shadow_risk, shadow_sell
from .forward_health import POLL_SECONDS
from .live_store import LiveStore, live_database_path
from .research import research_directory
from .scalping_ai import ScalpingShadow, read_scalping_ai_report


_FILE = "live-shadow.db"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS shadow_monitor (
    id INTEGER PRIMARY KEY CHECK(id=1),
    started_ms INTEGER NOT NULL,
    last_poll_ms INTEGER,
    target_usdt TEXT NOT NULL,
    fee_bps TEXT NOT NULL,
    slippage_bps TEXT NOT NULL,
    status TEXT NOT NULL,
    model TEXT
);
"""
logger = logging.getLogger(__name__)


def _bps(key: str, default: str) -> str:
    value = Decimal(os.getenv(key, default))
    if not value.is_finite() or not 0 <= value < 10000:
        raise ValueError("Invalid BTC shadow fee or slippage.")
    return str(value)


def initialize(directory: Path, live: LiveStore, now: int) -> None:
    path = directory / _FILE
    if path.resolve() in {live.path.resolve(), (directory / shadow_sell.AUDIT_FILE).resolve()}:
        raise ValueError("Live shadow needs its own database.")
    directory.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + shadow_risk.SCHEMA + shadow_sell.SCHEMA)
        # Freeze assumptions for this forward trial across restarts.
        db.execute(
            """INSERT OR IGNORE INTO shadow_monitor (id, started_ms, target_usdt, fee_bps, slippage_bps, status)
               VALUES (1, ?, ?, ?, ?, 'waiting')""",
            (now, str(shadow_sell.TARGET), _bps("LIVE_FEE_BPS", "40.44"), _bps("SLIPPAGE_BPS", "10")),
        )


def observe_once(directory: Path, live: LiveStore, shadow: ScalpingShadow, now: int) -> None:
    with closing(sqlite3.connect(directory / _FILE)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        settings = db.execute("SELECT * FROM shadow_monitor WHERE id=1").fetchone()
        if now <= (settings["last_poll_ms"] or settings["started_ms"] - 1):
            return
        shadow_risk.observe_risk(db, live, shadow, settings["started_ms"], now)
        model = read_scalping_ai_report(live, now_ms=now)
        summary = {k: model[k] for k in (
            "status", "cutoff_ms", "examples", "min_examples", "min_class_examples",
            "wins", "losses", "breakeven", "closed_positions",
        )}
        try:
            status = shadow_sell.observe_sell(db, live, directory, settings, now)
        except (OSError, sqlite3.Error, ValueError, ArithmeticError) as error:
            # An outage of the separate bid collector must not interrupt scoring.
            logger.warning("SELL comparison postponed (%s)", type(error).__name__)
            status = "unavailable"
        db.execute(
            "UPDATE shadow_monitor SET last_poll_ms=?, status=?, model=? WHERE id=1",
            (now, status, json.dumps(summary, allow_nan=False)),
        )


def read_shadow_report(directory: Path | None = None, *, now_ms: int | None = None) -> dict | None:
    path = (directory if directory is not None else research_directory()) / _FILE
    if not path.is_file():
        return None
    now = time.time_ns() // 1_000_000 if now_ms is None else now_ms
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        monitor = db.execute("SELECT * FROM shadow_monitor WHERE id=1").fetchone()
        if not monitor or not monitor["last_poll_ms"]:
            return None
        result = dict(monitor)
        result.pop("id")
        if now - monitor["last_poll_ms"] > 3 * POLL_SECONDS * 1000:
            result["status"] = "observer_stale"
        result.update(poll_seconds=POLL_SECONDS, model=json.loads(monitor["model"]),
                      risk=shadow_risk.risk_report(db), sell=shadow_sell.sell_report(db))
        return result


def run() -> None:
    live = LiveStore(live_database_path())
    directory = research_directory()
    initialize(directory, live, time.time_ns() // 1_000_000)
    shadow = ScalpingShadow(live)
    logger.info("BTC observer started, using the existing SELL audit and read-only pilot ledger")
    while True:
        start = time.monotonic()
        try:
            observe_once(directory, live, shadow, time.time_ns() // 1_000_000)
        except (sqlite3.Error, OSError, ValueError, ArithmeticError) as error:
            logger.warning("BTC observation postponed (%s)", type(error).__name__)
        time.sleep(max(1, POLL_SECONDS - (time.monotonic() - start)))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    run()
