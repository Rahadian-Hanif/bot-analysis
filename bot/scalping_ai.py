"""Local shadow model for outcomes of confirmed BTC scalping executions."""

import os
import sqlite3
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, time as day_time
from decimal import Decimal
from statistics import mean

from .breakeven_model import AnalogExample, MoveEstimator, fit_move_estimator
from .live_store import SCALPING_PILOT_MAX_ORDER, LiveStore, live_database_path
from .live_worker import JAKARTA
from .scalping_ai_live_data import ScalpingFeatures, ScalpingOutcome, read_scalping_outcomes
from .training_strategy import BPS


MIN_EXAMPLES = 20
MIN_CLASS_EXAMPLES = 5
_MAX_EXAMPLES = 60
_EVALUATION_POSITIONS = 120
_NEIGHBORS = 10
_MIN_PROFIT_PCT = Decimal(60)
_ZERO = Decimal(0)


def _cutoff(timestamp_ms: int) -> int:
    local = datetime.fromtimestamp(timestamp_ms / 1000, JAKARTA)
    midnight = datetime.combine(local.date(), day_time.min, tzinfo=JAKARTA)
    return int(midnight.timestamp()) * 1000


def _fit(outcomes: Sequence[ScalpingOutcome], cutoff_ms: int) -> tuple[tuple[ScalpingOutcome, ...], MoveEstimator | None]:
    known = tuple(sorted(
        (row for row in outcomes if row.signal_ms < row.closed_ms < cutoff_ms),
        key=lambda row: (row.closed_ms, row.signal_ms),
    )[-_MAX_EXAMPLES:])
    wins = sum(row.net_return_bps > 0 for row in known)
    if len(known) < MIN_EXAMPLES or min(wins, len(known) - wins) < MIN_CLASS_EXAMPLES:
        return known, None
    model = fit_move_estimator(
        [AnalogExample(row.signal_ms, row.features, row.net_return_bps) for row in known], neighbors=_NEIGHBORS,
    )
    return known, model


@dataclass(frozen=True, slots=True)
class ScalpScore:
    status: str
    cutoff_ms: int
    examples: int
    would_buy: bool | None = None
    comparable_positions: int = 0
    profit_rate_pct: Decimal | None = None
    expected_net_usdt: Decimal | None = None
    loss_rate_pct: Decimal | None = None
    mean_loss_usdt: Decimal | None = None
    worst_loss_usdt: Decimal | None = None

    def public(self) -> dict:
        return {key: str(value) if isinstance(value, Decimal) else value for key, value in asdict(self).items()}


def _score(
    model: MoveEstimator, features: Sequence[float], cutoff_ms: int, count: int,
) -> ScalpScore:
    neighbors = model.nearest_examples(features)
    losses = [-row.move_bps for row in neighbors if row.move_bps < 0]
    profit_pct = Decimal(sum(row.move_bps > 0 for row in neighbors) * 100) / len(neighbors)
    expected = mean(row.move_bps for row in neighbors) * SCALPING_PILOT_MAX_ORDER / BPS
    if profit_pct < _MIN_PROFIT_PCT:
        status = "below_profit_rate"
    elif expected <= 0:
        status = "nonpositive_expected_net"
    else:
        status = "would_buy"
    return ScalpScore(
        status, cutoff_ms, count, status == "would_buy", len(neighbors), profit_pct, expected,
        Decimal(len(losses) * 100) / len(neighbors),
        mean(losses) * SCALPING_PILOT_MAX_ORDER / BPS if losses else _ZERO,
        max(losses, default=_ZERO) * SCALPING_PILOT_MAX_ORDER / BPS,
    )


