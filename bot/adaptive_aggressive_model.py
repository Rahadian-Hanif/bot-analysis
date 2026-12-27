"""Momentum entries using prior verified bid exits on the USDT scanner."""

import json
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING
from math import isfinite
from statistics import fmean

from .adaptive_model import _trend_gap
from .continuation_model import _per_unit
from .horizon_rules import safe_size
from .live_entry_cost import estimate_entry_cost
from .missed_features import _describe, signal_dynamics
from .momentum_model import _WEIGHTS, _complete, _vector
from .scanner_activity import ActivityCandle
from .scanner_strategy import _fresh
from .strategy import analyze
from .training_strategy import BAR_MS


_K = 15
EDGE_REJECTION = "Potensi laba belum sebanding dengan risiko."
_FLAT_FLOOR_BPS = -10
_HORIZONS = (15, 30, 60, 120)
_KEYS = """
    SELECT id FROM observations
    WHERE period=:period AND decision='rejected' AND signal>=:period
          AND signal<:cutoff-900000
    ORDER BY signal DESC,id LIMIT 12000
"""
_QUERY = """
    SELECT a.market,a.signal,m.features,json_extract(a.candidate,'$.order_limit_usdt'),
           MAX(CASE WHEN o.minutes=15 THEN o.net END),
           MAX(CASE WHEN o.minutes=30 THEN o.net END),
           MAX(CASE WHEN o.minutes=60 THEN o.net END),
           MAX(CASE WHEN o.minutes=120 THEN o.net END)
    FROM json_each(:ids) r CROSS JOIN momentum_cases m ON m.observation=r.value
    CROSS JOIN observations a ON a.id=m.observation
    CROSS JOIN outcomes o ON o.observation=a.id AND o.minutes IN (15,30,60,120)
    WHERE a.observed BETWEEN a.signal+1 AND a.signal+60000
      AND m.created>=a.observed AND m.created<:cutoff
      AND CASE WHEN json_valid(m.features) THEN json_extract(m.features,'$.volume_ratio') END>=3
      AND CASE WHEN json_valid(a.candidate) THEN json_type(a.candidate,'$.order_limit_usdt') END
          IN ('text','real','integer')
      AND o.status='measured' AND o.observed<:cutoff AND CAST(o.bid AS REAL)>0
      AND o.due=a.observed+o.minutes*60000 AND o.observed BETWEEN o.due AND o.due+60000
    GROUP BY a.id ORDER BY a.signal DESC,a.id
"""


def _burst(x):
    return (x["volume_ratio"] >= 3 and x["volume_growth_ratio"] > 1
            and x["momentum_5_pct"] >= .30 and x["accel_5_pp"] >= .20
            and x["momentum_15_pct"] >= 0)


