"""Bounded final reviews and independent advisory opinions. No order access."""

import asyncio
import json
import os
import sqlite3
import time
from contextlib import closing
from math import isfinite

import httpx

MODEL = "dahono/deepseek-v4-flash"
URL = "https://gateway.dahono.com/v1/chat/completions"
_DAY_MS = 86_400_000
_WIB_OFFSET_MS = 7 * 3_600_000
# An advisory has no execution authority and runs outside the trading loop.
_ADVISORY_TIMEOUT = 20
SCHEMA = """CREATE TABLE IF NOT EXISTS multi_dahono (
    signal INTEGER NOT NULL, market TEXT NOT NULL, revision INTEGER NOT NULL,
    trigger TEXT NOT NULL, day TEXT NOT NULL, requested INTEGER NOT NULL,
    sent INTEGER NOT NULL, result TEXT NOT NULL, latency INTEGER,
    PRIMARY KEY(signal,market)
)"""
# A near miss can never produce a receipt accepted by check() or the order ledger.
NEAR_SCHEMA = """CREATE TABLE IF NOT EXISTS multi_dahono_near (
    signal INTEGER NOT NULL, market TEXT NOT NULL, day TEXT NOT NULL,
    requested INTEGER NOT NULL, result TEXT NOT NULL, latency INTEGER,
    PRIMARY KEY(signal,market)
)"""
PROMPT = (
    "Review this locally approved spot BUY using only the numeric indicators below. "
    "All returns and volume ratios are from closed 5-minute bars. The AI estimate is net of fees "
    "at its own horizon, not a guarantee at the exit deadline. Veto excessive reversal, weak "
    "momentum or insufficient edge after costs. Reply with exactly APPROVE or VETO. No explanation."
)
NEAR_PROMPT = (
    "Independently assess a hypothetical spot BUY from numeric market indicators only. "
    "change_pct and volume_ratios are consecutive closed 5-minute bar changes and volume ratios. "
    "Optional 1-minute momentum and relative volume are from a closed bar. "
    "break_even_bps already includes bid-ask spread, fees, slippage and tick rounding. "
    "APPROVE only if a rise beyond break-even looks plausible within horizon_minutes. "
    "VETO on weak evidence or excessive reversal risk. Reply with exactly APPROVE or VETO."
)


def enabled():
    return os.getenv("LIVE_DAHONO_MODE", "off") == "veto"


def initialize(db):
    db.execute(SCHEMA)
    db.execute(NEAR_SCHEMA)
    db.execute("CREATE INDEX IF NOT EXISTS multi_dahono_near_time ON multi_dahono_near(requested)")
    db.execute("CREATE INDEX IF NOT EXISTS multi_dahono_near_day ON multi_dahono_near(day)")
    db.execute("CREATE TABLE IF NOT EXISTS multi_dahono_config(id INTEGER PRIMARY KEY, configured INTEGER)")
    db.execute("INSERT OR REPLACE INTO multi_dahono_config VALUES (1,?)",
               (int(bool(os.getenv("DAHONO_API_KEY", "").strip())),))


def limit():
    try:
        return max(0, min(100, int(os.getenv("DAHONO_DAILY_LIMIT", "100"))))
    except ValueError:
        return 0


