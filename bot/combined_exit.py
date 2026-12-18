"""Shared rules for a closed 5m candle in the live worker and model labels."""

from decimal import Decimal

from .adaptive_model import _features


TARGET = Decimal("0.002")
MOMENTUM_EXIT = "Tren melemah atau momentum 5 menit turun 0,2%."


def momentum_exit(prices: list[Decimal]) -> bool:
    """The original 5m drop / 1h trend guard, independent of the 15m SMA gap."""
    features = _features(prices, Decimal(0))
    return features[0] <= -20 or features[2] < -features[3] / 2


def defer_momentum(
    prices: list[Decimal], horizon: int | None, net: Decimal | None, basis: Decimal,
) -> bool:
    """Allow one isolated dip to wait for confirmation while the hour stays positive.

    Only called before the initial 15m review. A profit, a second bearish
    candle, or a deteriorating executable bid cancels the exception.
    """
    if (horizon not in (30, 60, 120, 180, 240) or len(prices) < 13
            or net is None or not net.is_finite() or net >= 0
            or not basis.is_finite() or basis <= 0):
        return False
    long = horizon >= 120
    loss_limit = Decimal("0.015") if long else Decimal("0.0125")
    drop_limit = Decimal("0.988") if long else Decimal("0.995")
    trigger = Decimal("0.998")
    return (net >= -basis * loss_limit and prices[-1] > prices[-13]
            and prices[-2] > prices[-3] * trigger
            and prices[-2] * drop_limit < prices[-1] <= prices[-2] * trigger)
