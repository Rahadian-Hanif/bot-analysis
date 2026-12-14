"""Observe public BTC bids and audit settled live SELLs without writing to the live ledger."""

import asyncio
import logging
import sqlite3
import time
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import httpx

from .forward_health import POLL_SECONDS
from .live_exchange import MarketSnapshot, VenueError, _BOOK_MAX_AGE_MS, read_public_market
from .live_journal import JournalFill, _amount
from .live_pnl_attribution import attribution_report
from .live_store import LiveStore, live_database_path
from .live_worker import FEE_RESERVE, _size
from .research import research_directory


_FILE = "sell-timing-audit.db"
_HISTORY_LIMIT = 30
_GAP_MS = 3 * POLL_SECONDS * 1000
_ESTIMATED_FEE = Decimal("0.004044")
_ZERO = Decimal(0)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS sell_timing_monitor (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    started_ms INTEGER NOT NULL,
    last_poll_ms INTEGER NOT NULL,
    last_quote_ms INTEGER,
    status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sell_timing_quotes (
    anchor TEXT NOT NULL,
    observed_ms INTEGER NOT NULL,
    bid TEXT NOT NULL,
    depth TEXT NOT NULL,
    sellable TEXT NOT NULL,
    min_qty TEXT NOT NULL,
    step TEXT NOT NULL,
    min_notional TEXT NOT NULL,
    PRIMARY KEY (anchor, observed_ms)
);
"""
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _Bid:
    observed_ms: int
    bid: Decimal
    depth: Decimal
    sellable: Decimal
    min_qty: Decimal
    step: Decimal
    min_notional: Decimal

    def executable(self, quantity: Decimal) -> bool:
        return (
            quantity > _ZERO and self.min_qty <= quantity <= min(self.depth, self.sellable)
            and (not self.step or (quantity - self.min_qty) % self.step == 0)
            and quantity * self.bid >= self.min_notional
        )


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _initialize(path: Path, now_ms: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=5)) as connection, connection:
        connection.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
        connection.execute(
            "INSERT OR IGNORE INTO sell_timing_monitor (id, started_ms, last_poll_ms, status) VALUES (1, ?, ?, 'idle')",
            (now_ms, now_ms),
        )


def _record(path: Path, now_ms: int, status: str, anchor: str | None = None, sample: _Bid | None = None) -> None:
    with closing(sqlite3.connect(path, timeout=5)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        if sample is not None and anchor is not None:
            connection.execute(
                "INSERT OR IGNORE INTO sell_timing_quotes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (anchor, sample.observed_ms, str(sample.bid), str(sample.depth), str(sample.sellable),
                 str(sample.min_qty), str(sample.step), str(sample.min_notional)),
            )
        connection.execute(
            """
            UPDATE sell_timing_monitor SET last_poll_ms = ?, status = ?,
                last_quote_ms = COALESCE(?, last_quote_ms)
            WHERE id = 1 AND last_poll_ms <= ?
            """,
            (now_ms, status, sample.observed_ms if sample else None, now_ms),
        )


def _settled(fills: list[JournalFill]) -> list[JournalFill]:
    return [fill for fill in fills if fill.has_execution and not fill.order.fee_accounting_pending]


def _tracked_position(store: LiveStore) -> tuple[str, tuple[JournalFill, Decimal, Decimal] | None]:
    state, raw = store.journal_snapshot()
    fills = [JournalFill(*row) for row in raw]
    if any(fill.order.status == "pending" or fill.order.fee_accounting_pending for fill in fills):
        return "settling", None
    trades = _settled(fills)
    if state.quantity <= _ZERO or not trades:
        return "idle", None
    return "sampling", (trades[-1], state.quantity, state.entry_cost)


def _bid_snapshot(market: MarketSnapshot, quantity: Decimal, now: int) -> _Bid | None:
    if market.quote_expires_ms is None or now >= market.quote_expires_ms or market.bid_quantity is None:
        raise VenueError("The public bid or its displayed volume is unavailable.")
    sellable = _size(quantity / (1 + FEE_RESERVE), market.bid, market)
    if not sellable:
        return None
    return _Bid(now, market.bid, market.bid_quantity, sellable, market.quantity_min, market.quantity_step,
                market.min_notional)


async def observe_once(client: httpx.AsyncClient, live: LiveStore, path: Path) -> None:
    status, before = await asyncio.to_thread(_tracked_position, live)
    if before is None:
        await asyncio.to_thread(_record, path, _now_ms(), status)
        return
    anchor, quantity, _ = before
    try:
        market = await read_public_market(client)
        observed = _now_ms()
        sample = _bid_snapshot(market, quantity, observed)
    except (VenueError, httpx.HTTPError):
        await asyncio.to_thread(_record, path, _now_ms(), "quote_unavailable")
        raise
    _, after = await asyncio.to_thread(_tracked_position, live)
    if before != after or market.quote_expires_ms - _BOOK_MAX_AGE_MS < anchor.displayed_ms:
        await asyncio.to_thread(_record, path, observed, "settling")
        return
    await asyncio.to_thread(
        _record, path, observed, "sampling" if sample else "dust",
        anchor.order.client_id, sample,
    )


def _load_quotes(path: Path, anchors: set[str]) -> tuple[dict, dict[str, list[_Bid]], int]:
    grouped: dict[str, list[_Bid]] = defaultdict(list)
    location = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(location, uri=True, timeout=5)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        monitor = dict(connection.execute("SELECT * FROM sell_timing_monitor WHERE id = 1").fetchone())
        count = connection.execute("SELECT COUNT(*) FROM sell_timing_quotes").fetchone()[0]
        if anchors:
            markers = ",".join("?" for _ in anchors)
            for anchor, observed, *values in connection.execute(
                f"SELECT * FROM sell_timing_quotes WHERE anchor IN ({markers}) ORDER BY observed_ms", sorted(anchors),
            ):
                grouped[anchor].append(_Bid(observed, *(Decimal(value) for value in values)))
    return monitor, grouped, count


def _score(
    anchor: JournalFill | None, samples: list[_Bid], until: int, quantity: Decimal,
    basis: Decimal | None, fee_rate: Decimal | None, actual: Decimal | None,
) -> dict:
    window = [bid for bid in samples if anchor is not None and anchor.displayed_ms <= bid.observed_ms < until]
    executable = [bid for bid in window if bid.executable(quantity)]
    best = max(executable, key=lambda bid: bid.bid, default=None) if basis is not None and fee_rate is not None else None
    estimate = best.bid * quantity * (1 - fee_rate) - basis if best is not None else None
    coverage = "none"
    if window:
        marks = [anchor.displayed_ms, *(bid.observed_ms for bid in window), until]
        partial = anchor.filled_ms is None or any(right - left > _GAP_MS for left, right in zip(marks, marks[1:]))
        coverage = "partial" if partial else "sampled"
    return {
        "best_net_usdt": _amount(estimate),
        "best_observed_ms": best.observed_ms if best else None,
        "best_bid_usdt": _amount(best.bid) if best else None,
        "best_bid_quantity_btc": _amount(best.depth) if best else None,
        "delta_usdt": _amount(estimate - actual) if estimate is not None and actual is not None else None,
        "sample_count": len(window), "executable_count": len(executable), "coverage": coverage,
        "first_observed_ms": window[0].observed_ms if window else None,
        "last_observed_ms": window[-1].observed_ms if window else None,
    }


def read_sell_timing_report(
    directory: Path | None = None, *, live_path: str | Path | None = None, now_ms: int | None = None,
) -> dict | None:
    path = (directory if directory is not None else research_directory()) / _FILE
    if not path.is_file():
        return None
    now = _now_ms() if now_ms is None else now_ms
    live = LiveStore(live_database_path() if live_path is None else live_path)
    state, raw_fills = live.journal_snapshot()
    fills = [JournalFill(*fill) for fill in raw_fills]
    pnl = attribution_report(state, fills, entry_spreads={}, now_ms=now, limit=_HISTORY_LIMIT)

    # Each inventory change starts a new comparable cost-basis window, including partial SELLs.
    previous = None
    sales = {}
    for fill in _settled(fills):
        if fill.order.side == "SELL":
            sales[fill.order.client_id] = (fill, previous)
        previous = fill
    anchors = set()
    for sale in pnl["sells"]:
        _, anchor = sales[sale["client_id"]]
        if anchor is not None:
            anchors.add(anchor.order.client_id)
    if previous is not None and state.quantity > _ZERO:
        anchors.add(previous.order.client_id)
    monitor, groups, captures = _load_quotes(path, anchors)
    status = monitor["status"] if now - monitor["last_poll_ms"] <= _GAP_MS else "stale"
    rows = []
    for sale in pnl["sells"]:
        fill, anchor = sales[sale["client_id"]]
        order = fill.order
        actual = Decimal(sale["net_pnl_usdt"]) if sale["net_pnl_usdt"] is not None else None
        basis = order.executed_quote - order.commission_quote - actual if actual is not None else None
        fee_rate = order.commission_quote / order.executed_quote if actual is not None and order.executed_quote else None
        samples = groups.get(anchor.order.client_id, []) if anchor else []
        rows.append({
            "status": "closed", "opened_ms": anchor.displayed_ms if anchor else None,
            "sell_ms": fill.displayed_ms, "sell_order_ms": order.created_ms, "reason": sale["reason"],
            "quantity_btc": _amount(order.executed_qty), "actual_realized_usdt": _amount(actual),
            **_score(anchor, samples, order.created_ms, order.executed_qty, basis, fee_rate, actual),
        })
    if previous is not None and state.quantity > _ZERO:
        samples = [
            bid for bid in groups.get(previous.order.client_id, [])
            if previous.displayed_ms <= bid.observed_ms < now
        ]
        if previous.order.side == "BUY" or samples:
            quantity = samples[-1].sellable if samples else _ZERO
            basis = state.entry_cost * quantity / state.quantity if quantity and pnl["consistent"] else None
            rows.insert(0, {
                "status": "open", "opened_ms": previous.displayed_ms, "sell_ms": None, "sell_order_ms": None,
                "reason": None, "quantity_btc": _amount(quantity) if quantity else None, "actual_realized_usdt": None,
                **_score(previous, samples, now, quantity, basis, _ESTIMATED_FEE, None),
            })
    matched = [row for row in rows if row["status"] == "closed" and row["best_net_usdt"] is not None]
    return {
        "market": "BTC/USDT", "status": status, "started_ms": monitor["started_ms"],
        "last_poll_ms": monitor["last_poll_ms"], "last_quote_ms": monitor["last_quote_ms"],
        "poll_seconds": POLL_SECONDS, "ledger_consistent": pnl["consistent"],
        "summary": {
            "settled_sells": len(pnl["sells"]), "audited_sells": len(matched),
            "positive_peaks": sum(Decimal(row["best_net_usdt"]) > _ZERO for row in matched),
            "capture_count": captures,
        },
        "rows": rows,
    }


async def run() -> None:
    live = LiveStore(live_database_path())
    path = research_directory() / _FILE
    if path.resolve() == live.path.resolve():
        raise ValueError("The sell timing audit needs a separate research database.")
    await asyncio.to_thread(_initialize, path, _now_ms())
    logger.info("BTC sell timing audit observes public quotes and the read-only live ledger")
    async with httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False) as client:
        while True:
            started = time.monotonic()
            delay = POLL_SECONDS
            try:
                await observe_once(client, live, path)
            except VenueError as error:
                delay = max(delay, error.retry_after or 0)
                logger.warning("BTC sell timing quote postponed (%s)", type(error).__name__)
            except (sqlite3.Error, OSError, ArithmeticError, ValueError, httpx.HTTPError) as error:
                logger.warning("BTC sell timing capture postponed (%s)", type(error).__name__)
            await asyncio.sleep(max(1, delay - (time.monotonic() - started)))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
