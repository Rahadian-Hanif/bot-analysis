"""Fit a small, deterministic score from labeled paper entries."""

from dataclasses import dataclass
from math import exp, isfinite, sqrt
from statistics import fmean
from typing import Sequence


def _sigmoid(value: float) -> float:
    if value >= 0:
        return 1 / (1 + exp(-value))
    numerator = exp(value)
    return numerator / (1 + numerator)


@dataclass(frozen=True, slots=True)
class BuyScore:
    means: tuple[float, ...]
    scales: tuple[float, ...]
    weights: tuple[float, ...]
    intercept: float

    def score(self, features: Sequence[float]) -> float:
        if len(features) != len(self.weights) or not all(isfinite(value) for value in features):
            raise ValueError("Scoring requires the trained set of finite features")
        return _sigmoid(self.intercept + sum(
            weight * (value - center) / scale
            for weight, value, center, scale in zip(self.weights, features, self.means, self.scales)
        ))


def fit_buy_score(examples: Sequence[tuple[Sequence[float], bool]]) -> BuyScore:
    """Scale from training rows only, then fit regularized binary logistic regression."""
    if not examples or len({label for _, label in examples}) < 2:
        raise ValueError("Training needs both positive and nonpositive paper outcomes")
    width = len(examples[0][0])
    if not width or any(len(row) != width or not all(isfinite(value) for value in row) for row, _ in examples):
        raise ValueError("Training requires consistent finite features")
    columns = list(zip(*(row for row, _ in examples)))
    means = tuple(fmean(column) for column in columns)
    scales = tuple(sqrt(fmean((value - mean) ** 2 for value in column)) or 1.0
                   for mean, column in zip(means, columns))
    data = [tuple((value - mean) / scale for value, mean, scale in zip(row, means, scales))
            for row, _ in examples]
    labels = tuple(label for _, label in examples)
    weights = [0.0] * width
    intercept = 0.0
    count = len(examples)
    for _ in range(450):
        differences = [
            _sigmoid(intercept + sum(weight * value for weight, value in zip(weights, row))) - label
            for row, label in zip(data, labels)
        ]
        for index, weight in enumerate(weights):
            gradient = sum(error * row[index] for error, row in zip(differences, data)) / count
            weights[index] -= 0.1 * (gradient + 0.04 * weight)
        intercept -= 0.1 * fmean(differences)
    return BuyScore(means, scales, tuple(weights), intercept)
