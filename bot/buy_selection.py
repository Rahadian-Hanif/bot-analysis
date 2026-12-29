"""Bounded live BUY checks. Diagnostics cannot authorize orders."""

import json
import os
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal

from . import dahono


LIMIT = 5
MINUTE = 60_000
SCHEMA = """CREATE TABLE IF NOT EXISTS multi_buy_checks(
    signal INTEGER NOT NULL, market TEXT NOT NULL, rank INTEGER NOT NULL CHECK(rank BETWEEN 1 AND 5),
    observed INTEGER NOT NULL, trigger TEXT NOT NULL, status TEXT NOT NULL,
    stage TEXT NOT NULL, reason TEXT NOT NULL, forecasts TEXT,
    PRIMARY KEY(signal,market), UNIQUE(signal,rank))"""


def enabled():
    return os.getenv("LIVE_MULTI_CANDIDATES", "off") == "on"


def exclusions(store, signal, current=None):
    """Freeze already examined pairs for rechecks, even if the shortlist changes."""
    with closing(store._connect(read_only=True)) as db:
        rows = db.execute("SELECT market,status FROM multi_buy_checks WHERE signal=? ORDER BY rank",
                          (signal,)).fetchall()
    skip = set()
    for market, status in rows:
        if current == market:
            return skip if status == "checking" else None
        if status != "rejected":
            return None
        skip.add(market)
    return skip if current is None and len(skip) < LIMIT else None


@dataclass
class Check:
    signal: int
    market: str
    trigger: str
    stage: str = "Verifikasi"
    reason: str = "Pemeriksaan belum selesai."
    status: str = "checking"
    forecasts: dict | None = None
    near: dict | None = None
    training: dict | None = None

    def begin(self, store, now, skipped):
        with store._write() as db:
            rows = db.execute("SELECT market,status FROM multi_buy_checks WHERE signal=?",
                              (self.signal,)).fetchall()
            if (not 0 < now - self.signal <= MINUTE or len(rows) >= LIMIT or self.market in skipped
                    or {r[0] for r in rows} != skipped or any(r[1] != "rejected" for r in rows)):
                return False
            db.execute("INSERT INTO multi_buy_checks VALUES(?,?,?,?,?,?,?,?,NULL)",
                       (self.signal, self.market, len(rows)+1, now, self.trigger,
                        self.status, self.stage, self.reason))
            return True

    def reject(self, stage, reason, *, near=None, stop=False):
        self.status = "blocked" if stop else "rejected"
        self.stage, self.reason, self.near = stage, reason, near
        return Decimal(0)

    def finish(self, store):
        if self.status == "checking":
            self.reject(self.stage, "Pemeriksaan terputus. Menunggu sinyal baru.", stop=True)
        forecasts = dict(self.forecasts or {}, advisory=self.near) if self.near else self.forecasts
        if self.training is not None:
            forecasts = dict(forecasts or {}, pair_training=self.training)
        with store._write() as db:
            db.execute("""UPDATE multi_buy_checks SET trigger=?,status=?,stage=?,reason=?,forecasts=?
                          WHERE signal=? AND market=? AND status='checking'""",
                       (self.trigger, self.status, self.stage, self.reason[:200],
                        json.dumps(forecasts, allow_nan=False), self.signal, self.market))


def report(store, now):
    from .multi_ledger import _day
    from . import home_report, turbo_exit, turbo_pair, turbo_veto
    start = (now + 25_200_000) // 86_400_000 * 86_400_000 - 25_200_000
    with closing(store._connect(read_only=True)) as db:
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='multi_buy_checks'").fetchone():
            return None
        stats = db.execute("""SELECT count(*), count(DISTINCT c.signal), count(*) FILTER(WHERE c.rank>1),
                              count(*) FILTER(WHERE c.status='passed' OR o.submitted_ms IS NOT NULL),
                              count(*) FILTER(WHERE c.status IN ('rejected','blocked') OR
                                (c.status='checking' AND c.signal<? AND o.submitted_ms IS NULL)),
                              count(o.submitted_ms),
                              count(*) FILTER(WHERE json_extract(c.forecasts,'$.advisory.offered')=1)
                              FROM multi_buy_checks c LEFT JOIN multi_orders o
                              ON o.signal_ms=c.signal AND o.market=c.market AND o.side='BUY'
                              WHERE c.signal>=?""", (now-MINUTE,start-1)).fetchone()
        reasons = db.execute("""SELECT reason,count(*) AS count FROM multi_buy_checks
                             WHERE signal>=? AND status IN ('rejected','blocked')
                             GROUP BY reason ORDER BY count DESC,reason LIMIT 5""", (start-1,)).fetchall()
        rows = db.execute("""SELECT c.*,o.submitted_ms,o.status AS order_status FROM multi_buy_checks c
                           LEFT JOIN multi_orders o ON o.signal_ms=c.signal AND o.market=c.market AND o.side='BUY'
                           WHERE c.signal>=? ORDER BY c.signal DESC,c.rank DESC LIMIT 25""", (start-1,)).fetchall()
        opinions = dahono.near_results(db, start, now=now) if dahono.enabled() else {}
        paired = turbo_pair.report(db, start, now) if turbo_pair.enabled() else None
    recent = []
    for row in rows:
        check = dict(row)
        scores = json.loads(check.pop("forecasts") or "null") or {}
        opinion = opinions.get((check["signal"], check["market"])) or {}
        if check.pop("submitted_ms") is not None:
            check.update(status="submitted", stage="Order", reason="Status order " + check["order_status"])
        elif check["order_status"] == "rejected":
            check.update(status="blocked", stage="Order", reason="BUY dibatalkan sebelum dikirim.")
        elif check["status"] == "checking" and now > check["signal"] + MINUTE:
            check.update(status="blocked", reason="Jendela pemeriksaan berakhir tanpa konfirmasi.")
        recent.append(dict(**check, m3=scores.get("m3"), m5=scores.get("m5"), paired=scores.get("paired"),
                           opinion=opinion.get("result"), latency=opinion.get("latency")))
    keys = ("checked", "minutes", "extra", "passed", "rejected", "orders", "offered")
    return dict(zip(keys, stats), limit=LIMIT, day=_day(now), reasons=[dict(r) for r in reasons],
                recent=recent, turbo_pair=paired, adaptive_exit=turbo_exit.report(store, now),
                home=home_report.report(store, now),
                veto=turbo_veto.report(store, now) if turbo_pair.enabled() else None)
