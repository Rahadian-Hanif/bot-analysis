import unittest
from decimal import Decimal

from bot.config import Settings
from bot.execution_stress import replay_execution_stress
from bot.training_market import TrainingBar
from bot.training_strategy import BAR_MS, SIGNAL_MS


_START = 1_800_000_000_000
_SETTINGS = Settings(
    symbol="BTC/USDT", interval="15m", initial_quote=Decimal("1000"), trade_quote=Decimal("8"),
    max_position_quote=Decimal("250"), max_daily_loss_quote=Decimal("30"), stop_loss=Decimal("0.03"),
    fee_rate=Decimal("0.004044"), slippage=Decimal("0.001"), poll_seconds=30, fast_ma=9, slow_ma=21,
)


def _bars(*, crossover_exit: bool = True, drop_for_stop: bool = False):
    bars = []
    for time in range(_START - 24 * SIGNAL_MS, _START + 7 * BAR_MS, BAR_MS):
        price = Decimal("80" if drop_for_stop and time == _START + 2 * BAR_MS else "100")
        close = Decimal("100")
        if time == _START - BAR_MS:
            close = Decimal("102")
        if crossover_exit and time == _START + 2 * BAR_MS:
            close = Decimal("95")
        bars.append(TrainingBar(time, price, max(price, close), min(price, close), close, Decimal(1)))
    return bars


def _replay(bars, end, accepted=frozenset({_START - 1})):
    return {row["key"]: row for row in replay_execution_stress(bars, _SETTINGS, _START, end, accepted)}


class ExecutionStressTests(unittest.TestCase):
    def test_cost_scenarios_charge_more_and_candidate_removes_only_its_buys(self):
        result = _replay(_bars(), _START + 5 * BAR_MS, accepted=frozenset())
        reference = result["reference"]["arms"]["baseline"]
        self.assertEqual((reference["orders_filled"], reference["completed_trades"]), (2, 1))
        self.assertEqual(result["reference"]["arms"]["candidate"]["orders_filled"], 0)
        self.assertLess(result["wide_spread"]["arms"]["baseline"]["net_usdt"], reference["net_usdt"])
        self.assertLess(result["higher_fee"]["arms"]["baseline"]["net_usdt"], reference["net_usdt"])

    def test_partial_sell_leaves_open_btc_and_latency_never_uses_the_excluded_end(self):
        result = _replay(_bars(), _START + 4 * BAR_MS)
        scenario = result["partial"]
        baseline, candidate = scenario["arms"].values()
        self.assertEqual(baseline, candidate)
        self.assertEqual((baseline["orders_filled"], baseline["partial_fills"], baseline["completed_trades"]), (2, 1, 0))
        self.assertGreater(baseline["open_btc"], 0)

        delayed = result["delayed"]["arms"]["baseline"]
        self.assertEqual((delayed["orders_filled"], delayed["pending_at_end"], delayed["completed_trades"]), (1, 1, 0))

    def test_protection_can_trigger_delayed_sell_before_later_price_rebounds(self):
        result = _replay(_bars(crossover_exit=False, drop_for_stop=True), _START + 5 * BAR_MS)
        delayed = result["delayed"]["arms"]["baseline"]
        self.assertEqual((delayed["orders_filled"], delayed["completed_trades"], delayed["open_btc"]), (2, 1, 0))
