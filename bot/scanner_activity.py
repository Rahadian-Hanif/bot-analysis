"""Closed five-minute activity for the paper scanner, using its existing kline request."""

from dataclasses import dataclass
from decimal import Decimal
from math import isfinite
from statistics import median

import httpx

from .aggressive_paper_market import SCANNER_MARKETS
from .config import INTERVAL_MS
from .market import Candle, MarketDataError, _KLINES_URL, _MAX_LIMIT, _TIME_URL, _closed_candles, _payload


THRESHOLDS = {"volume_ratio": 2.0, "volatility_ratio": 1.5, "lookback": 20}
_WIDTH = INTERVAL_MS["5m"]


@dataclass(frozen=True, slots=True)
class ActivityCandle(Candle):
    high: Decimal
    low: Decimal
    quote_volume: Decimal


def _with_activity(bar: Candle, row: list) -> Candle:
    """A bad range or volume must not discard the close used by the original scanner."""
    if len(row) < 8:
        return bar
    values = (row[1], row[2], row[3], row[5], row[7])
    if any(isinstance(x, bool) or not isinstance(x, (Decimal, int, str)) for x in values):
        return bar
    try:
        opening, high, low, base, quote = map(Decimal, values)
    except (ValueError, ArithmeticError):
        return bar
    if not all(x.is_finite() for x in (opening, high, low, base, quote)):
        return bar
    if not (0 < low <= opening <= high and low <= bar.close <= high and min(base, quote) >= 0):
        return bar
    return ActivityCandle(bar.open_time, bar.close_time, bar.close, high, low, quote)


async def fetch_activity_candles(
    client: httpx.AsyncClient, market: str, interval: str, limit: int,
) -> list[Candle]:
    if market not in SCANNER_MARKETS or interval != "5m" or not 1 <= limit <= _MAX_LIMIT:
        raise ValueError("Unsupported scanner candle request.")
    clock = _payload(await client.get(_TIME_URL))
    server_time = clock.get("timestamp") if isinstance(clock, dict) else None
    if type(server_time) is not int or server_time <= 0:
        raise MarketDataError("Tokocrypto returned an invalid server timestamp")
    payload = _payload(await client.get(_KLINES_URL, params={
        "symbol": market.replace("/", ""), "interval": interval, "limit": min(limit + 1, _MAX_LIMIT),
    }))
    rows = payload.get("data") if isinstance(payload, dict) else payload
    closed = _closed_candles(rows, server_time, limit)
    by_time = {bar.open_time: bar for bar in closed}
    enriched = {}
    for row in rows:
        bar = by_time.get(row[0])
        if bar is None or row[6] != bar.close_time:
            continue
        candidate = _with_activity(bar, row)
        # Conflicting activity for the same close cannot establish a spike.
        previous = enriched.setdefault(bar.open_time, candidate)
        if previous != candidate:
            enriched[bar.open_time] = bar
    return [enriched[bar.open_time] for bar in closed]


def _ratio(series: list[Decimal]) -> float | None:
    base = median(series[:-1])
    if base <= 0:
        return None
    result = float(series[-1] / base)
    return result if isfinite(result) else None


def measure(candles: list[Candle]) -> dict:
    """Compare the last closed candle with the preceding 20, normalized by prior closes."""
    missing = dict(volume_ratio=None, volatility_ratio=None, volume_spike=False, volatility_spike=False, spike=False)
    size = THRESHOLDS["lookback"] + 2
    if len(candles) < size:
        return missing
    window = candles[-size:]
    start = window[0].open_time
    if start % _WIDTH or any(
        bar.open_time != start + i * _WIDTH or bar.close_time != bar.open_time + _WIDTH - 1
        or not bar.close.is_finite() or bar.close <= 0 for i, bar in enumerate(window)
    ):
        return missing
    volumes, ranges = [], []
    try:
        for prev, bar in zip(window, window[1:]):
            if not isinstance(bar, ActivityCandle) or not all(
                x.is_finite() for x in (bar.high, bar.low, bar.quote_volume)
            ) or not (0 < bar.low <= bar.close <= bar.high and bar.quote_volume >= 0):
                return missing
            volumes.append(bar.quote_volume)
            ranges.append((bar.high - bar.low) / prev.close)
        volume, volatility = _ratio(volumes), _ratio(ranges)
    except (ArithmeticError, ValueError):
        return missing
    volume_spike = volume is not None and volume >= THRESHOLDS["volume_ratio"]
    volatility_spike = volatility is not None and volatility >= THRESHOLDS["volatility_ratio"]
    return dict(
        volume_ratio=volume, volatility_ratio=volatility, volume_spike=volume_spike,
        volatility_spike=volatility_spike, spike=volume_spike and volatility_spike,
    )
