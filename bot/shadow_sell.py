"""Compare the first executable target bid with the real, settled scalp exit."""

import json
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from .live_store import SCALPING_DUST_FRACTION, SCALPING_DUST_MAX_USDT, LiveStore
from .live_worker import FEE_RESERVE
from .scalping_ai_live_data import _closed_outcome, _confirmed_amounts
from .sell_timing import _FILE as AUDIT_FILE, _GAP_MS, _Bid, _load_quotes


ZERO = Decimal(0)
TARGET = Decimal("0.002")
SCHEMA = """
CREATE TABLE IF NOT EXISTS shadow_sell (
    signal_ms INTEGER PRIMARY KEY,
    closed_ms INTEGER,
    result TEXT NOT NULL
);
"""


def _positions(live: LiveStore, started: int, now: int, finished: set[int]) -> dict:
    # Keep the same fill verification and cost allocation as the pilot's training labels.
    with closing(live._connect(read_only=True)) as source:
        rows = source.execute(
            """
            SELECT o.*, tag.buy_client_id, tag.signal_ms, tag.observed_ms, tag.features_json,
                   tag.settled_ms, t.sent_ms, t.last_fill_ms, t.signal_ms AS trace_signal_ms,
                   COALESCE(d.finalized = 0, 0) AS fee_pending, b.signal_ms AS buy_signal
            FROM live_scalping_orders tag JOIN live_orders o USING (client_id)
            JOIN live_scalping_orders b ON b.client_id = tag.buy_client_id
            LEFT JOIN live_order_execution t ON t.client_id = o.client_id
            LEFT JOIN live_buy_fee_deferrals d ON d.client_id = tag.buy_client_id
            WHERE b.observed_ms >= ? AND o.created_ms < ? AND CAST(o.executed_qty AS NUMERIC) > 0
            ORDER BY o.candle_close
            """, (started, now),
        ).fetchall()
    positions = {}
    for row in rows:
        if row["buy_signal"] not in finished:
            positions.setdefault(row["buy_client_id"], []).append(row)
    return positions


def _quantity(bid: _Bid, gross: Decimal, received: Decimal) -> Decimal:
    # The audit already applied lot filters, the fee reserve and the actual balance.
    # Limit inherited dust to exactly the pilot's allowance, without looking at its future SELL.
    allowance = min(gross * SCALPING_DUST_FRACTION, SCALPING_DUST_MAX_USDT / bid.bid)
    maximum = min(bid.sellable, (received + allowance) / (1 + FEE_RESERVE))
    if maximum < bid.min_qty:
        return ZERO
    if bid.step:
        maximum -= (maximum - bid.min_qty) % bid.step
    return maximum if bid.executable(maximum) else ZERO