class ScalpingShadow:
    """Freeze a read-only fit at WIB midnight and leave real order decisions to the pilot rules."""

    def __init__(self, store: LiveStore):
        self.store = store
        self.cutoff_ms = 0
        self.examples = 0
        self.model: MoveEstimator | None = None

    def score(self, features: ScalpingFeatures) -> ScalpScore:
        cutoff_ms = _cutoff(features.observed_ms)
        try:
            if cutoff_ms != self.cutoff_ms:
                outcomes = read_scalping_outcomes(self.store, cutoff_ms=cutoff_ms)
                known, model = _fit(outcomes, cutoff_ms)
                self.cutoff_ms, self.examples, self.model = cutoff_ms, len(known), model
            if self.model is not None:
                return _score(self.model, features.values, cutoff_ms, self.examples)
        except (OSError, sqlite3.Error, ValueError, ArithmeticError):
            return ScalpScore("unavailable", cutoff_ms, 0)
        return ScalpScore("insufficient_samples", cutoff_ms, self.examples)


def _evaluate(outcomes: Sequence[ScalpingOutcome]) -> dict:
    ordered = sorted(outcomes, key=lambda row: row.signal_ms)[-_EVALUATION_POSITIONS:]
    models: dict[int, tuple[tuple[ScalpingOutcome, ...], MoveEstimator | None]] = {}
    scored = []
    for row in ordered:
        cutoff_ms = _cutoff(row.signal_ms + 1)
        if cutoff_ms not in models:
            models[cutoff_ms] = _fit(outcomes, cutoff_ms)
        training, model = models[cutoff_ms]
        if model is not None:
            scored.append((row.net_usdt, _score(model, row.features, cutoff_ms, len(training)).would_buy))
    all_net = [net for net, _ in scored]
    selected = [net for net, buy in scored if buy]
    missed = [net for net, buy in scored if not buy]
    return {
        "scored_positions": len(scored), "would_buy": len(selected), "would_skip": len(missed),
        "missed_wins": sum(net > 0 for net in missed), "avoided_losses": sum(net < 0 for net in missed),
        "net_baseline_usdt": str(sum(all_net, _ZERO)) if scored else None,
        "net_selected_usdt": str(sum(selected, _ZERO)) if scored else None,
        "worst_baseline_loss_usdt": str(-min([_ZERO, *all_net])) if scored else None,
        "worst_selected_loss_usdt": str(-min([_ZERO, *selected])) if selected else None,
    }


def read_scalping_ai_report(store: LiveStore | None = None, *, now_ms: int | None = None) -> dict:
    store = store if store is not None else LiveStore(live_database_path())
    now = time.time_ns() // 1_000_000 if now_ms is None else now_ms
    cutoff_ms = _cutoff(now)
    status = "unavailable"
    outcomes: Sequence[ScalpingOutcome] = ()
    known: Sequence[ScalpingOutcome] = ()
    try:
        outcomes = read_scalping_outcomes(store, cutoff_ms=now)
        known, model = _fit(outcomes, cutoff_ms)
        status = "ready" if model is not None else "insufficient_samples"
    except (OSError, sqlite3.Error, ValueError, ArithmeticError):
        outcomes, known = (), ()
    losses = [-row.net_usdt for row in outcomes if row.net_usdt < 0]
    fit_wins = sum(row.net_usdt > 0 for row in known)
    fit_losses = sum(row.net_usdt < 0 for row in known)
    mode = os.getenv("LIVE_SCALPING_PILOT", "off").strip().lower()
    return {
        "market": "BTC/USDT", "mode": mode if mode in {"off", "collect"} else "unknown",
        "score_mode": "shadow", "generated_ms": now, "cutoff_ms": cutoff_ms, "status": status,
        "examples": len(known), "wins": fit_wins, "losses": fit_losses, "breakeven": len(known) - fit_wins - fit_losses,
        "min_examples": MIN_EXAMPLES, "min_class_examples": MIN_CLASS_EXAMPLES,
        "closed_positions": len(outcomes), "closed_net_usdt": str(sum((row.net_usdt for row in outcomes), _ZERO)),
        "risk": {
            "losing_positions": len(losses), "worst_closed_loss_usdt": str(max(losses)) if losses else None,
            "mean_closed_loss_usdt": str(mean(losses)) if losses else None,
        },
        "evaluation": _evaluate(outcomes),
    }
