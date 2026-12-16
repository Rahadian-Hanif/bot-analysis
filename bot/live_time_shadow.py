"""Continue each verified BTC pilot entry beyond its real exit, using public bids only."""

import json
import sqlite3
from decimal import Decimal

from .config import INTERVAL_MS
from .forward_paper import _MAX_SIGNAL_AGE_MS
from .live_exchange import MarketSnapshot
from .live_store import SCALPING_DUST_FRACTION, SCALPING_DUST_MAX_USDT, LiveStore
from .live_worker import FEE_RESERVE, _size
from .scalping_ai_live_data import _closed_outcome, _confirmed_amounts
from .scalping_store import QUOTE_INTERVAL_SECONDS
from .shadow_sell import _positions
from .timed_exit_store import TIME_CHECK_GRACE_SECONDS


SCHEMA = """
CREATE TABLE IF NOT EXISTS live_time_shadow (
    signal_ms INTEGER PRIMARY KEY,
    done INTEGER NOT NULL,
    result TEXT NOT NULL
);
"""
_MINUTES = ("30", "45")
_BAR = INTERVAL_MS["5m"]
_GAP = 3 * QUOTE_INTERVAL_SECONDS * 1000
_ZERO = Decimal(0)


def _new(signal: int) -> dict:
    return {
        "signal_ms": signal, "opened_ms": None, "actual_ms": None,
        "actual_net_usdt": None, "actual_quantity_btc": None,
        **{m: dict(status="settling", exit_ms=None, reason="Menunggu konfirmasi biaya BUY.",
                   quantity_btc=None, shadow_net_usdt=None, delta_net_usdt=None,
                   fixed_net_usdt=None, fixed_ms=None, fixed_status="waiting") for m in _MINUTES},
    }


