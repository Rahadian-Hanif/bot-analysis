"""Full USDT versus the original eight markets. This observer has no exchange credentials."""

import asyncio
import logging
import os
import sqlite3
import time
from pathlib import Path

import httpx

from .candle_cache import CandleCache
from .combined_strategy import enabled as combined_enabled, radar_enabled
from .full_feed import Feed, Public, _ERRORS
from .horizon_scan import HorizonScan
from .full_models import ModelBank, freeze
from .full_scanner_store import FullScannerStore
from .quote_paper import _now_ms
from .research import research_directory
from .scalping_store import QUOTE_INTERVAL_SECONDS
from .scanner_activity import measure
from .scanner_feed import MARKETS
from .scanner_lifecycle import continuous, renewal_at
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


async def _observe(feed: Feed, bank: ModelBank, store: FullScannerStore, horizons=None) -> int | None:
    now = _now_ms()
    due = renewal_at(feed.config)
    if due is not None and now >= due:
        # Renew before computing books or scores. Every consumer must see
        # the same new boundary, including both fixed-time paper baselines.
        config = await asyncio.to_thread(store.renew, feed.config, now)
        feed.config = bank.scanner.config = config
        logger.info("Continuous USDT scanner observation window renewed through %d", config.ends_ms)
    required = await asyncio.to_thread(store.required)
    extra = await asyncio.to_thread(horizons.required) if horizons else set()
    books, candles, coverage = await feed.snapshot(required | extra)
    coverage.update(continuous_scan=continuous(), renew_at_ms=renewal_at(feed.config))
    now = _now_ms()
    added = [*feed.dynamic_selected, *feed.crossovers, *feed.breakouts] if horizons else []
    names = tuple(dict.fromkeys((*added, *MARKETS, *feed.selected, *sorted(required), *feed.standby)))
    bank.sync(feed.pairs, names, now)
    # Consume local model hits on the first scan after rotation. Never wait
    # for a network training job to finish before publishing the shortlist.
    loading = [bank.pending[n][1] for n in added if n in bank.pending]
    if loading:
        await asyncio.wait(loading, timeout=0.2)
        now = _now_ms()
        bank.sync(feed.pairs, names, now)
    full, eight = await asyncio.to_thread(
        _compare, bank.scanner, books, candles, now, feed.selected if not coverage["reason"] else [],
        required, feed.tickers, coverage, bank.cutoff,
    )
    deadline = await asyncio.to_thread(store.observe, feed.config, now, books, full, eight, coverage)
    if horizons:
        other = await horizons.observe(feed, now, books, candles, full, coverage)
        if other and (not deadline or other < deadline):
            deadline = other
    return deadline


async def run() -> None:
    directory = research_directory()
    store = FullScannerStore(directory)
    config = await asyncio.to_thread(store.initialize, _now_ms())
    cutoff = await asyncio.to_thread(freeze, directory, config.model_generated_ms)
    logger.info("Paired paper period %d to %d, training cutoff %d", config.started_ms, config.ends_ms, cutoff)
    async with httpx.AsyncClient(timeout=6, trust_env=False, follow_redirects=False) as client:
        api = Public(client)
        feed = Feed(api, config, CandleCache(directory))
        bank = ModelBank(directory, cutoff, api, Scanner(config, {}))
        feed.dynamic = os.getenv("PAPER_MULTI_OPPORTUNITIES", "off").strip().lower() == "on"
        feed.combined = combined_enabled()
        if feed.combined and not feed.dynamic:
            raise ValueError("Combined signals require PAPER_MULTI_OPPORTUNITIES=on")
        feed.radar = feed.stream.minutes_enabled = feed.combined and radar_enabled()
        stream = asyncio.create_task(feed.stream.run())
        horizons = HorizonScan(directory, bank) if feed.dynamic else None
        while continuous() or _now_ms() < feed.config.ends_ms:
            if stream.done():
                await stream
                raise RuntimeError("USDT market stream unexpectedly stopped")
            tick = time.monotonic()
            deadline = None
            try:
                deadline = await _observe(feed, bank, store, horizons)
            except (*_ERRORS, sqlite3.Error) as error:
                logger.warning("Full scanner observation delayed (%s)", type(error).__name__)
            now = _now_ms()
            delay = QUOTE_INTERVAL_SECONDS - (time.monotonic() - tick)
            if deadline and deadline > now:
                delay = min(delay, (deadline - now) / 1000)
            # REST backoff must never stop the paper exit loop on streaming quotes.
            await asyncio.sleep(max(1, delay))
        tasks = [stream, *feed.pending.values(), *(task for _, task in bank.pending.values())]
        if feed.minute_job:
            tasks.append(feed.minute_job)
        if horizons and horizons.job:
            tasks.append(horizons.job[1])
        if horizons and horizons.experimental.job:
            tasks.append(horizons.experimental.job[1])
        if horizons and horizons.combined and horizons.combined.models.job:
            tasks.append(horizons.combined.models.job[1])
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    logger.info("Full scanner comparison finished")
    await asyncio.Event().wait()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
