"""Read-only WIB dashboard for live HOME decisions and paired price simulations."""

import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from decimal import Decimal
from math import isfinite

from . import home_live, home_model, home_quotes, profit_live
from .buy_diagnostics import _ro
from .home_model import EVIDENCE_MAX_AGE_MS
from .profit_model import MINUTE, valid_entry


_cache = None
_CACHE_MS = 10_000
_CHECKS = """
SELECT signal,market,observed,CASE WHEN json_valid(forecasts) THEN json_extract(forecasts,'$.home') END
FROM multi_buy_checks WHERE signal BETWEEN ? AND ? AND status IN ('passed','rejected','blocked')
  AND trigger IN ('Turbo Momentum','Early Breakout','Re-entry')
"""

# Use the (source, signal, market) index. No scan of earlier evaluation periods.
_RESULTS = """
SELECT s.signal,s.market,s.source,s.kind,s.observed,s.net,s.entry
FROM json_each(?) AS k CROSS JOIN samples AS s
WHERE s.source IN ('decision3','decision5','3m','1m')
  AND s.signal=json_extract(k.value,'$[0]') AND s.market=json_extract(k.value,'$[1]')
  AND s.state='measured' AND s.observed BETWEEN s.signal+1 AND s.signal+60000
  AND s.due=s.observed+CASE WHEN s.source IN ('decision3','3m') THEN 180000 ELSE 300000 END
  AND s.measured BETWEEN s.due AND s.due+30000 AND s.measured<=?
"""


def _latest(q):
    f, p = q["features"], q["prediction"]
    return dict(market=q["market"], signal=q["signal"], observed_ms=q["observed_ms"],
                latency_ms=q["observed_ms"] - (q["signal"]+1), extra=q.get("extra", False),
                volume=f["volume"], change=f["change"], **p)


def _checks(db, result, start, now):
    checks = {}
    latest = None
    # Release each read lock before decoding at most one hour of checks.
    for lower in range(start-1, now, 60*MINUTE):
        rows = db.execute(_CHECKS, (lower, min(now, lower+60*MINUTE)-1)).fetchall()
        for signal, market, checked, raw in rows:
            if not raw:
                continue
            try:
                payload = json.loads(raw)
                q = home_quotes._quote(raw, signal, market, Decimal(payload["fee"]), Decimal(payload["slip"]))
            except (TypeError, KeyError, ValueError, ArithmeticError, RecursionError):
                continue
            if (not q or type(checked) is not int or not signal < checked <= q["observed_ms"]
                    or not start <= q["observed_ms"] <= now):
                continue
            result["phases"][q["features"]["phase"]] += 1
            result["extra"] += int(q.get("extra") is True)
            checks[signal, market] = (q["observed_ms"], q["kind"], q["ask"], q["ask_volume_usdt"],
                                      q["fee"], q["slip"], q["quantity"])
            if not latest or q["observed_ms"] > latest[0]["observed_ms"]:
                latest = q, payload.get("training")
    result["recorded"] = len(checks)
    if latest:
        quote, training = latest
        result["latest"] = _latest(quote)
        cutoff = training.get("cutoff", quote["signal"])
        for k in ("trained", "markets", "aligned"):
            if type(training[k]) is not int or training[k] < 0:
                raise ValueError("Invalid training snapshot")
            result[k] = training[k]
        if (result["aligned"] > result["trained"] or not cutoff <= quote["signal"]
                or now - cutoff > EVIDENCE_MAX_AGE_MS
                or result["aligned"] and now - training.get("latest", cutoff) > EVIDENCE_MAX_AGE_MS):
            result["status"] = "unavailable"
    return checks


def _valid(raw, source, key, observed, check):
    try:
        if source in ("3m", "1m"):
            return observed <= check[0] and valid_entry(raw, Decimal(check[4]), Decimal(check[5]))
        entry = json.loads(raw)
        if (Decimal(entry["order_limit_usdt"]) != 8
                or not all(Decimal(entry[k]).is_finite() and Decimal(entry[k]) > 0
                           for k in ("ask", "ask_volume_usdt"))):
            return False
        return (observed == check[0] == entry["observed_ms"] and (entry["signal"], entry["market"]) == key
                and entry["kind"] == check[1] and tuple(entry[k] for k in
                ("ask", "ask_volume_usdt", "fee", "slip", "quantity")) == check[2:])
    except (KeyError, TypeError, ArithmeticError, ValueError, RecursionError):
        return False


