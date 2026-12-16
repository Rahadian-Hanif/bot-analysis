"""Indicative BTC market context and 15-minute historical outcomes. No trading signals are sent."""

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from .adaptive_model import _HISTORY, _features, _trend_gap
from .breakeven_model import AnalogExample, MoveEstimator, fit_move_estimator
from .config import Settings
from .live_entry_cost import estimate_entry_cost
from .live_exchange import MarketSnapshot
from .live_worker import FEE_RESERVE, _size
from .market import Candle
from .scalping_paper import _expected_close
from .strategy import analyze
from .training_market import TrainingBar
from .training_strategy import BAR_MS, BPS, SIGNAL_MS, _validate_bars


HISTORY_MS = 90 * 86_400_000
_NEIGHBORS = 25
_HOLD = SIGNAL_MS // BAR_MS
_Key = tuple[str, bool, str]


@dataclass(frozen=True)
class Model:
    cutoff_ms: int
    groups: dict[_Key, MoveEstimator]


def _context(closes: list[Decimal], end: int) -> tuple[_Key, tuple[float, ...]]:
    # Only completed 15m intervals contribute to the 15m SMA, even at :05 and :10.
    gap = _trend_gap(closes, end)
    features = _features(closes, gap)
    hour, threshold = features[2], features[3] / 2
    regime = "bullish" if hour > threshold else "bearish" if hour < -threshold else "sideways"
    return (analyze(closes, 9, 21).signal, gap > 0, regime), features


def train(bars: list[TrainingBar], cutoff_ms: int) -> Model:
    if type(cutoff_ms) is not int or cutoff_ms <= 0 or cutoff_ms % BAR_MS:
        raise ValueError("A closed BTC history cutoff is required.")
    past = [b for b in bars if cutoff_ms - HISTORY_MS <= b.open_ms and b.open_ms + BAR_MS <= cutoff_ms]
    if past:
        _validate_bars(past)
    closes = [b.close for b in past]
    buckets = defaultdict(list)
    for i in range(_HISTORY, len(past) - _HOLD + 1):
        first = past[i]
        key, features = _context(closes[i - _HISTORY:i], first.open_ms)
        # Label only the next open through the third close, never a hindsight high.
        move = BPS * (closes[i + _HOLD - 1] / first.open_price - 1)
        buckets[key].append(AnalogExample(first.open_ms - 1, features, move))
    # Each selected 15m label can block at most four overlapping starts on a 5m grid.
    return Model(cutoff_ms, {
        k: fit_move_estimator(rows, neighbors=min(len(rows), _NEIGHBORS * (2 * _HOLD - 1)))
        for k, rows in buckets.items()
    })


def _nearest(model: Model, key: _Key, features: tuple[float, ...]) -> list[Decimal]:
    estimator = model.groups.get(key)
    if not estimator:
        return []
    selected = {}
    for row in estimator.nearest_examples(features):
        if all(abs(row.signal_ms - t) >= SIGNAL_MS for t in selected):
            selected[row.signal_ms] = row.move_bps
            if len(selected) == _NEIGHBORS:
                break
    return list(selected.values())


def assess(
    model: Model | None, candles: list[Candle], book: MarketSnapshot, settings: Settings,
    order_limit: Decimal, now: int,
) -> tuple[dict, dict]:
    end = _expected_close(now, "5m") + 1
    history = [c for c in candles if c.close_time < end][-_HISTORY:]
    if len(history) != _HISTORY or any(
        c.open_time != end - (_HISTORY - i) * BAR_MS or c.close_time != c.open_time + BAR_MS - 1
        or not c.close.is_finite() or c.close <= 0 for i, c in enumerate(history)
    ):
        raise ValueError("Only consecutive, current, finalized BTC closes are usable.")
    if model and model.cutoff_ms > end:
        raise ValueError("Training must precede the observation.")
    if book.quote_expires_ms is None or now >= book.quote_expires_ms or not order_limit.is_finite() or order_limit < 0:
        raise ValueError("A fresh quote and a valid order budget are required.")
    key, features = _context([c.close for c in history], end)
    signal, up, regime = key
    market = dict(regime=regime, signal=signal, candle_ms=end - 1, trend_up=up,
                  trend_gap_bps=features[4], hour_move_bps=features[2], volatility_bps=features[3])
    cost = estimate_entry_cost(
        bid=book.bid, ask=book.ask, fee_rate=settings.live_fee_rate, slippage=settings.slippage,
        max_rise_bps=settings.live_max_entry_rise_bps,
    )
    quantity = _size(order_limit / (book.ask * (1 + FEE_RESERVE)), book.ask, book)
    sellable = _size(quantity * (1 - settings.live_fee_rate) / (1 + FEE_RESERVE), book.bid, book)
    depth_ok = bool(quantity and sellable and book.ask_quantity is not None and book.bid_quantity is not None
                    and book.ask_quantity.is_finite() and book.bid_quantity.is_finite()
                    and book.ask_quantity >= quantity and book.bid_quantity >= sellable)
    notional = quantity * book.ask
    opportunity = {
        "quote_ms": now, "bid": str(book.bid), "ask": str(book.ask),
        "fee_bps": str(cost.fee_bps), "slippage_bps": str(cost.slippage_bps), "spread_bps": str(cost.spread_bps),
        "order_limit_usdt": str(order_limit), "notional_usdt": str(notional) if quantity else None,
        "quantity_btc": str(quantity) if quantity else None, "depth_ok": depth_ok,
        "break_even_bid": str(cost.break_even_bid), "required_rise_bps": str(cost.required_rise_bps),
        "max_rise_bps": str(cost.max_rise_bps), "within_limit": cost.within_limit,
        "cutoff_ms": model.cutoff_ms if model else None, "neighbors": 0, "wins": None,
        "probability": None, "estimated_net_usdt": None, "horizon_minutes": SIGNAL_MS // 60_000,
    }
    if not quantity or not sellable:
        reason = "Ukuran transaksi belum memenuhi minimum beli dan jual."
    elif not depth_ok:
        reason = "Volume pada bid atau ask belum cukup."
    elif not model:
        reason = "Menunggu histori BTC yang lengkap."
    else:
        moves = _nearest(model, key, features)
        opportunity["neighbors"] = len(moves)
        if len(moves) < _NEIGHBORS:
            reason = "Belum ada 25 periode serupa yang tidak tumpang tindih."
        else:
            # Same return convention as the paper scanner, using the rounded BTC lot.
            hurdle = cost.required_rise_bps
            wins = sum(m > hurdle for m in moves)
            mean = sum((m - hurdle) / (BPS + hurdle) for m in moves) / len(moves)
            opportunity.update(wins=wins, probability=wins / len(moves), estimated_net_usdt=str(notional * mean))
            if not cost.within_limit:
                reason = "Kenaikan untuk impas melebihi batas biaya pilot."
            elif signal != "BUY":
                reason = "Belum ada sinyal BUY pada candle 5 menit terakhir."
            elif not up:
                reason = "Sinyal BUY muncul saat tren 15 menit belum naik."
            else:
                reason = "Sinyal BUY dan tren searah. Eksekusi mengikuti pemeriksaan bot."
    opportunity["reason"] = reason
    return market, opportunity
