"""Descriptive STRK audit and forward-only kNN for rejected BUYs. No order interface."""

from bisect import bisect_left, bisect_right
from heapq import nsmallest
from math import isfinite
from statistics import fmean, median

# Percentages are percentage points. Book depth is quoted at the best price only.
METRICS = (
    ("momentum_5_pct", "Perubahan 5 menit", "%", 3),
    ("momentum_15_pct", "Perubahan 15 menit", "%", 3),
    ("momentum_60_pct", "Perubahan 60 menit", "%", 3),
    ("sma_gap_pct", "Selisih SMA 5 terhadap 13", "%", 3),
    ("volatility_pct", "Volatilitas 1 jam (5m)", "%", 3),
    ("volume_ratio", "Volume vs median 20 candle", "×", 2),
    ("spread_pct", "Spread terhadap ask", "%", 4),
    ("bid_depth", "Nilai di bid terbaik", "USDT", 2),
    ("ask_depth", "Nilai di ask terbaik", "USDT", 2),
    ("bid_share", "Porsi bid dari bid + ask", "%", 1),
    ("ai_wins", "Pembanding AI yang untung", "/25", 1),
    ("ai_net", "Estimasi AI awal", "USDT", 5),
)
# Never use pair identity, rejection text, later quotes, or the outcome as features.
# Depth enters as a share so a large absolute book does not dominate the distance.
_INPUTS = tuple(key for key, *_ in METRICS if key not in ("bid_depth", "ask_depth"))
_NEIGHBORS = 7
_MIN_HISTORY = 15


def _number(value):
    try:
        x = float(value)
        if isfinite(x):
            return x
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def features(candidate, bars):
    result = dict(bars, trigger=candidate.get("trigger"))
    bid, ask = (_number(candidate.get(k)) for k in ("bid", "ask"))
    if bid and ask and 0 < bid <= ask:
        result["spread_pct"] = 100 * (ask - bid) / ask
    for side in ("bid", "ask"):
        depth = _number(candidate.get(side + "_volume_usdt"))
        if depth is not None and depth >= 0:
            result[side + "_depth"] = depth
    if "bid_depth" in result and "ask_depth" in result:
        total = result["bid_depth"] + result["ask_depth"]
        if total > 0:
            result["bid_share"] = 100 * result["bid_depth"] / total
    for h in candidate.get("horizons", []):
        if h.get("minutes") == 15:
            for key, name in (("ai_wins", "wins"), ("ai_net", "estimated_net_usdt")):
                if (value := _number(h.get(name))) is not None:
                    result[key] = value
            break
    return result


def _cohort(measured):
    # The requested audit is the first 35 *measured* outcomes, not a moving
    # window or a search for the most successful example in a larger sample.
    first = sorted(measured, key=lambda r: (r["checked"], r["id"]))[:35]
    losses = [r for r in first if r["net"] < 0]
    example = next((r for r in first if r["market"] == "STRK/USDT" and r["net"] > 0), None)
    if not example or len(losses) != 34:
        return None
    x = example["x"]
    metrics = []
    for key, label, unit, decimals in METRICS:
        values = [r["x"][key] for r in losses if key in r["x"]]
        metrics.append(dict(label=label, unit=unit, decimals=decimals, example=x.get(key),
                            median=median(values) if values else None, count=len(values)))
    return dict(market=example["market"], observed_ms=example["observed"], trigger=x["trigger"],
                net_usdt=example["net"], losses=len(losses), loss_median_usdt=median(r["net"] for r in losses),
                same_trigger=sum(r["x"]["trigger"] == x["trigger"] for r in losses), metrics=metrics)


def _rank(values, value):
    # Empirical midrank fit to earlier samples only. Robust to large volume spikes.
    return (bisect_left(values, value) + bisect_right(values, value)) / (2 * len(values))


def forecast(row, measured):
    """Learn from exits already observed before this 5m candle closed."""
    train = [r for r in measured if r["checked"] < row["signal"]]
    if len(train) < _MIN_HISTORY:
        return None
    x = row["x"]
    scales = {}
    for key in _INPUTS:
        if key not in x:
            continue
        values = sorted(r["x"][key] for r in train if key in r["x"])
        if len(values) >= _NEIGHBORS and values[0] < values[-1]:
            scales[key] = values, _rank(values, x[key])
    if len(scales) < 4:
        return None

    def distance(sample):
        y = sample["x"]
        diffs = [abs(_rank(values, y[key]) - target) for key, (values, target) in scales.items() if key in y]
        if len(diffs) < 4:
            return float("inf")
        # Missing components must not make a pair look closer.
        return sum(diffs) + (len(scales) - len(diffs)) + int(x["trigger"] != y["trigger"])

    nearest = nsmallest(_NEIGHBORS, train, key=distance)
    if not isfinite(distance(nearest[-1])):
        return None
    return dict(train_size=len(train), neighbors=len(nearest), wins=sum(r["net"] > 0 for r in nearest),
                estimate_usdt=fmean(r["net"] for r in nearest), baseline_usdt=fmean(r["net"] for r in train))


def report(rows, now, cohort=None):
    measured = [r for r in rows if r["status"] == "measured"]
    scored = [r for r in rows if r["forecast"]]
    paired = [r for r in scored if r["status"] == "measured"]

    def mae(key):
        return fmean(abs(r["net"] - r["forecast"][key]) for r in paired) if paired else None

    recent = [dict(market=r["market"], observed_ms=r["observed"], trigger=r["x"]["trigger"],
                   status=r["status"], net_usdt=r["net"], **r["forecast"])
              for r in sorted(scored, key=lambda r: (r["observed"], r["id"]), reverse=True)[:6]]
    return dict(updated_ms=now, minutes=15, measured=len(measured), wins=sum(r["net"] > 0 for r in measured),
                losses=sum(r["net"] < 0 for r in measured), flat=sum(r["net"] == 0 for r in measured),
                pending=sum(r["status"] == "pending" for r in rows), missing=sum(r["status"] == "missing" for r in rows),
                with_candles=sum("momentum_5_pct" in r["x"] for r in measured),
                cohort=cohort or _cohort(measured), recent=recent,
                evaluation=dict(count=len(paired), mae_usdt=mae("estimate_usdt"), baseline_mae_usdt=mae("baseline_usdt")))
