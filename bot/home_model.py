"""Point-in-time surge analogues for all USDT pairs. Pure functions, no order access.

Amounts are net USDT on 8 USDT. A score needs 8 analogues. Readiness requires
30 decision-aligned outcomes across 8 markets and 6 UTC hour buckets. Older
scanner samples may inform warm-up scores and coarse ordering only.
"""

from collections import defaultdict
from math import asinh, expm1, isfinite, log1p, sqrt
from statistics import fmean

from .candle_cache import _valid
from .missed_features import _describe, signal_dynamics
from .profit_model import MINUTE, WINDOW, bucket
from .scanner_activity import ActivityCandle
from .training_strategy import BAR_MS


EVIDENCE_MAX_AGE_MS = 12 * MINUTE
_BASE = ("change", "volume", "momentum", "acceleration", "growth", "volatility")
_EXTRA = ("momentum15", "high_gap", "volume_accel", "persistence")


def _finite(*values):
    return all(type(x) in (int, float) and -1e9 < x < 1e9 and isfinite(x) for x in values)


def _phase(x):
    # A weakening rally or rejection far below the recent high is a separate regime.
    speed, accel = x["momentum"], x["acceleration"]
    near_high = x.get("high_gap", 0) >= -max(.5, x["volatility"])
    if (speed < 0 and accel <= 0 or
            x.get("momentum15", speed) > 0 and not near_high and (accel < 0 or x["growth"] < 1)):
        return "exhaustion"
    if (speed > 0 and accel > 0 and x.get("momentum15", speed) > 0
            and (near_high or x.get("persistence", 0) >= 2)):
        return "continuation"
    if x["volume"] >= 3 and (accel > 0 or speed <= .2):
        return "early"
    return "neutral"


def _valid_vector(x, full):
    return (isinstance(x, dict) and _finite(*(x.get(k) for k in _BASE))
            and x["change"] >= .2 and x["volume"] >= 2 and x["momentum"] > -100
            and x["growth"] >= 0 and x["volatility"] >= 0
            and (not full or (_finite(*(x.get(k) for k in _EXTRA)) and 0 <= x["persistence"] <= 3
                              and int(x["persistence"]) == x["persistence"]
                              and type(x.get("close_ms")) is int and x["close_ms"] > 0))
            and x.get("phase") == _phase(x))


def features(history, change, volume):
    """Use the closed minute plus a contiguous 100-bar window of closed 5m candles."""
    if (not history or not all(isinstance(b, ActivityCandle) for b in history)
            or type(history[-1].close_time) is not int or not _valid(history, history[-1].close_time + 1)
            or not _finite(change, volume)):
        return None
    try:
        d = signal_dynamics(history)
        if not d:
            return None
        info = _describe(history[-21:])
        high = max(b.high for b in history[-13:-1])
        x = dict(change=change, volume=volume, momentum=info["momentum_5_pct"],
                 acceleration=d["accel_5_pp"], growth=d["volume_growth_ratio"],
                 volatility=info["volatility_pct"], momentum15=info["momentum_15_pct"],
                 high_gap=float(100 * (history[-1].close / high - 1)), volume_accel=d["volume_accel"],
                 persistence=sum(b.close > a.close for a, b in zip(history[-4:-1], history[-3:])),
                 close_ms=history[-1].close_time)
        x["phase"] = _phase(x)
        return x if _valid_vector(x, True) else None
    except (ArithmeticError, ValueError, TypeError):
        return None


def legacy(six_vector):
    """Decode the original six features. Never fabricate the four missing fields."""
    if not isinstance(six_vector, (tuple, list)) or len(six_vector) != 6 or not _finite(*six_vector):
        return None
    x = dict(zip(_BASE, six_vector))
    try:
        x["volume"], x["growth"] = round(expm1(x["volume"]), 10), expm1(x["growth"])
    except OverflowError:
        return None
    x["phase"] = _phase(x)
    return x if _valid_vector(x, False) else None


def _market(name):
    return (isinstance(name, str) and name.endswith("/USDT") and name[:-5].isalnum()
            and name == name.upper())


