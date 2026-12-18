"""Observe the live ledger read-only. Only monitor.db stores delivery progress."""

import sqlite3
from contextlib import closing
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from .live_store import LiveStore
from .monitor_store import Alert, notification_exists
from .multi_daily import daily_recap


_WIB = ZoneInfo("Asia/Jakarta")
_RECAP_DELAY = timedelta(minutes=5)
_STOP = "Stop-loss posisi."


def _clock(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, _WIB).strftime("%d/%m %H:%M:%S WIB")


def _decimal(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _order_alert(monitor, row, entry, provisional: bool, now: int, native=None) -> Alert | None:
    market, side = row["market"], row["side"]
    symbol = market.split("/")[0]
    key = f"multi-order:{row['client_id']}"
    title = f"Live multi-koin · {side} {market}"
    stamp = f"Order {_clock(row['created_ms'])}"
    if row["status"] == "pending":
        # A verified GTC can rest for the entire hold. Keep the cursor behind
        # it so a subsequent fill or failed reconciliation is still observed.
        if (native and native["mode"] == "open" and native["executed"] == "0"
                and native["cancel_ms"] is None):
            return None
        if now - row["created_ms"] < 60_000:
            return None
        return Alert(f"{key}:pending", f"{title} belum terkonfirmasi.\n{stamp}\nMenunggu status Tokocrypto.")

    qty = Decimal(row["executed_qty"])
    if not qty:
        if native and row["status"] == "canceled":
            return None  # Expected release before the worker's own exit.
        # Avoid a flood of identical unfilled exit retries for the same position.
        if side == "SELL" and entry:
            key = f"multi-retry:{entry['client_id']}"
        status = {"expired": "kedaluwarsa", "rejected": "ditolak", "canceled": "dibatalkan"}[row["status"]]
        return Alert(f"{key}:{row['status']}", f"{title} {status} tanpa terisi.\n{stamp}")

    confirmed_ms = native["confirmed_ms"] if native else None
    if confirmed_ms:
        stamp = f"Konfirmasi SELL {_clock(confirmed_ms)}"
    gross = Decimal(row["executed_quote"])
    status = "terisi penuh" if qty == Decimal(row["quantity"]) else "terisi sebagian"
    if not provisional and notification_exists(monitor, f"{key}:provisional"):
        status = "· konfirmasi biaya akhir"
    lines = [
        f"{title} {status}", stamp,
        f"{_decimal(qty)} {symbol} · Harga rata-rata {_decimal(round(gross / qty, 12))} USDT",
        f"Nilai kotor {gross:.8f} USDT",
    ]
    if side == "SELL":
        if entry and (not native or confirmed_ms):
            elapsed = max(0, ((confirmed_ms or row["created_ms"]) - entry["created_ms"]) // 1000)
            lines.append(f"Estimasi hold {elapsed // 60} menit {elapsed % 60} detik")
        lines.append(f"Alasan jual · {row['reason']}")
    elif row["reason"].startswith("BUY Gabungan"):
        lines.append(row["reason"])
    if provisional:
        lines.append("Biaya BUY belum final. Hasil bersih menunggu konfirmasi.")
        return Alert(f"{key}:provisional", "\n".join(lines))

    base_fee, quote_fee = Decimal(row["commission_base"]), Decimal(row["commission_quote"])
    fees = [f"{_decimal(v)} {unit}" for v, unit in ((base_fee, symbol), (quote_fee, "USDT")) if v]
    lines.append(f"Biaya {side} " + (" + ".join(fees) or "0 USDT"))
    if side == "SELL":
        # realized_usdt already includes both sides' actual commissions and proportional cost.
        lines.append(f"Laba/rugi bersih SELL ini {Decimal(row['realized_usdt']):+.8f} USDT")
    else:
        lines.append(f"Diterima {_decimal(qty - base_fee)} {symbol} · Total dibayar {gross + quote_fee:.8f} USDT")
    return Alert(f"{key}:final", "\n".join(lines))


def _stop(entry) -> Alert:
    return Alert(
        f"multi-stop:{entry['client_id']}",
        f"Stop-loss live multi-koin terpicu · {entry['market']}\n"
        f"BUY {_clock(entry['created_ms'])}\nHasil eksekusi dilaporkan lewat notifikasi SELL.",
    )


def _orders(db, monitor, now, last_order, events):
    # The pilot permits one open position. SELLs have no signal_ms. Match the
    # preceding filled BUY in ledger order, including across a monitor restart.
    entry = db.execute("""
        SELECT * FROM multi_orders WHERE rowid<=? AND side='BUY' AND filled_day IS NOT NULL
        ORDER BY rowid DESC LIMIT 1
    """, (last_order,)).fetchone()
    deferred = db.execute("SELECT client_id FROM multi_deferred WHERE active=1").fetchone()
    # The monitor can start before the worker adds the native stop table.
    has_stops = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='multi_native_stops'").fetchone()
    for row in db.execute("SELECT rowid AS seq,* FROM multi_orders WHERE rowid>? ORDER BY rowid", (last_order,)):
        if row["side"] == "BUY" and row["filled_day"]:
            entry = row
        native = None
        if has_stops and row["side"] == "SELL":
            native = db.execute("""
                SELECT mode,executed,cancel_ms,confirmed_ms FROM multi_native_stops
                LEFT JOIN multi_sell_confirmations USING(client_id) WHERE client_id=?
            """, (row["client_id"],)).fetchone()
        stamp = (native and native["confirmed_ms"]) or row["created_ms"]
        if row["side"] == "SELL" and entry and (row["reason"] == _STOP or native and row["filled_day"]):
            events.append((stamp, _stop(entry)))
        # A protective SELL can settle before the BUY fee is known. finalize_buy
        # rewrites those SELLs. Keep the cursor before the BUY until then.
        provisional = bool(deferred and entry and entry["client_id"] == deferred["client_id"])
        alert = _order_alert(monitor, row, entry, provisional, now, native)
        if alert:
            events.append((stamp, alert))
        if not provisional and row["status"] != "pending":
            last_order = row["seq"]

    state = db.execute("SELECT market,exit_reason,last_signal_ms FROM multi_state WHERE id=1").fetchone()
    if (entry and state and state["exit_reason"] == _STOP and state["market"] == entry["market"]
            and state["last_signal_ms"] == entry["signal_ms"]):
        # Also notify if the stop latched but no SELL can be submitted yet.
        events.append((now, _stop(entry)))
    return last_order


def _hold_rows(db):
    source = "SELECT rowid AS seq,* FROM multi_hold_events"
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='multi_long_hold_events'").fetchone():
        source += " UNION ALL SELECT rowid AS seq,* FROM multi_long_hold_events"
    return source


def _holds(db, last_hold, events):
    # The initial 15-minute row is written before execution, even for failed BUYs.
    for row in db.execute(f"""
        SELECT h.*,b.market,b.created_ms FROM ({_hold_rows(db)}) h
        JOIN multi_orders b USING(signal_ms) WHERE h.seq>? AND h.minutes>15
        AND b.side='BUY' AND b.filled_day IS NOT NULL ORDER BY h.seq
    """, (last_hold,)):
        last_hold = row["seq"]
        minutes = row["minutes"]
        previous = {30: 15, 60: 30, 120: 60, 180: 120, 240: 180}[minutes]
        deadline = row["created_ms"] + minutes * 60_000
        label = "Adaptive Recovery" if minutes == 30 and Decimal(row["net"]) <= 0 else "Adaptive Hold"
        alert = Alert(
            f"multi-hold:{row['signal_ms']}:{minutes}",
            f"{label} live · {row['market']} · {previous} → {minutes} menit\n"
            f"Evaluasi {_clock(row['decided_ms'])} · Tren naik\n"
            f"Estimasi bersih saat evaluasi {Decimal(row['net']):+.8f} USDT\n"
            f"Batas baru sekitar {_clock(deadline)}. SELL bisa lebih awal.",
        )
        events.append((row["decided_ms"], alert))
    return last_hold


def multi_alerts(monitor: sqlite3.Connection, live_path: str, now: int) -> list[Alert]:
    """Called in the same monitor transaction as the unique outbox inserts."""
    clock = datetime.fromtimestamp(now / 1000, _WIB)
    cursor = monitor.execute("SELECT * FROM multi_alert_cursor WHERE id=1").fetchone()
    events = []
    with closing(LiveStore(live_path)._connect(read_only=True)) as db:
        db.execute("BEGIN")
        if cursor is None:
            recap_day = clock.date()
            since = int(datetime.combine(recap_day, time.min, _WIB).timestamp()) * 1000
            # Only backfill today on first installation, plus outstanding older orders.
            last_order = db.execute("""
                SELECT coalesce(min(CASE WHEN created_ms>=? OR filled_day=? OR status='pending' OR
                   client_id IN (SELECT client_id FROM multi_deferred WHERE active=1)
                   THEN rowid END)-1, max(rowid), 0) FROM multi_orders
            """, (since, recap_day.isoformat())).fetchone()[0]
            last_hold = db.execute(
                f"SELECT coalesce(max(seq),0) FROM ({_hold_rows(db)}) WHERE decided_ms<?", (since,)
            ).fetchone()[0]
        else:
            last_order, last_hold = cursor["last_order"], cursor["last_hold"]
            recap_day = date.fromisoformat(cursor["recap_day"])

        last_order = _orders(db, monitor, now, last_order, events)
        last_hold = _holds(db, last_hold, events)
        if recap_day < (clock - _RECAP_DELAY).date():
            # Catch up one day per cycle. Do not skip a day on delayed settlement.
            message = daily_recap(db, recap_day)
            if message is not None:
                events.append((now, Alert(f"multi-daily:{recap_day}", message)))
                recap_day += timedelta(days=1)

    monitor.execute("""
        INSERT INTO multi_alert_cursor(id,last_order,last_hold,recap_day) VALUES(1,?,?,?)
        ON CONFLICT(id) DO UPDATE SET last_order=excluded.last_order,
          last_hold=excluded.last_hold, recap_day=excluded.recap_day
    """, (last_order, last_hold, recap_day.isoformat()))
    # A stop can be visible in both the active state and the first SELL.
    distinct = {}
    for _, alert in sorted(events, key=lambda event: event[0]):
        distinct.setdefault(alert.event_key, alert)
    return list(distinct.values())