def _start(row: dict, opened: int, amounts: tuple, live: LiveStore, sold: bool,
           fee: Decimal, stop_loss: Decimal) -> None:
    gross, quote, base_fee, quote_fee = amounts
    received = gross - base_fee
    # Preserve only pre-existing dust at entry, never a later purchase or the actual sale size.
    held = received if sold else max(received, live.snapshot().quantity)
    row.update(opened_ms=opened, last_ms=opened, next_close=(opened // _BAR + 1) * _BAR - 1,
               gross=str(gross), received=str(received), cost=str(quote + quote_fee),
               held=str(held), fee=str(fee), stop_loss=str(stop_loss))
    for m in _MINUTES:
        row[m].update(status="waiting", reason=f"Menunggu pemeriksaan menit ke-{m}.")


def _mark(row: dict, book: MarketSnapshot) -> tuple[Decimal, Decimal | None, bool]:
    received, cost = Decimal(row["received"]), Decimal(row["cost"])
    allowance = min(Decimal(row["gross"]) * SCALPING_DUST_FRACTION, SCALPING_DUST_MAX_USDT / book.bid)
    size = _size(min(Decimal(row["held"]), received + allowance) / (1 + FEE_RESERVE), book.bid, book)
    stop = received * book.bid * (1 - FEE_RESERVE) <= cost * (1 - Decimal(row["stop_loss"]))
    if not size or book.bid_quantity is None or book.bid_quantity < size:
        return size, None, stop
    # Match the live label builder: exclude the proceeds of any prior dust.
    own = min(size, received)
    net = own * book.bid * (1 - Decimal(row["fee"])) - cost * (own / received)
    return size, net, stop


def _tick(row: dict, now: int, book: MarketSnapshot, scalp: tuple[int | None, str], halted: bool) -> None:
    stamp, action = scalp
    sell = False
    if stamp == row["next_close"] and 0 <= now - stamp <= _MAX_SIGNAL_AGE_MS:
        row["next_close"] += _BAR
        sell = action == "SELL"
    gap = now - row["last_ms"] > _GAP or now - row["next_close"] > _MAX_SIGNAL_AGE_MS
    row["last_ms"] = now
    size, net, stopped = _mark(row, book)
    for minutes in _MINUTES:
        arm = row[minutes]
        due = row["opened_ms"] + int(minutes) * 60_000
        # This independent fixed-hold mark can still be measured after a strategy exit.
        if arm["fixed_status"] == "waiting" and now >= due:
            if now > due + TIME_CHECK_GRACE_SECONDS * 1000:
                arm.update(fixed_status="missing")
            elif net is not None:
                arm.update(fixed_status="closed", fixed_ms=now, fixed_net_usdt=str(net))
        if arm["status"] not in {"waiting", "holding"}:
            continue
        if gap:
            arm.update(status="missing", reason="Kutipan atau candle 5 menit terputus.")
            continue
        trigger = arm.get("pending")
        if halted:
            trigger = "Batas rugi harian live tercapai."
        elif stopped:
            trigger = "Stop-loss tercapai."
        elif sell:
            trigger = "Sinyal SELL SMA 9/21."
        elif not trigger and arm["status"] == "waiting":
            if arm["fixed_status"] == "missing":
                arm.update(status="missing", reason="Volume bid tidak cukup saat pemeriksaan.")
                continue
            if arm["fixed_ms"] == now:
                if net < 0:
                    trigger = f"Rugi setelah biaya pada menit ke-{minutes}."
                else:
                    arm.update(status="holding", reason="Sudah impas atau untung. Menunggu SELL.")
        if trigger:
            if net is None:
                arm.update(pending=trigger, reason="Menunggu volume bid yang cukup.")
            else:
                arm.update(status="settling", exit_ms=now, reason=trigger, bid=str(book.bid),
                           quantity_btc=str(size), shadow_net_usdt=str(net))


def _match(row: dict, buy: sqlite3.Row, sales: list, now: int) -> None:
    if row["actual_ms"] is None:
        outcome = _closed_outcome(buy, sales, now)
        if outcome is None:
            return
        sold = sum((Decimal(s["executed_qty"]) for s in sales), _ZERO)
        row.update(actual_ms=sales[-1]["last_fill_ms"], actual_net_usdt=str(outcome.net_usdt),
                   actual_quantity_btc=str(sold))
    for m in _MINUTES:
        arm = row[m]
        if arm["status"] != "settling" or arm["exit_ms"] is None:
            continue
        if Decimal(arm["quantity_btc"]) != Decimal(row["actual_quantity_btc"]):
            arm.update(status="unmatched", reason="Jumlah BTC SELL berbeda.")
        else:
            delta = Decimal(arm["shadow_net_usdt"]) - Decimal(row["actual_net_usdt"])
            arm.update(status="matched", delta_net_usdt=str(delta))


def observe(
    db: sqlite3.Connection, live: LiveStore, started_ms: int, now: int, book: MarketSnapshot,
    scalp: tuple[int | None, str], fee: Decimal, stop_loss: Decimal, daily_halted: bool,
) -> None:
    if (now < started_ms or book.quote_expires_ms is None or now >= book.quote_expires_ms
            or not book.bid.is_finite() or book.bid <= 0):
        return
    finished = {r[0] for r in db.execute("SELECT signal_ms FROM live_time_shadow WHERE done=1")}
    for buy, *sales in _positions(live, started_ms, now, finished).values():
        if buy["side"] != "BUY":
            continue
        signal = buy["signal_ms"]
        saved = db.execute("SELECT result FROM live_time_shadow WHERE signal_ms=?", (signal,)).fetchone()
        row = json.loads(saved[0]) if saved else _new(signal)
        if now <= row.get("last_ms", 0):
            continue
        amounts = _confirmed_amounts(buy, now)
        if amounts:
            if row["opened_ms"] is None:
                _start(row, buy["last_fill_ms"], amounts, live, bool(sales), fee, stop_loss)
            _tick(row, now, book, scalp, daily_halted)
            _match(row, buy, sales, now)
        done = row["actual_ms"] is not None and all(
            row[m]["fixed_status"] != "waiting" and row[m]["status"] in {"matched", "unmatched", "missing"}
            for m in _MINUTES
        )
        db.execute(
            """INSERT INTO live_time_shadow VALUES (?,?,?) ON CONFLICT(signal_ms) DO UPDATE SET
               done=excluded.done,result=excluded.result WHERE live_time_shadow.done=0""",
            (signal, int(done), json.dumps(row, allow_nan=False)),
        )


def _summary(rows: list, m: str) -> dict:
    matched = [r for r in rows if r[m]["status"] == "matched"]
    deltas = [Decimal(r[m]["delta_net_usdt"]) for r in matched]
    return {
        "matched": len(matched), "better": sum(d > 0 for d in deltas),
        "worse": sum(d < 0 for d in deltas), "tied": sum(d == 0 for d in deltas),
        "actual_net_usdt": str(sum(Decimal(r["actual_net_usdt"]) for r in matched)) if matched else None,
        "shadow_net_usdt": str(sum(Decimal(r[m]["shadow_net_usdt"]) for r in matched)) if matched else None,
        "delta_net_usdt": str(sum(deltas)) if matched else None,
    }


def report(db: sqlite3.Connection) -> dict:
    rows = [json.loads(r[0]) for r in db.execute("SELECT result FROM live_time_shadow ORDER BY signal_ms DESC")]
    fields = ("signal_ms", "opened_ms", "actual_ms", "actual_net_usdt", "actual_quantity_btc", *_MINUTES)
    return {
        "positions": len(rows), "arms": {m: _summary(rows, m) for m in _MINUTES},
        "rows": [{k: row[k] for k in fields} for row in rows[:20]],
    }