def _close(signal):
    return (signal + 1) // BAR_MS * BAR_MS - 1


def _valid_row(r, cutoff):
    if not isinstance(r, dict) or not _market(r.get("market")) or type(r.get("aligned")) is not bool:
        return False
    t, start, end = (r.get(k) for k in ("signal", "observed", "measured"))
    return (all(type(v) is int for v in (t, start, end)) and t > 0 and (t+1) % MINUTE == 0
            and cutoff-WINDOW <= t < start <= t+MINUTE and start+5*MINUTE <= end <= start+330_000
            and end < cutoff and _finite(r.get("net3"), r.get("net5"), r.get("cost_bps"))
            and min(r["net3"], r["net5"]) >= -8 and 0 < r["cost_bps"] <= 120
            and _valid_vector(r.get("features"), r["aligned"])
            and (not r["aligned"] or r["features"]["close_ms"] == _close(t)))


def _distance(a, b, gap, aligned):
    # Fixed units in percentage points and log volume, independent of P&L.
    diffs = [abs(a["change"]-b["change"]) / max(.5, a["change"]*.5),
             abs(log1p(a["volume"])-log1p(b["volume"])),
             abs(a["momentum"]-b["momentum"]) / 1.5,
             abs(a["acceleration"]-b["acceleration"]) / 1.5,
             abs(log1p(a["growth"])-log1p(b["growth"])),
             abs(a["volatility"]-b["volatility"]), gap / 10]
    if aligned:
        diffs.extend((abs(a["high_gap"]-b["high_gap"]) / 2,
                      abs(a["momentum15"]-b["momentum15"]) / 3,
                      abs(asinh(a["volume_accel"])-asinh(b["volume_accel"])) / 2,
                      abs(a["persistence"]-b["persistence"])))
    return fmean(diffs) if max(diffs) <= 3 else float("inf")


def _balanced(rows, market, limit=60):
    counts = defaultdict(int)
    result = []
    for row in rows:
        name = row["market"]
        if counts[name] < (6 if name == market else 4):
            counts[name] += 1
            result.append(row)
            if len(result) == limit:
                break
    return result


def fresh(latest, cutoff, now):
    return type(latest) is int and 0 < latest < cutoff <= now and now - latest <= EVIDENCE_MAX_AGE_MS


