"""Shared, deterministic admission for the combined multi-market pilot."""

import os
from dataclasses import replace
from decimal import Decimal
from math import isfinite
from statistics import median

from .adaptive_model import _NEIGHBORS, assess
from .forward_paper import ForwardConfig
from .hold_model import _trend
from .horizon_model import HORIZONS, forecasts
from .horizon_rules import sized_limit
from .live_exchange import MarketSnapshot
from .market import Candle
from .scanner_activity import ActivityCandle, measure
from .scanner_strategy import _fresh
from .strategy import analyze
from .training_strategy import BAR_MS, SIGNAL_MS


_STANDARD = "SMA 9/21"
_QUARTER = "SMA 9/21 15m"
_SPIKE = "Volume Spike"
_FAST = "SMA 5/13"
BREAKOUT = "Breakout 5m"
FAST_TRIGGERS = (_SPIKE, _FAST)
TRIGGERS = (_STANDARD, _QUARTER, *FAST_TRIGGERS, BREAKOUT)
_LONGER = (*HORIZONS, 180, 240)
_FIELDS = ("neighbors", "wins", "probability", "estimated_net_usdt", "median_net_usdt",
           "volatility_ok", "admitted", "reason")
MIN_WINS = 15


def enabled() -> bool:
    return os.getenv("LIVE_MULTI_COMBINED", "off").strip().lower() == "on"


def radar_enabled() -> bool:
    return os.getenv("LIVE_MARKET_RADAR", "off").strip().lower() == "on"


def breakout_level(history: list[Candle]) -> Decimal | None:
    """Return the prior 20-bar high only on a confirmed, closed 5m breakout."""
    if not history or len(history) < 21:
        return None
    window = history[-21:]
    for i, bar in enumerate(window):
        if (not isinstance(bar, ActivityCandle) or type(bar.open_time) is not int
                or type(bar.close_time) is not int or bar.open_time < 0 or bar.open_time % BAR_MS
                or bar.open_time != window[0].open_time + i * BAR_MS
                or bar.close_time != bar.open_time + BAR_MS - 1
                or not all(isinstance(v, Decimal) and v.is_finite()
                           for v in (bar.low, bar.close, bar.high, bar.quote_volume))
                or not 0 < bar.low <= bar.close <= bar.high or bar.quote_volume < 0):
            return None
    prior, current = window[:-1], window[-1]
    level = max(bar.high for bar in prior)
    if current.close <= level or current.quote_volume <= prior[-1].quote_volume:
        return None
    try:
        typical = median(bar.quote_volume for bar in prior)
        return level if typical > 0 and current.quote_volume >= 2 * typical else None
    except ArithmeticError:
        return None


def _positive(value) -> bool:
    return (type(value) is int or type(value) is float and isfinite(value)) and value > 0


def confident(choice: dict) -> bool:
    """Require an internally consistent, profitable 25-neighbor distribution."""
    if not isinstance(choice, dict):
        return False
    wins = choice.get("wins")
    return (type(choice.get("neighbors")) is int and choice["neighbors"] == _NEIGHBORS
            and type(wins) is int and MIN_WINS <= wins <= _NEIGHBORS
            and type(choice.get("probability")) in (int, float)
            and choice["probability"] == wins / _NEIGHBORS
            and _positive(choice.get("median_net_usdt")) and _positive(choice.get("estimated_net_usdt")))


def quarter_buy(prices, close_ms: int, market: str | None) -> bool:
    """Evaluate only a newly closed 15m candle from consecutive 5m closes."""
    if (close_ms + 1) % SIGNAL_MS or not isinstance(market, str) or not market.endswith("/USDT"):
        return False
    base = market[:-5]
    if not base.isalnum() or len(base) > 46 or base != base.upper() or base == "USDT":
        return False
    quarters = prices[::-3][::-1]
    return len(quarters) >= 22 and analyze(quarters, 9, 21).signal == "BUY"


def crossover(prices, close_ms: int, market: str | None) -> tuple[str | None, str]:
    """Use the same SMA priority and SELL veto in preselection and final checks."""
    if len(prices) < 22:
        return None, "HOLD"
    primary = analyze(prices, 9, 21).signal
    fast = analyze(prices, 5, 13).signal
    if "SELL" in (primary, fast):
        return None, "SELL"
    if primary == "BUY":
        return _STANDARD, "BUY"
    if quarter_buy(prices, close_ms, market):
        return _QUARTER, "BUY"
    if fast == "BUY":
        return _FAST, "BUY"
    return None, "HOLD"


def _trigger(history, prices, market):
    trigger, signal = crossover(prices, history[-1].close_time, market)
    if signal == "SELL" or trigger in (_STANDARD, _QUARTER):
        return trigger, signal
    if measure(history)["spike"] and prices[-1] > history[-2].high:
        return _SPIKE, "BUY"
    if signal == "HOLD" and radar_enabled() and breakout_level(history) is not None:
        return BREAKOUT, "BUY"
    return trigger, signal


