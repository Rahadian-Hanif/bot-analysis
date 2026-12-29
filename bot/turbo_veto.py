"""Read-only daily overlap of the paired and additional Turbo signals.

These are recorded forecasts, including checks that stopped before the second
gate. A model pass is not a BUY. The fixed 3/5-minute benchmark uses public
observations only and deliberately does not attempt to reproduce live fills.
"""

import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from decimal import Decimal
from math import isfinite

from .buy_diagnostics import _ro
from .profit_live import directory
from .profit_model import valid_entry


_GROUPS = ("paired", "additional", "both", "neither", "unknown")
_CACHE_MS = 10_000
_cache = None

# Use JSON types to distinguish explicit false from absent or malformed scores.
_CHECKS = """
SELECT signal, market, json_type(forecasts,'$.paired.passed'),
       json_type(forecasts,'$.m3.veto'), json_type(forecasts,'$.m5.veto')
FROM multi_buy_checks
WHERE signal BETWEEN ? AND ? AND observed BETWEEN signal+1 AND signal+60000
  AND observed<=? AND CASE WHEN json_valid(forecasts)
                           THEN json_type(forecasts,'$.paired')='object' END
"""

# Probe the samples primary key for this small batch instead of scanning the
# whole research database. The observer calls its 5-minute exit source '1m'.
_SAMPLES = """
SELECT s.signal,s.market,s.source,s.net,s.kind,s.observed,s.entry,s.cell,s.cost
FROM json_each(?) AS k CROSS JOIN samples AS s
WHERE s.source IN ('3m','1m') AND s.signal=json_extract(k.value,'$[0]')
  AND s.market=json_extract(k.value,'$[1]') AND s.state='measured'
  AND s.kind IN (1,3) AND s.observed BETWEEN s.signal+1 AND s.signal+60000
  AND s.due=s.observed+CASE s.source WHEN '3m' THEN 180000 ELSE 300000 END
  AND s.measured BETWEEN s.due AND s.due+30000 AND s.measured<=?
  AND s.cell IS NOT NULL AND s.cost IS NOT NULL
"""


def _group(passed, short, long):
    if passed not in ("true", "false"):
        return "unknown"
    if "true" in (short, long):
        return "additional" if passed == "true" else "both"
    if short == long == "false":
        return "neither" if passed == "true" else "paired"
    return "unknown"


def _record(group, outcomes):
    short, long = outcomes.get("3m"), outcomes.get("1m")
    if short and long and short[1:] != long[1:]:
        return  # Different venue, entry time, quote, feature cell or cost.
    for result, suffix in ((short, "3"), (long, "5")):
        if result:
            group["count" + suffix] += 1
            group["wins" + suffix] += int(result[0] > 0)
    if not short or not long:
        return
    net = short[0] if short[0] <= 0 else long[0]
    group["complete"] += 1
    group["wins" if net > 0 else "losses" if net < 0 else "flat"] += 1
    group["net"] = (group["net"] or 0.) + net


def _aggregate(prices, checks, groups, now):
    with closing(_ro(prices)) as db:
        settings = db.execute("SELECT fee,slip FROM run WHERE id=1").fetchone()
        if not settings:
            return
        fee, slip = map(Decimal, settings)
        for start in range(0, len(checks), 128):
            batch = checks[start:start+128]
            labels = {}
            keys = json.dumps([(t, m) for t, m, *_ in batch])
            for t, m, source, net, *identity in db.execute(_SAMPLES, (keys, now)).fetchall():
                if type(net) in (int, float) and isfinite(net) and net >= -8 and valid_entry(identity[2], fee, slip):
                    labels.setdefault((t, m), {})[source] = (net, *identity)
            for t, m, *flags in batch:
                _record(groups[_group(*flags)], labels.get((t, m), {}))


def _read(path, prices, day, now):
    start = (now + 25_200_000) // 86_400_000 * 86_400_000 - 25_200_000
    groups = {k: dict(id=k, count=0, complete=0, wins=0, losses=0, flat=0,
                      net=None, wins3=0, count3=0, wins5=0, count5=0) for k in _GROUPS}
    status = "waiting"
    try:
        with closing(_ro(path)) as db:
            # Candle close is 1 ms before the minute checked by the worker.
            checks = db.execute(_CHECKS, (start-1, now-1, now)).fetchall()
        if checks:
            for _, _, *flags in checks:
                groups[_group(*flags)]["count"] += 1
            measured = deepcopy(groups)
            _aggregate(prices, checks, measured, now)
            groups, status = measured, "running"
    except (sqlite3.Error, OSError, ValueError, ArithmeticError, TypeError):
        # Preserve live decision counts but never present partial batch totals.
        status = "unavailable"
    return dict(status=status, day=day, total=sum(g["count"] for g in groups.values()),
                unknown=groups["unknown"]["count"], blocked_after_pass=groups["additional"]["count"],
                groups=list(groups.values()))


def report(store, now):
    """Keep polling cheap. Never reuse a later snapshot for an earlier cutoff."""
    from .multi_ledger import _day
    global _cache
    prices = directory() / "performance.db"
    day = _day(now)
    key = (store.path, prices, day)
    previous = _cache
    if previous and previous[0] == key and 0 <= now - previous[1] < _CACHE_MS:
        return deepcopy(previous[2])
    result = _read(store.path, prices, day, now)
    _cache = (key, now, deepcopy(result))
    return result
