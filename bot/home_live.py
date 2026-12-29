"""Turbo continuation evidence. A scanner quote alone can never open a position."""

import logging
import os
import sqlite3
from collections import Counter
from contextlib import closing
from decimal import Decimal
from math import isfinite

from . import home_model, home_quotes, profit_live
from .buy_diagnostics import _ro
from .full_universe import eligible
from .horizon_rules import safe_size
from .profit_model import MINUTE, WINDOW, entry_cost

SCHEMA = """CREATE TABLE IF NOT EXISTS multi_home_entries(
    signal_ms INTEGER PRIMARY KEY REFERENCES multi_entry_predictions(signal_ms),
    extra INTEGER NOT NULL, adverse INTEGER NOT NULL, recovery_n INTEGER NOT NULL,
    recovery REAL, shortened_ms INTEGER
)"""
EVIDENCE_SCHEMA = """CREATE TABLE IF NOT EXISTS multi_turbo_evidence(
    signal_ms INTEGER PRIMARY KEY REFERENCES multi_entry_predictions(signal_ms),
    latest_ms INTEGER NOT NULL, recovery_latest_ms INTEGER
)"""
SHORT = "Adaptive Exit Turbo · peluang pulih rendah berdasarkan hasil setelah biaya."
ERRORS = (sqlite3.Error, OSError, KeyError, TypeError, ValueError, ArithmeticError, AttributeError)


def enabled():
    return os.getenv("LIVE_HOME_CONTINUATION") == "additional"


def tighten():
    return enabled() and os.getenv("LIVE_HOME_EXIT") == "tighten"


def fit(paired, settings):
    """Use older benchmarks only before the first decision quote for this deployment."""
    cutoff = paired.cutoff
    try:
        with closing(_ro(profit_live.directory() / "performance.db")) as db:
            cfg = db.execute("SELECT fee,slip FROM run WHERE id=1").fetchone()
            if not cfg or tuple(map(Decimal, cfg)) != (settings.live_fee_rate, settings.slippage):
                return None
            start = db.execute("SELECT min(signal) FROM samples WHERE source='decision3'").fetchone()[0]
            rows = home_quotes.measured(db, cutoff - WINDOW, cutoff)
        for s in paired.samples:
            if not s.features or (start is not None and s.signal >= start):
                continue
            x = home_model.legacy(s.features)
            if x:
                rows.append(dict(market=s.market, signal=s.signal, observed=s.observed,
                                 measured=s.measured, net3=s.net3, net5=s.net5,
                                 features=x, cost_bps=s.cost, aligned=False))
        return home_model.fit(rows, cutoff)
    except ERRORS as error:
        logging.getLogger(__name__).warning("HOME training unavailable: %s", type(error).__name__)
        return None


def capture(model, pair, book, history, minute, check, settings, now):
    """Rebuilt from the worker's executable quote on each verification, including after review."""
    if not enabled() or model is None or model.cutoff != check.signal:
        return
    try:
        if (not 0 < now - check.signal <= MINUTE or not 0 < book.quote_expires_ms - now <= 10_000
                or not book.account_can_trade or not 0 < book.bid <= book.ask
                or not book.ask_quantity or book.ask_quantity <= 0 or pair.market != check.market):
            return
        budget = Decimal(8)
        if not eligible(pair, budget):
            return
        quantity = safe_size(book, budget, settings.stop_loss)
        if not quantity:
            return
        x = home_model.features(history, *minute)
        if not x:
            return
        quote = entry_cost(book, settings.live_fee_rate, settings.slippage)
        cost = quote["cost"]
        if not isfinite(cost) or cost <= 0:
            return
        prediction = model.predict(pair.market, x, cost, now=now)
        check.forecasts["home"] = dict(
            signal=check.signal, market=pair.market, observed_ms=now, kind=pair.kind,
            ask=str(book.ask), bid=str(book.bid), ask_volume_usdt=str(book.ask_quantity * book.ask),
            quantity=str(quantity), expires_ms=book.quote_expires_ms, order_limit_usdt=str(budget),
            fee=str(settings.live_fee_rate), slip=str(settings.slippage), cost_bps=cost,
            features=x, prediction=prediction, extra=False,
            training=dict(cutoff=model.cutoff, trained=model.trained, aligned=model.aligned,
                          latest=model.latest, markets=model.markets))
    except ERRORS as error:
        logging.getLogger(__name__).warning("HOME decision unavailable: %s", type(error).__name__)


def _independent(scores):
    return all(isinstance(s, dict) and s.get("veto") is False and s.get("validated") is True
               for s in (scores.get("m3"), scores.get("m5")))


def _strong(p):
    return (p.get("phase") == "continuation" and p.get("ready") is True and p.get("adverse") is False
            and type(p.get("aligned")) is int and p["aligned"] >= 30 and p["aligned"] == p.get("n")
            and all(type(p.get(k)) in (int, float) and isfinite(p[k]) and p[k] > 0
                    for k in ("net3", "net5", "probability")) and p["probability"] <= 1)


def configured():
    from . import dahono, native_stops, settled_risk, turbo_exit, turbo_pair
    return (enabled() and turbo_pair.enabled() and turbo_exit.enabled() and dahono.enabled()
            and native_stops.enabled() and profit_live.enabled() and settled_risk.mode() == "tiered")


