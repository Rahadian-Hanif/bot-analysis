"""Measure Turbo's public decision book separately from earlier scanner quotes."""

import json
from contextlib import closing
from decimal import Decimal
from math import isfinite
from pathlib import Path

from .buy_diagnostics import _ro
from .live_exchange import _BOOK_MAX_AGE_MS, _Instrument, VenueError
from .live_store import live_database_path
from .live_worker import FEE_RESERVE
from .profit_model import MINUTE

_PHASES = ("early", "continuation", "exhaustion", "neutral")
_FEATURES = ("change", "volume", "momentum", "acceleration", "growth", "volatility",
             "momentum15", "high_gap", "volume_accel", "persistence")
_HORIZONS = (("decision3", 3), ("decision5", 5))


def _number(v):
    return type(v) in (int, float) and isfinite(v)


def _prediction(raw, phase):
    # Only known public statistics may cross the read-only live mount.
    out = {"phase": phase}
    if not isinstance(raw, dict):
        return out
    for k in ("n", "aligned", "local", "legacy", "markets", "hours", "latest", "recovery_n", "recovery_latest"):
        if type(raw.get(k)) is int and raw[k] >= 0:
            out[k] = raw[k]
    for k in ("net3", "net5", "probability", "recovery", "rank"):
        if raw.get(k) is None or _number(raw[k]):
            out[k] = raw.get(k)
    for k in ("ready", "adverse"):
        if type(raw.get(k)) is bool:
            out[k] = raw[k]
    return out


def _quote(raw, signal, market, fee, slip):
    """Recheck provenance on both ingestion and readback, never trusting arbitrary JSON fields."""
    try:
        d = json.loads(raw)
        observed, expiry, kind = d["observed_ms"], d["expires_ms"], d["kind"]
        _Instrument(market, kind)  # Same USDT symbols, including Unicode, and venue rules as the worker.
        if (any(type(x) is not int for x in (observed, expiry, signal, d["signal"]))
                or signal < 0 or (signal + 1) % MINUTE or d["signal"] != signal
                or not signal < observed <= signal + MINUTE or not 0 < expiry-observed <= _BOOK_MAX_AGE_MS
                or d["market"] != market):
            return None
        prices = {}
        for key in ("ask", "bid", "quantity", "ask_volume_usdt", "order_limit_usdt", "fee", "slip"):
            value = d[key]
            if not isinstance(value, str) or len(value) > 72:
                return None
            amount = Decimal(value)
            if not amount.is_finite() or not isfinite(float(amount)):
                return None
            prices[key] = amount
        notional = prices["quantity"] * prices["ask"]
        if (not 0 < prices["bid"] <= prices["ask"] or not 0 < notional <= prices["ask_volume_usdt"]
                or notional * (1 + FEE_RESERVE) > 8
                or prices["order_limit_usdt"] != 8 or prices["fee"] != fee or prices["slip"] != slip
                or not 0 <= fee < 1 or not 0 <= slip < 1
                or not _number(d["cost_bps"]) or d["cost_bps"] <= 0):
            return None
        f = d["features"]
        if (f["phase"] not in _PHASES or type(f["close_ms"]) is not int
                or f["close_ms"] != (signal+1)//300000*300000 - 1
                or not all(_number(f[k]) for k in _FEATURES)):
            return None
        quote = {k: str(v) for k, v in prices.items()}
        quote.update(signal=signal, market=market, kind=kind, observed_ms=observed, expires_ms=expiry,
                     cost_bps=d["cost_bps"], features={k: f[k] for k in (*_FEATURES, "phase", "close_ms")},
                     prediction=_prediction(d.get("prediction"), f["phase"]))
        if type(d.get("extra")) is bool:
            quote["extra"] = d["extra"]
        return quote
    except (TypeError, KeyError, ValueError, ArithmeticError, RecursionError, VenueError):
        return None


def decisions(start, now, settings):
    """A short rolling overlap picks up checks completed between observer polls and restarts."""
    with closing(_ro(Path(live_database_path()))) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='multi_buy_checks'").fetchone():
            return []
        rows = db.execute("""
            SELECT signal,market,observed,
                   CASE WHEN json_valid(forecasts) THEN json_extract(forecasts,'$.home') END
            FROM multi_buy_checks WHERE signal BETWEEN ? AND ? AND status IN ('rejected','passed','blocked')
              AND trigger IN ('Turbo Momentum','Early Breakout','Re-entry')
            """, (max(start-MINUTE, now-20*MINUTE), now-1)).fetchall()
    quotes = []
    for signal, market, checked, raw in rows:
        if not raw:
            continue
        quote = _quote(raw, signal, market, settings.live_fee_rate, settings.slippage)
        if (quote and type(checked) is int and signal < checked <= quote["observed_ms"]
                and start <= quote["observed_ms"] <= now):
            quotes.append(quote)
    return quotes


def capture(db, quotes):
    # Persist the same immutable quote for both horizons. Existing settlement checks
    # public depth, fee reserves, lot sizes, slippage and the first timely exit bid.
    for q in quotes:
        raw = json.dumps(q, separators=(",", ":"), allow_nan=False)
        for source, minutes in _HORIZONS:
            db.execute("""INSERT OR IGNORE INTO samples(source,signal,market,kind,observed,due,entry,cost)
                       VALUES(?,?,?,?,?,?,?,?)""",
                       (source, q["signal"], q["market"], q["kind"], q["observed_ms"],
                        q["observed_ms"]+minutes*MINUTE, raw, q["cost_bps"]))


def measured(db, start, cutoff):
    """Only matched decision-time 8 USDT outcomes, both known strictly before cutoff."""
    settings = db.execute("SELECT fee,slip FROM run WHERE id=1").fetchone()
    if not settings:
        return []
    try:
        fee, slip = map(Decimal, settings)
    except (TypeError, ValueError, ArithmeticError):
        return []
    rows = db.execute("""
        SELECT a.signal,a.market,a.kind,a.observed,a.entry,a.cost,a.measured,b.measured,a.net,b.net
        FROM samples a JOIN samples b USING(signal, market)
        WHERE a.source='decision3' AND b.source='decision5' AND a.signal>=? AND a.signal<?
          AND a.state='measured' AND b.state='measured' AND a.entry=b.entry
          AND a.kind=b.kind AND a.observed=b.observed AND a.cost=b.cost
          AND a.due=a.observed+180000 AND b.due=b.observed+300000
          AND a.measured BETWEEN a.due AND a.due+30000 AND b.measured BETWEEN b.due AND b.due+30000
          AND a.measured<? AND b.measured<? ORDER BY a.signal DESC,a.market LIMIT 24000
        """, (start, cutoff, cutoff, cutoff))
    result = []
    for signal, market, kind, observed, raw, cost, t3, t5, n3, n5 in rows:
        if (not all(type(v) is int for v in (kind, observed, t3, t5))
                or not all(_number(n) and n >= -8 for n in (n3, n5))):
            continue
        q = _quote(raw, signal, market, fee, slip)
        if not q or q["kind"] != kind or q["observed_ms"] != observed or q["cost_bps"] != cost:
            continue
        result.append(dict(market=market, signal=signal, observed=observed, measured=t5,
                           features=q["features"], prediction=q["prediction"], cost_bps=cost,
                           net3=n3, net5=n5, aligned=True))
    return result
