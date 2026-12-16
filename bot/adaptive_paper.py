"""Forward-only adaptive BTC scalping comparison using public exchange data."""

import asyncio
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable
from decimal import Decimal
from pathlib import Path

import httpx

from .adaptive_model import assess, train
from .adaptive_store import AdaptiveStore
from .aggressive_paper_market import PaperMarkets
from .config import INTERVAL_MS
from .forward_paper import ForwardConfig, _MAX_SIGNAL_AGE_MS
from .live_exchange import VenueError, _backoff
from .market import Candle, MarketDataError, fetch_candles
from .quote_paper import _MARKET, _now_ms
from .research import research_directory
from .scalping_paper import _SignalFeed, _confirmed_analysis, _expected_close
from .scalping_store import QUOTE_INTERVAL_SECONDS
from .training_market import load_training_bars


logger = logging.getLogger(__name__)
_DAY_MS = 86_400_000
_INTERVAL_MS = QUOTE_INTERVAL_SECONDS * 1000
_TEMPORARY_ERRORS = (OSError, ValueError, ArithmeticError, sqlite3.Error, httpx.HTTPError)


def read_adaptive_report(directory: Path | None = None, *, now_ms: int | None = None) -> dict | None:
    store = AdaptiveStore(directory or research_directory())
    return store.report(_now_ms() if now_ms is None else now_ms)


def read_adaptive_replay(trade_id: int, directory: Path | None = None) -> list[dict]:
    return AdaptiveStore(directory or research_directory()).replay(trade_id)


async def _prepare(client: httpx.AsyncClient, directory: Path, store: AdaptiveStore) -> tuple[ForwardConfig, dict]:
    saved = await asyncio.to_thread(store.initialize)
    if saved is not None:
        return saved
    hour = INTERVAL_MS["1h"]
    cutoff = _now_ms() // hour * hour
    bars = await load_training_bars(
        client, directory / "adaptive-btc-bars.db", cutoff - 90 * _DAY_MS, cutoff,
    )
    model = await asyncio.to_thread(train, bars, cutoff)
    return await asyncio.to_thread(store.freeze, trial_config(_now_ms()), model)


def trial_config(frozen: int) -> ForwardConfig:
    """Use identical risk settings and duration for each new adaptive comparison."""
    start = (frozen // _INTERVAL_MS + 1) * _INTERVAL_MS
    return ForwardConfig(
        started_ms=start, ends_ms=start + 10 * _DAY_MS, model_generated_ms=frozen,
        order_limit=Decimal(8), max_daily_loss=Decimal(1), max_position=Decimal(250),
        stop_loss=Decimal("0.03"), fee_rate=Decimal("0.004044"), slippage=Decimal("0.001"),
        max_rise_bps=Decimal(120), model=None, cutoff=0.0,
    )


class AdaptiveFeed:
    history_size = 100

    def __init__(self, market: str = _MARKET):
        self.market = market
        self.pilot = _SignalFeed()
        self.candles: list[Candle] = []
        self.retry_ms = 0

    async def refresh(
        self, client: httpx.AsyncClient, now: int, *,
        fetch: Callable[[httpx.AsyncClient, str, str, int], Awaitable[list[Candle]]] | None = None,
    ) -> None:
        expected = _expected_close(now, "5m")
        if now < self.retry_ms or self.candles and self.candles[-1].close_time == expected:
            return
        try:
            load = fetch or fetch_candles
            bars = await asyncio.wait_for(load(client, self.market, "5m", self.history_size), timeout=5)
            fast = _confirmed_analysis(bars, "5m", expected)
            if fast is None or len(bars) != self.history_size:
                return
            width = INTERVAL_MS["5m"]
            if any(bar.open_time != expected + 1 - (self.history_size - i) * width or
                   bar.close_time != bar.open_time + width - 1 for i, bar in enumerate(bars)):
                raise MarketDataError("Incomplete five-minute history.")
            # Use the last close in each fully completed quarter-hour. A forming
            # 15m candle must not influence either strategy's 5m signal.
            quarter = INTERVAL_MS["15m"]
            trend_end = _expected_close(now, "15m")
            trend_bars = [
                Candle(bar.close_time + 1 - quarter, bar.close_time, bar.close)
                for bar in bars if (bar.close_time + 1) % quarter == 0
            ]
            trend = _confirmed_analysis(trend_bars, "15m", trend_end)
            if trend is None:
                return
            self.candles = bars
            self.pilot.confirmed = {"5m": (expected, fast), "15m": (trend_end, trend)}
        except (MarketDataError, httpx.HTTPError, TimeoutError) as error:
            if isinstance(error, httpx.HTTPStatusError):
                retry = _backoff(error.response)
                if retry:
                    self.retry_ms = now + retry * 1000
            # Stop-loss and timed exits still get a quote when history is missing.
            logger.warning("Adaptive %s candle feed delayed (%s)", self.market, type(error).__name__)


async def _observe_once(
    client: httpx.AsyncClient, feed: AdaptiveFeed, books: PaperMarkets, store: AdaptiveStore,
    config: ForwardConfig, model: dict,
) -> int | None:
    await feed.refresh(client, _now_ms())
    market = await books.quote(client, _MARKET)
    observed = _now_ms()
    _, signal, block = feed.pilot.signals(observed, config.started_ms)
    assessment = None
    if feed.candles and feed.candles[-1].close_time == _expected_close(observed, "5m"):
        try:
            assessment = assess(model, feed.candles, config, market)
            if observed - assessment["signal_ms"] > _MAX_SIGNAL_AGE_MS and assessment["neighbors"]:
                assessment.update(admitted=False, probability=None, estimated_net_usdt=None, neighbors=0,
                                  reason="Sinyal sudah lewat. Lihat keputusan saat sinyal muncul.")
        except (ValueError, ArithmeticError) as error:
            logger.warning("Adaptive scoring unavailable (%s)", type(error).__name__)
    return await asyncio.to_thread(store.observe, config, market, observed, signal, block, assessment)


async def run() -> None:
    directory = research_directory()
    store = AdaptiveStore(directory)
    async with httpx.AsyncClient(timeout=8, trust_env=False, follow_redirects=False) as client:
        while True:
            try:
                config, model = await _prepare(client, directory, store)
                break
            except _TEMPORARY_ERRORS as error:
                logger.warning("Adaptive training postponed (%s)", type(error).__name__)
                await asyncio.sleep(60)
        logger.info("Frozen BTC comparison with %d historical windows", model["samples"])
        feed = AdaptiveFeed()
        books = PaperMarkets()
        await asyncio.sleep(max(0, (config.started_ms - _now_ms()) / 1000))
        while _now_ms() < config.ends_ms:
            started = time.monotonic()
            deadline = retry = None
            try:
                deadline = await _observe_once(client, feed, books, store, config, model)
            except VenueError as error:
                retry = error.retry_after
                logger.warning("Adaptive quote delayed (%s)", type(error).__name__)
            except _TEMPORARY_ERRORS as error:
                logger.warning("Adaptive quote skipped (%s)", type(error).__name__)
            delay = QUOTE_INTERVAL_SECONDS - (time.monotonic() - started)
            now = _now_ms()
            if deadline is not None and deadline > now:
                delay = min(delay, (deadline - now) / 1000)
            await asyncio.sleep(max(0, min(delay, (config.ends_ms - now) / 1000), retry or 0))
    logger.info("Adaptive paper comparison finished")
    await asyncio.Event().wait()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
