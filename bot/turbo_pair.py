"""Worker-only Turbo evidence. Learn from matched executable 3m and 5m observations."""

import json
import os
import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal
from functools import cached_property
from math import isfinite, log1p
from statistics import fmean, median

from . import adaptive_aggressive_model, combined_strategy, home_live, home_model, live_turbo, profit_live
from .buy_diagnostics import _ro
from .candle_cache import _valid as valid_window
from .full_universe import eligible
from .horizon_rules import safe_size
from .missed_features import _describe, signal_dynamics
from .profit_model import MINUTE, WINDOW, bucket, entry_cost, valid_entry
from .scanner_activity import ActivityCandle
from .scanner_strategy import _fresh
from .training_strategy import BAR_MS

_K = 15
_ZERO = Decimal(0)
# Fixed units, independent of future data or P&L. One-minute price and activity,
# five-minute price, acceleration, activity growth, and volatility respectively.
# Price units are percentage points. Volume uses log1p to bound large ratios.
_SCALES = (.50, .70, 1., 1., .70, .50)
_WEIGHTS = (2, 2, 1, 2, 2, 1)
# Same entry, venue, features, fees and notional. No proxy candles or unpriced exits.
_PAIRS = """
SELECT a.market,a.signal,a.cell,a.cost,a.net,b.net,a.entry,a.observed,b.measured
FROM samples a JOIN samples b
 ON b.source='1m' AND a.market=b.market AND a.signal=b.signal
WHERE a.source='3m' AND a.signal>=? AND a.signal<? AND a.kind=b.kind AND a.kind IN (1,3)
 AND a.state='measured' AND b.state='measured' AND a.cell=b.cell AND a.entry=b.entry
 AND a.cost=b.cost AND a.observed=b.observed AND a.observed BETWEEN a.signal+1 AND a.signal+60000
 AND a.due=a.observed+180000 AND b.due=b.observed+300000
 AND a.measured BETWEEN a.due AND a.due+30000 AND b.measured BETWEEN b.due AND b.due+30000
 AND a.measured<? AND b.measured<?
ORDER BY a.signal DESC,a.market LIMIT 24000
"""


def enabled():
    return os.getenv("LIVE_TURBO_PAIRED", "off") == "on"


def _numbers(values):
    try:
        return all(type(v) in (int, float) and isfinite(v) for v in values)
    except OverflowError:
        return False


def _pattern(history, context, change, volume):
    """Capture even vetoed surges using only the last fully closed 5m window."""
    if (not history or not valid_window(history, context + 1)
            or not all(isinstance(bar, ActivityCandle) for bar in history)):
        return None
    try:
        dynamics = signal_dynamics(history)
        if not dynamics:
            return None
        x = _describe(history[-21:])
        values = (change, log1p(volume), x["momentum_5_pct"], dynamics["accel_5_pp"],
                  log1p(dynamics["volume_growth_ratio"]), x["volatility_pct"])
        return values if _numbers(values) else None
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return None


@dataclass(frozen=True)
class Sample:
    market: str
    signal: int
    trigger: str
    cell: str
    cost: float
    net3: float
    net5: float
    missed: bool
    features: tuple | None = None
    observed: int | None = None
    measured: int | None = None


def _missed(rows):
    rejected = [r for r in rows if r.missed]
    return dict(missed=len(rejected), missed_wins=sum(max(s.net3, s.net5) > 0 for s in rejected),
                continued=sum(s.net3 > 0 and s.net5 > 0 for s in rejected),
                faded=sum(s.net3 > 0 >= s.net5 for s in rejected))


