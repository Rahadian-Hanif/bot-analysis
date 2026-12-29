"""Read-only API and independent observation ledger for scanner diagnostics."""

import json
import logging
import os
import sqlite3
import time
from contextlib import closing
from decimal import Decimal, InvalidOperation
from pathlib import Path
from statistics import median

from .live_worker import FEE_RESERVE, _size
from .profit_model import buy_terms

MINUTE = 60_000
logger = logging.getLogger(__name__)
HORIZONS = (15, 30, 60, 120, 180, 240)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS monitor (
    id INTEGER PRIMARY KEY CHECK(id=1), period INTEGER NOT NULL, started INTEGER NOT NULL,
    ends INTEGER NOT NULL, fee TEXT NOT NULL, slip TEXT NOT NULL, observed INTEGER NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY, period INTEGER NOT NULL, signal INTEGER NOT NULL, market TEXT NOT NULL,
    kind INTEGER NOT NULL, observed INTEGER NOT NULL, candidate TEXT NOT NULL,
    decision TEXT NOT NULL DEFAULT 'checking',
    UNIQUE(period,signal,market)
);
CREATE INDEX IF NOT EXISTS decision_idx ON observations(period,decision,signal DESC);
CREATE TABLE IF NOT EXISTS outcomes (
    observation INTEGER NOT NULL REFERENCES observations(id),
    minutes INTEGER NOT NULL, due INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
    observed INTEGER, bid TEXT, net TEXT, reason TEXT, source TEXT,
    PRIMARY KEY(observation,minutes)
);
CREATE INDEX IF NOT EXISTS due_idx ON outcomes(due) WHERE status='pending';
CREATE TABLE IF NOT EXISTS missed_samples (
    observation INTEGER PRIMARY KEY REFERENCES observations(id), features TEXT NOT NULL, forecast TEXT
);
CREATE TABLE IF NOT EXISTS missed_reports (
    period INTEGER PRIMARY KEY, revision TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS momentum_cases (
    observation INTEGER PRIMARY KEY REFERENCES observations(id), features TEXT NOT NULL, forecast TEXT,
    replay INTEGER NOT NULL, created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS momentum_reports (
    period INTEGER PRIMARY KEY, revision TEXT NOT NULL, started INTEGER NOT NULL, payload TEXT NOT NULL,
    training TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS momentum_status (
    id INTEGER PRIMARY KEY CHECK(id=1), observed INTEGER NOT NULL, payload TEXT NOT NULL
);
"""


def database():
    return Path(os.getenv("DIAGNOSTICS_DIR", "data/diagnostics")) / "observations.db"


def _encode(value):
    return json.dumps(value, separators=(",", ":"), allow_nan=False, ensure_ascii=False)


def _ro(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.4)


def _positive(value):
    x = Decimal(str(value))
    if not x.is_finite() or x <= 0:
        raise ValueError("Nilai harus positif.")
    return x


def _outcome(candidate, book, fee, slip):
    """Fixed-time exit on the sellable portion, without valuing leftover dust as profit."""
    try:
        ask, qty, _ = buy_terms(candidate)
        bid = _positive(book.bid)
        sell = _size(qty * (1 - fee) / (1 + FEE_RESERVE), bid, book)
        if not sell or sell > _positive(book.bid_quantity):
            return None, "Volume bid atau ukuran lot saat keluar tidak cukup."
        per_unit = ask * (1 + slip) / (1 - fee)
        return sell * (bid * (1 - slip) * (1 - fee) - per_unit), None
    except (ArithmeticError, ValueError, TypeError, KeyError):
        return None, "Harga, batas BUY atau volume tidak valid."


class Observations:
    def __init__(self, path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db:
            db.executescript(_SCHEMA)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=.6)
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def previous(self):
        with closing(self.connect()) as db:
            row = db.execute("SELECT observed FROM monitor WHERE id=1").fetchone()
            return row[0] if row else 0

    def write(self, save):
        """Retry a whole local transaction without holding a pending lock during backoff."""
        # A scanner read can span two 2s polls. Limit retries to 10% of the 60s observation window.
        started = time.monotonic()
        deadline = started + 6
        delay = .025
        retries = 0
        while True:
            try:
                with closing(self.connect()) as db, db:
                    # The shortest live reader timeout is 25 ms. Yield before it expires.
                    db.execute("PRAGMA busy_timeout=10")
                    db.execute("BEGIN IMMEDIATE")
                    save(db)
                if retries:
                    logger.info("Diagnostic write committed after %d retries in %.2fs", retries, time.monotonic() - started)
                return
            except sqlite3.OperationalError as exc:
                remaining = deadline - time.monotonic()
                if getattr(exc, "sqlite_errorcode", 0) & 255 != sqlite3.SQLITE_BUSY or remaining <= 0:
                    raise
                retries += 1
                time.sleep(min(delay, remaining))
                delay = min(2 * delay, .2)

    def _receipts(self, source, period, stamp):
        with closing(self.connect()) as db:
            pending = db.execute("""SELECT id,signal,market,observed FROM observations
                                  WHERE period=? AND decision='checking' AND signal+?<?""",
                                 (period, MINUTE, stamp)).fetchall()
        receipts = []
        if pending:
            with closing(_ro(source / "combined-signals.db")) as signals:
                signals.execute("BEGIN")
                for key, signal, name, observed in pending:
                    receipt = signals.execute("SELECT payload FROM signals WHERE signal_ms=? AND market=?",
                                              (signal, name)).fetchone()
                    event = json.loads(receipt[0]) if receipt else {}
                    if event.get("market") == name and event.get("signal_ms") == signal:
                        receipts.append((key, observed, event.get("admitted") is False))
        return receipts

    def record(self, cfg, stamp, rows, source, *, momentum=None):
        """Capture the first quote once. Confirm rejection only after the whole entry window."""
        period = cfg.started_ms
        receipts = self._receipts(source, period, stamp)
        payload = _encode(rows)

        def save(db):
            saved = db.execute("SELECT period,started,observed FROM monitor WHERE id=1").fetchone()
            if saved and stamp <= saved[2]:
                return
            started = saved[1] if saved and saved[0] == period else stamp
            db.execute("""INSERT INTO monitor VALUES(1,?,?,?,?,?,?,?)
                        ON CONFLICT(id) DO UPDATE SET period=excluded.period,started=excluded.started,
                        ends=excluded.ends,fee=excluded.fee,slip=excluded.slip,observed=excluded.observed,
                        payload=excluded.payload""",
                       (period, started, cfg.ends_ms, str(cfg.fee_rate), str(cfg.slippage), stamp, payload))
            if isinstance(momentum, dict):
                db.execute("""INSERT INTO momentum_status VALUES(1,?,?) ON CONFLICT(id)
                           DO UPDATE SET observed=excluded.observed,payload=excluded.payload""",
                           (stamp, _encode(momentum)))
            for row in rows:
                signal = row.get("signal_ms")
                if (row.get("signal") != "BUY" or row.get("admitted") is not False
                        or type(signal) is not int or not period <= signal < stamp <= signal + MINUTE
                        or row.get("observed_ms") != stamp or row.get("kind") not in (1, 3)):
                    continue
                db.execute("""INSERT OR IGNORE INTO observations
                            (period,signal,market,kind,observed,candidate) VALUES(?,?,?,?,?,?)""",
                           (period, signal, row["market"], row["kind"], stamp, _encode(row)))
            for key, observed, rejected in receipts:
                changed = db.execute("""UPDATE observations SET decision=?
                                      WHERE id=? AND period=? AND decision='checking'""",
                                     ("rejected" if rejected else "excluded", key, period))
                if changed.rowcount and rejected:
                    db.executemany("INSERT INTO outcomes(observation,minutes,due) VALUES(?,?,?)",
                                   [(key, minutes, observed + minutes * MINUTE) for minutes in HORIZONS])

        self.write(save)

    def watching(self, now):
        with closing(self.connect()) as db:
            return set(db.execute("""SELECT DISTINCT o.market,o.kind FROM observations o JOIN outcomes r
                                  ON o.id=r.observation WHERE r.status='pending' AND r.due BETWEEN ? AND ?""",
                                  (now - MINUTE, now + 2 * MINUTE)))

    def mark(self, now, books):
        """A fresh public bid at/after the due time or an explicit gap. Never use a later backfill."""
        with closing(self.connect()) as db:
            rows = db.execute("""SELECT r.observation,r.minutes,r.due,o.market,o.kind,o.candidate,m.fee,m.slip
                               FROM outcomes r JOIN observations o ON o.id=r.observation
                               JOIN monitor m ON o.period=m.period WHERE r.status='pending' AND r.due<=?""",
                              (now,)).fetchall()
        updates = []
        for key, minutes, due, name, kind, payload, fee, slip in rows:
            net = stamp = bid = source = None
            if now <= due + MINUTE:
                quote = books.get((name, kind))
                if not quote:
                    continue
                stamp, book, source = quote
                if not due <= stamp <= now or not book.quote_expires_ms or book.quote_expires_ms <= now:
                    continue
                bid = str(book.bid)
                net, reason = _outcome(json.loads(payload), book, Decimal(fee), Decimal(slip))
            else:
                reason = "Tidak ada bid terverifikasi dalam 60 detik setelah jatuh tempo."
            updates.append(("missing" if net is None else "measured", stamp, bid,
                            None if net is None else str(net), reason, source, key, minutes))
        if updates:
            self.write(lambda db: db.executemany("""UPDATE outcomes SET status=?,observed=?,bid=?,net=?,reason=?,source=?
                                                 WHERE observation=? AND minutes=? AND status='pending'""", updates))


def _empty(status):
    return dict(status=status, started_ms=None, observed_ms=None, ends_ms=None, fee_rate=None, slippage=None,
                candidates=[], rejected=[], summary=[], rejected_count=0, pending_count=0, learning=None,
                momentum=None)


def _learning(db, period):
    # Keep the underlying tracker readable during upgrades or a failed refresh.
    try:
        row = db.execute("SELECT payload FROM missed_reports WHERE period=?", period).fetchone()
        return json.loads(row[0]) if row else None
    except (ValueError, TypeError, sqlite3.Error):
        return None


def _momentum(db, state, now, status):
    try:
        row = db.execute("""SELECT r.payload,s.payload FROM momentum_reports r
                         LEFT JOIN momentum_status s ON s.id=1 AND s.observed=? WHERE r.period=?""",
                         (state["observed"], state["period"])).fetchone()
        if not row:
            return None
        report = json.loads(row[0])
        latest = json.loads(row[1]) if row[1] else {}
        mode = latest.get("state", "off") if status == "running" else "stale"
        label = {
            "standby": "Prioritas live aktif untuk BUY yang lolos",
            "ready": "Prioritas live aktif untuk BUY yang lolos",
            "fallback": "Data AI belum lengkap · urutan lama dipakai",
            "stale": "Menunggu pembaruan scanner",
        }.get(mode, "Hanya pemantauan · prioritas belum aktif")
        active = [q for q in latest.get("active", []) if mode in ("ready", "fallback")
                  and 0 <= now - state["observed"] <= 25_000 and 0 < now - q["signal_ms"] <= MINUTE]
        return dict(report, mode=mode, mode_label=label, active=active)
    except (ValueError, KeyError, AttributeError, TypeError, sqlite3.Error):
        return None


def _read(db, now):
    db.row_factory = sqlite3.Row
    db.execute("BEGIN")
    state = db.execute("SELECT * FROM monitor WHERE id=1").fetchone()
    if not state:
        return _empty("waiting")
    period = (state["period"],)
    status = "running" if 0 <= now - state["observed"] <= 35_000 else "stale"
    if now >= state["ends"]:
        status = "finished"
    counts = db.execute("""SELECT count(*) FROM observations
                         WHERE period=? AND decision='rejected'""", period).fetchone()[0]
    stats = {m: dict(pending=0, missing=0, values=[]) for m in HORIZONS}
    pending = set()
    for oid, minutes, outcome, value in db.execute("""
        SELECT r.observation,r.minutes,r.status,r.net FROM outcomes r JOIN observations o
        ON o.id=r.observation WHERE o.period=? AND o.decision='rejected'""", period):
        if outcome == "measured":
            stats[minutes]["values"].append(Decimal(value))
        else:
            stats[minutes][outcome] += 1
            if outcome == "pending":
                pending.add(oid)
    summary = []
    for minutes, item in stats.items():
        values = item.pop("values")
        summary.append(dict(minutes=minutes, total=counts, measured=len(values),
                            profitable=sum(v > 0 for v in values), breakeven=sum(v >= 0 for v in values),
                            median_net_usdt=float(median(values)) if values else None, **item))
    history = []
    for key, payload in db.execute("""SELECT id,candidate FROM observations WHERE period=? AND decision='rejected'
                                    ORDER BY signal DESC,market LIMIT 60""", period):
        signal = json.loads(payload)
        signal["results"] = [
            dict(minutes=m, due_ms=due, status=state, observed_ms=stamp, bid=bid, source=source,
                 net_usdt=float(value) if value is not None else None, reason=reason)
            for m, due, state, stamp, bid, value, reason, source in db.execute("""
                SELECT minutes,due,status,observed,bid,net,reason,source FROM outcomes
                WHERE observation=? ORDER BY minutes""", (key,))
        ]
        history.append(signal)
    return dict(status=status, started_ms=state["started"], observed_ms=state["observed"], ends_ms=state["ends"],
                fee_rate=float(state["fee"]), slippage=float(state["slip"]), candidates=json.loads(state["payload"]),
                rejected=history, summary=summary, rejected_count=counts, pending_count=len(pending),
                learning=_learning(db, period), momentum=_momentum(db, state, now, status))


def read_report(path, now):
    if not path.is_file():
        return _empty("waiting")
    try:
        with closing(_ro(path)) as db:
            return _read(db, now)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, InvalidOperation):
        return _empty("unavailable")