def alternate(fitted, check, old, cell, cap):
    """Only replace the paired veto. All preconditions and downstream checks remain mandatory."""
    from . import turbo_pair

    try:
        scores = check.forecasts
        record = scores.get("home")
        if (not record or not fitted.home or not fitted.samples or old.get("passed") is not False
                or old.get("downside", 0) > .03 or not _independent(scores)
                or not configured() or not _strong(record["prediction"])):
            return None
        x, cost = record["features"], record["cost_bps"]
        if not (x["volume"] >= 3 and x["acceleration"] > 0 and 0 < cost <= 120):
            return None
        rows = fitted.home.evidence(check.market, x, cost)
        stats = home_model.coverage(rows)
        if (not home_model.diverse(stats) or any(record["prediction"].get(k) != v for k, v in stats.items())
                or any(r["aligned"] is not True or r["features"]["phase"] != "continuation"
                       or not r["signal"] < r["observed"] < r["measured"] < check.signal for r in rows)):
            return None
        # Use the original paired profitability, downside and sizing tests on the nearest 15
        # decision-time analogues, with at most three observations per market.
        selected, counts = [], Counter()
        for r in rows:
            name = r["market"]
            if counts[name] >= 3:
                continue
            counts[name] += 1
            selected.append(turbo_pair.Sample(name, r["signal"], check.trigger, cell, r["cost_bps"],
                                              r["net3"], r["net5"], False,
                                              observed=r["observed"], measured=r["measured"]))
            if len(selected) == 15:
                break
        candidate = fitted.assess(check.market, cell, cost, cap, selected, now=record["observed_ms"])
        if not candidate["passed"]:
            return None
        candidate.update(route="home", aligned=len(rows), markets=stats["markets"], hours=stats["hours"],
                         rich=len(selected), phase=x["phase"], volume=x["volume"], cost_bps=cost,
                         independent=True)
        record["extra"] = True
        return candidate
    except ERRORS as error:
        logging.getLogger(__name__).warning("HOME route rejected: %s", type(error).__name__)
        return None


def validate(pair, prediction, signal, market, now):
    """Bind the latest measured outcome to the selected 15 before reservation."""
    ids, latest = pair.get("neighbor_ids"), pair.get("latest")
    if (not home_model.fresh(latest, pair["cutoff"], now)
            or not isinstance(ids, list) or len(ids) != 15
            or any(not isinstance(row, (tuple, list)) or len(row) != 2
                   or not isinstance(row[0], str) or not row[0].endswith("/USDT")
                   or type(row[1]) is not int or not signal-WINDOW <= row[1] < signal-5*MINUTE for row in ids)
            or len(set(map(tuple, ids))) != 15 or max(Counter(name for name, _ in ids).values()) > 3
            or not 5*MINUTE < latest - max(t for _, t in ids) <= 6*MINUTE + 30_000):
        raise ValueError("Pembanding Turbo tidak valid atau kedaluwarsa.")
    if "route" not in pair:
        return
    evidence = prediction.get("home")
    if (pair["route"] != "home" or not configured() or pair.get("cutoff") != signal
            or pair.get("market") != market
            or pair.get("independent") is not True or not isinstance(evidence, dict)
            or not _strong(evidence) or pair.get("phase") != "continuation"
            or not home_model.fresh(evidence.get("latest"), signal, now) or latest > evidence["latest"]
            or any(pair.get(k) != evidence.get(k) for k in ("markets", "hours"))
            or pair.get("aligned") != evidence["aligned"] or pair.get("rich") != 15
            or not all(type(pair.get(k)) is int and pair[k] >= v for k, v in (("markets", 8), ("hours", 6)))
            or not 0 < pair.get("cost_bps", 0) <= 120 or not pair.get("volume", 0) >= 3):
        raise ValueError("Bukti kelanjutan belum cukup untuk BUY tambahan.")


def register(db, signal, prediction, now):
    p = prediction.get("home")
    recovery_latest = p.get("recovery_latest") if p else None
    if not home_model.fresh(recovery_latest, signal, now):
        recovery_latest = None
    db.execute("INSERT INTO multi_turbo_evidence(signal_ms,latest_ms,recovery_latest_ms) VALUES(?,?,?)",
               (signal, prediction["paired"]["latest"], recovery_latest))
    if not enabled() or not p:
        return
    n, prob = p.get("recovery_n", 0), p.get("recovery")
    adverse = (tighten() and recovery_latest is not None
               and p.get("adverse") is True and p.get("ready") is True and n >= 30
               and prob is not None and 0 <= prob < .20)
    db.execute("""INSERT INTO multi_home_entries(signal_ms,extra,adverse,recovery_n,recovery)
                  VALUES(?,?,?,?,?)""", (signal, prediction["paired"].get("route") == "home", adverse, n, prob))


def avoid_wait(db, signal, now):
    if not tighten():
        return False
    evidence = db.execute("""SELECT recovery_latest_ms FROM multi_home_entries JOIN multi_turbo_evidence USING(signal_ms)
            WHERE signal_ms=? AND adverse=1 AND recovery_n>=30 AND recovery>=0 AND recovery<0.20""",
                          (signal,)).fetchone()
    return evidence is not None and home_model.fresh(evidence[0], signal, now)
