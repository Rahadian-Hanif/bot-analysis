"""Private paired-paper ledger. Neither the scanner nor the live worker reads this file."""

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from .forward_paper import _json, _read_configuration


def path():
    return Path(os.getenv("ADAPTIVE_PAPER_DIR", "data/adaptive-paper")) / "comparison.db"


_SCHEMA = """
CREATE TABLE IF NOT EXISTS trial(
    id INTEGER PRIMARY KEY CHECK(id=1), config TEXT NOT NULL,
    observed INTEGER NOT NULL, state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS signals(
    signal INTEGER NOT NULL, market TEXT NOT NULL, observed INTEGER NOT NULL,
    verdict TEXT NOT NULL, PRIMARY KEY(signal,market)
);
CREATE TABLE IF NOT EXISTS fills(
    arm TEXT NOT NULL, side TEXT NOT NULL, observed INTEGER NOT NULL,
    payload TEXT NOT NULL, PRIMARY KEY(arm,side,observed)
);
"""
ARMS = ("baseline", "aggressive")


def _encode(value):
    return json.dumps(value, allow_nan=False, separators=(",", ":"), ensure_ascii=False)


def initialize(now):
    from .adaptive_aggressive_portfolio import portfolio
    from .adaptive_paper import trial_config

    file = path()
    file.parent.mkdir(exist_ok=True, parents=True)
    with closing(sqlite3.connect(file)) as db, db:
        db.executescript(_SCHEMA)
        first = dict(baseline=portfolio(), aggressive=portfolio(), observed_ms=0, ready=0, total=0,
                     trained=0, patterns=0, qualified=0, latest=None, history={arm: [] for arm in ARMS},
                     seen={}, signal_ms=0, paired=0, paired_ms=None, note=None)
        db.execute("INSERT OR IGNORE INTO trial VALUES(1,?,0,?)", (_json(trial_config(now)), _encode(first)))
        cfg, state = db.execute("SELECT config,state FROM trial WHERE id=1").fetchone()
    return _read_configuration(cfg), json.loads(state)


def save(previous, state, decisions):
    """Commit both arms, first price decisions and fills in one transaction."""
    now = state["observed_ms"]
    if now <= previous["observed_ms"]:
        raise ValueError("Repeated or backwards paper clock")
    with closing(sqlite3.connect(path())) as db, db:
        changed = db.execute("UPDATE trial SET observed=?, state=? WHERE id=1 AND observed=?",
                             (now, _encode(state), previous["observed_ms"]))
        if changed.rowcount != 1:
            raise RuntimeError("Concurrent paper observer")
        for row in decisions:
            db.execute("INSERT INTO signals VALUES(?,?,?,?)",
                       (row["signal_ms"], row["market"], now, _encode(row)))
        for arm in ARMS:
            for key, side, field in (("buys", "BUY", "position"), ("sells", "SELL", "last")):
                if state[arm][key] > previous[arm][key]:
                    db.execute("INSERT INTO fills VALUES(?,?,?,?)",
                               (arm, side, now, _encode(state[arm][field])))


def read_report(now):
    """The web service only has a read-only mount and never creates a trial."""
    try:
        with closing(sqlite3.connect(path().resolve().as_uri() + "?mode=ro", uri=True, timeout=.4)) as db:
            row = db.execute("SELECT config,observed,state FROM trial WHERE id=1").fetchone()
        if not row or not row[1]:
            return dict(status="waiting")
        config, stamp, state = _read_configuration(row[0]), row[1], json.loads(row[2])
        for key in ("seen", "history"):
            state.pop(key, None)
        status = "running"
        if stamp >= config.ends_ms and all(not state[arm]["position"] for arm in ARMS):
            status = "finished"
        elif not 0 <= now - stamp <= 45_000:
            status = "stale"
        elif now < config.started_ms:
            status = "waiting"
        return dict(state, status=status, started_ms=config.started_ms, ends_ms=config.ends_ms)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, ArithmeticError):
        return dict(status="waiting")
