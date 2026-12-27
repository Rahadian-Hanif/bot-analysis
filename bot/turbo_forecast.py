"""Point-in-time net returns for one-minute signals at the Turbo exit checks."""

from collections import defaultdict
from math import isfinite
from statistics import median

from .profit_model import MINUTE, WINDOW, bucket, estimate, fit


def annotate(model, rows, horizon):
    """Compute cell medians on the same non-overlapping, capped returns as fit()."""
    values = defaultdict(list)
    last = {}
    for signal, name, _, key, net, _, _ in rows:
        if (not key or not isfinite(net) or net < -8
                or signal - last.get(name, -WINDOW) < horizon * MINUTE):
            continue
        last[name] = signal
        values[key].append(min(.10, net / 8))
    for key, cell in model["cells"].items():
        if values[key]:
            cell["median"] = median(values[key])


def attach_exit_profile(db, model):
    """Rank using a 3m exit on losses, else 5m. Both labels must already exist.

    This fixed-checkpoint simulation cannot price an intrabar trail or live fills.
    The profile is used only to sort candidates. It cannot approve or veto an order.
    """
    cutoff = model["cutoff"]
    rows = db.execute("""SELECT a.signal,a.market,b.measured,a.cell,
                          (CASE WHEN a.net<=0 THEN a.net ELSE b.net END)/8.0
        FROM samples a JOIN samples b ON b.source='1m' AND b.signal=a.signal AND b.market=a.market
        WHERE a.source='3m' AND a.signal>=? AND b.measured<?
          AND a.kind=b.kind AND a.entry=b.entry AND a.cell=b.cell AND a.observed=b.observed
          AND a.state='measured' AND b.state='measured'
          AND a.observed BETWEEN a.signal+1 AND a.signal+60000
          AND a.due=a.observed+180000 AND b.due=b.observed+300000
          AND a.measured BETWEEN a.due AND a.due+30000
          AND b.measured BETWEEN b.due AND b.due+30000""", (cutoff-WINDOW, cutoff))
    profile = fit(rows, cutoff, 5)
    model["exit_training"] = profile["count"]
    for key, cell in model["cells"].items():
        result = estimate(profile, key)
        if result:
            cell["exit_net"] = result["net"]


def _forecast(model, signal, now, key):
    if not model or not now - 12 * MINUTE < model["cutoff"] <= signal:
        return None
    result = estimate(model, key)
    if not result:
        return None
    cell = model["cells"][key]
    valid = model["validated"] is True
    result.update(validated=valid, veto=valid and result["veto"], median=cell.get("median"))
    if "exit_net" in cell:
        result["exit_net"] = cell["exit_net"]
    return result


def score(frame, signal, now, change, volume, spread_bps):
    """Score only the currently closed minute, using no outcomes from that minute."""
    try:
        if (not frame or not 0 <= now - frame["observed"] <= 15_000
                or signal != now // MINUTE * MINUTE - 1):
            return None
        key = bucket(change, volume, spread_bps)
        models = frame["models"]
        short = _forecast(models.get("3m"), signal, now, key)
        long = _forecast(models.get("1m"), signal, now, key)
        return dict(m3=short, m5=long) if short or long else None
    except (KeyError, AttributeError, TypeError, ValueError, ArithmeticError):
        return None


def rank(mark):
    """Expected net per USDT, with the existing 5m model used during warmup."""
    short, long = mark.get("m3") or {}, mark.get("score") or {}
    value = short.get("exit_net") if long else None
    if value is None:
        value = long.get("net", short.get("net"))
    if type(value) not in (float, int) or not isfinite(value):
        return None
    return min(value, 0.) if short.get("veto") or long.get("veto") else value
