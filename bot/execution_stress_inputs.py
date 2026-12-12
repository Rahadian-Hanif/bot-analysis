"""Read the frozen model and post-validation inputs for the offline execution replay."""

import csv
import sqlite3
from contextlib import closing
from math import isclose, isfinite
from pathlib import Path

from .historical_candles import _MAX_CANDLES
from .training_market import TrainingBar, _read_window
from .training_model import BuyScore
from .training_strategy import BAR_MS, FEATURE_NAMES, HOUR_MS, SIGNAL_MS


_WARM_UP = 51 * HOUR_MS
_MAX_EPOCH = 2**63 - 1


def _split(report: dict) -> tuple[int, int, int, int, int]:
    split = report.get("split")
    if not isinstance(split, dict):
        raise ValueError("The replay requires the chronological split from the training report.")
    start, validation, test, end = (split.get(key) for key in ("start_ms", "validation_start_ms", "test_start_ms", "end_ms"))
    generated = report.get("generated_ms")
    if (
        any(type(value) is not int for value in (start, validation, test, end, generated))
        or not 0 < start < validation < test < end <= generated <= _MAX_EPOCH
        or any(value % HOUR_MS for value in (start, validation, test, end))
        or test - _WARM_UP < start
        or (end - test + _WARM_UP) // BAR_MS > _MAX_CANDLES
    ):
        raise ValueError("The frozen model requires an hour-aligned test period and 51 hours of preceding data.")
    return start, validation, test, end, generated


def _finite(value: object) -> float:
    if type(value) not in (int, float, str):
        raise ValueError("The frozen model and its scores must be finite numbers.")
    try:
        number = float(value)
    except (ValueError, OverflowError) as error:
        raise ValueError("The frozen model and its scores must be finite numbers.") from error
    if not isfinite(number):
        raise ValueError("The frozen model and its scores must be finite numbers.")
    return number


def _model(report: dict) -> tuple[BuyScore, float]:
    features = report.get("features")
    params = report.get("model")
    if not isinstance(features, (tuple, list)) or tuple(features) != FEATURE_NAMES or not isinstance(params, dict):
        raise ValueError("The frozen BUY model does not match the supported training features.")
    vectors = []
    for key in ("means", "scales", "weights"):
        values = params.get(key)
        if not isinstance(values, (tuple, list)) or len(values) != len(FEATURE_NAMES):
            raise ValueError("The frozen BUY model has an invalid feature width.")
        vectors.append(tuple(_finite(value) for value in values))
    means, scales, weights = vectors
    cutoff = _finite(report.get("cutoff"))
    intercept = _finite(params.get("intercept"))
    if any(scale <= 0 for scale in scales) or not 0 <= cutoff <= 1:
        raise ValueError("The frozen BUY model requires positive scales and a valid cutoff.")
    return BuyScore(means, scales, weights, intercept), cutoff


def _timestamp(value: str | None) -> int:
    try:
        timestamp = int(value)
    except (TypeError, ValueError) as error:
        raise ValueError("Invalid timestamp in the frozen training dataset.") from error
    if not 0 < timestamp <= _MAX_EPOCH or str(timestamp) != value:
        raise ValueError("Invalid timestamp in the frozen training dataset.")
    return timestamp


def _accepted_signals(
    path: Path, *, start: int, validation: int, test: int, end: int,
    model: BuyScore, cutoff: float, expected_rows: int | None,
) -> frozenset[int]:
    accepted = set()
    count = 0
    previous = 0
    with path.open(encoding="utf-8", newline="") as source:
        rows = csv.DictReader(source)
        columns = set(rows.fieldnames or ())
        if len(columns) != len(rows.fieldnames or ()) or not {"entry_ms", "signal_ms", "period", *FEATURE_NAMES} <= columns:
            raise ValueError("The frozen training dataset has an invalid header.")
        for row in rows:
            count += 1
            signal, entry = (_timestamp(row.get(key)) for key in ("signal_ms", "entry_ms"))
            if not start <= entry < end or entry <= previous or entry != signal + 1 or entry % SIGNAL_MS:
                raise ValueError("The frozen training dataset has duplicate, misaligned, or out-of-range rows.")
            previous = entry
            period = "train" if entry < validation else "validation" if entry < test else "test"
            if row.get("period") != period:
                raise ValueError("A frozen training row conflicts with the report's chronological split.")
            if period != "test":
                continue
            score = _finite(model.score(tuple(_finite(row.get(name)) for name in FEATURE_NAMES)))
            if "score" in columns and not isclose(score, _finite(row.get("score")), rel_tol=1e-10, abs_tol=1e-12):
                raise ValueError("A test score does not match the frozen BUY model.")
            selected = score >= cutoff
            if "selected_by_model" in columns and row.get("selected_by_model") != str(int(selected)):
                raise ValueError("A test selection does not match the frozen BUY cutoff.")
            if selected:
                accepted.add(signal)
    if expected_rows is not None and count != expected_rows:
        raise ValueError("The frozen training dataset does not match its published signal count.")
    return frozenset(accepted)


def load_stress_inputs(directory: Path, report: dict) -> tuple[list[TrainingBar], int, int, frozenset[int]]:
    """Load the post-validation test period and 51-hour warm-up without writing to the source."""
    if (report.get("market"), report.get("interval")) != ("BTC/USDT", "15m"):
        raise ValueError("Execution stress requires the saved BTC/USDT 15-minute report.")
    start, validation, test, end, generated = _split(report)
    model, cutoff = _model(report)
    filename = f"buy-filter-dataset-{generated}.csv"
    dataset = report.get("dataset")
    if not isinstance(dataset, dict) or dataset.get("csv") != filename:
        raise ValueError("The dataset filename does not match the frozen training report.")
    expected_rows = dataset.get("signals")
    if expected_rows is not None and (type(expected_rows) is not int or expected_rows < 0):
        raise ValueError("Invalid published training signal count.")
    accepted = _accepted_signals(
        directory / filename, start=start, validation=validation, test=test, end=end,
        model=model, cutoff=cutoff, expected_rows=expected_rows,
    )
    warm_start = test - _WARM_UP
    cache = (directory / "buy-filter-bars.db").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(cache, timeout=5, uri=True)) as connection:
        known = _read_window(connection, warm_start, end)
    try:
        bars = [known[opened] for opened in range(warm_start, end, BAR_MS)]
    except KeyError as error:
        raise ValueError(f"A finalized five-minute bar is missing at {error.args[0]}.") from error
    return bars, test, end, accepted
