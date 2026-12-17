"""Read-only Telegram recap from the multi-coin ledger's settled WIB fills."""

import sqlite3
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo


_WIB = ZoneInfo("Asia/Jakarta")
_ZERO = Decimal(0)


def daily_recap(db: sqlite3.Connection, day: date) -> str | None:
    """Read one snapshot. Retry later if an order or a fee can still change the result."""
    key = day.isoformat()
    end = datetime.combine(day + timedelta(days=1), time.min, _WIB)
    if db.execute(
        "SELECT 1 FROM multi_orders WHERE status='pending' AND created_ms<?",
        (int(end.timestamp()) * 1000,),
    ).fetchone():
        return None

    # Each filled BUY starts one position. Include the preceding BUY and its
    # partial sales if the first fill of this day was a SELL.
    rows = db.execute("""
        SELECT o.side, o.filled_day, o.realized_usdt, d.active AS provisional
        FROM multi_orders o LEFT JOIN multi_deferred d USING(client_id)
        WHERE o.filled_day IS NOT NULL AND o.rowid >= (
            SELECT max(rowid) FROM multi_orders WHERE side='BUY' AND filled_day IS NOT NULL
            AND rowid <= (SELECT min(rowid) FROM multi_orders WHERE filled_day=?)
        ) ORDER BY o.rowid
    """, (key,))
    buys = sells = 0
    positions: list[list[tuple[str, Decimal]]] = []
    for row in rows:
        if row["filled_day"] > key:
            # A later SELL belongs to the same position. A later filled BUY
            # proves the preceding position had already closed, even on the same pair.
            still_open = row["side"] == "SELL"
            break
        if row["provisional"]:
            return None
        today = row["filled_day"] == key
        if row["side"] == "BUY":
            buys += int(today)
            positions.append([])
        else:
            if row["realized_usdt"] is None:
                return None
            sells += int(today)
            positions[-1].append((row["filled_day"], Decimal(row["realized_usdt"])))
    else:
        still_open = db.execute("SELECT market FROM multi_state WHERE id=1").fetchone()[0] is not None

    # Only today's realized proceeds affect today's P&L. Classify a position
    # once, on the final SELL day, using its full result including earlier sales.
    profit = loss = _ZERO
    won = lost = flat = 0
    for index, sales in enumerate(positions):
        daily = sum((amount for stamp, amount in sales if stamp == key), _ZERO)
        profit += max(_ZERO, daily)
        loss += min(_ZERO, daily)
        if not sales or (still_open and index == len(positions) - 1):
            continue
        result = sum((amount for _, amount in sales), _ZERO)
        won += int(result > 0)
        lost += int(result < 0)
        flat += int(result == 0)

    closed = won + lost + flat
    rate = f"{Decimal(won) / closed:.1%}" if closed else "—"
    return (
        f"Rekap harian live multi-koin · {key} WIB\n"
        f"Order terisi · BUY {buys} · SELL {sells}\n"
        f"Realisasi SELL setelah biaya\n"
        f"Laba {profit:.8f} USDT · Rugi {loss:.8f} USDT\n"
        f"Bersih {profit + loss:+.8f} USDT\n"
        f"Posisi selesai {closed} · Untung {won} · Rugi {lost} · Impas {flat}\n"
        f"Win rate {rate}"
    )
