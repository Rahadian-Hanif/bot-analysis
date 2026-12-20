"""Match closed 5m momentum bursts to earlier, fee-adjusted 15m exits."""

from dataclasses import dataclass
from decimal import Decimal
from heapq import nsmallest
from math import isfinite, log2
from statistics import fmean, median
from sys import float_info

from .missed_features import _describe, signal_dynamics
from .missed_model import features
from .training_strategy import BAR_MS

_FLOORS = {
    "momentum_5_pct": .7, "momentum_15_pct": 1., "accel_5_pp": .5,
    "volume_ratio": 3., "volume_3_ratio": 3.,
}
_SPREAD = .20  # percentage points
_K = 25
_LIMIT = 1500


def _finite(value):
    try:
        return type(value) in (float, int, Decimal) and isfinite(value)
    except (ValueError, OverflowError):
        return False


def _complete(x):
    return (isinstance(x, dict) and isinstance(x.get("trigger"), str) and bool(x["trigger"].strip())
            and _finite(x.get("spread_pct")) and 0 <= x["spread_pct"] < 100
            and all(_finite(x.get(k)) for k in _FLOORS))


def signal_features(history, row):
    """Use the same candle window and spread convention as the measured examples."""
    if not history or not isinstance(row, dict) or type(row.get("signal_ms")) is not int:
        return {}
    try:
        window = history[-21:]
        dynamics = signal_dynamics(window)
        if not dynamics or window[-1].close_time != row["signal_ms"]:
            return {}
        quote = {key: row[key] for key in ("bid", "ask", "trigger")}
        if any(type(quote[side]) is bool for side in ("bid", "ask")):
            return {}
        x = features(quote, {**_describe(window), **dynamics})
        return x if _complete(x) else {}
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return {}


def detect(x) -> bool:
    # A high-volume burst can peak one bar early. Compare three closed bars
    # with the preceding three, even when the last bar alone lost volume.
    return _complete(x) and all(x[k] >= minimum for k, minimum in _FLOORS.items())


def _vector(x):
    # A doubling has the same distance at any scale, including volume outliers.
    return tuple(log2(x[k]) for k in _FLOORS) + (float(x["spread_pct"]) / _SPREAD,)


@dataclass(frozen=True, slots=True)
class _Sample:
    vector: tuple[float, ...]
    trigger: str
    net_per_usdt: float


@dataclass(frozen=True, slots=True)
class SurgeModel:
    samples: tuple[_Sample, ...] = ()

    @property
    def trained(self):
        return len(self.samples)

    def predict(self, x, budget=8):
        if not detect(x) or not _finite(budget) or not 0 < budget <= 8:
            return None
        target = _vector(x)

        def distance(sample):
            return sum(abs(a - b) for a, b in zip(target, sample.vector)) + (x["trigger"] != sample.trigger)

        nearest = nsmallest(_K, self.samples, key=distance)
        net = sorted(s.net_per_usdt * float(budget) for s in nearest)
        wins = sum(n > 0 for n in net)
        estimate = middle = None
        if net:
            # Cap the top decile of gains only. Keep losses intact so a rare
            # large winner cannot make an otherwise losing sample qualify.
            cap = max(0., net[-1 - len(net) // 10])
            estimate = fmean(min(v, cap) for v in net)
            middle = median(net)
        if x["spread_pct"] > _SPREAD:
            reason = "Spread melebihi 0,20%."
        elif len(net) < _K:
            reason = f"Baru {len(net)} dari 25 pembanding lonjakan tersedia."
        elif wins < 15:
            reason = f"Hanya {wins} dari 25 pembanding untung. Minimal 15."
        elif estimate <= 0 or middle <= 0:
            reason = "Estimasi atau median hasil bersih 15 menit belum positif."
        else:
            reason = None
        return dict(neighbors=len(net), wins=wins, estimate_usdt=estimate, median_net_usdt=middle,
                    qualified=reason is None, reason=reason or "Lonjakan memenuhi syarat model 15 menit.")


def fit(bank, signal_ms):
    """Learn only from earlier closed bursts with a measured exit before this signal."""
    if type(signal_ms) is not int or signal_ms <= 0:
        return SurgeModel()
    rows = {}
    seen, duplicates = set(), set()
    for row in bank or ():
        if not isinstance(row, dict):
            continue
        key, signal, checked = (row.get(k) for k in ("id", "signal", "checked"))
        market, x = row.get("market"), row.get("x")
        net, limit = row.get("net"), row.get("limit")
        # The first quote may lag the close by 60s and the exit bid by
        # another 60s. Ignore any label outside the observer's 15m window.
        if (not all(type(v) is int for v in (key, signal, checked))
                or not 0 < signal < checked < signal_ms
                or not 3 * BAR_MS <= checked - signal <= 3 * BAR_MS + 120_000
                or not isinstance(market, str) or not market.endswith("/USDT") or not market[:-5].isalnum()
                or not detect(x) or not _finite(net) or not _finite(limit) or not 0 < float(limit) <= 8
                or abs(float(net) / float(limit)) >= float_info.max / (16 * _K)):
            continue
        identity = (market, signal)
        if identity in seen:
            duplicates.add(identity)
        seen.add(identity)
        rows[key] = row if key not in rows else None
    unique = (r for r in rows.values() if r and (r["market"], r["signal"]) not in duplicates)
    recent = nsmallest(_LIMIT, unique, key=lambda r: (-r["checked"], r["id"]))
    return SurgeModel(tuple(_Sample(_vector(r["x"]), r["x"]["trigger"], float(r["net"]) / float(r["limit"]))
                            for r in recent))
