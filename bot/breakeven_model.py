"""Estimate historical 45-minute price moves from similar paper BUY signals."""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from heapq import nsmallest
from math import dist, isfinite
from statistics import median, quantiles

from .training_strategy import FEATURE_NAMES


@dataclass(frozen=True, slots=True)
class AnalogExample:
    signal_ms: int
    features: Sequence[float]
    move_bps: Decimal


def _feature_vector(features: Sequence[float]) -> tuple[float, ...]:
    vector = tuple(features)
    if len(vector) != len(FEATURE_NAMES) or not all(isfinite(value) for value in vector):
        raise ValueError("The move estimator requires the complete set of finite BUY features.")
    return vector


def _standardize(
    features: Sequence[float], centers: Sequence[float], scales: Sequence[float],
) -> tuple[float, ...]:
    return _feature_vector(tuple((value - center) / scale for value, center, scale in zip(features, centers, scales)))


@dataclass(frozen=True, slots=True)
class MoveEstimator:
    centers: tuple[float, ...]
    scales: tuple[float, ...]
    normalized_examples: tuple[AnalogExample, ...]
    neighbors: int

    def nearest_examples(self, features: Sequence[float]) -> list[AnalogExample]:
        normalized = _standardize(_feature_vector(features), self.centers, self.scales)
        return nsmallest(
            self.neighbors, self.normalized_examples,
            key=lambda example: (dist(normalized, example.features), example.signal_ms),
        )

    def estimate(self, features: Sequence[float]) -> Decimal:
        return median(example.move_bps for example in self.nearest_examples(features))


def fit_move_estimator(examples: Sequence[AnalogExample], *, neighbors: int = 25) -> MoveEstimator:
    """Freeze median and interquartile scaling using labeled fit rows only."""
    if type(neighbors) is not int or not 1 <= neighbors <= len(examples):
        raise ValueError("The move estimator needs at least one distinct fit row per neighbor.")

    timestamps = [example.signal_ms for example in examples]
    if any(type(value) is not int or value <= 0 for value in timestamps) or len(set(timestamps)) != len(timestamps):
        raise ValueError("Move-estimator examples require distinct positive signal timestamps.")
    if any(not isinstance(example.move_bps, Decimal) or not example.move_bps.is_finite() for example in examples):
        raise ValueError("Move-estimator examples require a finite price move in basis points.")

    vectors = [_feature_vector(example.features) for example in examples]
    columns = tuple(zip(*vectors))
    centers = tuple(float(median(column)) for column in columns)
    quartiles = [quantiles(column, method="inclusive") if len(column) > 1 else (column[0],) * 3 for column in columns]
    scales = tuple(float(upper - lower) or 1.0 for lower, _, upper in quartiles)
    if not all(isfinite(scale) for scale in scales):
        raise ValueError("Move-estimator features require finite scales.")
    normalized = tuple(
        AnalogExample(example.signal_ms, _standardize(features, centers, scales), example.move_bps)
        for example, features in zip(examples, vectors)
    )
    return MoveEstimator(centers, scales, normalized, neighbors)
