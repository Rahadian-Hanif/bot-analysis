"""Estimate the price needed to recover the cost of a live spot BUY."""

from dataclasses import dataclass
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext


_BASIS_POINTS = Decimal(10_000)
_COST_CONTEXT = Context(prec=50, rounding=ROUND_HALF_EVEN)


@dataclass(frozen=True, slots=True)
class LiveEntryCost:
    bid: Decimal
    ask: Decimal
    fee_bps: Decimal
    slippage_bps: Decimal
    spread_bps: Decimal
    break_even_bid: Decimal
    required_rise_bps: Decimal
    max_rise_bps: Decimal

    @property
    def within_limit(self) -> bool:
        return self.required_rise_bps <= self.max_rise_bps


def estimate_entry_cost(
    *, bid: Decimal, ask: Decimal, fee_rate: Decimal, slippage: Decimal, max_rise_bps: Decimal,
) -> LiveEntryCost:
    if not all(value.is_finite() for value in (bid, ask, fee_rate, slippage, max_rise_bps)):
        raise ValueError("Entry cost inputs must be finite")
    if bid <= 0 or ask < bid or not 0 <= fee_rate < 1 or not 0 <= slippage < 1 or max_rise_bps <= 0:
        raise ValueError("Entry cost requires an ordered positive quote, valid rates, and a positive limit")

    with localcontext(_COST_CONTEXT):
        entry_price = ask * (1 + slippage)
        # BUY fees reduce acquired BTC. SELL fees and slippage reduce the quote proceeds.
        net_exit_factor = (1 - fee_rate) ** 2 * (1 - slippage)
        net_at_current_bid = bid * net_exit_factor
        return LiveEntryCost(
            bid=bid,
            ask=ask,
            fee_bps=fee_rate * _BASIS_POINTS,
            slippage_bps=slippage * _BASIS_POINTS,
            spread_bps=(ask - bid) / bid * _BASIS_POINTS,
            break_even_bid=entry_price / net_exit_factor,
            required_rise_bps=(entry_price - net_at_current_bid) / net_at_current_bid * _BASIS_POINTS,
            max_rise_bps=max_rise_bps,
        )
