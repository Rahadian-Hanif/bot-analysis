"""Closed-candle acceleration and the independently verified cost exception."""

import os
from decimal import Decimal

from . import combined_strategy, continuation_model
from .live_entry_cost import estimate_entry_cost
from .surge_model import signal_features


def enabled():
    from .continuation import enabled as continuation_enabled

    return continuation_enabled() and os.getenv("LIVE_EARLY_MOMENTUM", "off").strip().lower() == "on"


def adaptive_enabled():
    return enabled() and os.getenv("LIVE_SURGE_MAX_RISE_BPS", "").strip() == "135"


def ceiling(config):
    """A stricter local cost policy always takes precedence."""
    base = min(config.max_rise_bps, Decimal(120))
    if base != 120 or not adaptive_enabled():
        return base
    return Decimal(135)


def cost(config, book):
    return estimate_entry_cost(bid=book.bid, ask=book.ask, fee_rate=config.fee_rate,
                               slippage=config.slippage, max_rise_bps=min(config.max_rise_bps, Decimal(120)))


def features(history, quote, signal):
    return signal_features(history, dict(bid=quote.bid, ask=quote.ask, signal_ms=signal,
                                         trigger=combined_strategy.BREAKOUT))


def screenable(history, tick, signal):
    """The ticker can request detailed analysis, never authorize an order."""
    return (combined_strategy.breakout_level(history) is not None
            and continuation_model.accelerating(features(history, tick, signal)))


def adaptive_limit(config, prediction):
    """Allow at most half of the smaller, already net, projected edge as extra cost."""
    base = min(config.max_rise_bps, Decimal(120))
    if not combined_strategy.confident(prediction) or not 0 < config.order_limit <= 8:
        return base
    edge = min(prediction["estimated_net_usdt"], prediction["median_net_usdt"])
    return min(ceiling(config), base + Decimal(str(edge)) * 5000 / config.order_limit)


def predictions(model, history, book, signal, config):
    x = features(history, book, signal)
    if not model or not continuation_model.accelerating(x):
        return []
    return model.predict(x, config.order_limit, early=True)
