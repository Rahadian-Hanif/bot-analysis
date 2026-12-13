"""Fit and assess a paper BUY filter using two-hour price forecasts."""

from collections.abc import Sequence

from .breakeven_model import MoveEstimator, fit_move_estimator
from .breakeven_report import _break_even_bps, _evaluate_period, _training_examples
from .config import Settings
from .training_market import TrainingBar
from .training_strategy import BAR_MS, buy_signal_inputs


HORIZON_MINUTES = 120
NEIGHBORS = 25
_HORIZON_MS = HORIZON_MINUTES * 60_000


def fit_two_hour_model(
    bars: Sequence[TrainingBar], settings: Settings, fit_end_ms: int,
) -> tuple[MoveEstimator, int]:
    """Fit on signals whose full two-hour outcome lies in the training window."""
    if (
        not bars or type(fit_end_ms) is not int or fit_end_ms % BAR_MS
        or not bars[0].open_ms < fit_end_ms <= bars[-1].open_ms + BAR_MS
    ):
        raise ValueError("The training endpoint must align with the available five-minute bars.")
    fit_bars = bars[:(fit_end_ms - bars[0].open_ms) // BAR_MS]
    examples = _training_examples(
        fit_bars, buy_signal_inputs(fit_bars, settings), fit_end_ms, horizon_ms=_HORIZON_MS,
    )
    return fit_move_estimator(examples, neighbors=NEIGHBORS), len(examples)


def evaluate_two_hour_window(
    bars: Sequence[TrainingBar], settings: Settings, model: MoveEstimator, start_ms: int, end_ms: int,
) -> dict:
    """Gate BUYs using the frozen model and replay both arms under the same costs."""
    if any(example.signal_ms + 1 + _HORIZON_MS >= start_ms for example in model.normalized_examples):
        raise ValueError("All training outcomes must precede the paper evaluation period.")
    threshold = _break_even_bps(settings.fee_rate, settings.slippage)
    results = _evaluate_period(bars, settings, buy_signal_inputs(bars, settings), model, threshold, start_ms, end_ms)
    return {"break_even_bps": threshold, **results}