def _history(store, path, cutoff, settings):
    # Read the two stores separately. Do not attach the live DB to a writable training DB.
    start = cutoff - WINDOW
    with closing(_ro(path)) as db:
        fee, slip = db.execute("SELECT fee,slip FROM run WHERE id=1").fetchone()
        if (Decimal(fee), Decimal(slip)) != (settings.live_fee_rate, settings.slippage):
            return None
        rows = db.execute(_PAIRS, (start, cutoff, cutoff, cutoff)).fetchall()
    if not rows:
        return PairModel(cutoff, ())
    if rows[0][1] < cutoff - home_model.EVIDENCE_MAX_AGE_MS:
        return None
    with closing(store._connect(read_only=True)) as db:
        checks = db.execute("""
            SELECT signal,market,trigger,status,json_extract(forecasts,'$.pair_features'),
                   json_extract(forecasts,'$.paired.cell')
            FROM multi_buy_checks WHERE signal>=? AND signal<? AND observed BETWEEN signal+1 AND signal+60000
              AND status IN ('rejected','passed')
              AND stage NOT IN ('Verifikasi','Daftar pasar','Candle 1 menit','Turbo','Model')
              AND (stage!='Pasar' OR json_type(forecasts,'$.pair_features')='array')
            ORDER BY signal DESC LIMIT 24000""", (start, cutoff - 5 * MINUTE)).fetchall()
    labels = {(t, m): (k, status, raw, cell) for t, m, k, status, raw, cell in checks
              if k in live_turbo.TRIGGERS}
    samples, last = [], {}
    for market, signal, cell, cost, net3, net5, entry, observed, measured in rows:
        key = (signal, market)
        if (key not in labels or type(signal) is not int or (signal+1) % MINUTE
                or type(observed) is not int or type(measured) is not int
                or not isinstance(cell, str) or not _numbers((cost, net3, net5))
                or not 0 < cost <= 120 or min(net3, net5) < -8):
            continue
        trigger, status, raw, worker_cell = labels[key]
        # The spread may change between two quotes, the closed candle must match.
        if worker_cell is not None and (not isinstance(worker_cell, str) or worker_cell[:4] != cell[:4]):
            continue
        if not valid_entry(entry, settings.live_fee_rate, settings.slippage):
            continue
        try:
            features = tuple(json.loads(raw)) if raw is not None else None
            if features is not None and (len(features) != len(_SCALES) or not _numbers(features)
                                         or min(features[1], features[4], features[5]) < 0):
                continue
        except (TypeError, KeyError, ArithmeticError, ValueError):
            continue
        # Newest non-overlapping evidence per market, chosen without looking at P&L.
        if market in last and last[market] - observed <= 5 * MINUTE + 30_000:
            continue
        last[market] = observed
        samples.append(Sample(market, signal, trigger, cell, cost, net3, net5, status == "rejected",
                              features, observed, measured))
    # Still verify the next minute's trigger to let the paired history recover.
    if not samples or samples[0].signal < cutoff - home_model.EVIDENCE_MAX_AGE_MS:
        return PairModel(cutoff, ())
    return PairModel(cutoff, tuple(samples))


def fit(store, settings, signal_ms):
    """One immutable snapshot per closed minute, also used during the final recheck."""
    try:
        paired = _history(store, profit_live.directory() / "performance.db", signal_ms, settings)
        if paired is not None and home_live.enabled():
            return PairModel(signal_ms, paired.samples, home_live.fit(paired, settings))
        return paired
    except (sqlite3.Error, OSError, KeyError, TypeError, ValueError, ArithmeticError):
        return None


def _metrics(values):
    # Winsorize the top winner to the second-best, keep the entire loss tail.
    ordered = sorted(values)
    ordered[-1] = min(ordered[-1], max(0., ordered[-2]))
    edge = fmean(v if v > 0 else 1.2*v for v in ordered)
    downside = fmean(max(0., -v) for v in ordered[:3])
    return fmean(ordered), median(ordered), edge, downside


