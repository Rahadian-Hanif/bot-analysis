"""Independent BTC monitoring. Only public market data and a read-only view of live activity."""

import asyncio
import json
import logging
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import httpx

from . import daily_equity, live_opportunity
from .adaptive_paper import AdaptiveFeed
from .aggressive_paper_market import PaperMarkets
from .config import Settings
from .live_exchange import MarketSnapshot, VenueError
from .live_store import LiveStore, live_database_path
from .live_watch_risk import effective_limits
from .live_worker import JAKARTA
from .market import Candle
from .quote_paper import _MARKET, _now_ms
from .research import research_directory
from .scalping_paper import _expected_close
from .scalping_store import QUOTE_INTERVAL_SECONDS
from .training_market import _load_cache, _read_window, _save_page, load_training_bars


logger = logging.getLogger(__name__)
_FILE = "live-insights.db"
_CACHE = "insights-btc-bars.db"
_ERRORS = (OSError, sqlite3.Error, ValueError, ArithmeticError, httpx.HTTPError)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS insights (
    id INTEGER PRIMARY KEY CHECK(id=1), started_ms INTEGER NOT NULL,
    observed_ms INTEGER, market TEXT, opportunity TEXT
);
""" + daily_equity.SCHEMA


def _midnight(now: int) -> int:
    local = datetime.fromtimestamp(now / 1000, JAKARTA)
    return int(local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()) * 1000


def initialize(directory: Path, live: LiveStore, now: int) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    if live.path.resolve() in {(directory / f).resolve() for f in (_FILE, _CACHE)}:
        raise ValueError("Insights require independent storage.")
    with closing(sqlite3.connect(directory / _FILE)) as db, db:
        db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
        db.execute("INSERT OR IGNORE INTO insights(id, started_ms) VALUES(1,?)", (now,))


def _seed_cache(directory: Path, start: int, end: int) -> None:
    # Read the available BTC archive once. Only the private cache can be extended.
    cache, source = directory / _CACHE, directory / "hold-btc-bars.db"
    if cache.exists() or not source.is_file():
        return
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        known = _read_window(db, start, end)
    _load_cache(cache, start, end)
    _save_page(cache, start, end, known)


async def _train(client: httpx.AsyncClient, directory: Path, end: int) -> live_opportunity.Model:
    start = end - live_opportunity.HISTORY_MS
    try:
        await asyncio.to_thread(_seed_cache, directory, start, end)
    except _ERRORS as error:
        logger.warning("Prior BTC archive unavailable (%s)", type(error).__name__)
    bars = await load_training_bars(client, directory / _CACHE, start, end)
    model = await asyncio.to_thread(live_opportunity.train, bars, end)
    logger.info("Loaded %d finalized BTC candles through %d", len(bars), end)
    return model


def observe(
    directory: Path, live: LiveStore, settings: Settings, now: int, book: MarketSnapshot,
    candles: list[Candle], model: live_opportunity.Model | None,
) -> None:
    with closing(sqlite3.connect(directory / _FILE)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        started, last = db.execute("SELECT started_ms,observed_ms FROM insights").fetchone()
        if now < started or last is not None and now <= last:
            return
        # Equity is independent of model readiness and remains observable across candle gaps.
        daily_equity.observe(db, live, now, book)
        market = opportunity = None
        if candles and candles[-1].close_time == _expected_close(now, "5m"):
            try:
                cap = effective_limits(live.snapshot(), settings)["order_limit_usdt"]
                if model and model.cutoff_ms != _midnight(now):
                    model = None
                context, forecast = live_opportunity.assess(model, candles, book, settings, Decimal(cap), now)
                market = json.dumps(context, allow_nan=False)
                opportunity = json.dumps(forecast, allow_nan=False)
            except _ERRORS as error:
                logger.warning("Skipping invalid BTC context (%s)", type(error).__name__)
        db.execute("UPDATE insights SET observed_ms=?,market=?,opportunity=? WHERE id=1", (now, market, opportunity))


def read_insights(directory: Path | None = None, *, now_ms: int | None = None) -> dict:
    now = _now_ms() if now_ms is None else now_ms
    path = (directory or research_directory()) / _FILE
    result = dict(status="waiting", started_ms=None, last_poll_ms=None, equity=None, market=None, opportunity=None)
    if not path.is_file():
        return result
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        started, last, context, forecast = db.execute(
            "SELECT started_ms, observed_ms, market, opportunity FROM insights WHERE id=1"
        ).fetchone()
        result.update(started_ms=started, last_poll_ms=last, equity=daily_equity.report(db, now))
    if not 0 <= now - (last or started) <= 3 * QUOTE_INTERVAL_SECONDS * 1000:
        result["status"] = "stale"
    elif last:
        result["status"] = "running"
        market = json.loads(context) if context else None
        if market and market["candle_ms"] == _expected_close(now, "5m"):
            result.update(market=market, opportunity=json.loads(forecast) if forecast else None)
    return result


async def run() -> None:
    directory, live = research_directory(), LiveStore(live_database_path())
    settings = Settings.from_env()
    await asyncio.to_thread(initialize, directory, live, _now_ms())
    feed, books = AdaptiveFeed(), PaperMarkets()
    model = training = None
    retry_training = 0
    async with httpx.AsyncClient(timeout=8, trust_env=False, follow_redirects=False) as client:
        while True:
            tick = time.monotonic()
            cutoff = _midnight(_now_ms())
            # Refresh in the background so a delayed history download never blocks the midnight mark.
            if training and training.done():
                try:
                    model = training.result()
                except _ERRORS as error:
                    logger.warning("BTC history delayed (%s)", type(error).__name__)
                    retry_training = tick + 120
                training = None
            if not training and tick >= retry_training and (not model or model.cutoff_ms != cutoff):
                training = asyncio.create_task(_train(client, directory, cutoff))
            retry = None
            try:
                await feed.refresh(client, _now_ms())
                book = await books.quote(client, _MARKET)
                await asyncio.to_thread(observe, directory, live, settings, _now_ms(), book, feed.candles, model)
            except VenueError as error:
                retry = error.retry_after
                logger.warning("Public BTC quote delayed (%s)", type(error).__name__)
            except _ERRORS as error:
                logger.warning("BTC analytics delayed (%s)", type(error).__name__)
            await asyncio.sleep(max(1, QUOTE_INTERVAL_SECONDS - (time.monotonic() - tick), retry or 0))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