def _results(db, checks, now):
    groups = [dict(minutes=h, count=0, wins=0, net=None, pending=0, missing=0,
                   scanner_count=0, matched_net=None, scanner_net=None) for h in (3, 5)]
    keys = list(checks)
    for i in range(0, len(keys), 128):
        batch = keys[i:i+128]
        prices = {}
        rows = db.execute(_RESULTS, (json.dumps(batch), now)).fetchall()
        for signal, market, source, kind, observed, net, raw in rows:
            key = signal, market
            if (kind == checks[key][1] and type(net) in (int, float) and isfinite(net)
                    and net >= -8 and _valid(raw, source, key, observed, checks[key])):
                prices[key, source] = net
        for key in batch:
            for g, source, early in zip(groups, ("decision3", "decision5"), ("3m", "1m")):
                net = prices.get((key, source))
                if net is None:
                    due = checks[key][0] + g["minutes"] * MINUTE
                    g["pending" if now <= due + 30_000 else "missing"] += 1
                    continue
                g["count"] += 1
                g["wins"] += int(net > 0)
                g["net"] = (g["net"] or 0.) + net
                other = prices.get((key, early))
                if other is not None:
                    g["scanner_count"] += 1
                    g["matched_net"] = (g["matched_net"] or 0.) + net
                    g["scanner_net"] = (g["scanner_net"] or 0.) + other
    json.dumps(groups, allow_nan=False)
    return groups


def _read(path, prices, now, day, mode):
    start = (now + 25_200_000) // 86_400_000 * 86_400_000 - 25_200_000
    result = dict(enabled=True, mode="additional", exit_mode=mode, status="warming", day=day,
                  trained=0, aligned=0, markets=0, recorded=0, extra=0, filled=0, shortened=0,
                  phases=dict.fromkeys(home_quotes._PHASES, 0), latest=None, results=[])
    try:
        with closing(_ro(path)) as db:
            checks = _checks(db, result, start, now)
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='multi_home_entries'").fetchone():
                result["shortened"] = db.execute("""SELECT count(*) FROM multi_home_entries
                    WHERE signal_ms>=? AND shortened_ms BETWEEN ? AND ?""", (start-12*MINUTE, start, now)).fetchone()[0]
                result["filled"] = db.execute("""SELECT count(*) FROM multi_orders o
                    JOIN multi_home_entries h USING(signal_ms) WHERE h.extra=1 AND o.side='BUY'
                    AND o.filled_day=? AND o.created_ms<=? AND CAST(o.executed_qty AS REAL)>0""",
                    (day, now)).fetchone()[0]
        with closing(_ro(prices)) as db:
            result["results"] = _results(db, checks, now)
    except (sqlite3.Error, OSError, ValueError, ArithmeticError, KeyError, AttributeError, TypeError):
        result["status"] = "unavailable"
    return result


def report(store, now):
    """Bound dashboard polling. Do not reuse a later snapshot or a previous WIB day."""
    if not home_live.enabled():
        return None
    from .multi_ledger import _day
    global _cache
    prices = profit_live.directory() / "performance.db"
    mode = "tighten" if home_live.tighten() else "observe"
    day = _day(now)
    key = store.path, prices, day, mode
    previous = _cache
    if previous and previous[0] == key and 0 <= now - previous[1] < _CACHE_MS:
        result = deepcopy(previous[2])
    else:
        result = _read(store.path, prices, now, day, mode)
        _cache = key, now, deepcopy(result)
    last = result["latest"]
    if last:
        last["fresh"] = home_model.fresh(last.get("latest"), last["signal"], now)
        last["ready"] = (last.get("ready") is True and last["fresh"] and home_model.diverse(last)
                         and last["aligned"] == last.get("n") and last["aligned"] <= result["aligned"]
                         and result["status"] != "unavailable")
        last["adverse"] = (last["ready"] and last.get("adverse") is True
                           and home_model.fresh(last.get("recovery_latest"), last["signal"], now))
        if last["ready"]:
            result["status"] = "running"
    return result