def coverage(rows):
    return dict(aligned=len(rows), markets=len({r["market"] for r in rows}),
                hours=len({r["observed"] // 3600000 for r in rows}),
                latest=max((r["measured"] for r in rows), default=0))


def diverse(stats, minimum=30, markets=8):
    return (stats.get("aligned", 0) >= minimum and stats.get("markets", 0) >= markets
            and stats.get("hours", 0) >= 6)


def _estimate(rows, market, cost):
    """Shrink each coin toward the peer mean with 18 pseudo-observations."""
    def pool(values):
        local = [v for v, r in zip(values, rows) if r["market"] == market]
        peers = [v for v, r in zip(values, rows) if r["market"] != market]
        return (sum(local) + 18 * fmean(peers)) / (len(local) + 18)

    def adjusted(key):
        # Keep losses. Cap isolated surges and charge extra current friction only.
        values = [min(.8, r[key]) - 8*max(0, cost-r["cost_bps"])/10000 for r in rows]
        values[values.index(max(values))] = min(max(values), max(0, sorted(values)[-2]))
        return values
    early, late = adjusted("net3"), adjusted("net5")
    return pool(early), pool(late), pool([x > 0 for x in late])


def _recovery(rows, market, cutoff, now):
    # Conditional on a loss no greater than 0.5% of the 8 USDT benchmark at 3m.
    subset = [r for r in rows if -.04 <= r["net3"] <= 0]
    n = len(subset)
    stats = coverage(subset)
    if n < 8:
        return n, None, False, stats["latest"]
    p = sum(r["net5"] > 0 for r in subset) / n
    # Conservative Wilson upper bound (z=2), plus deterioration in actual net.
    upper = (p + 2/n + 2*sqrt(p*(1-p)/n + 1/n**2)) / (1 + 4/n)
    adverse = (diverse(stats) and fresh(stats["latest"], cutoff, now) and upper < .20
               and sum(r["net5"]-r["net3"] for r in subset) < 0
               and not any(r["market"] == market and r["net5"] > 0 for r in subset))
    return n, p, adverse, stats["latest"]


class Model:
    def __init__(self, rows, cutoff):
        self.cutoff = cutoff
        self.trained = len(rows)
        self.aligned = sum(r["aligned"] for r in rows)
        self.latest = max((r["measured"] for r in rows if r["aligned"]), default=0)
        self.markets = len({r["market"] for r in rows})
        self._phases = defaultdict(list)
        self._radar = defaultdict(list)
        for r in reversed(rows):
            x = r["features"]
            self._phases[x["phase"]].append(r)
            self._radar[bucket(x["change"], x["volume"], 0)].append(r)

    def _matches(self, market, x, cost):
        if (not _market(market) or not _valid_vector(x, True) or x["close_ms"] != _close(self.cutoff)
                or not _finite(cost) or not 0 < cost <= 120):
            return []
        scored = []
        for row in self._phases.get(x["phase"], ()):
            distance = _distance(x, row["features"], abs(cost-row["cost_bps"]), row["aligned"])
            if distance <= 1:
                scored.append((not row["aligned"], distance, row))
        scored.sort(key=lambda t: t[:2])
        return _balanced((item[2] for item in scored), market)

    def evidence(self, market, features, cost_bps):
        """Only same-phase decision quotes qualify as continuation evidence."""
        if not isinstance(features, dict) or features.get("phase") != "continuation":
            return []
        return [dict(r, features=r["features"].copy()) for r in self._matches(market, features, cost_bps)
                if r["aligned"]]

    def predict(self, market, features, cost_bps, *, now=None):
        now = self.cutoff if now is None else now
        matches = self._matches(market, features, cost_bps)
        aligned = [r for r in matches if r["aligned"]]
        stats = coverage(aligned)
        ready = diverse(stats) and fresh(stats["latest"], self.cutoff, now)
        rows = aligned if ready else matches
        a, b, p = _estimate(rows, market, cost_bps) if len(rows) >= 8 else (None, None, None)
        n, recovery, adverse, recovery_latest = _recovery(aligned, market, self.cutoff, now)
        phase = features.get("phase") if isinstance(features, dict) else None
        return dict(phase=phase, n=len(rows), **stats, legacy=len(rows)-len(aligned),
                    local=sum(r["market"] == market for r in rows), probability=p, net3=a, net5=b,
                    recovery_n=n, recovery=recovery, recovery_latest=recovery_latest, adverse=adverse, ready=ready,
                    rank=min(a, b) if ready else 0.)

    def priority(self, market, change, volume):
        """Minute-only ordering before local price verification. No admission decision."""
        if not _market(market) or not _finite(change, volume) or change < .2 or volume < 2:
            return 0.
        group = self._radar.get(bucket(change, volume, 0), ())
        rows = _balanced((r for r in group if r["aligned"]), market)
        stats = coverage(rows)
        if self.aligned and not fresh(stats["latest"], self.cutoff, self.cutoff):
            return 0.
        limit = 1.
        if not diverse(stats):
            rows = _balanced(group, market, 90)
            if not diverse(coverage(rows), 60, 12):
                return 0.
            limit = .05
        a, b, p = _estimate(rows, market, 0)
        return limit * p if min(a, b) > 0 else 0.


def fit(rows, cutoff):
    """First available non-overlapping entry per pair, bounded by seven days."""
    if type(cutoff) is not int or cutoff <= 0:
        raise ValueError("Invalid surge model cutoff")
    history = sorted((r for r in rows if _valid_row(r, cutoff)),
                     key=lambda r: (r["signal"], not r["aligned"], r["observed"], r["market"]))
    selected, last = [], {}
    for row in history:
        if row["observed"] <= last.get(row["market"], 0):
            continue
        last[row["market"]] = row["measured"]
        selected.append(dict(row, features=row["features"].copy()))
    return Model(selected, cutoff)
