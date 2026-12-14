"""Compare the frozen policy BUY filter on prospective Tokocrypto bid/ask quotes."""

import asyncio
import logging
import sqlite3
import time
from collections.abc import Callable
from decimal import Decimal
from itertools import pairwise
from pathlib import Path

import httpx

from .config import Settings
from .forward_features import public_buy_features
from .forward_health import POLL_SECONDS
from .forward_paper import ForwardConfig, ForwardStore, _MAX_SIGNAL_AGE_MS
from .live_exchange import VenueError, _backoff, read_public_market
from .market import Candle, MarketDataError, fetch_candles
from .policy_evaluation import _score_buy
from .policy_paper import _TRIAL_FILE as _POLICY_FILE, _Trial as PolicyTrial, _decode_trial, _read_json, _write_json
from .research import research_directory
from .strategy import analyze
from .training_strategy import BPS, SIGNAL_MS


_TRIAL_FILE = "quote-paper-trial.json"
_MARKET = "BTC/USDT"
_INTERVAL = "15m"
_PERIOD_MS = 10 * 86_400_000
_PERIOD_COUNT = 3
_DAILY_LOSS_USDT = Decimal(1)
_QUOTE_GRACE_MS = 3 * POLL_SECONDS * 1000
_REASONS = {
    "low_break_even_probability": "Peluang impas historis di bawah ambang.",
    "nonpositive_expected_net": "Estimasi laba bersih historis tidak positif.",
}
logger = logging.getLogger(__name__)


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _freeze_trial(directory: Path) -> dict:
    path = directory / _TRIAL_FILE
    existing = _read_json(path)
    if existing is not None:
        return existing
    source = _read_json(directory / _POLICY_FILE)
    if source is None:
        raise ValueError("The saved policy BUY filter is required.")
    model = _decode_trial(source)
    frozen = _now_ms()
    if (
        (model.settings.symbol, model.settings.interval, model.settings.fast_ma, model.settings.slow_ma)
        != (_MARKET, _INTERVAL, 9, 21) or not 0 < model.fit_end_ms <= model.frozen_ms <= frozen
    ):
        raise ValueError("The quote trial requires a previously frozen BTC/USDT SMA 9/21 policy model.")
    starts = (frozen // SIGNAL_MS + 1) * SIGNAL_MS
    trial = {
        "schema_version": 1,
        "frozen_ms": frozen,
        "bounds_ms": [starts + i * _PERIOD_MS for i in range(_PERIOD_COUNT + 1)],
        "max_daily_loss_usdt": str(_DAILY_LOSS_USDT),
        "policy": source,
    }
    _write_json(path, trial)
    return trial


def _period_store(directory: Path, start_ms: int) -> ForwardStore:
    return ForwardStore(directory / f"quote-paper-{start_ms}.db")


def read_quote_paper_report(directory: Path | None = None, *, now_ms: int | None = None) -> dict | None:
    directory = directory if directory is not None else research_directory()
    trial = _read_json(directory / _TRIAL_FILE)
    if trial is None:
        return None
    now = _now_ms() if now_ms is None else now_ms
    first, *_, end = trial["bounds_ms"]
    periods = []
    latest = None
    for starts, ends in pairwise(trial["bounds_ms"]):
        data = _period_store(directory, starts).report()
        observed = data and data["last_observed_ms"]
        if observed is not None:
            latest = data
        if observed is None:
            status = "waiting" if now < ends else "no_data"
        elif min(now, ends) - observed > _QUOTE_GRACE_MS:
            status = "stale" if now < ends else "incomplete"
        else:
            status = "running" if now < ends else "complete"
        periods.append({
            "starts_ms": starts, "ends_ms": ends, "status": status, "last_observed_ms": observed,
            "quote_samples": data["quote_samples"] if data else 0,
            "buy_signals": data["buy_signals"] if data else 0,
            "filtered_buys": data["filtered_buys"] if data else 0,
            "unscored_buys": data["unscored_buys"] if data else 0,
            "arms": data["arms"] if observed is not None else None,
        })
    source = trial["policy"]
    settings = source["settings"]
    return {
        "mode": "paper", "status": "complete" if now >= end else "running" if latest else "waiting",
        "market": _MARKET, "interval": _INTERVAL, "started_ms": first, "ends_ms": end,
        "last_observed_ms": latest and latest["last_observed_ms"],
        "last_bid": latest and latest["last_bid"], "last_ask": latest and latest["last_ask"],
        "order_limit_usdt": settings["trade_quote"], "fee_bps": str(Decimal(settings["fee_rate"]) * BPS),
        "min_breakeven_pct": source["min_breakeven_pct"], "neighbors": source["model"]["neighbors"],
        "stop_loss_pct": str(Decimal(settings["stop_loss"]) * 100),
        "max_daily_loss_usdt": trial["max_daily_loss_usdt"], "quote_interval_seconds": POLL_SECONDS,
        "periods": periods,
    }


def _candle_signal(candles: list[Candle], settings: Settings, expected_ms: int) -> str | None:
    if len(candles) != settings.slow_ma + 1 or candles[-1].close_time != expected_ms:
        return None
    earliest = expected_ms + 1 - len(candles) * SIGNAL_MS
    if any(
        item.open_time != earliest + index * SIGNAL_MS or item.close_time != item.open_time + SIGNAL_MS - 1
        for index, item in enumerate(candles)
    ):
        raise MarketDataError("The BTC paper signal requires consecutive finalized 15-minute candles.")
    return analyze([item.close for item in candles], settings.fast_ma, settings.slow_ma).signal


async def observe_paper_market(
    client: httpx.AsyncClient, store: ForwardStore, config: ForwardConfig, settings: Settings, last_checked_ms: int,
    score_buy: Callable[[tuple[float, ...] | None], tuple[float | None, str | None]] | None,
    *, feature_timeout: float | None = None,
) -> int:
    now = _now_ms()
    expected = now // SIGNAL_MS * SIGNAL_MS - 1
    checked = last_checked_ms
    signal = "HOLD"
    score, rejection = None, None
    # A candle from before this period cannot open a position in its new portfolios.
    if config.started_ms <= expected and last_checked_ms < expected and now - expected <= _MAX_SIGNAL_AGE_MS:
        try:
            candles = await fetch_candles(client, _MARKET, _INTERVAL, settings.slow_ma + 1)
            confirmed = _candle_signal(candles, settings, expected)
            if confirmed is not None:
                signal, checked = confirmed, expected
        except (httpx.HTTPError, MarketDataError) as error:
            retry_after = _backoff(error.response) if isinstance(error, httpx.HTTPStatusError) else None
            if retry_after:
                raise VenueError("Public candles are throttled", retry_after=retry_after) from None
            logger.warning("BTC paper candle check postponed (%s)", type(error).__name__)

    if signal == "BUY" and score_buy is not None:
        try:
            features = await asyncio.wait_for(public_buy_features(client, checked, settings), timeout=feature_timeout)
            score, rejection = score_buy(features)
        except (TimeoutError, ValueError, ArithmeticError, httpx.HTTPError) as error:
            retry_after = _backoff(error.response) if isinstance(error, httpx.HTTPStatusError) else None
            if retry_after and feature_timeout is None:
                raise VenueError("Public BUY features are throttled", retry_after=retry_after) from None
            logger.warning("BTC BUY features unavailable (%s)", type(error).__name__)

    try:
        market = await read_public_market(client)
        observed = _now_ms()
        if market.quote_expires_ms is None or observed >= market.quote_expires_ms:
            raise VenueError("Public quote expired before the paper comparison.")
    except (VenueError, httpx.HTTPError):
        if signal == "BUY":
            observed = _now_ms()
            await asyncio.to_thread(
                store.record_unavailable_buy, checked, observed, score=score,
                expired=observed - checked > _MAX_SIGNAL_AGE_MS,
            )
        raise

    if observed >= config.ends_ms:
        return last_checked_ms
    if signal != "HOLD" and observed - checked > _MAX_SIGNAL_AGE_MS:
        if signal == "BUY":
            await asyncio.to_thread(store.record_unavailable_buy, checked, observed, score=score, expired=True)
        signal, score, rejection = "HOLD", None, None
    await asyncio.to_thread(
        store.apply_market, market, observed, signal_ms=checked if signal != "HOLD" else None,
        signal=signal, score=score, candidate_rejection=rejection,
    )
    await asyncio.to_thread(store.record_heartbeat, observed, last_candle_ms=checked or None)
    return checked


async def _observe_once(
    client: httpx.AsyncClient, store: ForwardStore, config: ForwardConfig, policy: PolicyTrial, last_checked_ms: int,
) -> int:
    def score_buy(features: tuple[float, ...] | None) -> tuple[float | None, str | None]:
        decision = _score_buy(policy.model, features, config.order_limit, policy.min_breakeven_pct)
        hit_rate = decision["break_even_probability_pct"]
        return (float(hit_rate / 100), _REASONS.get(decision["reason"])) if hit_rate is not None else (None, None)

    return await observe_paper_market(client, store, config, policy.settings, last_checked_ms, score_buy)


async def run() -> None:
    directory = research_directory()
    directory.mkdir(parents=True, exist_ok=True)
    trial = await asyncio.to_thread(_freeze_trial, directory)
    policy = _decode_trial(trial["policy"])
    settings = policy.settings
    async with httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False) as client:
        for starts, ends in pairwise(trial["bounds_ms"]):
            if _now_ms() >= ends:
                continue
            await asyncio.sleep(max(0, (starts - _now_ms()) / 1000))
            store = _period_store(directory, starts)
            config = ForwardConfig(
                started_ms=starts, ends_ms=ends, model_generated_ms=policy.frozen_ms, fee_rate=settings.fee_rate,
                order_limit=settings.trade_quote, stop_loss=settings.stop_loss,
                max_daily_loss=Decimal(trial["max_daily_loss_usdt"]), max_position=settings.max_position_quote,
                max_rise_bps=settings.live_max_entry_rise_bps, cutoff=float(policy.min_breakeven_pct / 100),
                model=None, slippage=policy.slippage_bps / BPS,
            )
            if await asyncio.to_thread(store.initialize, config) != config:
                raise ValueError("The paper portfolio no longer matches its frozen period.")
            last_checked = await asyncio.to_thread(store.last_signal_ms) or 0
            logger.info("Observing public BTC bid/ask for paper period starting %s", starts)
            while _now_ms() < ends:
                started = time.monotonic()
                delay = POLL_SECONDS
                try:
                    last_checked = await _observe_once(client, store, config, policy, last_checked)
                except VenueError as error:
                    delay = max(delay, error.retry_after or 0)
                    logger.warning("BTC paper quote unavailable (%s)", type(error).__name__)
                except (OSError, ValueError, ArithmeticError, sqlite3.Error, httpx.HTTPError) as error:
                    logger.warning("BTC paper observation postponed (%s)", type(error).__name__)
                await asyncio.sleep(max(0, min(delay - (time.monotonic() - started), (ends - _now_ms()) / 1000)))
    logger.info("BTC policy paper quote comparison completed")
    await asyncio.Event().wait()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
