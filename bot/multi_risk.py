"""Read-only live risk report and persisted, short-lived BUY decisions."""

import json
from contextlib import closing
from decimal import Decimal

from . import native_stops, settled_risk
from .live_outcomes import settled

SCHEMA = """CREATE TABLE IF NOT EXISTS multi_risk_scores(
    signal_ms INTEGER NOT NULL, market TEXT NOT NULL, revision INTEGER NOT NULL,
    observed_ms INTEGER NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(signal_ms,market)
)"""


def score(store, row, cap, now, revision):
    with store._write() as db:
        outcome = settled_risk.assess(settled(db, now + 1), row, cap, now)
        db.execute("""INSERT INTO multi_risk_scores VALUES(?,?,?,?,?)
                   ON CONFLICT(signal_ms,market) DO UPDATE SET observed_ms=excluded.observed_ms,
                   payload=excluded.payload,revision=excluded.revision""",
                   (row["signal_ms"], row["market"], revision, now,
                    json.dumps(outcome, allow_nan=False, ensure_ascii=False)))
    return outcome


def check_cap(db, signal, market, revision, now, cost):
    if settled_risk.mode() == "off":
        return
    entry = db.execute("""SELECT observed_ms,payload FROM multi_risk_scores
                       WHERE signal_ms=? AND market=? AND revision=?""", (signal, market, revision)).fetchone()
    if not entry or not signal < entry[0] <= now <= signal + 60_000:
        raise ValueError("Belum ada skor risiko BUY yang mutakhir.")
    item = json.loads(entry[1])
    level = item.get("level")
    limit = Decimal(item.get("cap_usdt", "0"))
    if (item.get("market") != market or level not in ("medium", "low")
            or not limit.is_finite() or not 0 < cost <= limit <= (6 if level == "medium" else 8)):
        raise ValueError("Batas risiko AI untuk BUY terlampaui.")


_NOTES = {
    "off": "Stop-limit bursa dinonaktifkan.",
    "standby": "Menunggu posisi baru. Belum ada stop-limit terbuka.",
    "submitting": "Menunggu bukti penerimaan order Tokocrypto.",
    "open": "Stop-limit terkonfirmasi di Tokocrypto. Worker tetap memantau.",
    "partial": "Terisi sebagian. Sisa akan direkonsiliasi sebelum SELL berikutnya.",
    "unknown": "Status belum pasti. SELL kedua diblokir sampai ada konfirmasi.",
    "canceling": "Menunggu konfirmasi akhir sebelum menjual sisa posisi.",
    "fallback": "Belum ada stop-limit terverifikasi. Worker memantau ambang di VPS.",
    "filled": "Stop-limit terakhir terisi dan sudah dibukukan.",
    "ended": "Order stop-limit terakhir sudah selesai.",
}


def _stop(db, tables, now, stop_pct):
    flag = native_stops.enabled()
    state = db.execute("SELECT market,opened_ms FROM multi_state WHERE id=1").fetchone()
    record = None
    if "multi_native_stops" in tables:
        record = db.execute("""SELECT o.market,o.price,o.quantity,o.created_ms,o.status,o.executed_qty,
                            n.mode,n.updated_ms,n.stop_price FROM multi_native_stops n
                            JOIN multi_orders o USING(client_id) ORDER BY o.rowid DESC LIMIT 1""").fetchone()
    active = state["market"] if state else None
    mode = "off" if not flag else "fallback" if active else "standby"
    data = dict(market=active, quantity=None, stop_price=None, limit_price=None, updated_ms=None)
    if record and record["status"] == "pending":
        mode = record["mode"] if 0 <= now - record["updated_ms"] <= 35_000 else "unknown"
        data.update(market=record["market"], quantity=record["quantity"], stop_price=record["stop_price"],
                    limit_price=record["price"], updated_ms=record["updated_ms"])
    elif record and not active and flag and record["status"] == "filled":
        mode = "filled"
        data.update(market=record["market"], updated_ms=record["updated_ms"])
    return dict(data, enabled=flag, mode=mode, note=_NOTES[mode], stop_pct=float(stop_pct * 100),
                offset_pct=float(native_stops.OFFSET * 100))


def report(store, settings, now):
    from .live_multi import limits
    from .live_store import _read_state

    with closing(store._connect(read_only=True)) as db:
        db.execute("BEGIN")
        control = _read_state(db, multi=True)
        cap, loss, _ = limits(control, settings)
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "multi_state" not in tables:
            return dict(status="waiting")
        learning, markets = settled_risk.summary(settled(db, now + 1), cap, now)
        latest = None
        if "multi_risk_scores" in tables:
            last = db.execute("SELECT payload FROM multi_risk_scores ORDER BY observed_ms DESC,rowid DESC LIMIT 1").fetchone()
            if last:
                latest = json.loads(last[0])
        stop = _stop(db, tables, now, settings.stop_loss)
    stamp = control.heartbeat_ms
    status = "running" if stamp and 0 <= now - stamp <= 45_000 else "stale"
    return dict(status=status, observed_ms=stamp, enabled=control.enabled, learning=learning, stop=stop,
                risk=dict(mode=settled_risk.mode(), limit_usdt=str(cap), medium_usdt=str(min(cap, Decimal(6))),
                          loss_limit_usdt=str(loss), latest=latest, markets=markets))