def evaluate(
    meta, estimator, models, history: list[Candle], config: ForwardConfig, book: MarketSnapshot,
    *, market: str | None = None, now: int | None = None, exit_models=None, continuation_model=None,
) -> dict:
    """Rebuild the trigger and price all horizons from the caller's own snapshot."""
    history = history[-100:]
    if len(history) != 100 or history[0].open_time % BAR_MS or any(
        bar.open_time != history[0].open_time + i * BAR_MS or bar.close_time != bar.open_time + BAR_MS - 1
        or not bar.close.is_finite() or bar.close <= 0 for i, bar in enumerate(history)
    ):
        raise ValueError("Combined admission needs 100 consecutive closed five-minute candles.")
    close = history[-1].close_time
    observed = close + 1 if now is None else now
    prices = [b.close for b in history]
    trigger, signal = _trigger(history, prices, market)
    dynamic = trigger == _STANDARD and _trend(prices, close + 1)[1]
    breakout = trigger is not None and trigger != _STANDARD
    limit = sized_limit(book, config.order_limit, config.stop_loss)
    sized = replace(config, order_limit=limit) if limit else config
    if sized.max_rise_bps > 120 and os.getenv("LIVE_EARLY_MOMENTUM", "off").strip().lower() == "on":
        sized = replace(sized, max_rise_bps=Decimal(120))
    base = assess(meta, history, sized, book, scanner_estimator=estimator, breakout=breakout, combined=True)
    current = dict(minutes=15, **{key: base.get(key) for key in _FIELDS})
    choices = [current]
    block = None
    if not trigger:
        if signal == "SELL":
            block = "Sinyal SELL lima menit mendahului BUY."
    elif not config.started_ms <= close < observed < config.ends_ms or observed - close > 60_000:
        block = "Sinyal BUY di luar periode atau sudah lewat."
    elif now is not None and not _fresh(book, observed):
        block = "Bid atau ask tidak lagi valid."
    elif not limit:
        block = "Volume atau lot tidak cukup untuk BUY dan SELL saat stop-loss."
    elif meta["status"] != "ready":
        block = "Model dasar belum siap."
    else:
        # Only longer models were trained on both trend directions. The
        # original 15m model always retains its strict positive trend gate.
        choices.extend(forecasts(models or {}, history, sized, book, horizons=_LONGER,
                                 breakout=breakout, dynamic_trend=dynamic, combined=True))
    if block:
        current.update(admitted=False, reason=block)
    if trigger and exit_models is not None:
        from .exit_learning import rescore

        rescore(choices, exit_models, prices, close, sized, book, adaptive=trigger not in FAST_TRIGGERS)
    rejected = []
    for choice in choices:
        if choice.get("admitted") is not True:
            choice["admitted"] = False
            continue
        if observed + choice["minutes"] * 60_000 >= config.ends_ms:
            choice.update(admitted=False, reason="Sisa waktu pilot tidak cukup.")
        elif (not trigger or base["regime"] != "bullish" or not choice["volatility_ok"]
              or not (base["trend_up"] or (dynamic and choice["minutes"] > 15))):
            choice.update(admitted=False, reason="Skor, tren atau estimasi bersih belum memenuhi syarat.")
        elif exit_models is not None and choice.get("exit_trained") is not True:
            choice.update(admitted=False, reason="Menunggu model yang mengikuti aturan SELL.")
        elif not confident(choice):
            choice.update(admitted=False, reason=(
                f"{choice['minutes']} menit perlu ≥{MIN_WINS}/{_NEIGHBORS} pembanding untung "
                "serta median dan estimasi bersih positif."
            ))
            rejected.append(choice)
    selected = current
    if not current["admitted"]:
        # Show the failing confidence gate if all otherwise eligible horizons failed.
        fallback = rejected[0] if rejected else current
        selected = max((f for f in choices[1:] if f["admitted"]),
                       key=lambda f: f["estimated_net_usdt"], default=fallback)
    additional = None
    if (not block and not selected["admitted"] and trigger == BREAKOUT
            and signal == "BUY" and continuation_model is not None):
        from .continuation import alternative

        additional = alternative(continuation_model, base, choices, history, sized, book, observed, exit_models)
        if additional:
            selected = additional
    result = dict(base, trigger=trigger, dynamic_trend=dynamic, signal=signal, forecasts=choices,
                  horizon_minutes=selected["minutes"], order_limit_usdt=str(limit),
                  exit_trained=selected.get("exit_trained") is True,
                  volatility_bps=selected.get("volatility_bps", base["volatility_bps"]))
    result.update({key: selected.get(key) for key in _FIELDS})
    if additional:
        result.update(continuation=True, reason=(
            f"AI Momentum Lanjutan · {selected['minutes']} menit lolos model breakout dan simulasi SELL. "
            f"Batas BUY {limit.normalize():f} USDT."))
        if selected.get("adaptive_cost") is True:
            result.update(adaptive_cost=True, allowed_bps=selected["allowed_bps"],
                          reason=(f"Lonjakan terkonfirmasi · AI dan SELL lolos {selected['minutes']} menit. "
                                  f"Batas impas adaptif {selected['allowed_bps']:.2f} bp."))
        # The diagnostics observer reads the verdict per horizon independently.
        previous = next(c for c in choices if c["minutes"] == selected["minutes"])
        previous.update(selected, continuation=True, reason=result["reason"],
                        original_estimated_net_usdt=previous["estimated_net_usdt"])
    elif result["admitted"]:
        note = " · tren 15 menit pulih" if dynamic else ""
        result["reason"] = (f"{trigger}{note} · estimasi bersih {selected['minutes']} menit lolos. "
                            f"Batas BUY {limit.normalize():f} USDT.")
    return result
