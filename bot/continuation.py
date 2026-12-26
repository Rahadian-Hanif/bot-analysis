"""Second opinion on confirmed breakouts. Only the worker may send orders."""

import logging
import os
from contextlib import closing
from decimal import Decimal
from math import isfinite

from . import combined_strategy, continuation_model, exit_learning
from .buy_diagnostics import database
from .live_entry_cost import estimate_entry_cost
from .surge_model import signal_features
from .surge_priority import _read
from .training_strategy import BAR_MS

logger = logging.getLogger(__name__)


def enabled():
    return (combined_strategy.enabled() and combined_strategy.radar_enabled()
            and os.getenv("LIVE_CONTINUATION", "off").strip().lower() == "on")


class Learner:
    """The scanner caches one frozen neighborhood. The worker uses its own read."""

    def __init__(self):
        self.key = self.model = None

    def current(self, config, now):
        signal = now // BAR_MS * BAR_MS - 1
        if not enabled() or not config.started_ms <= signal < now < config.ends_ms:
            return None
        key = (config.started_ms, config.ends_ms, config.fee_rate, config.slippage, signal)
        try:
            with closing(_read(database())) as db:
                # Keep the bounded training sort off the VPS disk. The worker
                # also runs with the diagnostics volume mounted read-only.
                db.execute("PRAGMA temp_store=MEMORY")
                db.execute("BEGIN")
                row = db.execute("SELECT period,ends,fee,slip,observed FROM monitor WHERE id=1").fetchone()
                if (not row or row[:2] != key[:2] or Decimal(row[2]) != config.fee_rate
                        or Decimal(row[3]) != config.slippage or not 0 <= now - row[4] <= 45_000):
                    return None
                if self.key != key:
                    self.model = continuation_model.load(db, config.started_ms, signal)
                    self.key = key
                return self.model
        except Exception as exc:
            logger.warning("Continuation history unavailable (%s)", type(exc).__name__)
            return None


def score(model, history, book, signal_ms, budget):
    features = signal_features(history, dict(bid=book.bid, ask=book.ask, signal_ms=signal_ms,
                                             trigger=combined_strategy.BREAKOUT))
    return features, model.predict(features, budget)


def alternative(model, base, choices, history, config, book, now, exits):
    """Only replace the failed return forecast. Preserve market gates and reprice SELL paths."""
    net = base.get("estimated_net_usdt")
    if (model is None or exits is None or not enabled() or base.get("trend_up") is not True
            or base.get("regime") != "bullish" or base.get("volatility_ok") is not True
            or type(net) not in (float, int) or not isfinite(net)
            or base.get("neighbors") != 25 or base.get("signal") != "BUY"):
        return None
    cost = estimate_entry_cost(bid=book.bid, ask=book.ask, fee_rate=config.fee_rate,
                               slippage=config.slippage, max_rise_bps=config.max_rise_bps)
    signal = history[-1].close_time
    wider = not cost.within_limit
    if wider:
        from . import early_momentum

        if (not early_momentum.enabled() or config.max_rise_bps != 120
                or cost.required_rise_bps > early_momentum.ceiling(config)
                or combined_strategy.breakout_level(history) is None):
            return None
        predictions = early_momentum.predictions(model, history, book, signal, config)
    else:
        if net >= 0:
            return None
        _, predictions = score(model, history, book, signal, config.order_limit)
    eligible = {c["minutes"]: c for c in choices if c["minutes"] in continuation_model.HORIZONS
                and c.get("volatility_ok") is True and c.get("neighbors") == 25
                and now + c["minutes"] * 60_000 < config.ends_ms}
    forecasts = {p["minutes"]: p for p in predictions if p["minutes"] in eligible
                 and p.get("qualified") is True and combined_strategy.confident(p)}
    if not forecasts:
        return None
    # Fixed-time returns alone cannot authorize entry: an early protective SELL
    # changes the outcome. Independently replay those exits on this pair.
    replay = [dict(minutes=m, admitted=True) for m in forecasts]
    exit_learning.rescore(replay, exits, [b.close for b in history], signal, config, book, adaptive=True)
    qualified = []
    for row in replay:
        if not row["admitted"] or row.get("exit_trained") is not True or not combined_strategy.confident(row):
            continue
        forecast = forecasts[row["minutes"]]
        for field in ("wins", "probability", "median_net_usdt", "estimated_net_usdt"):
            row[field] = min(row[field], forecast[field])
        if wider:
            limit = early_momentum.adaptive_limit(config, row)
            if cost.required_rise_bps > limit:
                continue
            row.update(adaptive_cost=True, allowed_bps=float(limit))
        row.update(volatility_ok=True, volatility_bps=eligible[row["minutes"]]["volatility_bps"])
        qualified.append(row)
    return max(qualified, key=lambda c: c["estimated_net_usdt"], default=None)
