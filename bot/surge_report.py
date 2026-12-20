"""Private, read-only dashboard. Separate the historical example from forward detections."""

import json
from contextlib import closing
from statistics import median

from .combined_scan import read_report
from .surge_priority import _FIELDS, _FILE, _read

# Closed 5m candle preceding 18:40 WIB, 20 December 2026. Display only.
_ZIL_SIGNAL = 1797766799999


def _reference(db):
    row = db.execute("""
        SELECT a.observed,m.features,o.net,json_extract(a.candidate,'$.reason')
        FROM observations a JOIN momentum_cases m ON m.observation=a.id
        JOIN outcomes o ON o.observation=a.id AND o.minutes=15
        WHERE a.signal=? AND a.market='ZIL/USDT' AND a.decision='rejected'
          AND o.status='measured' ORDER BY a.id LIMIT 1
    """, (_ZIL_SIGNAL,)).fetchone()
    if not row:
        return None
    features = json.loads(row[1])
    return dict(market="ZIL/USDT", observed_ms=row[0], net_usdt=float(row[2]), reason=row[3],
                **{k: features.get(k) for k in _FIELDS})


def _history(directory, period, now):
    if not (directory / _FILE).is_file():
        return None, []
    with closing(_read(directory / _FILE)) as db:
        db.execute("BEGIN")
        run = db.execute("SELECT started FROM runs WHERE period=?", (period,)).fetchone()
        if not run:
            return None, []
        rows = db.execute("""SELECT payload,promoted FROM events WHERE period=? AND signal<?
                             ORDER BY signal DESC,market""", (period, now))
        cases = [dict(json.loads(raw), promoted=bool(raised)) for raw, raised in rows]
    # An earlier rejection can turn into an admission in the same 60s window.
    if cases:
        with closing(_read(directory / "combined-signals.db")) as db:
            passed = {(s, m): json.loads(data) for s, m, data in db.execute("""
                SELECT signal_ms,market,payload FROM signals WHERE signal_ms>=?
                  AND json_extract(payload,'$.admitted')=1
            """, (cases[-1]["signal_ms"],))}
        for case in cases:
            match = passed.get((case["signal_ms"], case["market"]))
            if match:
                case.update(admitted=True, reason=match.get("reason"))
    return run[0], cases


def report(directory, diagnostics, now):
    snapshot = read_report(directory, now)
    if not snapshot:
        return dict(status="waiting")
    state = snapshot["coverage"].get("surge") or {}
    if state.get("mode") != "priority":
        return dict(status="off", mode="off")
    stamp, period = snapshot["last_observed_ms"], snapshot["started_ms"]
    current = (snapshot["status"] in ("running", "partial") and state.get("state") == "ready"
               and not snapshot["coverage"].get("reason"))
    started, cases = _history(directory, period, now)
    with closing(_read(diagnostics)) as db:
        db.execute("BEGIN")
        example = _reference(db)
        rows = db.execute("""
            SELECT a.signal,a.market,a.observed,a.decision,o.status,o.net
            FROM observations a LEFT JOIN outcomes o ON o.observation=a.id AND o.minutes=15
            WHERE a.period=? AND a.signal>=?
        """, (period, cases[-1]["signal_ms"] if cases else now))
        outcomes = {(s, m): (obs, decision, status, net) for s, m, obs, decision, status, net in rows}

    values = []
    for case in cases:
        if case["admitted"]:
            case["status"] = "admitted"
            continue
        key = case["signal_ms"], case["market"]
        obs, decision, status, net = outcomes.get(key, (None, None, None, None))
        # Only the same first quote can be paired with the forecast made at detection.
        if decision == "rejected" and obs == case["observed_ms"] and status == "measured" and net is not None:
            case.update(status="measured", net_usdt=float(net))
            values.append(float(net))
        elif status == "missing" or now > case["observed_ms"] + 17 * 60_000:
            case["status"] = "missing"
        else:
            case["status"] = "pending"

    summary = dict(detected=len(cases), admitted=sum(c["admitted"] for c in cases),
                   promoted=sum(c["promoted"] for c in cases), measured=len(values),
                   wins=sum(n > 0 for n in values), median_net_usdt=median(values) if values else None,
                   pending=sum(c["status"] == "pending" for c in cases),
                   missing=sum(c["status"] == "missing" for c in cases))
    active = [c for c in state.get("active", []) if 0 < now - c["signal_ms"] <= 60_000] if current else []
    return dict(status="running" if current else "stale", observed_ms=stamp, started_ms=started,
                mode="priority", trained=state.get("trained", 0), reference=example, summary=summary,
                recent=cases[:8], active=active)
