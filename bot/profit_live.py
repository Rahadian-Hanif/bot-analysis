"""Additional ranking only within an existing strategy. No access to exchange APIs."""

import json
import os
from contextlib import closing
from pathlib import Path

from .live_outcomes import settled
from .profit_model import MINUTE, bucket, entry_cost, estimate, performance
from .scanner_activity import _ratio
from . import turbo_forecast


SCORE_VERSION = 2
SCHEMA = """CREATE TABLE IF NOT EXISTS multi_profit_review(
 signal INTEGER NOT NULL, market TEXT NOT NULL, kind INTEGER NOT NULL,
 observed INTEGER NOT NULL, horizon INTEGER NOT NULL, payload TEXT NOT NULL,
 PRIMARY KEY(signal,market))"""


def enabled():
    return os.getenv("LIVE_PROFIT_LEARNING") == "on"


def directory():
    return Path(os.getenv("PROFIT_DIR", "/app/profit"))


def load(now):
    if not enabled():
        return None
    try:
        data = json.loads((directory() / "scores.json").read_bytes())
        if (data["version"] == SCORE_VERSION and 0 <= now - data["observed"] <= 15_000
                and 0 < now - data["fitted"] < 12 * MINUTE):
            return data
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def ranking(mark, width, horizon=15):
    if width == "1m":
        veto = any(s and s.get("veto") for s in (mark.get("m3"), mark["score"]))
        return turbo_forecast.rank(mark), veto
    score = mark["score"] if horizon == 15 else None
    return (score["net"], score["veto"]) if score else (None, False)


def priority(cost, forecast, cap, modeled):
    net, veto = forecast
    # Net estimates already include spread. Charge only the extra tick friction.
    edge = net * 10000 - cost["tick"] if modeled else -cost["cost"]
    return (not cost["feasible"] or cost["cost"] > cap, veto, -edge, cost["cost"])


def order(rows, frame, width, signal, now):
    if not frame or not 0 <= now - frame["observed"] <= 15_000:
        return rows
    marks = frame["quotes"][width]
    eligible = []
    for index, row in enumerate(rows):
        if width == "5m" and (row.get("admitted") is not True or row.get("signal_ms") != signal):
            continue
        mark = marks.get(row["market"])
        if (not mark or mark["signal"] != signal or not signal < mark["stamp"] <= now < mark["expires"]):
            continue
        eligible.append((index, row, mark, ranking(mark, width, row.get("horizon_minutes"))))
    # Do not compare modeled returns with costs on unrelated scales.
    modeled = all(net is not None for _, _, _, (net, _) in eligible)

    def rank(item):
        _, row, mark, forecast = item
        cap = row["allowed_bps"] if row.get("adaptive_cost") is True else 120
        base = priority(mark, forecast, cap, modeled)
        model = frame.get("home_ranker")
        if width == "1m" and model and model.cutoff == signal and not any(base[:2]):
            # A bounded priority adjustment cannot outrank a lower risk tier or bypass a veto.
            boost = model.priority(row["market"], row.get("change_1m_pct"), row.get("volume_1m_ratio"))
            return (*base[:2], base[2] - 5 * max(0., min(1., boost)), base[3])
        return base
    result = list(rows)
    for (index, *_), (_, row, *_) in zip(eligible, sorted(eligible, key=rank)):
        result[index] = row
    return result


def ranked(report, frame, now):
    if not frame or not report or report.get("mode") != "combined":
        return report
    signal = now // 300_000 * 300_000 - 1
    return dict(report, markets=order(report["markets"], frame, "5m", signal, now))


def inspect(store, frame, row, pair, book, history, one, settings, now, qty, *, repeated=False):
    """Rebuild the score on verified candles. A model can only remove a BUY."""
    minute = one is not None
    horizon = 5 if minute else 15
    quote = entry_cost(book, settings.live_fee_rate, settings.slippage)
    cap = min(120., float(settings.live_max_entry_rise_bps))
    if row.get("adaptive_cost") is True:
        cap = min(float(row["allowed_bps"]), 135.)
    score = None
    short = None
    if (frame and 0 <= now - frame["observed"] <= 15_000 and
            (minute or row.get("horizon_minutes") == 15)):
        model = frame["models"]["1m" if minute else "5m"]
        if model["cutoff"] <= row["signal_ms"] and now - model["cutoff"] < 12 * MINUTE:
            try:
                if minute:
                    change, volume = one
                    scores = turbo_forecast.score(frame, row["signal_ms"], now, change, volume, quote["spread"])
                    short = (scores or {}).get("m3")
                else:
                    change = float(100 * (history[-1].close / history[-2].close - 1))
                    volume = _ratio([b.quote_volume for b in history[-21:]])
                score = estimate(model, bucket(change, volume, quote["spread"]))
            except (ValueError, ArithmeticError, AttributeError, IndexError):
                score = None
    gate = "pass"
    if not quote["feasible"] or quote["cost"] > cap:
        gate = "cost"
    elif (score and score["veto"]) or (short and short["veto"]):
        gate = "model"
    if not repeated:
        payload = dict(**quote, gate=gate, score=score, short=short, cap=cap, ask=str(book.ask),
                       bid=str(book.bid), ask_volume_usdt=str(book.ask_quantity * book.ask),
                       quantity=str(qty), fee=str(settings.live_fee_rate), slip=str(settings.slippage))
        with store._write() as db:
            db.execute("INSERT OR IGNORE INTO multi_profit_review VALUES(?,?,?,?,?,?)",
                       (row["signal_ms"], pair.market, pair.kind, now, horizon, json.dumps(payload, allow_nan=False)))
    return gate


def report(store, now):
    if not enabled():
        return None
    try:
        snapshot = json.loads((directory() / "report.json").read_bytes())
    except (OSError, ValueError):
        return dict(status="waiting")
    start = snapshot["start"]
    snapshot["status"] = "running" if 0 <= now - snapshot["observed"] <= 45_000 else "stale"
    with closing(store._connect(read_only=True)) as db:
        db.execute("BEGIN")
        rows = [r for r in settled(db, now) if r["signal_ms"] >= start]
        snapshot["live"] = performance([r["net_usdt"] for r in rows])
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='multi_profit_review'").fetchone():
            snapshot["gates"] = dict(db.execute("""SELECT json_extract(payload,'$.gate'),count(*)
                FROM multi_profit_review WHERE observed>=? GROUP BY 1""", (start,)))
            last = db.execute("""SELECT market,observed,payload FROM multi_profit_review
                                 WHERE observed>=? ORDER BY observed DESC LIMIT 1""", (start,)).fetchone()
            if last:
                x = json.loads(last[2])
                snapshot["review"] = dict(market=last[0], observed=last[1], cost=x["cost"],
                                          gate=x["gate"], score=x["score"])
    return snapshot