def _compare(buy: sqlite3.Row, sales: list, quotes: list[_Bid], now: int,
             target: Decimal, fee: Decimal, slip: Decimal) -> dict | None:
    amounts = _confirmed_amounts(buy, now)
    if amounts is None or buy["side"] != "BUY":
        return None
    gross, quote, base_fee, quote_fee = amounts
    received = gross - base_fee
    outcome = _closed_outcome(buy, sales, now)
    end = sales[0]["created_ms"] if sales else now
    opened = buy["last_fill_ms"]
    previous = opened
    coverage = True
    samples = 0
    sizes = set()
    hit = None
    for bid in quotes:
        if not max(opened, buy["settled_ms"]) <= bid.observed_ms < end:
            continue
        coverage &= bid.observed_ms - previous <= _GAP_MS
        previous = bid.observed_ms
        size = _quantity(bid, gross, received)
        if not size:
            continue
        samples += 1
        sizes.add(size)
        # Attribute only the BTC acquired by this pilot, excluding rolled-in dust.
        own = min(size, received)
        basis = (quote + quote_fee) * (own / received)
        proceeds = own * bid.bid * (1 - fee)
        if proceeds - basis >= target:
            hit = (bid, size, proceeds - basis, proceeds * (1 - slip) - basis)
            break
    if not hit:
        coverage &= end - previous <= _GAP_MS
    row = {
        "opened_ms": opened, "closed_ms": None, "samples": samples,
        "target_ms": None, "bid": None, "quantity_btc": None,
        "shadow_net_usdt": None, "stressed_net_usdt": None, "actual_net_usdt": None,
        "delta_net_usdt": None, "status": "open", "coverage": bool(samples and coverage),
    }
    if hit:
        bid, size, net, stressed = hit
        row.update(target_ms=bid.observed_ms, bid=str(bid.bid), quantity_btc=str(size),
                   shadow_net_usdt=str(net), stressed_net_usdt=str(stressed), status="triggered")
    if outcome is None:
        return row

    actual = outcome.net_usdt
    sold = sum((Decimal(sale["executed_qty"]) for sale in sales), ZERO)
    row.update(closed_ms=outcome.closed_ms, sold_ms=sales[-1]["last_fill_ms"],
               actual_net_usdt=str(actual), actual_quantity_btc=str(sold))
    if not row["coverage"]:
        row["status"] = "missing"
    elif sold not in ({hit[1]} if hit else sizes):
        row["status"] = "unmatched"
    elif hit:
        row.update(status="matched", delta_net_usdt=str(hit[2] - actual))
    else:
        # The alternative kept the original exit. Never impute a tie across a quote outage.
        row.update(status="fallback", quantity_btc=str(sold), shadow_net_usdt=str(actual), delta_net_usdt="0")
    return row


def observe_sell(db: sqlite3.Connection, live: LiveStore, directory: Path,
                 settings: sqlite3.Row, now: int) -> str:
    path = directory / AUDIT_FILE
    if not path.is_file():
        return "unavailable"
    finished = {r[0] for r in db.execute("SELECT signal_ms FROM shadow_sell WHERE closed_ms IS NOT NULL")}
    positions = _positions(live, settings["started_ms"], now, finished)
    monitor, quotes, _ = _load_quotes(path, set(positions))
    status = "waiting"
    for anchor, (buy, *sales) in positions.items():
        row = _compare(buy, sales, quotes.get(anchor, []), now, Decimal(settings["target_usdt"]),
                       Decimal(settings["fee_bps"]) / 10000, Decimal(settings["slippage_bps"]) / 10000)
        if row is not None:
            db.execute(
                """INSERT INTO shadow_sell VALUES (?, ?, ?)
                   ON CONFLICT(signal_ms) DO UPDATE SET closed_ms=excluded.closed_ms, result=excluded.result
                   WHERE shadow_sell.closed_ms IS NULL""",
                (buy["signal_ms"], row["closed_ms"], json.dumps(row, allow_nan=False)),
            )
        if row is None or sales and not row["closed_ms"]:
            status = "settling"
        elif not row["closed_ms"]:
            status = "sampling"
    if now - monitor["last_poll_ms"] > _GAP_MS:
        return "stale"
    if monitor["status"] in ("quote_unavailable", "settling"):
        return monitor["status"]
    return status


def sell_report(db: sqlite3.Connection) -> dict:
    rows = [json.loads(row[0]) for row in db.execute("SELECT result FROM shadow_sell ORDER BY signal_ms DESC")]
    matched = [row for row in rows if row["delta_net_usdt"] is not None]
    deltas = [Decimal(row["delta_net_usdt"]) for row in matched]

    def total(key):
        return str(sum((Decimal(row[key]) for row in matched), ZERO)) if matched else None

    return {
        "positions": len(rows), "matched": len(matched),
        "triggered": sum(row["target_ms"] is not None for row in rows),
        "better": sum(d > ZERO for d in deltas), "worse": sum(d < ZERO for d in deltas),
        "tied": sum(d == ZERO for d in deltas),
        **{key: total(key) for key in ("actual_net_usdt", "shadow_net_usdt", "delta_net_usdt")},
        "rows": rows[:20],
    }
