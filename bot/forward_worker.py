"""Run a fixed-duration, credential-free forward paper experiment."""

import asyncio
import logging
import sqlite3
import time
from decimal import Decimal
from pathlib import Path

import httpx

from .config import INTERVAL_MS, Settings, database_path
from .forward_features import public_buy_features
from .forward_health import IDLE_SAMPLE_SECONDS, POLL_SECONDS
from .forward_paper import ForwardConfig, ForwardStore
from .live_exchange import VenueError, read_public_market
from .research import research_directory
from .store import read_status
from .training import read_training_report
from .training_model import BuyScore
from .training_strategy import FEATURE_NAMES


logger = logging.getLogger(__name__)
_DURATION_MS = 30 * 86_400_000
_SIGNAL_AGE_MS = 2 * POLL_SECONDS * 1_000
_MARKET = "BTC/USDT"
_INTERVAL = "15m"


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def new_forward_config(settings: Settings, *, now_ms: int) -> ForwardConfig:
    report = read_training_report()
    if report is None:
        raise ValueError("The paper training report is required to start the forward comparison.")
    if (report.get("market"), report.get("interval")) != (_MARKET, _INTERVAL) or tuple(report["features"]) != FEATURE_NAMES:
        raise ValueError("The saved model does not match the paper signal definitions.")
    fitted = report["model"]
    model = BuyScore(tuple(fitted["means"]), tuple(fitted["scales"]), tuple(fitted["weights"]), fitted["intercept"])
    if len(model.weights) != len(FEATURE_NAMES):
        raise ValueError("The saved model has an unexpected feature count.")
    return ForwardConfig(
        started_ms=now_ms, ends_ms=now_ms + _DURATION_MS, model_generated_ms=report["generated_ms"],
        fee_rate=Decimal(report["fee_bps"]) / 10_000, order_limit=Decimal("8"),
        stop_loss=settings.stop_loss, max_daily_loss=settings.max_daily_loss_quote,
        max_position=settings.max_position_quote, max_rise_bps=settings.live_max_entry_rise_bps,
        cutoff=report["cutoff"], model=model, slippage=Decimal(report["slippage_bps"]) / 10_000,
    )


def _closed_candle(decision: dict | None, now_ms: int) -> int | None:
    close = decision.get("candle_close") if decision else None
    if type(close) is int and 0 < close <= now_ms and (close + 1) % INTERVAL_MS[_INTERVAL] == 0:
        return close
    return None


def _fresh_signal(source: dict, *, started_ms: int, last_signal_ms: int | None, now_ms: int) -> tuple[int | None, str]:
    if (source.get("symbol"), source.get("interval")) != (_MARKET, _INTERVAL):
        raise ValueError("Forward paper requires the BTC/USDT 15m signal source.")
    decision = source.get("latest_decision")
    close = _closed_candle(decision, now_ms)
    if (
        close is None or close < started_ms or now_ms - close > _SIGNAL_AGE_MS
        or (last_signal_ms is not None and close <= last_signal_ms)
    ):
        return None, "HOLD"
    signal = decision.get("signal")
    if signal not in ("BUY", "SELL"):
        return None, "HOLD"
    return close, signal


async def _record_unavailable_buy(
    store: ForwardStore, signal_ms: int, observed_ms: int, score: float | None, *, expired: bool,
) -> None:
    try:
        await asyncio.to_thread(store.record_unavailable_buy, signal_ms, observed_ms, score=score, expired=expired)
    except sqlite3.Error as error:
        logger.warning("Forward BUY diagnostic could not be saved (%s)", type(error).__name__)


async def _record_heartbeat(
    store: ForwardStore, now_ms: int, *, last_candle_ms: int | None = None, retry_until_ms: int | None = None,
) -> None:
    try:
        await asyncio.to_thread(
            store.record_heartbeat, now_ms, last_candle_ms=last_candle_ms, retry_until_ms=retry_until_ms,
        )
    except sqlite3.Error as error:
        logger.warning("Forward heartbeat could not be saved (%s)", type(error).__name__)


