"""Bounded second opinion for final multi-market entries. No exchange client or order access."""

import asyncio
import json
import os
import time
from contextlib import closing

import httpx

MODEL = "dahono/deepseek-v4-flash"
URL = "https://gateway.dahono.com/v1/chat/completions"
SCHEMA = """CREATE TABLE IF NOT EXISTS multi_dahono (
    signal INTEGER NOT NULL, market TEXT NOT NULL, revision INTEGER NOT NULL,
    trigger TEXT NOT NULL, day TEXT NOT NULL, requested INTEGER NOT NULL,
    sent INTEGER NOT NULL, result TEXT NOT NULL, latency INTEGER,
    PRIMARY KEY(signal,market)
)"""
PROMPT = (
    "Review this locally approved spot BUY using only the numeric indicators below. "
    "All returns and volume ratios are from closed 5-minute bars. The AI estimate is net of fees "
    "at its own horizon, not a guarantee at the exit deadline. Veto excessive reversal, weak "
    "momentum or insufficient edge after costs. Reply with exactly APPROVE or VETO. No explanation."
)


def enabled():
    return os.getenv("LIVE_DAHONO_MODE", "off") == "veto"


def initialize(db):
    db.execute(SCHEMA)
    db.execute("CREATE TABLE IF NOT EXISTS multi_dahono_config(id INTEGER PRIMARY KEY, configured INTEGER)")
    db.execute("INSERT OR REPLACE INTO multi_dahono_config VALUES (1,?)",
               (int(bool(os.getenv("DAHONO_API_KEY", "").strip())),))


def limit():
    try:
        return max(0, min(100, int(os.getenv("DAHONO_DAILY_LIMIT", "100"))))
    except ValueError:
        return 0


def indicators(row, trigger, history, book, prediction):
    # Whitelist derived values. Never serialize a snapshot, ledger, settings or credentials.
    from .live_turbo import TRIGGERS
    bars = history[-13:]
    changes = [round(float(100 * (b.close / a.close - 1)), 5) for a, b in zip(bars, bars[1:])]
    volumes = [getattr(b, "quote_volume", None) for b in bars]
    ratios = [round(float(b / a), 3) if a and b is not None else None for a, b in zip(volumes, volumes[1:])]
    return dict(market=row["market"], trigger=trigger, change_pct=changes, volume_ratios=ratios,
                spread_bps=round(float(10000 * (book.ask / book.bid - 1)), 3),
                wins=prediction["wins"], neighbors=prediction.get("neighbors", 25),
                net_estimate_usdt=prediction["estimated_net_usdt"], median_usdt=prediction["median_net_usdt"],
                forecast_minutes=prediction["horizon_minutes"], turbo_exit_minutes=5 if trigger in TRIGGERS else None)


async def ask(key, data):
    body = dict(model=MODEL, max_tokens=96, stream=False, temperature=0,
                thinking={"type": "disabled"},
                messages=[dict(role="system", content=PROMPT),
                          dict(role="user", content=json.dumps(data, allow_nan=False, separators=(",", ":")))])
    async with httpx.AsyncClient(timeout=4, follow_redirects=False, trust_env=False) as client:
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
        count = db.execute("SELECT count(*) FROM multi_dahono WHERE day=? AND sent=1", (day,)).fetchone()[0]
        result = "no_key" if not key else "quota" if count >= limit() else "pending"
        db.execute("INSERT INTO multi_dahono VALUES (?,?,?,?,?,?,?,?,NULL)",
                   (signal, name, revision, trigger, day, now, int(result == "pending"), result))
    if result != "pending":
        return result
    start = time.monotonic()
    try:
        result = await asyncio.wait_for(ask(key, data), timeout=5)
    except (asyncio.TimeoutError, httpx.TimeoutException):
        result = "timeout"
    except (httpx.HTTPError, OSError, ValueError, TypeError, AttributeError, KeyError, IndexError):
        result = "invalid"
    elapsed = int((time.monotonic() - start) * 1000)
    with store._write() as db:
        db.execute("UPDATE multi_dahono SET result=?,latency=? WHERE signal=? AND market=?",
                   (result, elapsed, signal, name))
    return result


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
        results = {(s["signal_ms"],s["market"]): s["net_usdt"] for s in settled(db, now)}
    def group(items):
        values = [results[r[0], r[1]] for r in items if (r[0], r[1]) in results]
        return dict(total=len(items), closed=len(values), net=sum(values), wins=sum(v > 0 for v in values))
    return dict(day=day, model=MODEL, configured=bool(configured), limit=limit(), calls=sum(r["sent"] for r in rows),
                local=len(rows), approved=group([r for r in rows if r["result"] == "approved"]),
                veto=sum(r["result"] == "veto" for r in rows),
                fallback=group([r for r in rows if r["result"] not in ("veto", "approved", "pending")]),
                pending=sum(r["result"] == "pending" for r in rows), latest=dict(rows[0]) if rows else None)
