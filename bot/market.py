"""Public Tokocrypto main-market candle feed."""

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx


_TIME_URL = "https://www.tokocrypto.com/open/v1/common/time"
_KLINES_URL = "https://www.tokocrypto.site/api/v3/klines"
_MAX_LIMIT = 1000
CANDLE_INTERVALS = frozenset(
    {
        "1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h",
        "1d", "3d", "1w", "1M",
    }
)


class MarketDataError(ValueError):
    """Tokocrypto returned a response that cannot be used to make a decision."""


@dataclass(frozen=True, slots=True)
class Candle:
    open_time: int
    close_time: int
    close: Decimal


def _payload(response: httpx.Response) -> Any:
    response.raise_for_status()
    try:
        payload = response.json(parse_float=Decimal)
    except ValueError as exc:
        raise MarketDataError("Tokocrypto returned invalid JSON") from exc
    if isinstance(payload, dict) and payload.get("code") != 0:
        raise MarketDataError(f"Tokocrypto API error code {payload.get('code')!r}")
    return payload


def _closed_candles(data: Any, server_time: int, limit: int) -> list[Candle]:
    if not isinstance(data, list):
        raise MarketDataError("Tokocrypto returned an invalid candle list")

    by_open_time: dict[int, Candle] = {}
    for row in data:
        if not isinstance(row, list) or len(row) < 7:
            raise MarketDataError("Tokocrypto returned an invalid candle row")
        open_time, close_time = row[0], row[6]
        if type(open_time) is not int or type(close_time) is not int:
            raise MarketDataError("Tokocrypto returned non-integer candle timestamps")
        if not 0 < open_time < close_time:
            raise MarketDataError("Tokocrypto returned invalid candle timestamps")
        if close_time >= server_time:
            continue

        try:
            if not isinstance(row[4], (str, int, Decimal)) or isinstance(row[4], bool):
                raise MarketDataError("Tokocrypto returned an invalid closing price")
            close = Decimal(row[4])
        except InvalidOperation as exc:
            raise MarketDataError("Tokocrypto returned an invalid closing price") from exc
        if not close.is_finite() or close <= 0:
            raise MarketDataError("Tokocrypto returned a non-positive or non-finite price")

        candle = Candle(open_time, close_time, close)
        previous = by_open_time.setdefault(open_time, candle)
        if previous != candle:
            raise MarketDataError("Tokocrypto returned conflicting candles for the same time")

    return [by_open_time[key] for key in sorted(by_open_time)[-limit:]]


async def fetch_candles(
    client: httpx.AsyncClient, symbol: str, interval: str, limit: int
) -> list[Candle]:
    """Return up to `limit` finalized candles in chronological order."""
    pair = symbol.strip().upper()
    if len(pair) > 50 or not re.fullmatch(r"[A-Z0-9]+(?:[/_][A-Z0-9]+)?", pair):
        raise ValueError("Symbol must use main-market format such as BTC/USDT")
    if interval not in CANDLE_INTERVALS:
        raise ValueError(f"Unsupported Tokocrypto candle interval: {interval!r}")
    if not 1 <= limit <= _MAX_LIMIT:
        raise ValueError(f"Candle limit must be between 1 and {_MAX_LIMIT}")

    # Read exchange time first so a candle closing during the request is skipped.
    time_payload = _payload(await client.get(_TIME_URL))
    server_time = time_payload.get("timestamp") if isinstance(time_payload, dict) else None
    if type(server_time) is not int or server_time <= 0:
        raise MarketDataError("Tokocrypto returned an invalid server timestamp")

    response = await client.get(
        _KLINES_URL,
        params={
            "symbol": pair.replace("/", "").replace("_", ""),
            "interval": interval,
            "limit": min(limit + 1, _MAX_LIMIT),
        },
    )
    payload = _payload(response)
    data = payload.get("data") if isinstance(payload, dict) else payload
    return _closed_candles(data, server_time, limit)
