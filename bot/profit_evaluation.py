"""Forward-only USDT evaluation, on a dedicated volume without trading credentials."""

import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from decimal import Decimal
from math import isfinite
from pathlib import Path
from statistics import fmean

from . import turbo_forecast
from .buy_diagnostics import _outcome, _ro, database
from .live_store import live_database_path
from .live_worker import FEE_RESERVE, _size
from .multi_signals import pick
from .profit_live import directory, priority, ranked, ranking
from .profit_model import MINUTE, WINDOW, Example, bucket, buy_terms, fit, non_overlapping, valid_entry, validate


SCHEMA = """
CREATE TABLE IF NOT EXISTS run(id INTEGER PRIMARY KEY, started INTEGER, fee TEXT, slip TEXT);
CREATE TABLE IF NOT EXISTS samples(
 source TEXT, signal INTEGER, market TEXT, kind INTEGER, observed INTEGER, due INTEGER,
 entry TEXT, cell TEXT, cost REAL, tick REAL, p REAL, prior REAL, expected REAL,
 original INTEGER, chosen INTEGER, measured INTEGER, net REAL, state TEXT DEFAULT 'pending',
 PRIMARY KEY(source,signal,market));
CREATE INDEX IF NOT EXISTS due_idx ON samples(due) WHERE state='pending';
CREATE INDEX IF NOT EXISTS recent_idx ON samples(observed);
"""


def connect():
    db = sqlite3.connect(directory() / "performance.db", timeout=1)
    db.row_factory = sqlite3.Row
    return db


def initialize(now, settings):
    directory().mkdir(parents=True, exist_ok=True)
    with closing(connect()) as db, db:
        db.executescript(SCHEMA)
        db.execute("INSERT OR IGNORE INTO run VALUES(1,?,?,?)", (now, str(settings.live_fee_rate), str(settings.slippage)))
        start, fee, slip = db.execute("SELECT started,fee,slip FROM run WHERE id=1").fetchone()
        if (Decimal(fee), Decimal(slip)) != (settings.live_fee_rate, settings.slippage):
            raise ValueError("Cost settings changed. A separate evaluation period is required.")
        return start


def history(cutoff, settings):
    """Bound I/O and release the diagnostics read lock between small batches."""
    with closing(_ro(database())) as db:
        period, fee, slip = db.execute("SELECT period,fee,slip FROM monitor WHERE id=1").fetchone()
        if (Decimal(fee), Decimal(slip)) != (settings.live_fee_rate, settings.slippage):
            return
        ids = [r[0] for r in db.execute("""SELECT id FROM observations WHERE period=?
            AND decision='rejected' AND signal>=? AND signal<? ORDER BY signal DESC,id LIMIT 12000""",
                                        (period, cutoff-WINDOW, cutoff-15*MINUTE))]
        for i in range(0, len(ids), 100):
            rows = db.execute("""SELECT a.signal,a.market,a.observed,o.observed,o.net,s.features,a.candidate
                FROM json_each(?) j CROSS JOIN observations a ON a.id=j.value
                CROSS JOIN missed_samples s ON s.observation=a.id
                CROSS JOIN outcomes o ON o.observation=a.id AND o.minutes=15
                WHERE a.observed BETWEEN a.signal+1 AND a.signal+60000 AND o.status='measured'
                  AND o.observed<? AND o.due=a.observed+900000 AND o.observed BETWEEN o.due AND o.due+60000
                  AND CAST(o.bid AS REAL)>0""", (json.dumps(ids[i:i+100]), cutoff)).fetchall()
            for signal, market, observed, measured, net, raw, candidate in rows:
                try:
                    _, _, budget = buy_terms(json.loads(candidate))
                    x = json.loads(raw)
                    spread = 10000 * x["spread_pct"] / (100 - x["spread_pct"])
                    key = bucket(x["momentum_5_pct"], x["volume_ratio"], spread)
                    yield Example(signal, market, observed, measured, key, float(net)/float(budget))
                except (TypeError, KeyError, ArithmeticError, ValueError, RecursionError):
                    continue


