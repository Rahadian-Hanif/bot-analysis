"""Capture public order-book quotes for fresh paper BUY signals."""

import asyncio
import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import httpx

from .config import INTERVAL_MS, Settings, database_path
from .live_entry_cost import estimate_entry_cost
from .live_exchange import VenueError, _best_price, _depth
from .research import research_directory
from .store import read_status


logger = logging.getLogger(__name__)
_SYMBOL = "BTC/USDT"
_INTERVAL = "15m"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS signal_quotes (
    candle_close_ms INTEGER PRIMARY KEY CHECK (candle_close_ms > 0),
    observed_ms INTEGER NOT NULL CHECK (observed_ms >= candle_close_ms),
    bid TEXT NOT NULL,
    ask TEXT NOT NULL,
    spread_bps TEXT NOT NULL,
    break_even_bps TEXT NOT NULL,
    paper_action TEXT NOT NULL,
    paper_reason TEXT NOT NULL
)
"""


def observation_path() -> Path:
    return research_directory() / "paper-signal-quotes.db"


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _connect_read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)


def initialize_observations(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=5)) as connection, connection:
        connection.execute(_SCHEMA)


def observation_summary(path: str | Path | None = None) -> dict[str, int | None]:
    source = Path(path) if path is not None else observation_path()
    if not source.exists():
        return {"observations": 0, "latest_signal_ms": None, "latest_observed_ms": None}
    with closing(_connect_read_only(source)) as connection:
        count, latest_signal, latest_observed = connection.execute(
            "SELECT COUNT(*), MAX(candle_close_ms), MAX(observed_ms) FROM signal_quotes"
        ).fetchone()
    return {"observations": count, "latest_signal_ms": latest_signal, "latest_observed_ms": latest_observed}


def _has_observation(path: Path, signal_ms: int) -> bool:
    with closing(_connect_read_only(path)) as connection:
        return connection.execute(
            "SELECT 1 FROM signal_quotes WHERE candle_close_ms = ?", (signal_ms,),
        ).fetchone() is not None


def _save_observation(path: Path, row: tuple[int, int, str, str, str, str, str, str]) -> bool:
    with closing(sqlite3.connect(path, timeout=5)) as connection, connection:
        inserted = connection.execute(
            """
            INSERT INTO signal_quotes (
                candle_close_ms, observed_ms, bid, ask, spread_bps, break_even_bps, paper_action, paper_reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (candle_close_ms) DO NOTHING
            """,
            row,
        )
        return inserted.rowcount == 1


def _recent_buy(status: dict, now_ms: int, maximum_age_ms: int) -> dict | None:
    if status.get("symbol") != _SYMBOL or status.get("interval") != _INTERVAL:
        return None
    decision = status.get("latest_decision")
    if not isinstance(decision, dict) or decision.get("signal") != "BUY":
        return None
    opened = decision.get("candle_open")
    closed = decision.get("candle_close")
    interval_ms = INTERVAL_MS[_INTERVAL]
    if (
        type(opened) is not int or type(closed) is not int or opened <= 0 or opened % interval_ms
        or closed != opened + interval_ms - 1 or not 0 <= now_ms - closed <= maximum_age_ms
        or not isinstance(decision.get("action"), str) or not isinstance(decision.get("reason"), str)
    ):
        return None
    return decision


async def observe_once(client: httpx.AsyncClient, settings: Settings, paper_path: str, path: Path) -> bool:
    """Record at most one quote for the newest paper BUY while it is fresh."""
    status = await asyncio.to_thread(read_status, paper_path)
    maximum_age_ms = settings.poll_seconds * 2_000
    decision = _recent_buy(status, _now_ms(), maximum_age_ms)
    if decision is None:
        return False
    signal_ms = decision["candle_close"]
    if await asyncio.to_thread(_has_observation, path, signal_ms):
        return False

    book, expires_ms = await _depth(client)
    observed_ms = _now_ms()
    if observed_ms >= expires_ms or not 0 <= observed_ms - signal_ms <= maximum_age_ms:
        return False

    costs = estimate_entry_cost(
        bid=_best_price(book, "bids"), ask=_best_price(book, "asks"),
        fee_rate=settings.live_fee_rate, slippage=settings.slippage, max_rise_bps=settings.live_max_entry_rise_bps,
    )
    row = (
        signal_ms, observed_ms, str(costs.bid), str(costs.ask), str(costs.spread_bps),
        str(costs.required_rise_bps), decision["action"], decision["reason"],
    )
    return await asyncio.to_thread(_save_observation, path, row)


async def run() -> None:
    settings = Settings.from_env()
    if (settings.symbol, settings.interval, settings.fast_ma, settings.slow_ma) != (_SYMBOL, _INTERVAL, 9, 21):
        raise ValueError("The training observer requires a BTC/USDT 15m SMA9/21 paper source.")
    paper_path = database_path()
    path = observation_path()
    if path.resolve() == Path(paper_path).resolve():
        raise ValueError("Use a separate database for training quotes.")
    await asyncio.to_thread(initialize_observations, path)
    logger.info("Observing fresh BTC/USDT 15m paper BUY signals")

    async with httpx.AsyncClient(timeout=12, trust_env=False, follow_redirects=False) as client:
        while True:
            delay = settings.poll_seconds
            try:
                if await observe_once(client, settings, paper_path, path):
                    logger.info("Recorded a market quote for a fresh paper BUY signal")
            except VenueError as error:
                if error.retry_after is not None:
                    delay = max(delay, error.retry_after)
                logger.warning("Could not observe the public quote: %s", error)
            except (sqlite3.Error, ValueError) as error:
                logger.warning("Could not record a training observation: %s", type(error).__name__)
            await asyncio.sleep(delay)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())