@dataclass(frozen=True)
class PairModel:
    cutoff: int
    samples: tuple
    home: object | None = None

    @cached_property
    def summary(self):
        examples = [dict(market=s.market, signal=s.signal, net3=s.net3, net5=s.net5)
                    for s in self.samples if s.missed and max(s.net3, s.net5) > 0][:3]
        rich = sum(s.features is not None for s in self.samples)
        return dict(cutoff=self.cutoff, trained=len(self.samples), markets=len({s.market for s in self.samples}),
                    pattern=dict(rich=rich, legacy=len(self.samples)-rich), examples=examples, **_missed(self.samples))

    def neighbors(self, trigger, cell, cost, features):
        # Legacy observations know the closed minute's momentum & volume buckets,
        # trigger and tick-adjusted cost. New observations add continuous dynamics.
        def distance(s):
            gap = abs(s.cost - cost) / 20
            gap += .35 * abs(int(s.cell[-1]) - int(cell[-1]))
            if s.features is None:
                # Bucket-only history remains a fallback when there are too few
                # close matches. Missing detail must not count as a perfect match.
                return gap + 1.5
            difference = sum(weight * min(2., abs(a-b) / scale)
                             for a, b, scale, weight in zip(features, s.features, _SCALES, _WEIGHTS))
            return gap + difference / sum(_WEIGHTS)

        nearby = [s for s in self.samples if s.trigger == trigger and s.cell[:-1] == cell[:-1]
                  and len(s.cell) == 5 and s.cell[-1] in "012"]
        selected = []
        counts = defaultdict(int)
        for s in sorted(nearby, key=distance):
            if counts[s.market] >= 3:
                continue
            counts[s.market] += 1
            selected.append(s)
            if len(selected) == _K:
                break
        return selected

    def predict(self, market, trigger, cell, cost, features, cap, *, now=None):
        rows = self.neighbors(trigger, cell, cost, features)
        return self.assess(market, cell, cost, cap, rows, now=now)

    def assess(self, market, cell, cost, cap, rows, *, now=None):
        latest = max((s.measured for s in rows if type(s.measured) is int), default=0)
        result = dict(market=market, signal=self.cutoff, cutoff=self.cutoff, n=len(rows),
                      rich=sum(s.features is not None for s in rows), cost_bps=cost, cell=cell,
                      neighbor_ids=[(s.market, s.signal) for s in rows], latest=latest,
                      wins3=0, wins5=0, net3=None, net5=None, path_net=None, budget=None,
                      passed=False, reason="Belum ada 15 pembanding lengkap di kedua durasi.", **_missed(rows))
        # Historical P&L is net of fees. Penalize only additional current friction.
        def adjust(net, old):
            return min(.10, net/8) - max(0., cost-old)/10000
        short = [adjust(s.net3, s.cost) for s in rows]
        long = [adjust(s.net5, s.cost) for s in rows]
        wins3, wins5 = (sum(x > 0 for x in values) for values in (short, long))
        result.update(wins3=wins3, wins5=wins5)
        if len(rows) != _K:
            return result
        # Keep each path paired. A loss at 3m cannot be rescued by a later rally.
        path = [a if a <= 0 else b for a, b in zip(short, long)]
        three, five, exit_plan = map(_metrics, (short, long, path))
        downside = max(three[3], five[3], exit_plan[3])
        edge = min(three[2], five[2], exit_plan[2])
        budget = 8 if min(wins3, wins5) >= 8 and downside <= .015 and cap >= 8 else 6
        fresh = home_model.fresh(latest, self.cutoff, self.cutoff if now is None else now)
        passed = fresh and min(wins3, wins5) >= 3 and edge > 0 and downside <= .03
        if not fresh:
            reason = "Hasil terbaru dari 15 pembanding sudah kedaluwarsa atau belum tersedia."
        elif min(wins3, wins5) < 3:
            reason = "Perlu minimal 3 dari 15 pembanding untung di tiap durasi."
        elif downside > .03:
            reason = "Rata-rata tiga kerugian terburuk melebihi 3%."
        elif edge <= 0:
            reason = "Laba belum menutup 1,2 kali rugi di kedua durasi dan simulasi keluar."
        else:
            reason = "Kedua prediksi dan simulasi keluar lolos. Verifikasi order terpisah."
        result.update(net3=three[0]*budget, net5=five[0]*budget, median3=three[1]*budget,
                      median5=five[1]*budget, path_net=exit_plan[0]*budget, edge=edge*budget,
                      downside=downside, budget=budget, passed=passed, reason=reason)
        return result