def _train(source, width, target, now, settings):
    cutoff = now // (width*MINUTE) * width*MINUTE - 1
    with closing(connect()) as db:
        samples = db.execute("""
            SELECT entry,signal,market,observed,measured,cell,net/8.0,p,prior FROM samples
            WHERE source=? AND state='measured' AND signal>=? AND measured<?
              AND net>=-8 AND observed BETWEEN signal+1 AND signal+60000
              AND due=observed+? AND measured BETWEEN due AND due+30000
            """, (source, cutoff-WINDOW, cutoff, target*MINUTE))
        rows = [Example(*row) for entry, *row in samples
                if valid_entry(entry, settings.live_fee_rate, settings.slippage)]
    model = fit(history(cutoff, settings) if source == "5m" else rows, cutoff)
    scored = (r for r in rows if r.p is not None and r.prior is not None)
    paired = []
    by_cell = defaultdict(list)
    for row in non_overlapping(scored, cutoff):
        paired.append((row.p, row.prior, row.net_per_usdt))
        by_cell[row.cell].append((row.signal, row.market, row.net_per_usdt))
    for key, cell in model["cells"].items():
        checks = by_cell[key]
        cell["confirmed"] = (len(checks) >= 30 and len({r[0] for r in checks}) >= 10
                             and len({r[1] for r in checks}) >= 5 and sum(r[2] for r in checks) < 0)
    model["test"] = validate(paired)
    model["validated"] = model["test"]["validated"] and model["ready"]
    return model


def train(now, settings):
    # Each fit releases its sample buffer before the next, including the paired profile.
    models = {name: _train(name, width, target, now, settings)
              for name, width, target in (("1m", 1, 5), ("3m", 1, 3), ("5m", 5, 15))}
    with closing(connect()) as db:
        turbo_forecast.attach_exit_profile(db, models["3m"], settings)
    return models


def _capture_scan(db, signal, now, entries, scan, frame, max_bps):
    if not scan or scan.get("mode") != "combined" or not frame or not 0 < now - frame["fitted"] < 12 * MINUTE:
        return
    quotes = {e["market"]: e for e in entries}

    def eligible(row):
        e = quotes.get(row["market"])
        if (not e or row.get("admitted") is not True or e["kind"] != row.get("kind")
                or not e["feasible"] or "horizon_minutes" not in row):
            return False
        cap = min(row["allowed_bps"], 135) if row.get("adaptive_cost") is True else min(120, max_bps)
        return e["cost"] <= cap and not ranking(e, "5m", row["horizon_minutes"])[1]

    original, chosen = (pick(dict(view, markets=[r for r in view["markets"] if eligible(r)]), now)
                        for view in (scan, ranked(scan, frame, now)))
    if not original or not chosen:
        return
    for row in (original,) if original is chosen else (original, chosen):
        e = quotes[row["market"]]
        db.execute("""INSERT INTO samples
            (source,signal,market,kind,observed,due,entry,cost,tick,original,chosen)
            VALUES ('pick5m',?,?,?,?,?,?,?,?,?,?)""",
                   (signal, e["market"], e["kind"], now, now+row["horizon_minutes"]*MINUTE,
                    json.dumps(e["entry"]), e["cost"], e["tick"], int(row is original), int(row is chosen)))


