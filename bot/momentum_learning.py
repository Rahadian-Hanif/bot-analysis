"""Append-only inputs and paired 15m evaluation in the diagnostics service."""

import json
import sqlite3
from contextlib import closing
from statistics import fmean

from .buy_diagnostics import MINUTE, _encode
from .diagnostic_history import history, pending_15m
from .missed_features import candle_features
from .momentum_model import fit, training_bank


def _snapshot(db, now):
    # The original learner publishes its revision together with the saved
    # first-quote forecasts. Only advance the challenger after that commit.
    db.row_factory = sqlite3.Row
    db.execute("BEGIN")
    state = db.execute("""
        SELECT m.period,b.revision,p.revision AS done,p.started
        FROM monitor m JOIN missed_reports b ON b.period=m.period
        LEFT JOIN momentum_reports p ON p.period=m.period WHERE m.id=1
    """).fetchone()
    if not state or state["revision"] == state["done"]:
        return None
    period = state["period"]
    rows = history(db, period, pending_15m(db, period), """
        SELECT o.id,o.signal,o.observed,o.market,o.kind,r.status,r.net,r.observed AS checked,
               s.forecast AS original,c.features,c.forecast,c.replay,
               CASE WHEN c.observation IS NULL THEN s.features END AS initial
        FROM json_each(?) k CROSS JOIN observations o ON o.id=k.value
        CROSS JOIN outcomes r ON r.observation=o.id AND r.minutes=15
        CROSS JOIN missed_samples s ON s.observation=o.id LEFT JOIN momentum_cases c ON c.observation=o.id
        ORDER BY k.key
    """)
    return period, state["revision"], state["started"] or now, rows


def _stats(cases):
    measured = [r for r in cases if r["status"] == "measured"]
    stats = dict(count=len(measured), actual_positive=sum(r["net_usdt"] > 0 for r in measured),
                 pending=sum(r["status"] == "pending" for r in cases),
                 missing=sum(r["status"] == "missing" for r in cases))
    for key, prefix in (("estimate_usdt", ""), ("old_usdt", "old_")):
        positives = [r for r in measured if r[key] > 0]
        stats[prefix + "positive"] = len(positives)
        stats[prefix + "hits"] = sum(r["net_usdt"] > 0 for r in positives)
        stats[prefix + "mae_usdt"] = fmean(abs(r[key] - r["net_usdt"]) for r in measured) if measured else None
    return stats


def _report(rows, model, reference, started, now):
    cases = [dict(market=r["market"], observed_ms=r["observed"], status=r["status"],
                  net_usdt=r["net"], old_usdt=r["old"], replay=bool(r["replay"]), **r["prediction"])
             for r in rows if r["prediction"] and r["old"] is not None]
    forward = [r for r in cases if not r["replay"]]
    replay = [r for r in cases if r["replay"]]
    example = None
    if reference:
        example = dict(market=reference["market"], observed_ms=reference["observed"], net_usdt=reference["net"],
                       **reference["x"])
    # Keep at least one completed comparison visible during a burst of new signals.
    latest = list(reversed(cases))[:6]
    if latest and not any(r["status"] == "measured" for r in latest):
        last = next((r for r in reversed(cases) if r["status"] == "measured"), None)
        if last:
            latest[-1] = last
    return dict(updated_ms=now, started_ms=started, trained=model.trained, profitable=model.profitable,
                reference=example, forward=_stats(forward), replay=_stats(replay), recent=latest)


def _inputs(initial, window):
    # Only data available to both the scanner and the historical observer.
    # Candle features end at the signal, quotes and trigger are frozen at first sight.
    if "volume_accel" not in window or "spread_pct" not in initial:
        return {}
    return dict(window, trigger=initial.get("trigger"), spread_pct=initial["spread_pct"])


def refresh_momentum(store, directory, now):
    with closing(store.connect()) as db:
        snapshot = _snapshot(db, now)
    if not snapshot:
        return
    period, revision, started, rows = snapshot
    new = [r for r in rows if r["features"] is None]
    windows = candle_features(directory, new, with_dynamics=True) if new else {}
    for r in rows:
        r["net"] = float(r["net"]) if r["status"] == "measured" else None
        r["old"] = json.loads(r["original"])["estimate_usdt"] if r["original"] else None
        r["prediction"] = json.loads(r["forecast"]) if r["forecast"] else None
        if r["features"] is None:
            r["x"] = _inputs(json.loads(r["initial"]), windows.get(r["id"], {}))
            r["replay"] = r["observed"] < started
        else:
            r["x"] = json.loads(r["features"])

    labeled = [r for r in rows if r["x"] and r["net"] is not None and r["checked"] <= now]
    reference = next((r for r in labeled if r["market"] == "FLOKI/USDT" and r["net"] > 0), None)
    training = [dict(id=r["id"], checked=r["checked"], net=r["net"], x=r["x"], reference=r is reference)
                for r in labeled]
    records = []
    last_signal = model = None
    for r in new:
        # Historical replay may use old labels only as of the signal, and is
        # never mixed with forecasts made ahead of the observed outcome.
        timely = r["status"] == "pending" and r["observed"] <= now < r["observed"] + 2 * MINUTE
        if r["old"] is not None and r["x"] and (r["replay"] or timely):
            if last_signal != r["signal"]:
                last_signal = r["signal"]
                model = fit(training, last_signal)
            r["prediction"] = model.predict(r["x"])
        records.append((r["id"], _encode(r["x"]), _encode(r["prediction"]) if r["prediction"] else None,
                        int(r["replay"]), now))

    # Keep a bounded, immutable-on-read training set for the scanner. Its fit
    # also enforces the earlier candle cutoff even if a bid just arrived.
    bank = training_bank(training, now)
    payload = _encode(_report(rows, fit(bank, now + 1), reference, started, now))
    encoded = _encode(bank)

    def save(db):
        db.executemany("""INSERT INTO momentum_cases(observation,features,forecast,replay,created)
                         VALUES(?,?,?,?,?)""", records)
        db.execute("""INSERT INTO momentum_reports(period,revision,started,payload,training)
                   VALUES(?,?,?,?,?) ON CONFLICT(period) DO UPDATE SET
                   revision=excluded.revision,payload=excluded.payload,training=excluded.training""",
                   (period, revision, started, payload, encoded))

    store.write(save)
