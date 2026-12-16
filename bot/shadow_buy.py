"""Follow each rejected BTC crossing independently, without booking a portfolio fill."""

import json
import sqlite3
from dataclasses import replace
from decimal import Decimal

from .adaptive_strategy import Arm
from .exit_policy import MINUTES, advance_exit
from .forward_paper import ForwardConfig, _INITIAL_CASH, _json
from .live_exchange import MarketSnapshot
from .live_worker import FEE_RESERVE, _size
from .scalping_store import QUOTE_INTERVAL_SECONDS


_GRACE = 3 * QUOTE_INTERVAL_SECONDS * 1000
_SCHEMA = """
CREATE TABLE IF NOT EXISTS shadow_buys (
    signal_ms INTEGER PRIMARY KEY,
    entered INTEGER NOT NULL,
    result TEXT NOT NULL,
    pending TEXT
);
"""


def _outcome(status: str, reason: str = "", *, at: int | None = None, net: Decimal | None = None,
             bid: Decimal | None = None) -> dict:
    return {
        "status": status, "at_ms": at, "reason": reason,
        "net_usdt": str(net) if net is not None else None, "bid": str(bid) if bid is not None else None,
    }


def _mark(pending: dict, book: MarketSnapshot, fee: Decimal) -> Decimal | None:
    # Match the dashboard equity convention. Require depth for the sellable lot,
    # mark the small unsellable residual to the same bid less estimated exit fee.
    btc = Decimal(pending["btc"])
    lot = _size(btc / (1 + FEE_RESERVE), book.bid, book)
    if not lot or book.bid_quantity is None or book.bid_quantity < lot:
        return None
    return btc * book.bid * (1 - fee) - Decimal(pending["cost"])


def _sample(row: dict, pending: dict, book: MarketSnapshot, observed: int, fee: Decimal) -> Decimal | None:
    net = _mark(pending, book, fee)
    if net is not None and observed <= row["observed_ms"] + max(MINUTES) * 60_000:
        row["samples"] += 1
        if row["best_net_usdt"] is None or net > Decimal(row["best_net_usdt"]):
            row.update(best_net_usdt=str(net), best_ms=observed, best_bid=str(book.bid))
    return net


def open_shadow(
    db: sqlite3.Connection, config: ForwardConfig, book: MarketSnapshot, observed: int,
    signal_ms: int, rejected: list[dict],
) -> None:
    # A single counterfactual for the entire cohort. Ignore strategy selection,
    # existing inventory, daily BUY count and the entry cost filter only here.
    # The original ask, depth, lot limits and immediate protective checks remain.
    seed = Arm()
    hypothetical = replace(config, max_rise_bps=Decimal("1000000"))
    event = advance_exit(seed, (max(MINUTES), "strict", False, False), hypothetical,
                         book, observed, signal_ms, "BUY", None, None, True)
    entered = bool(event and event["action"] == "BUY")
    reason = None if entered else (event["reason"] if event else "Sinyal sudah lewat.")
    row = {
        "signal_ms": signal_ms, "observed_ms": observed, "ask": str(book.ask),
        "skipped": len(rejected), "reason": rejected[0]["reason"],
        "entered": entered, "entry_block": reason, "quantity_btc": event["quantity"] if entered else None,
        "samples": 0, "best_net_usdt": None, "best_ms": None, "best_bid": None, "results": [],
    }
    pending = None
    if entered:
        pending = {
            "btc": str(seed.portfolio.btc), "cost": str(seed.portfolio.cost),
            "last_ms": observed, "arms": {},
        }
        _sample(row, pending, book, observed, config.fee_rate)
    for minutes in MINUTES:
        result = {"hold_minutes": minutes}
        for mode in ("fixed", "sma", "adaptive"):
            result[mode] = _outcome("pending") if entered else _outcome("blocked", reason)
            if entered and mode != "fixed":
                pending["arms"][f"{minutes}-{mode}"] = _json(seed)
        row["results"].append(result)
    db.execute("INSERT INTO shadow_buys VALUES(?,?,?,?)",
               (signal_ms, int(entered), json.dumps(row), json.dumps(pending) if entered else None))


def _step(
    row: dict, pending: dict, config: ForwardConfig, book: MarketSnapshot, observed: int,
    signal_ms: int | None, signal: str, trend_up: bool | None, deadlines: list[int],
) -> bool:
    gap = observed - pending["last_ms"] > _GRACE
    pending["last_ms"] = observed
    net = _sample(row, pending, book, observed, config.fee_rate)
    for result in row["results"]:
        minutes = result["hold_minutes"]
        due = row["observed_ms"] + minutes * 60_000
        if result["fixed"]["status"] == "pending":
            if observed > due + _GRACE:
                result["fixed"] = _outcome("missing", "Bid dengan volume cukup tidak tersedia saat jatuh tempo.")
            elif observed >= due and net is not None:
                result["fixed"] = _outcome("closed", "Durasi penuh.", at=observed, net=net, bid=book.bid)
            elif due > observed:
                deadlines.append(due)
        for mode in ("sma", "adaptive"):
            key = f"{minutes}-{mode}"
            if key not in pending["arms"]:
                continue
            if gap:
                result[mode] = _outcome("missing", "Jeda kutipan melebihi 45 detik sebelum SELL.")
                del pending["arms"][key]
                continue
            arm = Arm.decode(pending["arms"][key])
            # No re-entry or overlap within this one hypothetical position.
            event = advance_exit(
                arm, (minutes, "strict", False, mode == "adaptive"), config, book, observed,
                signal_ms, "SELL" if signal == "SELL" else "HOLD", None, None, trend_up,
            )
            if arm.opened_ms is None:
                result[mode] = _outcome("closed", event["reason"], at=observed,
                                        net=arm.portfolio.equity - _INITIAL_CASH, bid=book.bid)
                del pending["arms"][key]
            else:
                pending["arms"][key] = _json(arm)
                if arm.defer_until_ms and arm.defer_until_ms > observed:
                    deadlines.append(arm.defer_until_ms)
    return bool(pending["arms"] or any(item["fixed"]["status"] == "pending" for item in row["results"]))


def update_shadows(
    db: sqlite3.Connection, config: ForwardConfig, book: MarketSnapshot, observed: int,
    signal_ms: int | None, signal: str, trend_up: bool | None,
) -> list[int]:
    deadlines = []
    rows = db.execute("SELECT signal_ms,result,pending FROM shadow_buys WHERE pending IS NOT NULL").fetchall()
    for target, data, state in rows:
        row, pending = json.loads(data), json.loads(state)
        active = _step(row, pending, config, book, observed, signal_ms, signal, trend_up, deadlines)
        db.execute("UPDATE shadow_buys SET result=?,pending=? WHERE signal_ms=?",
                   (json.dumps(row), json.dumps(pending) if active else None, target))
    return deadlines


def shadow_report(db: sqlite3.Connection, ended: bool) -> dict:
    total, entered, outstanding = db.execute(
        "SELECT COUNT(*),COALESCE(SUM(entered),0),COUNT(pending) FROM shadow_buys"
    ).fetchone()
    rows = [json.loads(r[0]) for r in db.execute(
        "SELECT result FROM shadow_buys ORDER BY signal_ms DESC LIMIT 20"
    )]
    if ended:
        for row in rows:
            for result in row["results"]:
                for mode in ("fixed", "sma", "adaptive"):
                    if result[mode]["status"] == "pending":
                        result[mode] = _outcome("missing", "Periode berakhir sebelum harga keluar tersedia.")
    return {"total": total, "entered": entered, "outstanding": outstanding, "rows": rows}
