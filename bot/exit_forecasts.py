"""Frozen entry forecasts shared by the standard and adaptive paper exits."""

from . import hold_model
from .adaptive_paper import AdaptiveFeed
from .forward_paper import ForwardConfig
from .live_exchange import MarketSnapshot
from .market import Candle
from .training_market import TrainingBar


_LONG_MINUTES = (180, 240)


class ExitFeed(AdaptiveFeed):
    # 24 trailing four-hour moves sampled 15 minutes apart require 118 closes.
    history_size = 120


def train(bars: list[TrainingBar], cutoff_ms: int) -> dict:
    # Fitting all six together would discard valid short-horizon crossover
    # examples near both ends of the original 90-day training window.
    short = hold_model.train(bars, cutoff_ms)
    long = hold_model.train(bars, cutoff_ms, minutes=_LONG_MINUTES)
    return {
        **short, "long_samples": long["samples"], "long_status": long["status"],
        "models": {**short.get("models", {}), **long.get("models", {})},
    }


def assess(model: dict, candles: list[Candle], config: ForwardConfig, market: MarketSnapshot) -> dict:
    result = hold_model.assess(model, candles, config, market)
    extended = dict(model, samples=model["long_samples"], status=model["long_status"])
    long = hold_model.assess(extended, candles, config, market, minutes=_LONG_MINUTES)
    result["horizons"].update(long["horizons"])
    return result