def near_limit():
    try:
        return max(0, min(limit() // 2, int(os.getenv("DAHONO_NEAR_LIMIT", "0"))))
    except ValueError:
        return 0


def _market_indicators(history, book):
    bars = history[-13:]
    changes = [round(float(100 * (b.close / a.close - 1)), 5) for a, b in zip(bars, bars[1:])]
    volumes = [getattr(b, "quote_volume", None) for b in bars]
    ratios = [round(float(b / a), 3) if a and b is not None else None for a, b in zip(volumes, volumes[1:])]
    return dict(change_pct=changes, volume_ratios=ratios,
                spread_bps=round(float(10000 * (book.ask / book.bid - 1)), 3))


def indicators(row, trigger, history, book, prediction):
    # Whitelist derived values. Never serialize a snapshot, ledger, settings or credentials.
    from .live_turbo import TRIGGERS
    return dict(market=row["market"], trigger=trigger, **_market_indicators(history, book),
                wins=prediction["wins"], neighbors=prediction.get("neighbors", 25),
                net_estimate_usdt=prediction["estimated_net_usdt"], median_usdt=prediction["median_net_usdt"],
                forecast_minutes=prediction["horizon_minutes"], turbo_exit_minutes=5 if trigger in TRIGGERS else None)


async def ask(key, data, *, advisory=False):
    body = dict(model=MODEL, max_tokens=96, stream=False, temperature=0,
                thinking={"type": "disabled"},
                messages=[dict(role="system", content=NEAR_PROMPT if advisory else PROMPT),
                          dict(role="user", content=json.dumps(data, allow_nan=False, separators=(",", ":")))])
    timeout = httpx.Timeout(4, read=_ADVISORY_TIMEOUT) if advisory else 4
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False) as client:
        async with client.stream("POST", URL, headers={"Authorization": "Bearer " + key}, json=body) as response:
            if response.status_code != 200:
                return "http_" + str(response.status_code)
            payload = bytearray()
            async for block in response.aiter_bytes():
                payload.extend(block)
                if len(payload) > 32768:
                    return "invalid"
    choices = json.loads(payload)["choices"]
    if not isinstance(choices, list) or len(choices) != 1 or choices[0].get("finish_reason") != "stop":
        return "invalid"
    text = choices[0]["message"]["content"]
    return {"APPROVE": "approved", "VETO": "veto"}.get(text.strip(), "invalid")


async def _request(key, data, *, advisory=False):
    start = time.monotonic()
    try:
        call = ask(key, data, advisory=True) if advisory else ask(key, data)
        result = await asyncio.wait_for(call, timeout=_ADVISORY_TIMEOUT if advisory else 5)
    except (asyncio.TimeoutError, httpx.TimeoutException):
        result = "timeout"
    except (httpx.HTTPError, OSError, ValueError, TypeError, AttributeError, KeyError, IndexError):
        result = "invalid"
    return result, int((time.monotonic() - start) * 1000)


def _counts(db, day):
    # Call inside the same BEGIN IMMEDIATE transaction as the reservation.
    final = db.execute("SELECT count(*) FROM multi_dahono WHERE day=? AND sent=1", (day,)).fetchone()[0]
    near = db.execute("SELECT count(*) FROM multi_dahono_near WHERE day=?", (day,)).fetchone()[0]
    return final + near, near


async def review(store, row, revision, trigger, data, now):
    from .multi_ledger import _day
    signal, name = row["signal_ms"], row["market"]
    day = _day(now)
    key = os.getenv("DAHONO_API_KEY", "").strip()
    # Reserve the call before networking. A timeout or restart never restores quota.
    with store._write() as db:
        old = db.execute("SELECT result FROM multi_dahono WHERE signal=? AND market=?", (signal, name)).fetchone()
        if old:
            return old[0]
        count, _ = _counts(db, day)
        result = "no_key" if not key else "quota" if count >= limit() else "pending"
        db.execute("INSERT INTO multi_dahono VALUES (?,?,?,?,?,?,?,?,NULL)",
                   (signal, name, revision, trigger, day, now, int(result == "pending"), result))
    if result != "pending":
        return result
    result, elapsed = await _request(key, data)
    with store._write() as db:
        db.execute("UPDATE multi_dahono SET result=?,latency=? WHERE signal=? AND market=?",
                   (result, elapsed, signal, name))
    return result


def _reserve_near(store, signal, market, now):
    from .multi_ledger import _day
    day, cap = _day(now), near_limit()
    with store._write() as db:
        old = db.execute("SELECT result FROM multi_dahono_near WHERE signal=? AND market=?",
                         (signal, market)).fetchone()
        if old:
            return old[0]
        if db.execute("SELECT 1 FROM multi_dahono WHERE signal=? AND market=?", (signal, market)).fetchone():
            return "skipped"
        total, near = _counts(db, day)
        if total >= limit() or near >= cap:
            return "quota"
        # One opinion per evenly spaced WIB slot. Never catch up on unused slots.
        last = db.execute("SELECT max(requested) FROM multi_dahono_near").fetchone()[0]
        current_slot = (now + _WIB_OFFSET_MS) * cap // _DAY_MS
        if last is not None and (now - last < 60_000 or (last + _WIB_OFFSET_MS) * cap // _DAY_MS >= current_slot):
            return "paced"
        db.execute("INSERT INTO multi_dahono_near VALUES(?,?,?,?,'pending',NULL)", (signal, market, day, now))
    return None


def _finish_near(store, signal, market, result, elapsed):
    with store._write() as db:
        db.execute("UPDATE multi_dahono_near SET result=?,latency=? WHERE signal=? AND market=?",
                   (result, elapsed, signal, market))


async def second_opinion(store, row, trigger, history, book, minute_features, cost_bps, now):
    """Advisory only. Never call the final review path or transmit scores or account fields."""
    if not enabled() or not near_limit():
        return "disabled"
    key = os.getenv("DAHONO_API_KEY", "").strip()
    if not key:
        return "no_key"
    try:
        signal, market = row["signal_ms"], row["market"]
        if not 0 < now - signal <= 60_000 or not book.quote_expires_ms or now >= book.quote_expires_ms:
            return "stale"
        data = _market_indicators(history, book)
        data.update(break_even_bps=round(float(cost_bps), 4), horizon_minutes=15)
        if minute_features is not None:
            change, volume = minute_features
            data.update(momentum_1m_pct=round(float(change), 5), volume_ratio_1m=round(float(volume), 3),
                        horizon_minutes=5)
        if (not data["change_pct"] or data["spread_bps"] < 0
                or not isfinite(data["break_even_bps"]) or data["break_even_bps"] <= 0):
            return "invalid"
        json.dumps(data, allow_nan=False)
        # Keep SQLite lock waits on advisory writes off the live event loop.
        skip = await asyncio.to_thread(_reserve_near, store, signal, market, now)
        if skip:
            return skip
        result, elapsed = await _request(key, data, advisory=True)
        await asyncio.to_thread(_finish_near, store, signal, market, result, elapsed)
        return result
    except (sqlite3.Error, OSError, ValueError, TypeError, AttributeError, KeyError, ArithmeticError):
        return "invalid"


def near_results(db, since, *, now=None):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='multi_dahono_near'").fetchone():
        return {}
    rows = db.execute("""SELECT signal,market,result,latency,requested FROM multi_dahono_near
                         WHERE requested>=? ORDER BY requested DESC""", (since,))
    # A restart after charging the quota may leave a receipt without a response.
    return {(signal, market): dict(result="unconfirmed" if (now is not None and result == "pending"
                                                            and now - requested > 30_000) else result,
                                    latency=latency, requested=requested)
            for signal, market, result, latency, requested in rows if now is None or requested <= now}


def check(db, signal, market, revision, trigger, now):
    if not enabled():
        return
    row = db.execute("""SELECT result,requested FROM multi_dahono
                        WHERE signal=? AND market=? AND revision=? AND trigger=?""",
                     (signal, market, revision, trigger)).fetchone()
    if (not row or not signal < row[1] <= now or now - row[1] > 25_000
            or not (row[0] in ("approved", "timeout", "invalid", "quota", "no_key") or row[0].startswith("http_"))):
        raise ValueError("Verifikasi Dahono tidak berlaku untuk BUY ini.")


def report(store, now):
    from .multi_ledger import _day
    from .live_outcomes import settled
    day = _day(now)
    with closing(store._connect(read_only=True)) as db:
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='multi_dahono'").fetchone():
            return None
        configured = db.execute("SELECT configured FROM multi_dahono_config WHERE id=1").fetchone()[0]
        rows = db.execute("""SELECT signal,market,requested,sent,result,latency FROM multi_dahono
                             WHERE day=? ORDER BY requested DESC""", (day,)).fetchall()
        since = (now + _WIB_OFFSET_MS) // _DAY_MS * _DAY_MS - _WIB_OFFSET_MS
        opinions = near_results(db, since, now=now)
        results = {(s["signal_ms"],s["market"]): s["net_usdt"] for s in settled(db, now)}
    def group(items):
        values = [results[r[0], r[1]] for r in items if (r[0], r[1]) in results]
        return dict(total=len(items), closed=len(values), net=sum(values), wins=sum(v > 0 for v in values))
    latest = next((dict(signal=s, market=m, **v) for (s, m), v in opinions.items()), None)
    near = dict(limit=near_limit(), calls=len(opinions), latest=latest)
    for label in ("approved", "veto", "pending"):
        near[label] = sum(v["result"] == label for v in opinions.values())
    near["failed"] = near["calls"] - near["approved"] - near["veto"] - near["pending"]
    return dict(day=day, model=MODEL, configured=bool(configured), limit=limit(), near=near,
                calls=sum(r["sent"] for r in rows) + near["calls"],
                local=len(rows), approved=group([r for r in rows if r["result"] == "approved"]),
                veto=sum(r["result"] == "veto" for r in rows),
                fallback=group([r for r in rows if r["result"] not in ("veto", "approved", "pending")]),
                pending=sum(r["result"] == "pending" for r in rows), latest=dict(rows[0]) if rows else None)