async def observe_once(
    client: httpx.AsyncClient, settings: Settings, store: ForwardStore, config: ForwardConfig,
    *, paper_path: str, sample_idle_quote: bool = False,
) -> bool:
    now = _now_ms()
    if now >= config.ends_ms:
        return False
    last_candle = None
    try:
        source, last_signal = await asyncio.gather(
            asyncio.to_thread(read_status, paper_path), asyncio.to_thread(store.last_signal_ms),
        )
        signal_ms, signal = _fresh_signal(source, started_ms=config.started_ms, last_signal_ms=last_signal, now_ms=now)
        last_candle = _closed_candle(source.get("latest_decision"), now)
    finally:
        await _record_heartbeat(store, now, last_candle_ms=last_candle)
    if signal_ms is None and not sample_idle_quote and not await asyncio.to_thread(store.has_position):
        return False

    buy_signal_ms = signal_ms if signal == "BUY" else None
    score = None
    expired_buy = False
    if buy_signal_ms is not None:
        try:
            features = await public_buy_features(client, buy_signal_ms, settings)
            if features is not None:
                score = config.model.score(features)
        except (VenueError, ValueError, ArithmeticError) as error:
            if isinstance(error, VenueError) and error.retry_after:
                raise
            logger.warning("Forward candidate feature collection failed (%s)", type(error).__name__)
        expired_buy = _now_ms() - buy_signal_ms > _SIGNAL_AGE_MS
        if expired_buy:
            signal_ms, signal = None, "HOLD"

    try:
        market = await read_public_market(client)
    except (VenueError, httpx.HTTPError):
        if buy_signal_ms is not None:
            await _record_unavailable_buy(store, buy_signal_ms, _now_ms(), score, expired=expired_buy)
        raise
    observed = _now_ms()
    if observed >= config.ends_ms:
        return False
    if market.quote_expires_ms is None or observed >= market.quote_expires_ms:
        if buy_signal_ms is not None:
            await _record_unavailable_buy(store, buy_signal_ms, observed, score, expired=expired_buy)
        return False
    if signal_ms is not None and observed - signal_ms > _SIGNAL_AGE_MS:
        signal_ms, signal = None, "HOLD"
        expired_buy = buy_signal_ms is not None
    await asyncio.to_thread(
        store.apply_market, market, observed, signal_ms=signal_ms, signal=signal, score=score if signal == "BUY" else None,
    )
    if expired_buy and buy_signal_ms is not None:
        await _record_unavailable_buy(store, buy_signal_ms, observed, score, expired=True)
    return True


async def run() -> None:
    settings = Settings.from_env()
    if (settings.symbol, settings.interval, settings.fast_ma, settings.slow_ma) != (_MARKET, _INTERVAL, 9, 21):
        raise ValueError("Forward paper requires the BTC/USDT 15m SMA9/21 source.")
    paper_path = database_path()
    path = research_directory() / "forward-paper.db"
    if path.resolve() == Path(paper_path).resolve():
        raise ValueError("Forward paper requires its own storage.")
    store = ForwardStore(path)
    config = store.initialize(store.configuration() or new_forward_config(settings, now_ms=_now_ms()))
    now = _now_ms()
    if now < config.ends_ms:
        store.start_weekly_tracking(now)
    logger.info("Forward paper comparison loaded for a fixed 30-day window")
    next_idle_sample = 0.0
    async with httpx.AsyncClient(timeout=12, trust_env=False, follow_redirects=False) as client:
        while _now_ms() < config.ends_ms:
            delay = POLL_SECONDS
            try:
                if await observe_once(
                    client, settings, store, config, paper_path=paper_path,
                    sample_idle_quote=time.monotonic() >= next_idle_sample,
                ):
                    next_idle_sample = time.monotonic() + IDLE_SAMPLE_SECONDS
            except VenueError as error:
                delay = max(delay, error.retry_after or 0)
                now = _now_ms()
                if delay > POLL_SECONDS and now < config.ends_ms:
                    await _record_heartbeat(store, now, retry_until_ms=now + int(delay * 1_000))
                logger.warning("Forward paper market snapshot unavailable: %s", error)
            except (ValueError, sqlite3.Error, ArithmeticError, httpx.HTTPError) as error:
                logger.warning("Forward paper cycle skipped (%s)", type(error).__name__)
            remaining = (config.ends_ms - _now_ms()) / 1000
            if remaining > 0:
                await asyncio.sleep(min(delay, remaining))
    logger.info("Forward paper comparison ended. Its report remains available.")
    # Leave the service idle after the end, avoiding repeated restarts on a completed experiment.
    await asyncio.Event().wait()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