def capture(db, source, signal, now, entries, *, scan=None, frame=None, max_bps=120):
    """Freeze both ranking decisions before any output is known. One matched pick per cohort."""
    if not entries or not signal < now <= signal + MINUTE:
        return
    cohort = "pick5m" if source == "5m" else source
    first = not db.execute("SELECT 1 FROM samples WHERE source=? AND signal=? LIMIT 1",
                           (cohort, signal)).fetchone()
    # Compare orders of arrival on the same pool. Later hints are scored but cannot rewrite the picks.
    eligible = []
    if first and source == "5m":
        _capture_scan(db, signal, now, entries, scan, frame, max_bps)
    elif first:
        for entry in entries:
            forecast = ranking(entry, source)
            if entry["feasible"] and entry["cost"] <= entry["cap"] and not forecast[1]:
                eligible.append((entry, forecast))
    original = chosen = None
    if eligible:
        original = eligible[0][0]
        modeled = all(net is not None for _, (net, _) in eligible)
        chosen, _ = min(eligible, key=lambda item: priority(item[0], item[1], item[0]["cap"], modeled))
    horizons = (("1m", 5, "score"), ("3m", 3, "m3")) if source == "1m" else (("5m", 15, "score"),)
    for e in entries:
        for name, target, field in horizons:
            score = e.get(field) or {}
            added = db.execute("""INSERT OR IGNORE INTO samples
                (source,signal,market,kind,observed,due,entry,cell,cost,tick,p,prior,expected,original,chosen)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (name, signal, e["market"], e["kind"], now, now+target*MINUTE, json.dumps(e["entry"]),
                        e["key"], e["cost"], e["tick"], score.get("p"), score.get("prior"), score.get("net"),
                        int(e is original), int(e is chosen)))
            if not added.rowcount:
                break  # A pre-upgrade 5m label must never acquire a retroactive 3m forecast.


def reviews(start, since):
    """The read-only connection sees a public quote and model decision, never API keys."""
    with closing(_ro(Path(live_database_path()))) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='multi_profit_review'").fetchone():
            return []
        return db.execute("""SELECT r.signal,r.market,r.kind,r.observed,r.horizon,r.payload,
                        d.result,d.latency FROM multi_profit_review r
                        LEFT JOIN multi_dahono d ON d.signal=r.signal AND d.market=r.market
                        WHERE r.observed>=? ORDER BY r.observed""", (max(start, since),)).fetchall()


def import_reviews(db, rows):
    for signal, name, kind, observed, horizon, raw, _, _ in rows:
        db.execute("""INSERT OR IGNORE INTO samples(source,signal,market,kind,observed,due,entry)
            VALUES ('review',?,?,?,?,?,?)""", (signal, name, kind, observed, observed+horizon*MINUTE, raw))


def close_result(row, book, settings):
    if row["source"] in ("1m", "3m", "5m", "pick5m"):
        fee, slip = settings.live_fee_rate, settings.slippage
        if not valid_entry(row["entry"], fee, slip):
            return None
        return _outcome(json.loads(row["entry"]), book, fee, slip)[0]
    entry = json.loads(row["entry"])
    if row["source"] in ("decision3", "decision5"):
        if "quantity" not in entry:
            return None
    elif row["source"] != "review":
        return None
    fee, slip = Decimal(entry["fee"]), Decimal(entry["slip"])
    qty = Decimal(entry["quantity"])
    ask = Decimal(entry["ask"])
    sell = _size(qty*(1-fee)/(1+FEE_RESERVE), book.bid, book)
    if not sell or not book.bid_quantity or book.bid_quantity < sell or qty*ask > Decimal(entry["ask_volume_usdt"]):
        return None
    return sell*(book.bid*(1-slip)*(1-fee)-ask*(1+slip)/(1-fee))


def settle(db, books, now, settings):
    db.execute("UPDATE samples SET state='missing' WHERE state='pending' AND due<?", (now-30_000,))
    due = db.execute("SELECT * FROM samples WHERE state='pending' AND due<=?", (now,)).fetchall()
    for row in due:
        item = books.get((row["market"], row["kind"]))
        if not item:
            continue
        stamp, book = item
        if not row["due"] <= stamp <= now < book.quote_expires_ms:
            continue
        net = close_result(row, book, settings)
        if net is not None and isfinite(float(net)):
            db.execute("""UPDATE samples SET state='measured', measured=?, net=?
                        WHERE source=? AND signal=? AND market=? AND state='pending'""",
                       (now, float(net), row["source"], row["signal"], row["market"]))


def _measured(row, now):
    return (row["state"] == "measured" and row["measured"] is not None
            and row["due"] <= row["measured"] <= min(now, row["due"]+30_000)
            and row["net"] is not None and isfinite(row["net"]) and row["net"] >= -8)


def _turbo_exits(long, short, now):
    early = {(r["signal"], r["market"]): r for r in short}
    identity = ("kind", "observed", "entry", "cell", "cost", "tick", "original", "chosen")
    for row in long:
        check = early.get((row["signal"], row["market"]))
        net = None
        if (check and all(check[key] == row[key] for key in identity)
                and row["signal"] < row["observed"] <= row["signal"] + MINUTE
                and check["due"] == row["observed"] + 3*MINUTE
                and row["due"] == row["observed"] + 5*MINUTE
                and _measured(check, now) and _measured(row, now)):
            net = check["net"] if check["net"] <= 0 else row["net"]
        yield dict(row, net=net)


def paired(rows, now=float("inf")):
    """Compare one position per strategy. Both must be closed before the next entry."""
    groups = defaultdict(dict)
    for row in rows:
        for key in ("original", "chosen"):
            if row[key]:
                groups[row["signal"]][key] = row
    matched = []
    last_exit = -1
    overlap = unmatched = 0
    for signal in sorted(groups):
        pair = groups[signal]
        if len(pair) != 2 or not all(_measured(r, now) for r in pair.values()):
            unmatched += 1
            continue
        if min(r["observed"] for r in pair.values()) <= last_exit:
            overlap += 1
            continue
        matched.append(pair)
        last_exit = max(r["measured"] for r in pair.values())

    def metrics(key):
        selected = [g[key] for g in matched]
        return dict(net=fmean(r["net"] for r in selected) if selected else None,
                    cost=fmean(r["cost"] for r in selected) if selected else None,
                    wins=sum(r["net"]>0 for r in selected))
    return dict(count=len(matched), total=len(groups), overlap=overlap, unmatched=unmatched,
                different=sum(g["original"]["market"]!=g["chosen"]["market"] for g in matched),
                original=metrics("original"), chosen=metrics("chosen"))


def comparisons(rows, reviews):
    results = {(r["signal"], r["market"]): r["net"] for r in rows if r["state"]=="measured"}
    groups = defaultdict(list)
    times = []
    for signal, name, _, _, _, raw, result, latency in reviews:
        if latency is not None:
            times.append(latency)
        group = json.loads(raw)["gate"]
        if group == "pass":
            if not result or result == "pending":
                continue
            group = result if result in ("approved","veto") else "fallback"
        groups[group].append(results.get((signal, name)))
    def metrics(group):
        values = [v for v in groups[group] if v is not None]
        return dict(total=len(groups[group]), count=len(values), wins=sum(v>0 for v in values), net=sum(values))
    groups["local"] = groups["approved"] + groups["veto"] + groups["fallback"]
    groups["filtered"] = groups["approved"] + groups["fallback"]
    return dict(latency=fmean(times) if times else None, **{g:metrics(g) for g in
                ("approved","veto","fallback","cost","model","local","filtered")})


def summary(start, now, models):
    result = dict(start=start, observed=now)
    with closing(connect()) as db:
        fee, slip = map(Decimal, db.execute("SELECT fee,slip FROM run WHERE id=1").fetchone())
        turbo = {}
        for source in ("1m", "3m", "5m"):
            model = models[source]
            recent = db.execute("""SELECT signal,market,state,net,cost,tick,original,chosen,observed,due,measured,
                                          entry,p,expected,kind,cell FROM samples
                                  WHERE source=? AND observed BETWEEN ? AND ?""", (source, now-86400_000, now))
            rows, excluded = [], 0
            for row in recent:
                if valid_entry(row["entry"], fee, slip):
                    rows.append(row)
                else:
                    excluded += 1
            example = max((r for r in rows if r["p"] is not None),
                          key=lambda r: (r["signal"], r["expected"] or 0), default=None)
            if source == "5m":
                picks = db.execute("""SELECT * FROM samples WHERE source='pick5m'
                                      AND observed BETWEEN ? AND ?""", (now-86400_000, now))
                comparison = paired((r for r in picks if valid_entry(r["entry"], fee, slip)), now)
                comparison["legacy"] = len({r["signal"] for r in rows if r["original"] or r["chosen"]})
            else:
                turbo[source] = [r for r in rows if r["original"] or r["chosen"]]
                comparison = paired(turbo[source], now)
            result[source] = dict(training=model["count"], positives=model["wins"], ready=model["ready"],
                                  validation=model["test"], paired=comparison, total=len(rows),
                                  legacy_excluded=excluded,
                                  example={k: example[k] for k in ("market", "observed", "p", "expected", "cost")}
                                  if example else None,
                                  over=sum(r["cost"]>120 for r in rows),
                                  rounded=sum(r["cost"]>120 and r["cost"]-r["tick"]<=120 for r in rows),
                                  missing=sum(r["state"]=="missing" for r in rows))
            if source == "3m":
                result[source]["exit_training"] = model.get("exit_training", 0)
        result["turbo_exit"] = paired(_turbo_exits(turbo["1m"], turbo["3m"], now), now)
        rows = db.execute("SELECT * FROM samples WHERE source='review'").fetchall()
        result["comparison"] = comparisons(rows, reviews(start, start))
    return result