def setup(history, signal_ms, *, minute_context=False, check=None):
    """Only finalized 5m bars, including the last fully closed 15m SMA pair."""
    def skip(reason):
        if check:
            check.reject("Konteks 5 menit", reason)
        return None

    if (not history or len(history) != 100 or type(signal_ms) is not int
            or (signal_ms + 1) % BAR_MS):
        return skip("Belum ada 100 candle 5 menit yang sesuai.")
    for index, bar in enumerate(history):
        if (not isinstance(bar, ActivityCandle) or type(bar.open_time) is not int
                or type(bar.close_time) is not int or bar.open_time < 0
                or bar.close_time != signal_ms - (99 - index) * BAR_MS
                or bar.open_time != bar.close_time + 1 - BAR_MS
                or not all(isinstance(v, Decimal) and v.is_finite()
                           for v in (bar.close, bar.high, bar.low, bar.quote_volume))
                or not 0 < bar.low <= bar.close <= bar.high or bar.quote_volume < 0):
            return skip("Waktu atau isi candle 5 menit tidak valid.")
    try:
        # Avoid the relatively expensive volatility calculation for quiet pairs.
        dynamics = signal_dynamics(history)
        if not dynamics:
            return skip("Data percepatan volume tidak lengkap.")
        if not minute_context and (dynamics["accel_5_pp"] < .20 or dynamics["volume_growth_ratio"] <= 1):
            return skip("Percepatan harga atau pertumbuhan volume terlalu rendah.")
        x = dict(_describe(history[-21:]), **dynamics)
        if x["momentum_15_pct"] < 0:
            return skip("Momentum 15 menit negatif.")
        if (not minute_context and not _burst(x)) or not all(map(isfinite, x.values())):
            return skip("Lonjakan 5 menit tidak terkonfirmasi.")
        prices = [bar.close for bar in history]
        gap = _trend_gap(prices, signal_ms + 1)
        # A narrow negative gap is flat only if it is no longer widening.
        previous = _trend_gap(prices[:-3], signal_ms + 1 - 3 * BAR_MS)
        if gap < _FLAT_FLOOR_BPS or (gap < 0 and gap < previous):
            return skip("Selisih SMA 15 menit terlalu negatif atau memburuk.")
        if analyze(prices, 9, 21).signal == "SELL":
            return skip("Veto SELL SMA 9/21.")
        return dict(x, signal_ms=signal_ms, trend_bps=float(gap))
    except (ArithmeticError, KeyError, ValueError):
        return skip("Indikator 5 menit tidak dapat dihitung.")


@dataclass(frozen=True, slots=True)
class _Sample:
    market: str
    signal: int
    spread: float
    vector: tuple
    returns: tuple


def _skip(reason, minutes=15, neighbors=0, wins=0, estimate=None):
    return dict(admitted=False, reason=reason, score=0., budget="0", minutes=minutes,
                estimate=estimate, wins=wins, neighbors=neighbors, risk="high")


