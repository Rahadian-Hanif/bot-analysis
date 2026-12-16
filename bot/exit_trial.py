"""Forward-only BTC Adaptive SELL and Shadow BUY experiment on public data."""

import asyncio
import json
import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import httpx

from .adaptive_paper import trial_config
from .aggressive_paper_market import PaperMarkets
from .exit_forecasts import ExitFeed, assess, train
from .exit_store import ExitStore
from .forward_paper import ForwardConfig
from .live_exchange import VenueError
from .quote_paper import _MARKET, _now_ms
from .research import research_directory
from .scalping_paper import _expected_close
from .scalping_store import QUOTE_INTERVAL_SECONDS
from .training_market import _read_window, load_training_bars


logger = logging.getLogger(__name__)
_ERRORS = (OSError, sqlite3.Error, ValueError, ArithmeticError, httpx.HTTPError)
_HISTORY = 90 * 86_400_000


def read_exit_report(directory: Path | None = None, *, now_ms: int | None = None) -> dict | None:
    return ExitStore(directory or research_directory()).report(_now_ms() if now_ms is None else now_ms)


def _control_history(directory: Path, now: int):
    """Reuse the exact 90-day input of the current 16-arm trial without writing its cache."""
    trial, cache = directory / "hold-trial.db", directory / "hold-btc-bars.db"
    if not trial.is_file() or not cache.is_file():
        return None
    with closing(sqlite3.connect(trial.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        saved = db.execute("SELECT config,summary FROM trial WHERE id=1").fetchone()
    if not saved or json.loads(saved[0])["ends_ms"] <= now:
        return None
    cutoff = json.loads(saved[1])["cutoff_ms"]
    if not 0 < cutoff <= now:
        return None
    with closing(sqlite3.connect(cache.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        window = _read_window(db, cutoff - _HISTORY, cutoff)
    if len(window) == _HISTORY // 300_000:
        return [window[t] for t in sorted(window)], cutoff
    return None


async def _prepare(client: httpx.AsyncClient, directory: Path, store: ExitStore) -> tuple[ForwardConfig, dict]:
    saved = await asyncio.to_thread(store.initialize)
    if saved:
        return saved
    history = await asyncio.to_thread(_control_history, directory, _now_ms())
    if history:
        bars, cutoff = history
    else:
        cutoff = _now_ms() // 3_600_000 * 3_600_000
        bars = await load_training_bars(client, directory / "exit-btc-bars.db", cutoff - _HISTORY, cutoff)
    model = await asyncio.to_thread(train, bars, cutoff)
    return await asyncio.to_thread(store.freeze, trial_config(_now_ms()), model)


async def _observe_once(client: httpx.AsyncClient, feed: ExitFeed, books: PaperMarkets, store: ExitStore,
                        config: ForwardConfig, model: dict) -> int | None:
    await feed.refresh(client, _now_ms())
    book = await books.quote(client, _MARKET)
    observed = _now_ms()
    _, signal, block = feed.pilot.signals(observed, config.started_ms)
    trend = feed.pilot.confirmed.get("15m")
    trend_up = assessment = None
    if (feed.candles and feed.candles[-1].close_time == _expected_close(observed, "5m")
            and trend and trend[0] == _expected_close(observed, "15m")):
        trend_up = trend[1].fast_ma_value > trend[1].slow_ma_value
        if signal[1] == "BUY" or block:
            try:
                assessment = assess(model, feed.candles, config, book)
            except (ValueError, ArithmeticError) as error:
                logger.warning("BTC entry forecast unavailable (%s)", type(error).__name__)
    return await asyncio.to_thread(store.observe, config, book, observed, signal, block, assessment, trend_up)


async def run() -> None:
    directory = research_directory()
    store = ExitStore(directory)
    async with httpx.AsyncClient(timeout=8, trust_env=False, follow_redirects=False) as client:
        while True:
            try:
                config, model = await _prepare(client, directory, store)
                break
            except _ERRORS as error:
                logger.warning("BTC SELL trial preparation postponed (%s)", type(error).__name__)
                await asyncio.sleep(60)
        logger.info("BTC paper exits ready, %d short and %d long examples", model["samples"], model["long_samples"])
        feed, books = ExitFeed(), PaperMarkets()
        await asyncio.sleep(max(0, (config.started_ms - _now_ms()) / 1000))
        while _now_ms() < config.ends_ms:
            started = time.monotonic()
            deadline = retry = None
            try:
                deadline = await _observe_once(client, feed, books, store, config, model)
            except VenueError as error:
                retry = error.retry_after
                logger.warning("BTC exit quote delayed (%s)", type(error).__name__)
            except _ERRORS as error:
                logger.warning("BTC exit observation skipped (%s)", type(error).__name__)
            now = _now_ms()
            delay = QUOTE_INTERVAL_SECONDS - (time.monotonic() - started)
            if deadline and deadline > now:
                delay = min(delay, (deadline - now) / 1000)
            await asyncio.sleep(max(0, min(delay, (config.ends_ms - now) / 1000), retry or 0))
    logger.info("BTC paper exit trial finished")
    await asyncio.Event().wait()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
