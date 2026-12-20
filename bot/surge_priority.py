"""Order approved BUYs only. A stale or incomplete observer never changes the ranking."""

import json
import logging
import os
import sqlite3
from contextlib import closing
from decimal import Decimal

from . import surge_model
from .buy_diagnostics import database
from .training_strategy import BAR_MS

logger = logging.getLogger(__name__)
_FIELDS = ("momentum_5_pct", "momentum_15_pct", "accel_5_pp", "volume_ratio", "volume_3_ratio", "spread_pct")
_FILE = "surge-priority.db"


def _read(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.05)


def _load(db, period, signal):
    # Scan only completed 15m simulations. No Paper or real BUY is submitted here.
    samples = []
    for key, name, stamp, seen, checked, net, raw, limit in db.execute("""
        SELECT a.id,a.market,a.signal,a.observed,o.observed,o.net,m.features,
               json_extract(a.candidate,'$.order_limit_usdt')
        FROM observations a JOIN momentum_cases m ON m.observation=a.id
        JOIN outcomes o ON o.observation=a.id AND o.minutes=15
        WHERE a.period=? AND a.decision='rejected' AND o.status='measured'
              AND o.observed<? AND a.signal<? AND m.created<?
        ORDER BY a.signal DESC,a.id DESC LIMIT 12000
    """, (period, signal, signal, signal)):
        if not stamp < seen <= stamp + 60_000 or checked < seen + 900_000:
            continue
        x = json.loads(raw)
        if surge_model.detect(x):
            samples.append(dict(id=key, market=name, signal=stamp, checked=checked,
                                net=float(net), limit=float(limit), x=x))
    return surge_model.fit(samples, signal)


def _case(row, features, model, now):
    try:
        cap = Decimal(str(row.get("order_limit_usdt")))
    except ArithmeticError:
        return None
    if not cap.is_finite() or not 0 < cap <= 8:
        return None
    forecast = model.predict(features, cap)
    if forecast is None:
        return None
    note = forecast.pop("reason")
    return dict(market=row["market"], signal_ms=row["signal_ms"], observed_ms=now,
                trigger=row["trigger"], admitted=row["admitted"], promoted=False,
                reason=row.get("reason"), status="live", model_reason=note, limit_usdt=str(cap),
                **{k: features[k] for k in _FIELDS}, **forecast)


def rank(rows, candles, now, signal, model):
    """Stable ordering after normal momentum priority. Only move approved slots."""
    slots, active = [], {}
    for i, row in enumerate(rows):
        if (row.get("signal") != "BUY" or row.get("status") != "ready" or row.get("tracking_only")
                or row.get("signal_ms") != signal or type(row.get("admitted")) is not bool):
            continue
        if row["admitted"]:
            slots.append(i)
        x = surge_model.signal_features(candles.get(row["market"]), row)
        case = _case(row, x, model, now)
        if case:
            active[i] = case
    ordered = list(rows)
    top = [i for i in slots if i in active and active[i]["qualified"]]
    if top:
        top.sort(key=lambda i: -active[i]["estimate_usdt"])
        members = set(top)
        for slot, i in zip(slots, top + [j for j in slots if j not in members]):
            ordered[slot] = rows[i]
            if i in members and slot < i:
                active[i]["promoted"] = True
    return ordered, list(active.values())


class SurgePriority:
    def __init__(self):
        self.cache_key = self.model = None
        self.saved_period = None

    def prioritize(self, rows, candles, config, now):
        if os.getenv("LIVE_SURGE_PRIORITY", "off").strip().lower() != "on":
            return rows, dict(mode="off", active=[])
        signal = now - now % BAR_MS - 1
        key = (config.started_ms, config.ends_ms, config.fee_rate, config.slippage, signal)
        status = dict(mode="priority", state="waiting", active=[], trained=0)
        if not config.started_ms <= signal < now < config.ends_ms:
            return rows, status
        try:
            with closing(_read(database())) as db:
                db.execute("BEGIN")
                observer = db.execute("SELECT period,ends,fee,slip,observed FROM monitor WHERE id=1").fetchone()
                if (not observer or observer[:2] != key[:2] or not 0 <= now - observer[4] <= 45_000
                        or Decimal(observer[2]) != config.fee_rate or Decimal(observer[3]) != config.slippage):
                    return rows, status
                if self.cache_key != key:
                    self.model = _load(db, config.started_ms, signal)
                    self.cache_key = key
            candidates, cases = rows, []
            if now - signal <= 60_000:
                candidates, cases = rank(rows, candles, now, signal, self.model)
            status.update(state="ready", active=cases, trained=self.model.trained)
            return candidates, status
        except Exception as exc:
            logger.warning("Surge scoring unavailable (%s)", type(exc).__name__)
            return rows, status

    def record(self, directory, period, now, result):
        """Keep first predictions once per candle, after the trading snapshot commits."""
        if result["mode"] != "priority" or result.get("state") != "ready":
            return
        if self.saved_period == period and not result["active"]:
            return
        try:
            with closing(sqlite3.connect(directory / _FILE, timeout=.05)) as db, db:
                if self.saved_period != period:
                    db.execute("CREATE TABLE IF NOT EXISTS runs(period INTEGER PRIMARY KEY,started INTEGER NOT NULL)")
                    db.execute("""CREATE TABLE IF NOT EXISTS events(
                        period INTEGER, signal INTEGER, market TEXT, payload TEXT NOT NULL,
                        promoted INTEGER NOT NULL, PRIMARY KEY(period,signal,market))""")
                    db.execute("INSERT OR IGNORE INTO runs VALUES(?,?)", (period, now))
                for item in result["active"]:
                    db.execute("""INSERT INTO events VALUES(?,?,?,?,?)
                                  ON CONFLICT(period,signal,market) DO UPDATE SET promoted=1
                                  WHERE excluded.promoted=1 AND events.promoted=0""",
                               (period, item["signal_ms"], item["market"], json.dumps(item, allow_nan=False),
                                int(item["promoted"])))
            self.saved_period = period
        except Exception as exc:
            logger.warning("Surge history unavailable (%s)", type(exc).__name__)