def confirm(fitted, row, pair, book, history, cap, now, prediction, *, minute_trigger, minute_features,
            check, settings):
    """Rebuild the signal from exchange data even after a final API approval."""
    def reject(stage, reason, near=None):
        if check:
            check.reject(stage, reason, near=near)
        return _ZERO

    signal = row["signal_ms"]
    context = now // BAR_MS * BAR_MS - 1
    if (not enabled() or not live_turbo.enabled() or not fitted or not check
            or minute_trigger not in live_turbo.TRIGGERS or row["market"] != pair.market
            or row.get("horizon_minutes") != 5 or signal != now // MINUTE * MINUTE - 1
            or fitted.cutoff != signal or row.get("context_ms") != context):
        return reject("Turbo", "Sinyal atau model 3/5 menit belum cocok.")
    if (not minute_features or len(minute_features) != 2 or not _numbers(minute_features)
            or minute_features[0] < .20 or minute_features[1] < 2):
        return reject("Candle 1 menit", "Lonjakan harga atau volume belum terkonfirmasi.")
    change, volume = minute_features
    features = _pattern(history, context, change, volume)
    if features is None:
        # Keep invalid candles out of the training set, even as legacy samples.
        return reject("Turbo", "Pola lonjakan belum lengkap atau candle tidak valid.")
    check.forecasts = dict(check.forecasts or {}, pair_features=features)
    check.forecasts.pop("home", None)
    home_live.capture(fitted.home, pair, book, history, minute_features, check, settings, now)
    if (not 0 < cap <= 8 or not eligible(pair, cap) or not _fresh(book, now)
            or not book.account_can_trade):
        return reject("Pasar", "Harga, izin spot atau nominal tidak valid.")
    x = adaptive_aggressive_model.setup(history, context, minute_context=True, check=check)
    if not x:
        return _ZERO
    if combined_strategy._trigger(history, [b.close for b in history], pair.market)[1] == "SELL":
        return reject("Sinyal", "Veto SELL pada candle terkonfirmasi.")
    try:
        quote = entry_cost(book, settings.live_fee_rate, settings.slippage)
        if not quote["feasible"] or quote["cost"] > min(120., float(settings.live_max_entry_rise_bps)):
            return reject("Biaya", "Impas setelah pembulatan tick melampaui batas biaya.")
        if not adaptive_aggressive_model._complete(dict(x, trigger=minute_trigger,
                                                        spread_pct=float(100 * (1 - book.bid/book.ask)))):
            return reject("Turbo", "Konteks harga atau volume belum lengkap.")
        cell = bucket(change, volume, quote["spread"])
        verdict = fitted.predict(pair.market, minute_trigger, cell, quote["cost"], features, cap, now=now)
    except (KeyError, TypeError, ArithmeticError, ValueError):
        return reject("Turbo", "Bukti 3 dan 5 menit tidak valid.")
    verdict.update(change_pct=change, volume_ratio=volume, observed_ms=now)
    check.forecasts["paired"] = verdict
    if not verdict["passed"]:
        verdict = home_live.alternate(fitted, check, verdict, cell, cap) or verdict
    if not verdict["passed"]:
        near = None
        if verdict["n"] == _K:
            near = dict(wins=verdict["wins5"], neighbors=_K, estimate=verdict["net5"], minutes=5)
        return reject("AI Turbo 3/5", verdict["reason"], near)
    budget = Decimal(verdict["budget"])
    if cap < budget or book.free_quote < budget:
        return reject("Dana", "Nominal atau USDT bebas tidak mencukupi.")
    qty = safe_size(book, budget, min(Decimal(".03"), settings.stop_loss))
    if not qty:
        return reject("Ukuran", "Lot atau volume tidak cukup untuk BUY dan stop-loss.")
    prediction.update(wins=verdict["wins5"], neighbors=_K, horizon_minutes=5, observed_ms=now,
                      volatility_bps=x["volatility_pct"] * 100, estimated_net_usdt=verdict["net5"],
                      median_net_usdt=verdict["median5"], paired=verdict)
    if check.forecasts.get("home"):
        prediction["home"] = check.forecasts["home"]["prediction"]
    return qty


def report(db, start, now):
    """Show the actual worker snapshot and verdicts, not an API-side retraining."""
    count, passed, captured = db.execute("""
        SELECT count(*) FILTER(WHERE json_type(forecasts,'$.paired')='object'),
               count(*) FILTER(WHERE json_extract(forecasts,'$.paired.passed')=1),
               count(*) FILTER(WHERE json_array_length(forecasts,'$.pair_features')=?)
        FROM multi_buy_checks WHERE signal>=? AND signal<?
        """, (len(_SCALES), start-1, now)).fetchone()

    def latest(field):
        row = db.execute("""SELECT json_extract(forecasts,?) FROM multi_buy_checks
                            WHERE signal>=? AND signal<? AND json_type(forecasts,?)='object'
                            ORDER BY signal DESC,rank DESC LIMIT 1""",
                         (field, now-86400000, now, field)).fetchone()
        return json.loads(row[0]) if row else None

    summary = latest("$.pair_training") or {}
    summary.setdefault("pattern", {})["captured"] = captured
    cutoff = summary.get("cutoff")
    verdict = latest("$.paired")
    status = "waiting"
    if cutoff and summary["trained"] >= _K and verdict and verdict.get("n") == _K:
        fresh = verdict.get("cutoff") == cutoff and home_model.fresh(verdict.get("latest"), cutoff, now)
        status = "running" if fresh else "stale"
    return dict(enabled=True, status=status, evaluated=count, qualified=passed, blocked=count-passed,
                latest=verdict, **summary)
