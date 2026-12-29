"""Observer service. Its only writable mount is a private diagnostics volume."""

import asyncio
import json
import logging
import sqlite3
from contextlib import closing
from dataclasses import replace
from decimal import Decimal

from .buy_diagnostics import Observations, _ro, database
from .diagnostic_quotes import QuoteFeed
from .forward_paper import _read_configuration
from .missed_learning import refresh
from .momentum_learning import refresh_momentum
from .parallel_scoring import score_rows
from .quote_paper import _now_ms
from .research import research_directory

logger = logging.getLogger(__name__)


def _failure(exc):
    return getattr(exc, "sqlite_errorname", None) or type(exc).__name__


def _next_snapshot(directory, last, now):
    # Never acquire a write transaction in the scanner or keep a read transaction
    # open during scoring. Even if this process stops, the trading path is unchanged.
    with closing(_ro(directory / "combined-signals.db")) as db:
        row = db.execute("SELECT observed_ms,payload FROM snapshot WHERE id=1 AND observed_ms>?", (last,)).fetchone()
    if not row or not 0 <= now - row[0] <= 25_000:
        return None
    raw = json.loads(row[1])
    if (raw.get("mode") != "combined" or row[0] != raw.get("last_observed_ms")
            or not raw["started_ms"] <= row[0] < raw["ends_ms"]):
        return None
    with closing(_ro(directory / "full-scanner.db")) as db:
        cfg = _read_configuration(db.execute("SELECT config FROM trial WHERE id=1").fetchone()[0])
    if cfg.started_ms != raw["started_ms"] or cfg.ends_ms != raw["ends_ms"]:
        return None
    return cfg, raw


def _ingest(store, directory, last, now):
    packet = _next_snapshot(directory, last, now)
    if packet is None:
        return None
    config, snapshot = packet
    rows = score_rows(directory, snapshot, config)
    stamp = snapshot["last_observed_ms"]
    store.record(config, stamp, rows, directory, momentum=snapshot.get("coverage", {}).get("momentum"))
    return stamp, rows


def _quotes(feed, stamp, rows, now):
    books = {key: (*value, "stream") for key, value in feed.books(now).items()}
    if not 0 <= now - stamp < 10_000:
        return books
    # Type 3 has no matching market stream. Use the scanner's fresh public
    # book only while it still follows this market, never a candle close.
    for row in rows:
        if row.get("kind") != 3 or row.get("status") != "ready":
            continue
        name = row["market"]
        rules = feed.rules(name, 3)
        if rules is None:
            continue
        try:
            ask, bid = Decimal(row["ask"]), Decimal(row["bid"])
            depth = Decimal(str(row["bid_volume_usdt"]))
            if not (all(x.is_finite() for x in (ask, bid, depth)) and 0 < bid <= ask and depth > 0):
                continue
            book = replace(rules, bid=bid, ask=ask, bid_quantity=depth / bid, quote_expires_ms=stamp + 10_000)
            books[name, 3] = stamp, book, "scanner"
        except (ValueError, ArithmeticError, TypeError, KeyError):
            continue
    return books


async def _learn(store, directory):
    while True:
        try:
            await asyncio.to_thread(refresh, store, directory, _now_ms())
        except Exception as exc:
            # Diagnostics must continue to collect time-sensitive bids independently.
            logger.warning("Missed BUY learning delayed (%s)", _failure(exc))
        else:
            try:
                await asyncio.to_thread(refresh_momentum, store, directory, _now_ms())
            except Exception as exc:
                logger.warning("Momentum learning delayed (%s)", _failure(exc))
        await asyncio.sleep(10)


async def run():
    directory = research_directory()
    store = Observations(database())
    feed = QuoteFeed()
    last, rows = store.previous(), []
    stream = asyncio.create_task(feed.run())
    learning = asyncio.create_task(_learn(store, directory))
    try:
        while True:
            if stream.done():
                await stream
                raise RuntimeError("Market stream unexpectedly stopped")
            try:
                batch = await asyncio.to_thread(_ingest, store, directory, last, _now_ms())
                if batch:
                    last, rows = batch
            except (sqlite3.Error, OSError, ArithmeticError, ValueError, TypeError, KeyError) as exc:
                logger.warning("Snapshot unavailable (%s)", _failure(exc))
            try:
                stage = "watching"
                wanted = await asyncio.to_thread(store.watching, _now_ms())
                feed.set_markets(wanted)
                now = _now_ms()
                stage = "mark"
                await asyncio.to_thread(store.mark, now, _quotes(feed, last, rows, now))
            except (sqlite3.Error, OSError, ArithmeticError, ValueError, TypeError, KeyError) as exc:
                logger.warning("Observation delayed at %s (%s)", stage, _failure(exc))
            await asyncio.sleep(2)
    finally:
        stream.cancel()
        learning.cancel()
        await asyncio.gather(stream, learning, return_exceptions=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
