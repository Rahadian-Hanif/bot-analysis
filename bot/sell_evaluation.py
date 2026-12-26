"""Read-only comparison of entry-time SELL scores and later outcomes.

Fixed-time bids on rejected breakouts are a diagnostic proxy. Only settled
positions with an entry forecast can measure the actual live exit policy.
"""

import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from math import fsum, isfinite
from pathlib import Path
from threading import Lock

from .buy_diagnostics import MINUTE
from .combined_strategy import BREAKOUT
from .live_outcomes import settled


_HORIZONS = (15, 30, 60, 120)
_ERRORS = (OSError, sqlite3.Error, ValueError, ArithmeticError, TypeError, KeyError, IndexError)
_LOCK = Lock()
_CACHE = {}

# Read only the newest part of the indexed rejection history. Keep the
# original observation and its forecast together, never a current model fit.
_RECENT = """
    WITH recent AS (
        SELECT id FROM observations
        WHERE period=? AND decision='rejected' AND signal>=? AND signal<?
        ORDER BY signal DESC,id LIMIT 12000
    )
    SELECT a.id,a.signal,a.market,a.observed,a.candidate
    FROM recent r JOIN observations a ON a.id=r.id
    WHERE a.observed BETWEEN a.signal+1 AND a.signal+60000 AND a.observed<=?
      AND CASE WHEN json_valid(a.candidate) THEN json_extract(a.candidate,'$.trigger') END=?
    ORDER BY a.signal DESC,a.id LIMIT 2000
"""


def _open(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=.2)


def _number(value):
    if type(value) not in (int, float, str):
        return None
    try:
        number = float(value)
        return number if isfinite(number) else None
    except (ValueError, OverflowError):
        return None


def _scores(candidate):
    # live_estimate_usdt is the scanner's gate, not the parallel SELL model.
    scores = {}
    for f in candidate.get("horizons") or ():
        if not isinstance(f, dict) or f.get("minutes") not in _HORIZONS:
            continue
        minutes, wins = f["minutes"], f.get("wins")
        estimate = _number(f.get("estimated_net_usdt"))
        if (minutes in scores or type(wins) is not int or not 0 <= wins <= 25
                or estimate is None or _number(f.get("median_net_usdt")) is None
                or type(f.get("confident")) is not bool or f.get("score_reason")):
            scores[minutes] = None
        else:
            scores[minutes] = (estimate, wins, f["confident"])
    return scores


def _outcome(row, due, now):
    if row is None or row["due"] != due:
        return "missing", None
    if row["status"] == "pending" or due > now:
        return "pending", None
    stamp, net = row["observed"], _number(row["net"])
    if (row["status"] != "measured" or net is None or not (_number(row["bid"]) or 0) > 0
            or type(stamp) is not int or not due <= stamp <= min(due + MINUTE, now)):
        return "missing", None
    return "measured", net


def _totals(pairs):
    count = len(pairs)
    return dict(matched=count, wins=sum(net > 0 for _, net in pairs),
                estimated_usdt=fsum(x for x, _ in pairs) if count else None,
                net_usdt=fsum(y for _, y in pairs) if count else None,
                mae_usdt=fsum(abs(x - y) for x, y in pairs) / count if count else None)


def _window(db, period, now):
    stats = {m: dict(minutes=m, pending=0, missing=0, unscored=0, passed=0,
                     missed_wins=0, max_wins=None, pairs=[]) for m in _HORIZONS}
    total, since = 0, None
    for oid, signal, market, seen, raw in db.execute(_RECENT, (period, period, now, now, BREAKOUT)):
        candidate = json.loads(raw)
        if (candidate.get("signal") != "BUY" or candidate.get("admitted") is not False
                or candidate.get("signal_ms") != signal or candidate.get("observed_ms") != seen
                or candidate.get("market") != market or not market.endswith("/USDT")):
            continue
        total += 1
        since = signal + 1
        scores = _scores(candidate)
        outcomes = {row["minutes"]: row for row in db.execute("""
            SELECT minutes,status,due,observed,bid,net FROM outcomes
            WHERE observation=? AND minutes IN (15,30,60,120)""", (oid,))}
        for minutes, group in stats.items():
            state, net = _outcome(outcomes.get(minutes), seen + minutes * MINUTE, now)
            if state != "measured":
                group[state] += 1
            elif not scores.get(minutes):
                group["unscored"] += 1
            else:
                estimate, wins, passed = scores[minutes]
                group["pairs"].append((estimate, net))
                group["passed"] += int(passed)
                group["missed_wins"] += int(not passed and net > 0)
                group["max_wins"] = max(group["max_wins"] or 0, wins)
    for group in stats.values():
        pairs = group.pop("pairs")
        group.update(_totals(pairs))
        group["mean_estimated_usdt"] = group["estimated_usdt"] / len(pairs) if pairs else None
        group["mean_net_usdt"] = group["net_usdt"] / len(pairs) if pairs else None
    return dict(as_of_ms=now, signals=total, since_ms=since, horizons=list(stats.values()))


def _live(path, now):
    try:
        with closing(_open(path)) as db:
            db.execute("BEGIN")
            rows = [s for s in settled(db, now) if s["estimate_usdt"] is not None]
        latest = None
        if rows:
            latest = {k: rows[-1][k] for k in ("market", "closed_ms", "horizon_minutes", "hold_minutes",
                                               "estimate_usdt", "net_usdt", "legacy_time")}
        return dict(status="ok", latest=latest, **_totals([(s["estimate_usdt"], s["net_usdt"]) for s in rows]))
    except _ERRORS:
        return dict(status="unavailable", latest=None, **_totals([]))


def _diagnostics(path, now):
    empty = dict(as_of_ms=now, observed_ms=None, since_ms=None, signals=0, horizons=[])
    if not Path(path).is_file():
        return dict(empty, status="waiting")
    with _LOCK, closing(_open(path)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("BEGIN")
        monitor = db.execute("SELECT period,observed,ends FROM monitor WHERE id=1").fetchone()
        if not monitor:
            return dict(empty, status="waiting")
        period, seen, end = monitor
        status = "running" if 0 <= now - seen <= 45_000 else "stale"
        if now >= end:
            status = "finished"
        # Refresh liveness on every call even while totals are cached.
        key = (str(path), period)
        result = _CACHE.get(key)
        if not result or not 0 <= now - result["as_of_ms"] < MINUTE:
            result = _window(db, period, now)
            _CACHE.clear()
            _CACHE[key] = result
        return dict(deepcopy(result), status=status, observed_ms=seen)


def report(diagnostics_path, live_path, now):
    """Keep actual settled positions available if the observer is delayed, and vice versa."""
    try:
        result = _diagnostics(diagnostics_path, now)
    except _ERRORS:
        result = dict(status="unavailable", as_of_ms=now, observed_ms=None,
                      since_ms=None, signals=0, horizons=[])
    return dict(result, live=_live(live_path, now))
