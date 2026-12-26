"""Forward-only estimates of net 30/60/120 minute exits after a 5m breakout."""

import json
from dataclasses import dataclass
from decimal import Decimal
from math import isfinite
from statistics import fmean, median
from sys import float_info

from .combined_strategy import BREAKOUT, MIN_WINS
from .momentum_model import _WEIGHTS, _complete, _vector
from .training_strategy import BAR_MS

HORIZONS = (30, 60, 120)
_K = 25
_MINUTE = 60_000
_SPREAD = .20  # Percentage points, as in the short surge model.

# Limit the primary-key lookups before touching the JSON or any outcome.
# Only the first observed quote and labels known before this close are eligible.
_QUERY = """
    WITH recent AS (
        SELECT id FROM observations
        WHERE period=:period AND decision='rejected' AND signal>=:period
              AND signal<:close-1800000
        ORDER BY signal DESC,id LIMIT 12000
    )
    SELECT a.market,a.signal,m.features,a.candidate,MAX(o.observed),
           MAX(CASE WHEN o.minutes=30 THEN o.net END),
           MAX(CASE WHEN o.minutes=60 THEN o.net END),
           MAX(CASE WHEN o.minutes=120 THEN o.net END)
    FROM recent r JOIN observations a ON a.id=r.id
    JOIN momentum_cases m ON m.observation=a.id
    JOIN outcomes o ON o.observation=a.id AND o.minutes IN (30,60,120)
    WHERE a.observed BETWEEN a.signal+1 AND a.signal+60000
          AND m.created>=a.observed AND m.created<:close
          AND CASE WHEN json_valid(m.features) THEN json_extract(m.features,'$.trigger') END=:trigger
          AND o.status='measured' AND o.observed<:close
          AND o.due=a.observed+o.minutes*60000 AND o.observed BETWEEN o.due AND o.due+60000
    GROUP BY a.id ORDER BY a.signal DESC,a.id LIMIT 1500
"""


def _breakout(x):
    return (_complete(x) and x["trigger"] == BREAKOUT and x["momentum_5_pct"] > 0
            and x["momentum_15_pct"] > 0 and x["volume_ratio"] >= 2 and x["volume_growth_ratio"] > 1)


def acceleration_pattern(x):
    """A rising 5m bar, positive 15m momentum and a growing volume burst."""
    return (x.get("volume_ratio", 0) >= 3 and x["volume_growth_ratio"] > 1
            and x["momentum_5_pct"] >= .30 and x["momentum_15_pct"] > 0
            and x["accel_5_pp"] >= .20)


def accelerating(x):
    return _breakout(x) and acceleration_pattern(x)


def _per_unit(raw, cap):
    try:
        value = float(raw) / cap
    except (TypeError, ValueError, ArithmeticError):
        return None
    # Leave room for both budget scaling and summation. Never silently trim a loss.
    return value if abs(value) < float_info.max / (16 * _K) else None


@dataclass(frozen=True, slots=True)
class _Example:
    market: str
    signal: int
    vector: tuple[float, ...]
    returns: tuple[float | None, ...]
    spread: float
    accelerating: bool


def _forecast(nearest, index, budget, spread, *, early=False):
    minutes = HORIZONS[index]
    net = []
    chosen = {}
    for sample in nearest:
        value = sample.returns[index]
        if value is None:
            continue
        # One multi-candle rally must not get a vote for each adjacent breakout.
        stamps = chosen.setdefault(sample.market, [])
        if any(abs(t - sample.signal) <= minutes * _MINUTE for t in stamps):
            continue
        stamps.append(sample.signal)
        if early and spread > sample.spread:
            # Reprice the proceeds for any extra spread. Historical observations
            # already include both fees and slippage. Never credit a tighter spread.
            value -= max(0., 1 + value) * (spread - sample.spread) / (100 - sample.spread)
        net.append(value * budget)
        if len(net) == _K:
            break
    net.sort()
    count = len(net)
    wins = sum(v > 0 for v in net)
    estimate = middle = None
    if count:
        ceiling = max(0., net[-1 - count // 10])
        estimate = fmean(min(v, ceiling) for v in net)
        middle = median(net)
    return dict(minutes=minutes, wins=wins, neighbors=count, probability=wins / count if count else None,
                estimated_net_usdt=estimate, median_net_usdt=middle,
                qualified=count == _K and wins >= MIN_WINS and (early or spread <= _SPREAD)
                and estimate > 0 and middle > 0)


@dataclass(frozen=True, slots=True)
class ContinuationModel:
    _scales: tuple = ()
    _samples: tuple[_Example, ...] = ()
    learned_until_ms: int | None = None

    @property
    def trained(self):
        return len(self._samples)

    def predict(self, x: dict, budget: Decimal, *, early=False) -> list[dict]:
        """Use the same empirical momentum and volume ranks as the 15m learner."""
        try:
            valid = (type(budget) in (Decimal, float, int) and isfinite(budget) and 0 < float(budget) <= 8)
        except (ArithmeticError, ValueError):
            valid = False
        if not valid or not self._samples or not _breakout(x) or (early and not accelerating(x)):
            return [_forecast((), i, 0., 0.) for i in range(len(HORIZONS))]
        target = _vector(self._scales, x)

        def distance(sample):
            return sum(abs(t - v) for t, v in zip(target, sample.vector))

        # Stable tie-breaking by recency and observation ID, independent of profit.
        candidates = (s for s in self._samples if not early or s.accelerating)
        ordered = sorted(candidates, key=distance)
        return [_forecast(ordered, i, float(budget), x["spread_pct"], early=early)
                for i in range(len(HORIZONS))]


def load(db, period: int, signal: int) -> ContinuationModel:
    """Build a bounded, read-only training set within the caller's verified fee period."""
    if type(signal) is not int or type(period) is not int or not 0 <= period < signal < 2**63:
        return ContinuationModel()
    rows = []
    latest = 0
    for market, stamp, raw, candidate, measured, *labels in db.execute(
            _QUERY, dict(period=period, close=signal, trigger=BREAKOUT)):
        if (type(stamp) is not int or (stamp + 1) % BAR_MS
                or not isinstance(market, str) or not market.endswith("/USDT") or not market[:-5].isalnum()):
            continue
        try:
            x, entry = json.loads(raw), json.loads(candidate)
            if (not _breakout(x) or not isinstance(entry, dict) or entry.get("trigger") != BREAKOUT
                    or isinstance(entry.get("order_limit_usdt"), bool)):
                continue
            cap = float(entry.get("order_limit_usdt"))
        except (TypeError, ValueError, ArithmeticError):
            continue
        if not 0 < cap <= 8:
            continue
        returns = tuple(_per_unit(label, cap) for label in labels)
        if any(v is not None for v in returns):
            latest = max(latest, measured)
            rows.append((market, stamp, x, returns))
    if not rows:
        return ContinuationModel()
    scales = tuple((k, tuple(sorted(x[k] for _, _, x, _ in rows))) for k in _WEIGHTS)
    samples = tuple(_Example(market, stamp, _vector(scales, x), returns, x["spread_pct"], accelerating(x))
                    for market, stamp, x, returns in rows)
    return ContinuationModel(scales, samples, latest)
