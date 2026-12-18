"""Persist first-seen inputs and forward estimates only in the observer ledger."""

import json
import sqlite3
from contextlib import closing

from .buy_diagnostics import MINUTE, _encode
from .missed_features import candle_features
from .missed_model import features, forecast, report


def _snapshot(db):
    # Skip the history scan when no rejection or 15m outcome changed. The
    # tracker is append-only and pending outcomes can only settle once.
    db.row_factory = sqlite3.Row
    db.execute("BEGIN")
    state = db.execute("""
        SELECT m.period, COUNT(r.observation), COUNT(r.net),
               COUNT(CASE WHEN r.status='missing' THEN 1 END), p.revision
        FROM monitor m LEFT JOIN observations o ON o.period=m.period AND o.decision='rejected'
        LEFT JOIN outcomes r ON r.observation=o.id AND r.minutes=15
        LEFT JOIN missed_reports p ON p.period=m.period WHERE m.id=1 GROUP BY m.period
    """).fetchone()
    if not state or (revision := _encode(state[1:4])) == state[4]:
        return None
    # Carry only the published historical comparison across scanner periods.
    # No previous-period sample or forecast enters the new fit or evaluation.
    first = db.execute("SELECT payload FROM missed_reports ORDER BY period LIMIT 1").fetchone()
    cohort = json.loads(first[0]).get("cohort") if first else None
    rows = db.execute("""
        SELECT o.id,o.market,o.kind,o.signal,o.observed,r.status,r.observed AS checked,r.net,
               f.features,f.forecast,CASE WHEN f.observation IS NULL THEN o.candidate END AS candidate
        FROM observations o JOIN outcomes r ON r.observation=o.id AND r.minutes=15
        LEFT JOIN missed_samples f ON f.observation=o.id
        WHERE o.period=? AND o.decision='rejected' ORDER BY o.id
    """, (state[0],))
    return state[0], revision, cohort, [dict(row) for row in rows]


def refresh(store, directory, now):
    """One observer task. Release read locks before feature extraction and fitting."""
    with closing(store.connect()) as db:
        snapshot = _snapshot(db)
    if snapshot is None:
        return
    period, revision, cohort, rows = snapshot
    new = [r for r in rows if r["features"] is None]
    bars = candle_features(directory, new) if new else {}
    for r in rows:
        r["net"] = float(r["net"]) if r["status"] == "measured" else None
        r["forecast"] = json.loads(r["forecast"]) if r["forecast"] else None
        if r["features"] is not None:
            r["x"] = json.loads(r["features"])
        else:
            r["x"] = features(json.loads(r["candidate"]), bars.get(r["id"], {}))

    measured = [r for r in rows if r["status"] == "measured"]
    records = []
    for r in new:
        # Rejection is confirmed after 60s. Never generate retrospective
        # predictions for the seed sample, past outcomes or a long outage.
        if r["status"] == "pending" and r["observed"] <= now < r["observed"] + 2 * MINUTE:
            r["forecast"] = forecast(r, measured)
        records.append((r["id"], _encode(r["x"]), _encode(r["forecast"]) if r["forecast"] else None))

    payload = _encode(report(rows, now, cohort))
    with closing(store.connect()) as db, db:
        db.executemany("INSERT INTO missed_samples(observation,features,forecast) VALUES(?,?,?)", records)
        db.execute("""INSERT INTO missed_reports(period,revision,payload) VALUES(?,?,?)
                   ON CONFLICT(period) DO UPDATE SET revision=excluded.revision,payload=excluded.payload""",
                   (period, revision, payload))
