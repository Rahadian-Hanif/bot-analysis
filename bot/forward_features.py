"""Read finalized public candles for a single prospective paper BUY score."""

import httpx

from .config import Settings
from .historical_candles import HistoricalDataError, _download
from .market import _KLINES_URL, _MAX_LIMIT, _TIME_URL
from .training_market import _parse_bar
from .training_strategy import BAR_MS, HOUR_MS, SIGNAL_MS, features_for_buy_signal


async def public_buy_features(
    client: httpx.AsyncClient, signal_ms: int, settings: Settings,
) -> tuple[float, ...] | None:
    if type(signal_ms) is not int or signal_ms <= 0 or (signal_ms + 1) % SIGNAL_MS:
        raise ValueError("A forward score requires an exact fifteen-minute signal close.")
    end_ms = signal_ms + 1
    # Fifty-one complete hours are needed for both the current and prior SMA 50.
    hour_start = end_ms - end_ms % HOUR_MS - 51 * HOUR_MS
    signal_start = end_ms - (settings.slow_ma + 1) * SIGNAL_MS
    start_ms = min(hour_start, signal_start)
    count = (end_ms - start_ms) // BAR_MS
    if start_ms <= 0 or count > _MAX_LIMIT:
        raise ValueError("The forward-score history must fit within a public candle page.")

    clock = await _download(client, _TIME_URL)
    if not isinstance(clock, dict) or type(clock.get("timestamp")) is not int or clock["timestamp"] < end_ms:
        raise HistoricalDataError("Tokocrypto has not finalized the forward signal candle.")
    payload = await _download(
        client, _KLINES_URL, symbol="BTCUSDT", interval="5m", limit=count,
        startTime=start_ms, endTime=end_ms - 1,
    )
    rows = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(rows, list) or len(rows) != count:
        raise HistoricalDataError("The forward-score candle range is incomplete.")

    bars = []
    for expected_ms, row in zip(range(start_ms, end_ms, BAR_MS), rows):
        if (not isinstance(row, list) or len(row) < 7 or type(row[0]) is not int
                or type(row[6]) is not int or row[0] != expected_ms or row[6] != expected_ms + BAR_MS - 1):
            raise HistoricalDataError("The forward-score candles are missing, out of order, or misaligned.")
        bars.append(_parse_bar(row[0], row[1:6], start_ms, end_ms))
    return features_for_buy_signal(bars, signal_ms, settings)
