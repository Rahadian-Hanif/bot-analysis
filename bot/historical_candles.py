"""Cache finalized public Tokocrypto candles for historical evaluation."""

import asyncio
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

from .config import INTERVAL_MS
from .market import Candle, MarketDataError, _KLINES_URL, _MAX_LIMIT, _TIME_URL, _closed_candles, _payload


_DAY_MS = 86_400_000
_MAX_CANDLES = 100_000
_MAX_ATTEMPTS = 3
_MAX_RETRY_AFTER = 30

_SCHEMA = """
CREATE TABLE IF NOT EXISTS historical_candles (
    symbol TEXT NOT NULL,
    interval TEXT NOT NULL,
    open_time INTEGER NOT NULL,
    close_time INTEGER NOT NULL,
    closing_price TEXT NOT NULL,
    PRIMARY KEY (symbol, interval, open_time)
)
"""


class HistoricalDataError(ValueError):
    """Tokocrypto history could not be fetched or verified."""


@dataclass(frozen=True, slots=True)
class HistoryWindow:
    candles: list[Candle]
    start_ms: int
    end_ms: int
    expected_candles: int


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After", "").strip()
    if not value:
        return None
    if value.isascii() and value.isdecimal():
        # Durations exceeding the retry budget do not need an exact integer conversion.
        seconds = value.lstrip("0")
        return int(seconds or "0") if len(seconds) < 3 else _MAX_RETRY_AFTER + 1
    try:
        target = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    return max(0, (target - datetime.now(timezone.utc)).total_seconds())


async def _download(client: httpx.AsyncClient, url: str, **parameters: str | int):
    for attempt in range(_MAX_ATTEMPTS):
        last_attempt = attempt == _MAX_ATTEMPTS - 1
        try:
            response = await client.get(url, params=parameters, follow_redirects=False)
        except httpx.TransportError:
            if last_attempt:
                raise HistoricalDataError("Tokocrypto history was temporarily unreachable") from None
            await asyncio.sleep(2 ** attempt)
            continue

        status = response.status_code
        if status == 418:
            raise HistoricalDataError("Tokocrypto has temporarily blocked historical requests")
        if not last_attempt and (status in (408, 429) or status >= 500):
            delay = _retry_after(response)
            if delay is not None and delay > _MAX_RETRY_AFTER:
                raise HistoricalDataError("Tokocrypto asked for a longer wait before fetching more history")
            await asyncio.sleep(max(2 ** attempt, delay or 0))
            continue
        try:
            return _payload(response)
        except httpx.HTTPStatusError:
            raise HistoricalDataError(f"Tokocrypto history returned HTTP {status}") from None
        except MarketDataError as exc:
            raise HistoricalDataError(str(exc)) from None


def _validate_interval(candle: Candle, start: int, end: int, width: int) -> None:
    if (
        not start <= candle.open_time < end
        or (candle.open_time - start) % width
        or candle.close_time != candle.open_time + width - 1
        or not candle.close.is_finite()
        or candle.close <= 0
    ):
        raise HistoricalDataError("A historical candle falls outside the requested interval or has an invalid price")


def _read_window(
    connection: sqlite3.Connection, symbol: str, interval: str, start: int, end: int,
) -> dict[int, Candle]:
    rows = connection.execute(
        """
        SELECT open_time, close_time, closing_price FROM historical_candles
        WHERE symbol = ? AND interval = ? AND open_time >= ? AND open_time < ?
        """,
        (symbol, interval, start, end),
    )
    result = {}
    for opened, closed, price in rows:
        try:
            candle = Candle(opened, closed, Decimal(price))
            _validate_interval(candle, start, end, INTERVAL_MS[interval])
        except (InvalidOperation, TypeError):
            raise HistoricalDataError("A cached historical candle is malformed") from None
        result[opened] = candle
    return result


def _load_cache(path: Path, symbol: str, interval: str, start: int, end: int) -> dict[int, Candle]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=10)) as connection, connection:
        connection.execute(_SCHEMA)
        return _read_window(connection, symbol, interval, start, end)


def _save_page(
    path: Path, symbol: str, interval: str, start: int, end: int, candles: list[Candle],
) -> None:
    with closing(sqlite3.connect(path, timeout=10)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        cached = _read_window(connection, symbol, interval, start, end)
        if any(candle.open_time in cached and cached[candle.open_time] != candle for candle in candles):
            raise HistoricalDataError("Tokocrypto returned conflicting values for an already finalized candle")
        connection.executemany(
            """
            INSERT INTO historical_candles (symbol, interval, open_time, close_time, closing_price)
            VALUES (?, ?, ?, ?, ?) ON CONFLICT (symbol, interval, open_time) DO NOTHING
            """,
            ((symbol, interval, candle.open_time, candle.close_time, str(candle.close)) for candle in candles),
        )


async def backfill_history(
    client: httpx.AsyncClient, path: str | Path, symbol: str, interval: str, days: int = 180,
) -> HistoryWindow:
    """Fetch/cache missing historical pages and report gaps without interpolating them."""
    symbol = symbol.strip().upper()
    if len(symbol) > 50 or not re.fullmatch(r"[A-Z0-9]+/[A-Z0-9]+", symbol):
        raise ValueError("Symbol must use BASE/QUOTE format")
    if interval not in INTERVAL_MS:
        raise ValueError("Unsupported historical candle interval")
    if type(days) is not int or days < 1:
        raise ValueError("Historical range must contain at least one whole day")
    width = INTERVAL_MS[interval]
    expected = days * _DAY_MS // width
    if expected > _MAX_CANDLES:
        raise ValueError(f"Historical range exceeds {_MAX_CANDLES} candles at interval {interval}")

    clock = await _download(client, _TIME_URL)
    server_time = clock.get("timestamp") if isinstance(clock, dict) else None
    if type(server_time) is not int or server_time <= days * _DAY_MS:
        raise HistoricalDataError("Tokocrypto returned an invalid time for the requested historical range")
    end = server_time // width * width
    start = end - expected * width
    if start <= 0:
        raise HistoricalDataError("Tokocrypto returned an invalid starting time for historical candles")

    cache = Path(path)
    known = await asyncio.to_thread(_load_cache, cache, symbol, interval, start, end)
    page_width = _MAX_LIMIT * width
    for page_start in range(start, end, page_width):
        page_end = min(end, page_start + page_width)
        if all(open_time in known for open_time in range(page_start, page_end, width)):
            continue
        limit = (page_end - page_start) // width
        payload = await _download(
            client, _KLINES_URL, symbol=symbol.replace("/", ""), interval=interval,
            limit=limit, startTime=page_start, endTime=page_end - 1,
        )
        data = payload.get("data") if isinstance(payload, dict) else payload
        if isinstance(data, list) and len(data) > limit:
            raise HistoricalDataError("Tokocrypto exceeded the requested historical page size")
        try:
            page = _closed_candles(data, server_time, limit)
        except MarketDataError as exc:
            raise HistoricalDataError(str(exc)) from None
        for candle in page:
            _validate_interval(candle, page_start, page_end, width)
        if page:
            await asyncio.to_thread(_save_page, cache, symbol, interval, page_start, page_end, page)
            known.update((candle.open_time, candle) for candle in page)

    return HistoryWindow([known[opened] for opened in sorted(known)], start, end, expected)
