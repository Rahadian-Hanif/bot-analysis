"""Measure directional price moves following recorded paper signals."""

import sqlite3
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from .config import INTERVAL_MS
from .live_store import LiveDecision, LiveStore
from .store import read_decisions, read_status


_HORIZONS = (1, 3, 6)
_SIDES = ("BUY", "SELL")
_MAX_CANDLES = 3000
_MAX_SIGNAL_ROWS = 50


@dataclass(frozen=True, slots=True)
class _Candle:
    open_time: int
    close_time: int
    price: Decimal | None

    def has_width(self, width: int) -> bool:
        return self.close_time - self.open_time + 1 == width


def _price(raw: str) -> Decimal | None:
    try:
        price = Decimal(raw)
    except (InvalidOperation, TypeError):
        return None
    return price if price.is_finite() and price > 0 else None


def _decimal_text(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _outcomes(
    side: str, source: _Candle, candles: dict[int, _Candle], latest: int, width: int,
) -> dict[int, tuple[str, Decimal | None]]:
    if source.price is None or not source.has_width(width):
        return dict.fromkeys(_HORIZONS, ("unavailable", None))

    outcomes = {}
    missing = None
    direction = 1 if side == "BUY" else -1
    for offset in range(1, _HORIZONS[-1] + 1):
        close_time = source.close_time + offset * width
        candle = candles.get(close_time)
        if missing is None and (candle is None or not candle.has_width(width)):
            # A missing candle inside the observed range breaks all later horizons.
            missing = "pending" if close_time > latest else "gap"
        if offset not in _HORIZONS:
            continue
        if missing is not None:
            outcomes[offset] = (missing, None)
        elif candle is None or candle.price is None:
            outcomes[offset] = ("unavailable", None)
        else:
            move = (candle.price - source.price) * 100 * direction / source.price
            outcomes[offset] = ("measured", move)
    return outcomes


def _observed_live_decisions(live_store: LiveStore, symbol: str) -> dict[tuple[int, str], LiveDecision] | None:
    if symbol != "BTC/USDT":
        return None
    try:
        return {
            (decision.candle_close, decision.signal): decision
            for decision in live_store.recent_decisions(_MAX_CANDLES)
        }
    except sqlite3.Error:
        # Signal analysis remains useful when a live store has not been initialized.
        return None


def _summarize(values: list[Decimal]) -> dict:
    return {
        "samples": len(values),
        "favorable": sum(value > 0 for value in values),
        "average_return_pct": _decimal_text(sum(values, Decimal(0)) / len(values)) if values else None,
    }


def signal_quality(paper_path: str, live_store: LiveStore) -> dict:
    """Return gross candle returns for raw BUY/SELL signals, including skips."""
    state = read_status(paper_path)
    width = INTERVAL_MS[state["interval"]]
    recent = read_decisions(paper_path, _MAX_CANDLES + 1)
    rows = recent[:_MAX_CANDLES]
    candles = {
        row["candle_close"]: _Candle(row["candle_open"], row["candle_close"], _price(row["price"]))
        for row in rows
    }
    observed_live = _observed_live_decisions(live_store, state["symbol"])
    live = observed_live or {}
    latest = max(candles, default=0)
    by_side = {side: {horizon: [] for horizon in _HORIZONS} for side in _SIDES}
    signals = []
    signal_count = 0
    for row in rows:
        side = row["signal"]
        if side not in _SIDES:
            continue
        close_time = row["candle_close"]
        source = candles[close_time]
        outcomes = _outcomes(side, source, candles, latest, width)
        for horizon, (_, move) in outcomes.items():
            if move is not None:
                by_side[side][horizon].append(move)
        signal_count += 1
        if len(signals) >= _MAX_SIGNAL_ROWS:
            continue
        observed = live.get((close_time, side))
        signals.append({
            "candle_close": close_time,
            "signal": side,
            "reference_price": _decimal_text(source.price),
            "paper_action": row["action"],
            "paper_reason": row["reason"],
            "live_action": observed.action if observed else None,
            "live_reason": observed.reason if observed else None,
            "outcomes": {
                str(horizon): {"status": status, "return_pct": _decimal_text(move)}
                for horizon, (status, move) in outcomes.items()
            },
        })

    return {
        "symbol": state["symbol"],
        "interval": state["interval"],
        "window_start_ms": min(candles, default=None),
        "window_end_ms": latest if candles else None,
        "horizons": list(_HORIZONS),
        "signal_count": signal_count,
        "history_truncated": len(recent) > _MAX_CANDLES,
        "live_history_available": observed_live is not None,
        "stats": {
            side: {str(horizon): _summarize(samples) for horizon, samples in horizons.items()}
            for side, horizons in by_side.items()
        },
        "signals": signals,
    }
