"""Train nearest-neighbour BUY forecasts on simulated exits from closed 5m bars.

The frozen features select paths, not endpoint returns. Replay the neighbours
at the current cost, spread and size on both the scanner and the live worker.
Historical depth is unavailable. Check the adverse low before a close-based
SELL and never book the candle high as achievable proceeds.
"""

import json
import sqlite3
import zlib
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache

from .adaptive_model import _features, _trend_gap, _robust_net
from .breakeven_model import AnalogExample, MoveEstimator, fit_move_estimator
from .combined_exit import TARGET, defer_momentum, momentum_exit
from .horizon_rules import recovery_ok
from .live_worker import FEE_RESERVE
from .strategy import analyze
from .training_market import TrainingBar
from .training_strategy import BAR_MS, _validate_bars

FILENAME = "exit-paths-v1.db"
_SCHEMA = """CREATE TABLE IF NOT EXISTS paths (
    market TEXT NOT NULL, kind INTEGER NOT NULL, cutoff_ms INTEGER NOT NULL, payload BLOB NOT NULL,
    PRIMARY KEY(market, kind, cutoff_ms)
)"""
_HOLD = (15, 30, 60, 120, 180, 240)
_COUNT = 25


@dataclass(frozen=True)
class ExitModel:
    cutoff: int
    bars: list[TrainingBar]
    prices: list[Decimal]
    estimator: MoveEstimator


def train(bars, cutoff):
    _validate_bars(bars)
    if len(bars) > 1000 or bars[-1].open_ms + BAR_MS != cutoff:
        raise ValueError("Unexpected exit training period")
    prices = [b.close for b in bars]
    rows = []
    # One seed every 30 minutes. Retain a complete possible exit path through
    # minute 240 for every observation. Labels are repriced per executable book.
    for i in range(100, len(bars) - 47):
        opened = bars[i].open_ms
        if opened % (6 * BAR_MS):
            continue
        past = prices[i-100:i]
        features = _features(past, _trend_gap(past, opened))
        rows.append(AnalogExample(opened - 1, features, Decimal(0)))
    if len(rows) < _COUNT:
        return None
    return ExitModel(cutoff, bars, prices, fit_move_estimator(rows, neighbors=_COUNT))


def save_paths(directory, pair, bars, cutoff):
    bars = bars[-1000:]
    model = train(bars, cutoff)
    if model is None:
        return None
    data = [pair.market, pair.kind, cutoff, [
        [b.open_ms, str(b.open_price), str(b.high), str(b.low), str(b.close), str(b.volume)] for b in bars
    ]]
    blob = zlib.compress(json.dumps(data, separators=(",", ":")).encode(), 3)
    with closing(sqlite3.connect(directory / FILENAME, timeout=1)) as db, db:
        db.execute(_SCHEMA)
        db.execute("INSERT OR IGNORE INTO paths VALUES(?,?,?,?)", (pair.market, pair.kind, cutoff, blob))
    return model


@lru_cache(maxsize=40)
def _decode(name, kind, cutoff, blob):
    market, venue, end, raw = json.loads(zlib.decompress(blob))
    if (market, venue, end) != (name, kind, cutoff):
        raise ValueError("Mismatched exit history")
    return train([TrainingBar(stamp, *map(Decimal, values)) for stamp, *values in raw], cutoff)


def load_paths(directory, keys, cutoff):
    path = directory / FILENAME
    if not keys or not path.is_file():
        return {}
    models = {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=.3)) as db:
        for name, kind in keys:
            row = db.execute("SELECT payload FROM paths WHERE market=? AND kind=? AND cutoff_ms=?",
                             (name, kind, cutoff)).fetchone()
            if row:
                try:
                    model = _decode(name, kind, cutoff, row[0])
                except (ArithmeticError, KeyError, ValueError, TypeError, zlib.error):
                    continue
                if model is not None:
                    models[name, kind] = model
    return models


def _simulate(model, i, horizon, cfg, book, adaptive):
    """Return the net fraction earned when the historical path would first exit."""
    entry = model.bars[i].open_price * (1 + cfg.slippage)
    ratio = book.bid / book.ask
    qty_per_usdt = (1 - cfg.fee_rate) / entry
    sell = qty_per_usdt * (1 - cfg.fee_rate) * (1 - cfg.slippage)
    reserve = qty_per_usdt * (1 - FEE_RESERVE)
    limit = min(cfg.stop_loss, Decimal(".03"))
    peak = None
    recovering = deferred = False
    for minutes in range(5, 241, 5):
        j = i + minutes // 5
        bar = model.bars[j - 1]
        low = bar.low * ratio
        bid = bar.close * ratio
        if low * reserve <= 1 - limit or peak and low <= peak * Decimal(".9985"):
            return low * sell - 1
        net = bid * sell - 1
        amount = net * cfg.order_limit
        if amount >= TARGET:
            return net
        if recovering and net <= 0 and not recovery_ok(amount, cfg.order_limit):
            return net
        if minutes > 15 and not recovering and net <= 0:
            return net
        if bid * reserve > 1:
            peak = max(peak or bid, bid)
        prices = model.prices[j-100:j]
        decision = analyze(prices, 9, 21)
        up = _trend_gap(prices, bar.open_ms + BAR_MS) > 0 and prices[-1] > prices[-13]
        if deferred or decision.signal == "SELL":
            if not (adaptive and minutes < 15 and up and prices[-1] > prices[-2] * Decimal(".998")
                    and (deferred or net < 0 and recovery_ok(amount, cfg.order_limit))):
                return net
            deferred = True
        if momentum_exit(prices) and not (
                minutes < 15 and defer_momentum(prices, horizon, amount, cfg.order_limit)):
            return net
        if minutes in _HOLD:
            recovering = minutes == 15 and net <= 0 and recovery_ok(amount, cfg.order_limit)
            if (minutes == 240 or not up or decision.fast_ma_value <= decision.slow_ma_value
                    or (net <= 0 and not recovering)):
                return net
    raise ValueError("Unclosed historical path")


def rescore(choices, model, prices, close, cfg, book, *, adaptive=False):
    eligible = [choice for choice in choices if choice["admitted"]]
    if not eligible:
        return
    if (not isinstance(model, ExitModel) or not model.cutoff <= cfg.started_ms <= close
            or not 0 < book.bid <= book.ask or not 0 < cfg.order_limit <= 8):
        for c in eligible:
            c.update(admitted=False, reason="Menunggu data pelatihan SELL untuk pair ini.")
        return
    nearest = model.estimator.nearest_examples(_features(prices, _trend_gap(prices, close + 1)))
    if len(nearest) != _COUNT:
        raise ValueError("Incomplete exit neighbours")
    samples = [(e.signal_ms + 1 - model.bars[0].open_ms) // BAR_MS for e in nearest]
    groups = {}
    for choice in eligible:
        # Durations within each group use the same early SELL confirmation.
        horizon = choice["minutes"]
        group = 15 if horizon == 15 else 30 if horizon < 120 else 120
        if group not in groups:
            labels = [_simulate(model, i, horizon, cfg, book, adaptive) for i in samples]
            groups[group] = _robust_net(labels, cfg.order_limit)
        choice.update(groups[group], exit_trained=True)
