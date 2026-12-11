"""Public market-order filters for a Tokocrypto spot pair."""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

import httpx


_EXCHANGE_INFO_URL = "https://www.tokocrypto.site/api/v3/exchangeInfo"
_UNAVAILABLE = "Aturan pasar Tokocrypto sementara tidak tersedia."
_INVALID = "Aturan pasar Tokocrypto tidak dapat diproses."


class MarketRulesError(RuntimeError):
    """A public market rules lookup failure safe to show on the dashboard."""


@dataclass(frozen=True, slots=True)
class QuantityRule:
    minimum: Decimal
    maximum: Decimal | None
    step: Decimal


@dataclass(frozen=True, slots=True)
class MarketRules:
    quantity_rules: tuple[QuantityRule, ...]
    min_notional: Decimal | None
    max_notional: Decimal | None


def _amount(value: object) -> Decimal:
    if type(value) not in (str, int, Decimal):
        raise MarketRulesError(_INVALID)
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise MarketRulesError(_INVALID) from None
    if not amount.is_finite() or amount < 0 or not -50 <= amount.as_tuple().exponent <= 50:
        raise MarketRulesError(_INVALID)
    return amount


def _notional_limit(rule: dict, field: str, market_flag: str) -> Decimal | None:
    applies = rule.get(market_flag, rule.get("applyToMarket"))
    if type(applies) is not bool:
        raise MarketRulesError(_INVALID)
    return (_amount(rule.get(field)) or None) if applies else None


def _market_rules(filters: object) -> MarketRules:
    if not isinstance(filters, list):
        raise MarketRulesError(_INVALID)
    quantities = []
    minima = []
    maxima = []
    for rule in filters:
        if not isinstance(rule, dict) or not isinstance(rule.get("filterType"), str):
            raise MarketRulesError(_INVALID)
        kind = rule["filterType"]
        if kind in {"LOT_SIZE", "MARKET_LOT_SIZE"}:
            minimum = _amount(rule.get("minQty"))
            maximum = _amount(rule.get("maxQty")) or None
            if maximum is not None and maximum < minimum:
                raise MarketRulesError(_INVALID)
            quantities.append(QuantityRule(minimum, maximum, _amount(rule.get("stepSize"))))
        if kind in {"NOTIONAL", "MIN_NOTIONAL"}:
            if (minimum := _notional_limit(rule, "minNotional", "applyMinToMarket")) is not None:
                minima.append(minimum)
        if kind == "NOTIONAL":
            if (maximum := _notional_limit(rule, "maxNotional", "applyMaxToMarket")) is not None:
                maxima.append(maximum)

    minimum = max(minima, default=None)
    maximum = min(maxima, default=None)
    if not quantities or (minimum is not None and maximum is not None and maximum < minimum):
        raise MarketRulesError(_INVALID)
    return MarketRules(tuple(quantities), minimum, maximum)


async def fetch_market_rules(client: httpx.AsyncClient, symbol: str) -> MarketRules:
    """Read filters for the configured BASE/QUOTE pair using a public GET."""
    base, quote = symbol.split("/")
    try:
        response = await client.get(_EXCHANGE_INFO_URL, params={"symbol": base + quote}, follow_redirects=False)
        response.raise_for_status()
    except httpx.HTTPError:
        raise MarketRulesError(_UNAVAILABLE) from None
    try:
        payload = response.json(parse_float=Decimal)
    except (ValueError, InvalidOperation, RecursionError):
        raise MarketRulesError(_INVALID) from None
    symbols = payload.get("symbols") if isinstance(payload, dict) else None
    if not isinstance(symbols, list) or len(symbols) != 1 or not isinstance(symbols[0], dict):
        raise MarketRulesError(_INVALID)
    market = symbols[0]
    if (market.get("symbol"), market.get("baseAsset"), market.get("quoteAsset")) != (base + quote, base, quote):
        raise MarketRulesError(_INVALID)
    order_types = market.get("orderTypes")
    if (
        market.get("status") != "TRADING"
        or market.get("isSpotTradingAllowed") is not True
        or not isinstance(order_types, list)
        or "MARKET" not in order_types
    ):
        raise MarketRulesError("Pasangan ini sedang tidak mendukung order market spot di Tokocrypto.")
    return _market_rules(market.get("filters"))
