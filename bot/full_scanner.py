"""Full USDT versus the original eight markets. This observer has no exchange credentials."""

import asyncio
import logging
import sqlite3
import time
from pathlib import Path

import httpx

from .full_feed import Feed, Public, _ERRORS
from .full_models import ModelBank, freeze
from .full_scanner_store import FullScannerStore
from .quote_paper import _now_ms
from .research import research_directory
from .scalping_store import QUOTE_INTERVAL_SECONDS
from .scanner_activity import measure
from .scanner_feed import MARKETS
from .scanner_strategy import Scanner, _rank


logger = logging.getLogger(__name__)


def read_full_report(directory: Path | None = None, *, now_ms: int | None = None) -> dict | None:
    return FullScannerStore(directory or research_directory()).report(_now_ms() if now_ms is None else now_ms)


def _compare(scanner, books, candles, now, selected, required, tickers, coverage, cutoff):
    # Score overlapping markets only once. Copy the rows before either wallet consumes a signal.
    names = tuple(dict.fromkeys((*MARKETS, *selected, *sorted(required))))
    available = tuple(n for n in names if n in scanner.models)
    _, rows = scanner.scan(books, candles, now, markets=available)
    indexed = {row["market"]: row for row in rows}
    for name in names:
        if name not in indexed:
            indexed[name] = dict(market=name, signal=None, admitted=False, status="training",
                                 reason="Menyiapkan riwayat sebelum periode uji.")
    eight = sorted((indexed[n].copy() for n in MARKETS), key=_rank)
    full = []
    for name in dict.fromkeys((*selected, *sorted(required))):
        row = indexed[name].copy()
        if name not in selected:
            row.update(tracking_only=True, admitted=False)
        if name in tickers and not coverage["reason"]:
            tick = tickers[name]
            row.update(change_24h_pct=float(tick.change_pct), volume_24h_usdt=float(tick.volume))
        if row.get("signal_ms"):
            row.update(measure(candles[name]))
        full.append(row)
    full.sort(key=_rank)
    coverage.update(
        ready=sum(r["status"] == "ready" and not r.get("tracking_only") for r in full),
        eight_ready=sum(r["status"] == "ready" for r in eight), cutoff_ms=cutoff,
    )
    return full, eight


async def _observe(feed: Feed, bank: ModelBank, store: FullScannerStore) -> int | None:
    required = await asyncio.to_thread(store.required)
    books, candles, coverage = await feed.snapshot(required)
    now = _now_ms()
    names = tuple(dict.fromkeys((*MARKETS, *feed.selected, *sorted(required))))
    bank.sync(feed.pairs, names, now)
    full, eight = await asyncio.to_thread(
        _compare, bank.scanner, books, candles, now, feed.selected if not coverage["reason"] else [],
        required, feed.tickers, coverage, bank.cutoff,
    )
    return await asyncio.to_thread(store.observe, feed.config, now, books, full, eight, coverage)


async def run() -> None:
    directory = research_directory()
    store = FullScannerStore(directory)
    config = await asyncio.to_thread(store.initialize, _now_ms())
    cutoff = await asyncio.to_thread(freeze, directory, config.model_generated_ms)
    logger.info("Paired paper period %d to %d, training cutoff %d", config.started_ms, config.ends_ms, cutoff)
    async with httpx.AsyncClient(timeout=6, trust_env=False, follow_redirects=False) as client:
        api = Public(client)
        feed = Feed(api, config)
        bank = ModelBank(directory, cutoff, api, Scanner(config, {}))
        while _now_ms() < config.ends_ms:
            tick = time.monotonic()
            deadline = None
            try:
                deadline = await _observe(feed, bank, store)
            except (*_ERRORS, sqlite3.Error) as error:
                logger.warning("Full scanner observation delayed (%s)", type(error).__name__)
            now = _now_ms()
            delay = QUOTE_INTERVAL_SECONDS - (time.monotonic() - tick)
            if deadline and deadline > now:
                delay = min(delay, (deadline - now) / 1000)
            # Give the existing services priority after an exchange throttle.
            if api.resume_ms > now:
                delay = max(300, (api.resume_ms - now) / 1000)
                api.resume_ms = now + int(delay * 1000)
            await asyncio.sleep(max(1, delay))
        for _, task in bank.pending.values():
            task.cancel()
        await asyncio.gather(*(task for _, task in bank.pending.values()), return_exceptions=True)
    logger.info("Full scanner comparison finished")
    await asyncio.Event().wait()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
