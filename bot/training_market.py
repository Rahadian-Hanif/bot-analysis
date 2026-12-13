"""Load finalized public bars into a cache dedicated to one market."""

import asyncio
import logging
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx

from .config import INTERVAL_MS
from .historical_candles import HistoricalDataError, _MAX_CANDLES, _download
from .market import _KLINES_URL, _MAX_LIMIT, _TIME_URL


logger = logging.getLogger(__name__)
_WIDTH = INTERVAL_MS["5m"]
_HOUR = INTERVAL_MS["1h"]
_TABLE = "training_bars_5m"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS training_bars_5m (
    open_ms INTEGER PRIMARY KEY,
    open_price TEXT NOT NULL,
    high TEXT NOT NULL,
    low TEXT NOT NULL,
    close TEXT NOT NULL,
    volume TEXT NOT NULL
)
"""


@dataclass(frozen=True, slots=True)
class TrainingBar:
    open_ms: int
    open_price: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


def _parse_bar(open_ms: int, values: list | tuple, start_ms: int, end_ms: int) -> TrainingBar:
    if type(open_ms) is not int or not start_ms <= open_ms < end_ms or open_ms % _WIDTH:
        raise HistoricalDataError("Training bar timestamp is outside the requested five-minute grid")
    if any(type(value) not in (str, int, Decimal) for value in values):
        raise HistoricalDataError("Training bar contains an invalid price or volume")
    try:
        opened, high, low, close, volume = map(Decimal, values)
    except InvalidOperation:
        raise HistoricalDataError("Training bar contains an invalid price or volume") from None
    if (
        not all(value.is_finite() for value in (opened, high, low, close, volume))
        or not 0 < low <= min(opened, close) <= max(opened, close) <= high
        or volume < 0
    ):
        raise HistoricalDataError("Training bar has inconsistent prices or volume")
    return TrainingBar(open_ms, opened, high, low, close, volume)


def _read_window(connection: sqlite3.Connection, start_ms: int, end_ms: int) -> dict[int, TrainingBar]:
    rows = connection.execute(
        """
        SELECT open_ms, open_price, high, low, close, volume
        FROM training_bars_5m WHERE open_ms >= ? AND open_ms < ?
        """,
        (start_ms, end_ms),
    )
    return {opened: _parse_bar(opened, values, start_ms, end_ms) for opened, *values in rows}


def _load_cache(path: Path, start_ms: int, end_ms: int) -> dict[int, TrainingBar]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=10)) as connection, connection:
        tables = {
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        if tables - {_TABLE}:
            raise HistoricalDataError("Refusing to use an existing non-training database as a training cache")
        connection.execute(_SCHEMA)
        return _read_window(connection, start_ms, end_ms)


def _save_page(path: Path, start_ms: int, end_ms: int, page: dict[int, TrainingBar]) -> None:
    with closing(sqlite3.connect(path, timeout=10)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        cached = _read_window(connection, start_ms, end_ms)
        if any(open_ms in cached and cached[open_ms] != bar for open_ms, bar in page.items()):
            raise HistoricalDataError("Tokocrypto returned conflicting values for an already cached training bar")
        connection.executemany(
            """
            INSERT INTO training_bars_5m (open_ms, open_price, high, low, close, volume)
            VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (open_ms) DO NOTHING
            """,
            (
                (bar.open_ms, str(bar.open_price), str(bar.high), str(bar.low), str(bar.close), str(bar.volume))
                for bar in page.values()
            ),
        )


async def load_training_bars(
    client: httpx.AsyncClient, cache_path: Path, start_ms: int, end_ms: int, *, symbol: str = "BTCUSDT",
) -> list[TrainingBar]:
    """Read an hour-aligned, end-exclusive range with no missing or provisional bars."""
    if not isinstance(symbol, str) or not re.fullmatch(r"[A-Z0-9]{5,30}", symbol):
        raise ValueError("Training history requires a valid exchange symbol")
    if (
        type(start_ms) is not int or type(end_ms) is not int
        or not 0 < start_ms < end_ms <= time.time_ns() // 1_000_000
        or start_ms % _HOUR or end_ms % _HOUR
        or (end_ms - start_ms) // _WIDTH > _MAX_CANDLES
    ):
        raise ValueError("Training history requires a past, hour-aligned range within the candle limit")

    known = await asyncio.to_thread(_load_cache, cache_path, start_ms, end_ms)
    expected = (end_ms - start_ms) // _WIDTH
    if len(known) == expected:
        return [known[opened] for opened in range(start_ms, end_ms, _WIDTH)]

    clock = await _download(client, _TIME_URL)
    if not isinstance(clock, dict) or type(clock.get("timestamp")) is not int or clock["timestamp"] < end_ms:
        raise HistoricalDataError("Tokocrypto has not finalized the full training range")

    page_width = _MAX_LIMIT * _WIDTH
    for page_number, page_start in enumerate(range(start_ms, end_ms, page_width), 1):
        page_end = min(end_ms, page_start + page_width)
        timestamps = range(page_start, page_end, _WIDTH)
        if all(opened in known for opened in timestamps):
            continue
        payload = await _download(
            client, _KLINES_URL, symbol=symbol, interval="5m", limit=len(timestamps),
            startTime=page_start, endTime=page_end - 1,
        )
        rows = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(rows, list) or len(rows) > len(timestamps):
            raise HistoricalDataError("Tokocrypto returned an invalid training page")
        page = {}
        for row in rows:
            if not isinstance(row, list) or len(row) < 7:
                raise HistoricalDataError("Tokocrypto returned a malformed OHLCV row")
            bar = _parse_bar(row[0], row[1:6], page_start, page_end)
            if type(row[6]) is not int or row[6] != bar.open_ms + _WIDTH - 1 or bar.open_ms in page:
                raise HistoricalDataError("Tokocrypto returned a duplicate or misaligned training bar")
            page[bar.open_ms] = bar

        if any(opened not in page and opened not in known for opened in timestamps):
            raise HistoricalDataError(f"Missing five-minute OHLCV bars in training page starting {page_start}")
        await asyncio.to_thread(_save_page, cache_path, page_start, page_end, page)
        known.update(page)
        if page_number % 10 == 0 or len(known) == expected:
            logger.info("Training OHLCV cache progress: %s/%s verified bars", len(known), expected)
        if page_end < end_ms:
            await asyncio.sleep(0.2)

    return [known[opened] for opened in range(start_ms, end_ms, _WIDTH)]
