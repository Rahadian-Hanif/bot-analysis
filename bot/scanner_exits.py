"""Observe a faster exit for each actual paper fill of the eight-market surge scanner."""

import json
import sqlite3
from decimal import Decimal

from .adaptive_strategy import liquidation_net
from .forward_paper import ForwardConfig
from .live_exchange import MarketSnapshot
from .live_worker import FEE_RESERVE, _size
from .scanner_strategy import Portfolio


TARGET = Decimal("0.002")
SCHEMA = """
CREATE TABLE IF NOT EXISTS exit_trial (
    id INTEGER PRIMARY KEY CHECK(id=1),
    started_ms INTEGER NOT NULL,
    target TEXT NOT NULL,
    previous_signals INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS exit_pairs (
    opened_ms INTEGER PRIMARY KEY,
    closed_ms INTEGER,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS exit_quotes (
    opened_ms INTEGER NOT NULL REFERENCES exit_pairs(opened_ms),
    observed_ms INTEGER NOT NULL,
    bid TEXT NOT NULL,
    bid_quantity TEXT NOT NULL,
    PRIMARY KEY (opened_ms, observed_ms)
);
"""


def _new_trade(buy: dict) -> dict:
    return {
        "market": buy["market"], "opened_ms": buy["observed_ms"],
        "buy_price": buy["price"], "quantity": buy["quantity"],
        "current_ms": None, "current_price": None, "current_reason": None, "current_net_usdt": None,
        "fast_ms": None, "fast_price": None, "fast_reason": None, "fast_net_usdt": None,
        "current_quantity": "0", "fast_quantity": None, "gross": "0", "realized": "0",
        "delta_net_usdt": None,
    }


def _record_sell(trade: dict, sell: dict, closed: bool) -> None:
    # A SELL can leave a tradable remainder. Compare only completed positions.
    quantity = Decimal(sell["quantity"])
    sold = Decimal(trade["current_quantity"]) + quantity
    gross = Decimal(trade["gross"]) + quantity * Decimal(sell["price"])
    net = Decimal(trade["realized"]) + Decimal(sell["realized_usdt"])
    trade.update(current_quantity=str(sold), gross=str(gross), realized=str(net))
    if not closed:
        return
    trade.update(
        current_ms=sell["observed_ms"], current_price=str(gross / sold),
        current_reason=sell["reason"], current_net_usdt=str(net),
    )
    if trade["fast_ms"] is None:
        for field in ("ms", "price", "reason", "net_usdt", "quantity"):
            trade["fast_" + field] = trade["current_" + field]
    if Decimal(trade["fast_quantity"]) == sold:
        trade["delta_net_usdt"] = str(Decimal(trade["fast_net_usdt"]) - net)


def observe_exits(
    db: sqlite3.Connection, config: ForwardConfig, now: int, books: dict[str, MarketSnapshot],
    wallet: Portfolio, previous_signals: int, events: list[dict],
) -> None:
    """Only read the surge portfolio, never release its slot or advance a second BUY policy."""
    trial = db.execute("SELECT target FROM exit_trial").fetchone()
    if trial is None:
        db.execute("INSERT INTO exit_trial VALUES(1,?,?,?)", (now, str(TARGET), previous_signals))
    target = Decimal(trial["target"]) if trial else TARGET
    fill = next((e for e in events if e["action"] in ("BUY", "SELL")), None)
    if fill and fill["action"] == "BUY":
        db.execute("INSERT INTO exit_pairs VALUES(?,NULL,?)", (now, json.dumps(_new_trade(fill))))
        return
    if not fill and not wallet.open_market:
        return
    active = db.execute("SELECT data FROM exit_pairs WHERE closed_ms IS NULL").fetchone()
    if not active:
        # A position opened before this comparison began is never backfilled.
        return
    trade = json.loads(active["data"])
    book = books.get(trade["market"])
    if book is None:
        return
    # books contains only validated, unexpired scanner quotes. Keep executable depth for audits.
    db.execute(
        "INSERT INTO exit_quotes VALUES(?,?,?,?)",
        (trade["opened_ms"], now, str(book.bid), str(book.bid_quantity)),
    )
    if fill:
        _record_sell(trade, fill, wallet.open_market is None)
    elif trade["fast_ms"] is None and not Decimal(trade["current_quantity"]) and not wallet.arm.pending_exit:
        lot = wallet.arm.portfolio
        net = liquidation_net(lot, book, config.fee_rate)
        if net is None or net < target:
            return
        quantity = _size(lot.btc / (1 + FEE_RESERVE), book.bid, book)
        if _size((lot.btc - quantity) / (1 + FEE_RESERVE), book.bid, book):
            return
        trade.update(
            fast_ms=now, fast_price=str(book.bid), fast_quantity=str(quantity), fast_net_usdt=str(net),
            fast_reason=f"Target bersih {str(target).replace('.', ',')} USDT tercapai.",
        )
    else:
        return
    db.execute(
        "UPDATE exit_pairs SET data=?, closed_ms=? WHERE opened_ms=?",
        (json.dumps(trade), trade["current_ms"], trade["opened_ms"]),
    )


def _summary(completed: list[dict], name: str) -> dict:
    nets = [Decimal(t[name + "_net_usdt"]) for t in completed]
    duration = sum(t[name + "_ms"] - t["opened_ms"] for t in completed)
    return {
        "net_usdt": str(sum(nets)) if nets else None,
        "wins": sum(n > 0 for n in nets),
        "avg_hold_seconds": duration / (1000 * len(nets)) if nets else None,
    }


def exit_report(
    db: sqlite3.Connection, config: ForwardConfig, observed_ms: int, status: str, buy_signals: int,
) -> dict | None:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='exit_trial'").fetchone():
        return None
    trial = db.execute("SELECT * FROM exit_trial").fetchone()
    if trial is None:
        return None
    trades = [json.loads(r[0]) for r in db.execute("SELECT data FROM exit_pairs ORDER BY opened_ms DESC")]
    completed = [t for t in trades if t["delta_net_usdt"] is not None]
    deltas = [Decimal(t["delta_net_usdt"]) for t in completed]
    return {
        "started_ms": trial["started_ms"], "ends_ms": config.ends_ms,
        "last_observed_ms": observed_ms, "status": status, "target_usdt": trial["target"],
        "buy_signals": buy_signals - trial["previous_signals"], "buys": len(trades),
        "completed": len(completed), "unmatched": sum(t["current_ms"] is not None for t in trades) - len(completed),
        "early_exits": sum(t["fast_ms"] < t["current_ms"] for t in completed),
        "better": sum(d > 0 for d in deltas), "worse": sum(d < 0 for d in deltas), "tied": deltas.count(0),
        "delta_net_usdt": str(sum(deltas)) if deltas else None,
        "current": _summary(completed, "current"), "fast": _summary(completed, "fast"),
        "trades": trades,
    }
