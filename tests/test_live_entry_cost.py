import unittest
from decimal import Decimal, ROUND_UP, localcontext

from bot.live_entry_cost import estimate_entry_cost


class LiveEntryCostTests(unittest.TestCase):
    def test_break_even_recovers_cost_after_fee_and_slippage_on_both_sides(self):
        fee_rate = Decimal("0.004044")
        slippage = Decimal("0.001")
        ask = Decimal("47501")
        cost = estimate_entry_cost(
            bid=Decimal("47500"), ask=ask, fee_rate=fee_rate, slippage=slippage, max_rise_bps=Decimal(120),
        )
        gross_btc = Decimal("0.00016")
        entry_cost = gross_btc * ask * (1 + slippage)
        net_btc = gross_btc * (1 - fee_rate)
        sell_proceeds = net_btc * cost.break_even_bid * (1 - slippage) * (1 - fee_rate)
        self.assertAlmostEqual(sell_proceeds, entry_cost, places=16)
        self.assertEqual(cost.fee_bps, Decimal("40.44"))
        self.assertEqual(cost.slippage_bps, Decimal(10))
        self.assertGreater(cost.required_rise_bps, cost.spread_bps)
        self.assertTrue(cost.within_limit)

    def test_spread_counts_against_cost_limit_and_equality_is_inclusive(self):
        params = {"bid": Decimal(100), "fee_rate": Decimal(0), "slippage": Decimal(0), "max_rise_bps": Decimal(120)}
        at_limit = estimate_entry_cost(**params, ask=Decimal("101.20"))
        over_limit = estimate_entry_cost(**params, ask=Decimal("101.2001"))
        self.assertEqual(at_limit.break_even_bid, Decimal("101.20"))
        self.assertEqual(at_limit.spread_bps, Decimal(120))
        self.assertEqual(at_limit.required_rise_bps, Decimal(120))
        self.assertTrue(at_limit.within_limit)
        self.assertFalse(over_limit.within_limit)

    def test_calculation_is_independent_of_callers_decimal_precision(self):
        params = {
            "bid": Decimal("47488.01"), "ask": Decimal("47488.02"), "fee_rate": Decimal("0.004044"),
            "slippage": Decimal("0.001"), "max_rise_bps": Decimal(120),
        }
        expected = estimate_entry_cost(**params)
        with localcontext() as context:
            context.prec = 8
            context.rounding = ROUND_UP
            self.assertEqual(estimate_entry_cost(**params), expected)

    def test_rejects_invalid_quote_rates_and_limit(self):
        params = {"bid": "100", "ask": "101", "fee_rate": "0.004044", "slippage": "0.001", "max_rise_bps": "120"}
        invalid = [
            {"bid": "NaN"}, {"bid": "0"}, {"ask": "99"}, {"fee_rate": "-0.1"},
            {"fee_rate": "1"}, {"slippage": "1"}, {"slippage": "Infinity"}, {"max_rise_bps": "0"},
        ]
        for changes in invalid:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                estimate_entry_cost(**{key: Decimal(value) for key, value in (params | changes).items()})
