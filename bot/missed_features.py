"""Price and activity at a rejected BUY, isolated from later scanner candles."""

import sqlite3
from collections import defaultdict
from contextlib import closing
from decimal import Decimal
from math import isfinite
from pathlib import Path
from statistics import median, pstdev

from .candle_cache import CandleCache, _unpack
from .full_universe import Pair
from .market import Candle
from .scanner_activity import ActivityCandle, _ratio
from .training_strategy import BAR_MS


def signal_dynamics(window: list[Candle]) -> dict[str, float]:
    """Use the last 21 closed 5m bars, with the signal candle supplied last."""
    if not window or len(window) < 21:
        return {}
    bars = window[-21:]
    volumes = []
    for i, bar in enumerate(bars):
        if (not isinstance(bar, ActivityCandle) or type(bar.open_time) is not int
                or type(bar.close_time) is not int or bar.open_time < 0 or bar.open_time % BAR_MS
                or bar.open_time != bars[0].open_time + i * BAR_MS
                or bar.close_time != bar.open_time + BAR_MS - 1):
            return {}
        if not all(isinstance(v, Decimal) and v.is_finite()
                   for v in (bar.close, bar.high, bar.low, bar.quote_volume)):
            return {}
        if not 0 < bar.low <= bar.close <= bar.high or bar.quote_volume < 0:
            return {}
        volumes.append(bar.quote_volume)
    try:
        baseline = median(volumes[:-1])
        prior_three = sum(volumes[-6:-3])
        if not baseline or not prior_three or not volumes[-2]:
            return {}
        a, b, c = (bar.close for bar in bars[-3:])
        result = {
            "accel_5_pp": float(100 * (c / b - b / a)),
            "volume_growth_ratio": float(volumes[-1] / volumes[-2]),
            "volume_accel": float((volumes[-1] - 2 * volumes[-2] + volumes[-3]) / baseline),
            "volume_3_ratio": float(sum(volumes[-3:]) / prior_three),
        }
    except ArithmeticError:
        return {}
    return result if all(map(isfinite, result.values())) else {}


def _describe(window: list[Candle]) -> dict[str, float]:
    prices = [bar.close for bar in window[-13:]]
    returns = [(b / a - 1) * 100 for a, b in zip(prices, prices[1:])]
    result = {
        f"momentum_{steps * 5}_pct": float((prices[-1] / prices[-1 - steps] - 1) * 100)
        for steps in (1, 3, 12)
    }
    result["sma_gap_pct"] = float(((sum(prices[-5:]) / 5) / (sum(prices) / 13) - 1) * 100)
    result["volatility_pct"] = float(pstdev(returns))
    if all(isinstance(bar, ActivityCandle) for bar in window):
        ratio = _ratio([bar.quote_volume for bar in window])
        if ratio is not None:
            result["volume_ratio"] = ratio
    return result


def candle_features(directory: Path, rows: list[dict], *, with_dynamics: bool = False) -> dict[int, dict[str, float]]:
    """Use the 20 preceding bars and the signal bar. Never substitute a later close."""
    groups = defaultdict(list)
    for row in rows:
        signal, observed, kind = row["signal"], row["observed"], row["kind"]
        if (type(signal) is int and type(observed) is int and signal < observed <= signal + BAR_MS
                and (signal + 1) % BAR_MS == 0 and type(kind) is int and kind in (1, 3)):
            groups[Pair(row["market"], kind, None)].append(row)
    features = {}
    if not groups:
        return features
    try:
        uri = CandleCache(directory).path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=.1)) as db:
            for pair, signals in groups.items():
                # Fetch one blob, releasing SQLite's read lock before decoding and scoring.
                record = db.execute("""SELECT end_ms,payload FROM windows
                                    WHERE market=? AND kind=? AND symbol=?""",
                                    (pair.market, pair.kind, pair.symbol)).fetchone()
                if not record or not (bars := _unpack(pair, *record)):
                    continue
                # _unpack checks market identity and all 100 contiguous 5m boundaries.
                for row in signals:
                    stop = (row["signal"] + 1 - bars[0].open_time) // BAR_MS
                    if not 21 <= stop <= len(bars) or bars[stop - 1].close_time != row["signal"]:
                        continue
                    try:
                        window = bars[stop - 21:stop]
                        values = _describe(window)
                        if with_dynamics:
                            values.update(signal_dynamics(window))
                    except (ArithmeticError, ValueError):
                        continue
                    if all(map(isfinite, values.values())):
                        features[row["id"]] = values
    except sqlite3.OperationalError as exc:
        # Do not permanently freeze empty features because a writer was committing.
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise
    except (OSError, sqlite3.Error):
        # Incomplete cache coverage is reported separately from the outcome count.
        pass
    return features
