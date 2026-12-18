"""Price and activity at a rejected BUY, isolated from later scanner candles."""

import sqlite3
from collections import defaultdict
from contextlib import closing
from math import isfinite
from pathlib import Path
from statistics import pstdev

from .candle_cache import CandleCache, _unpack
from .full_universe import Pair
from .market import Candle
from .scanner_activity import ActivityCandle, _ratio
from .training_strategy import BAR_MS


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


def candle_features(directory: Path, rows: list[dict]) -> dict[int, dict[str, float]]:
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
                        values = _describe(bars[stop - 21:stop])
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
