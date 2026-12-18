"""Time-ordered analogs for 15-minute net outcomes of rejected BUYs."""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from heapq import nsmallest
from math import isfinite

from .training_strategy import BAR_MS

_LIMIT = 1500
_MIN_HISTORY = 15
_K = 7
# Emphasize the newest price and volume changes without boosting profitable
# examples. The trigger mismatch counts as one additional unit of distance.
_WEIGHTS = {
    "momentum_5_pct": 2, "accel_5_pp": 2, "momentum_15_pct": 1, "momentum_60_pct": 1,
    "volume_growth_ratio": 2, "volume_accel": 2, "volume_ratio": 1, "volume_3_ratio": 1,
    "sma_gap_pct": 1, "volatility_pct": 1, "spread_pct": 1,
}
_NONNEGATIVE = ("volume_ratio", "volume_growth_ratio", "volume_3_ratio", "volatility_pct", "spread_pct")


def _finite(value):
    try:
        return type(value) in (float, int) and isfinite(value)
    except OverflowError:
        return False


def _complete(x):
    return (isinstance(x, dict) and isinstance(x.get("trigger"), str) and bool(x["trigger"].strip())
            and all(_finite(x.get(key)) for key in _WEIGHTS)
            and all(x[key] >= 0 for key in _NONNEGATIVE) and x["spread_pct"] < 100)


def _vector(scales, x):
    """Weighted empirical midranks, so large volume spikes have bounded influence."""
    return tuple(_WEIGHTS[k] * (bisect_left(v, x[k]) + bisect_right(v, x[k])) / (2 * len(v))
                 for k, v in scales)


@dataclass(frozen=True, slots=True)
class _Sample:
    trigger: str
    vector: tuple[float, ...]
    net: float
    reference: bool


@dataclass(frozen=True, slots=True)
class MomentumModel:
    trained: int
    profitable: int
    _scales: tuple[tuple[str, tuple[float, ...]], ...] = ()
    _samples: tuple[_Sample, ...] = ()

    def predict(self, x: dict) -> dict | None:
        if not self._samples or not _complete(x):
            return None
        query = _vector(self._scales, x)
        total_weight = 1 + sum(_WEIGHTS[key] for key, _ in self._scales)

        def distance(sample):
            gap = sum(abs(a - b) for a, b in zip(query, sample.vector))
            return (gap + int(x["trigger"] != sample.trigger)) / total_weight

        nearest = nsmallest(_K, self._samples, key=distance)
        # The offset prevents one exact match from overwhelming the other six.
        weights = [1 / (0.05 + distance(sample)) for sample in nearest]
        total = sum(weights)
        estimate = sum(sample.net * (w / total) for sample, w in zip(nearest, weights))
        if not isfinite(estimate):
            return None
        return dict(estimate_usdt=estimate, similar=any(s.reference for s in nearest),
                    neighbors=_K, wins=sum(s.net > 0 for s in nearest), train_size=self.trained)


def _recent(rows, signal):
    if type(signal) is not int or signal <= 0:
        return []
    unique = {}
    for row in rows:
        if (not isinstance(row, dict) or type(row.get("id")) is not int
                or type(row.get("checked")) is not int or not 0 < row["checked"] < signal
                or not _finite(row.get("net")) or type(row.get("reference", False)) is not bool
                or not _complete(row.get("x"))):
            continue
        # Exclude conflicting IDs entirely. A future label must not disqualify
        # a sample that was unique at the time of the forecast.
        key = row["id"]
        unique[key] = row if key not in unique else None
    # This order also breaks equal-distance ties independently of profit.
    return nsmallest(_LIMIT, (r for r in unique.values() if r is not None),
                     key=lambda r: (-r["checked"], r["id"]))


def training_bank(rows: list[dict], now: int) -> list[dict]:
    # Retain the full window as of the current signal as well as outcomes
    # received since the close. A late bid must not displace an older neighbor.
    signal = now - now % BAR_MS - 1
    return _recent(rows, signal) + [r for r in rows if signal <= r["checked"] <= now]


def fit(rows: list[dict], signal: int) -> MomentumModel:
    """Fit once per signal time. Keep only outcomes known before candle close."""
    train = _recent(rows, signal)
    count = len(train)
    wins = sum(r["net"] > 0 for r in train)
    if count < _MIN_HISTORY:
        return MomentumModel(count, wins)
    scales = {}
    for key in _WEIGHTS:
        values = tuple(sorted(r["x"][key] for r in train))
        if values[0] != values[-1]:
            scales[key] = values
    if (len(scales) < 4 or not any(k.startswith("volume_") for k in scales)
            or not any(k.startswith("momentum_") or k == "accel_5_pp" for k in scales)):
        return MomentumModel(count, wins)
    fields = tuple(scales.items())
    samples = tuple(_Sample(r["x"]["trigger"], _vector(fields, r["x"]), r["net"], r.get("reference", False))
                    for r in train)
    return MomentumModel(count, wins, fields, samples)
