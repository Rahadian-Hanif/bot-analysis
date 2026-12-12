import unittest
from decimal import Decimal

from bot.breakeven_model import AnalogExample, fit_move_estimator
from bot.training_strategy import FEATURE_NAMES


def _features(first: float) -> tuple[float, ...]:
    return (first,) + (0.0,) * (len(FEATURE_NAMES) - 1)


class BreakevenModelTests(unittest.TestCase):
    def test_estimate_is_the_median_move_of_similar_signals(self):
        examples = [AnalogExample(index, _features(value), Decimal(move)) for index, value, move in (
            (1, 0.0, "-20"), (2, 1.0, "20"), (3, 2.0, "500"), (4, 100.0, "900"),
        )]
        model = fit_move_estimator(examples, neighbors=3)
        self.assertEqual(model.estimate(_features(0.9)), Decimal(20))
        self.assertEqual(model.centers[0], 1.5)
        self.assertEqual(model.scales[0], 25.75)
        self.assertEqual(model.scales[1:], (1.0,) * (len(FEATURE_NAMES) - 1))

    def test_equal_distances_prefer_earlier_signals_and_input_mutation_cannot_change_fit(self):
        features = list(_features(1.0))
        examples = [AnalogExample(2, features, Decimal(80)), AnalogExample(1, _features(3.0), Decimal(40))]
        model = fit_move_estimator(examples, neighbors=1)
        features[0] = 2.0
        examples.clear()
        self.assertEqual(model.estimate(_features(2.0)), Decimal(40))
        self.assertEqual(model.estimate(_features(1.0)), Decimal(80))

    def test_invalid_or_insufficient_examples_and_queries_are_rejected(self):
        example = AnalogExample(1, _features(1.0), Decimal(80))
        with self.assertRaises(ValueError):
            fit_move_estimator([example])
        with self.assertRaises(ValueError):
            fit_move_estimator([example, example], neighbors=2)
        with self.assertRaises(ValueError):
            fit_move_estimator([AnalogExample(1, _features(1.0), Decimal("NaN"))], neighbors=1)
        model = fit_move_estimator([example], neighbors=1)
        for features in ((), _features(float("inf"))):
            with self.subTest(features=features), self.assertRaises(ValueError):
                model.estimate(features)