def _forecast(ordered, index, spread, book, config):
    minutes = _HORIZONS[index]
    chosen, net = {}, []
    for s in ordered:
        value = s.returns[index]
        if value is None:
            continue
        stamps = chosen.setdefault(s.market, [])
        if any(abs(stamp - s.signal) <= minutes * 60_000 for stamp in stamps):
            continue  # Adjacent signals in one rally may not vote twice.
        stamps.append(s.signal)
        # The historical net already includes fees and slippage. Only penalize
        # a wider current spread, never credit a potentially transient improvement.
        if spread > s.spread:
            value -= max(0., 1 + value) * (spread - s.spread) / (100 - s.spread)
        net.append(value)
        if len(net) == _K:
            break
    wins = sum(v > 0 for v in net)
    if len(net) < _K:
        return _skip("Belum ada 15 pembanding terukur.", minutes, len(net), wins)

    # Do not let the largest winner alone finance the decision. Keep losses
    # intact and measure downside by the average of the three worst observations.
    net.sort()
    net[-1] = min(net[-1], max(0., net[-2]))
    loss = sum(max(0., -v) for v in net)
    edge = (sum(max(0., v) for v in net) - 1.2 * loss) / _K
    downside = fmean(max(0., -v) for v in net[:3])
    low = wins >= 8 and downside <= .015 and config.order_limit >= 8
    budget = 8 if low else 6
    estimate = fmean(net) * budget
    if wins < 3 or edge <= 0 or downside > .03:
        return _skip(EDGE_REJECTION, minutes, _K, wins, estimate)
    if config.order_limit < budget or not safe_size(book, Decimal(budget), config.stop_loss):
        return _skip("Lot atau volume tidak cukup untuk BUY dan stop-loss.", minutes, _K, wins, estimate)
    return dict(admitted=True, reason="Momentum dan rasio laba terhadap risiko lolos.",
                score=edge * budget, budget=str(budget), minutes=minutes, estimate=estimate, median=net[_K // 2] * budget,
                wins=wins, neighbors=_K, risk="low" if low else "medium")


@dataclass(frozen=True, slots=True)
class AdaptiveModel:
    cutoff: int
    scales: tuple = ()
    samples: tuple = ()

    @property
    def trained(self):
        return len(self.samples)

    def predict(self, features, book, config, *, minute_context=False):
        """The paper engine also checks the quote against its clock at execution."""
        try:
            if (not features or type(features["signal_ms"]) is not int or features["signal_ms"] != self.cutoff
                    or not isfinite(features["trend_bps"]) or features["trend_bps"] < _FLAT_FLOOR_BPS):
                return _skip("Sinyal atau tren 15 menit belum sesuai.")
            if not _fresh(book, features["signal_ms"] + 1):
                return _skip("Menunggu bid dan ask baru.")
            cost = estimate_entry_cost(bid=book.bid, ask=book.ask, fee_rate=config.fee_rate,
                                       slippage=config.slippage, max_rise_bps=min(config.max_rise_bps, Decimal(120)))
            ticks = ((cost.break_even_bid - book.price_min) / book.price_tick).to_integral_value(rounding=ROUND_CEILING)
            price = book.price_min + ticks * book.price_tick
            if (not cost.within_limit or price > book.bid * (1 + cost.max_rise_bps / 10_000)
                    or (book.price_max and price > book.price_max)):
                return _skip("Impas setelah pembulatan tick melampaui batas biaya.")
            spread = float(100 * (book.ask - book.bid) / book.ask)
            x = dict(features, spread_pct=spread, trigger="Adaptive Aggressive")
            if not _complete(x) or (not minute_context and not _burst(x)) or x["momentum_15_pct"] < 0:
                return _skip("Momentum atau volume belum cukup.")
            query = _vector(self.scales, x)

            def distance(s):
                return sum(abs(a - b) for a, b in zip(query, s.vector))

            # Stable ties prefer the most recent example, independent of its label.
            nearby = sorted((s for s in self.samples if distance(s) <= sum(_WEIGHTS.values()) / 3),
                            key=distance)
            results = [_forecast(nearby, i, spread, book, config) for i in range(len(_HORIZONS))]
            return max(results, key=lambda r: (r["admitted"], r["score"], r["neighbors"],
                                               r["estimate"] if r["estimate"] is not None else -float("inf")))
        except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
            return _skip("Data sinyal atau harga tidak valid.")


def _batches(db, period, cutoff):
    # Observations are finalized rejections. Release SQLite's shared read
    # lock before decoding each batch so diagnostics can keep writing bids.
    keys = [row[0] for row in db.execute(_KEYS, dict(period=period, cutoff=cutoff)).fetchall()]
    for index in range(0, len(keys), 64):
        ids = json.dumps(keys[index:index + 64])
        yield from db.execute(_QUERY, dict(ids=ids, cutoff=cutoff)).fetchall()


def train(db, period, before_ms, *, as_of=None):
    """Fit once per close from pre-existing diagnostics. Never update the scanner."""
    if type(period) is not int or type(before_ms) is not int or not 0 <= period < before_ms < 2**63:
        return AdaptiveModel(0)
    rows = []
    cutoff = before_ms if as_of is None else min(before_ms, as_of)
    for market, signal, raw, limit, *labels in _batches(db, period, cutoff):
        if (not isinstance(market, str) or not market.endswith("/USDT") or not market[:-5].isalnum()
                or type(signal) is not int or (signal + 1) % BAR_MS):
            continue
        try:
            x = json.loads(raw)
            limit = float(limit)
            if not 0 < limit <= 8 or not _complete(x) or not _burst(x):
                continue
        except (ValueError, TypeError, ArithmeticError):
            continue
        values = tuple(_per_unit(v, limit) for v in labels)
        if any(v is not None for v in values):
            rows.append((market, signal, x, values))
            if len(rows) == 1500:
                break
    scales = tuple((k, tuple(sorted(row[2][k] for row in rows))) for k in _WEIGHTS) if rows else ()
    samples = tuple(_Sample(name, stamp, x["spread_pct"], _vector(scales, x), values)
                    for name, stamp, x, values in rows)
    return AdaptiveModel(before_ms, scales, samples)
