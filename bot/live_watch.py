"""Observe BTC pilot activity from a read-only ledger and a separate public market feed."""

import asyncio
import logging
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import httpx

from . import live_time_shadow, watch_decisions
from .aggressive_paper_market import PaperMarkets
from .config import Settings
from .live_exchange import MarketSnapshot, VenueError
from .live_store import LiveStore, live_database_path
from .live_watch_risk import effective_limits, risk_report
from .live_worker import JAKARTA
from .quote_paper import _MARKET, _now_ms
from .research import research_directory
from .scalping_paper import _SignalFeed, _expected_close
from .scalping_store import QUOTE_INTERVAL_SECONDS


logger = logging.getLogger(__name__)
_FILE = "live-watch.db"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS watch (
    id INTEGER PRIMARY KEY CHECK(id=1), started_ms INTEGER NOT NULL,
    last_poll_ms INTEGER, bid TEXT
);
""" + watch_decisions.SCHEMA + live_time_shadow.SCHEMA


def initialize(directory: Path, live: LiveStore, now: int) -> int:
    path = directory / _FILE
    if path.resolve() == live.path.resolve():
        raise ValueError("Live monitoring requires a separate research database.")
    directory.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
        saved = db.execute("SELECT started_ms FROM watch WHERE id=1").fetchone()
        if saved:
            return saved[0]
        db.execute("INSERT INTO watch (id,started_ms) VALUES(1,?)", (now,))
        try:
            watch_decisions.seed(db, directory, now)
        except sqlite3.Error as error:
            logger.warning("Prior market context unavailable (%s)", type(error).__name__)
        return now


def _guard(live: LiveStore, settings: Settings, state, now: int, halted: bool) -> str | None:
    limits = effective_limits(state, settings)
    if not state.enabled or state.buy_paused or not limits["pilot"]:
        return "BUY pilot tidak aktif saat pemantauan."
    if halted:
        return "Batas rugi harian tercapai."
    if not state.heartbeat_ms or now - state.heartbeat_ms > 3 * QUOTE_INTERVAL_SECONDS * 1000:
        return "Kabar terakhir dari worker sudah terlambat."
    if live.pending_order():
        return "Ada order yang masih menunggu konfirmasi."
    if live.daily_buy_orders(now) >= limits["max_daily_buy_orders"]:
        return "Kuota BUY harian sudah terpakai."
    return None


def observe(
    directory: Path, live: LiveStore, settings: Settings, now: int, book: MarketSnapshot,
    scalp: tuple[int | None, str], trend_up: bool | None, block: str | None,
) -> None:
    if book.quote_expires_ms is None or now >= book.quote_expires_ms:
        return
    if (not book.bid.is_finite() or not book.ask.is_finite() or not 0 < book.bid <= book.ask
            or any(q is None or not q.is_finite() or q < 0 for q in (book.ask_quantity, book.bid_quantity))):
        raise ValueError("Invalid public BTC quote or depth.")
    state = live.snapshot()
    halted = state.daily_halted and state.day == datetime.fromtimestamp(now / 1000, JAKARTA).date().isoformat()
    guard = _guard(live, settings, state, now, halted) if scalp[1] == "BUY" else None
    with closing(sqlite3.connect(directory / _FILE)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        start, last = db.execute("SELECT started_ms,last_poll_ms FROM watch WHERE id=1").fetchone()
        if now < start or last is not None and now <= last:
            return
        watch_decisions.observe(db, start, now, scalp, trend_up, block, guard)
        live_time_shadow.observe(db, live, start, now, book, scalp, settings.live_fee_rate,
                                 settings.stop_loss, halted)
        db.execute("UPDATE watch SET last_poll_ms=?,bid=? WHERE id=1", (now, str(book.bid)))


def read_watch_report(
    live: LiveStore, settings: Settings, directory: Path | None = None, *, now_ms: int | None = None,
) -> dict:
    now = _now_ms() if now_ms is None else now_ms
    path = (directory or research_directory()) / _FILE
    start = last = bid = tracker = exits = None
    status = "waiting"
    if path.is_file():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            start, last, price = db.execute("SELECT started_ms,last_poll_ms,bid FROM watch WHERE id=1").fetchone()
            bid = Decimal(price) if price else None
            tracker = watch_decisions.report(db, live, now)
            exits = live_time_shadow.report(db)
        if not 0 <= now - (last or start) <= 3 * QUOTE_INTERVAL_SECONDS * 1000:
            status = "stale"
        elif last:
            status = "running"
    return {
        "risk": risk_report(live, settings, now, bid=bid, quote_ms=last),
        "status": status, "started_ms": start, "last_poll_ms": last, "tracker": tracker, "exits": exits,
    }


async def run() -> None:
    directory, live = research_directory(), LiveStore(live_database_path())
    settings = Settings.from_env()
    started = await asyncio.to_thread(initialize, directory, live, _now_ms())
    logger.info("Read-only BTC pilot watch started at %d", started)
    feed, books = _SignalFeed(), PaperMarkets()
    async with httpx.AsyncClient(timeout=8, trust_env=False, follow_redirects=False) as client:
        while True:
            tick = time.monotonic()
            retry = None
            try:
                await feed.refresh(client, _now_ms())
                book = await books.quote(client, _MARKET)
                now = _now_ms()
                _, scalp, block = feed.signals(now, started)
                trend = feed.confirmed.get("15m")
                up = None
                if trend and trend[0] == _expected_close(now, "15m"):
                    up = trend[1].fast_ma_value > trend[1].slow_ma_value
                await asyncio.to_thread(observe, directory, live, settings, now, book, scalp, up, block)
            except VenueError as error:
                retry = error.retry_after
                logger.warning("Public observation delayed (%s)", type(error).__name__)
            except (OSError, ValueError, ArithmeticError, sqlite3.Error, httpx.HTTPError) as error:
                logger.warning("BTC pilot monitoring delayed (%s)", type(error).__name__)
            await asyncio.sleep(max(1, QUOTE_INTERVAL_SECONDS - (time.monotonic() - tick), retry or 0))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
