"""Credential-free market snapshots for the paired paper experiments."""

import asyncio
import re
import time
from dataclasses import dataclass, field, replace
from decimal import Decimal
from email.utils import parsedate_to_datetime

import httpx

from .live_exchange import (
    MarketSnapshot, VenueError, _amount, _best_level, _get, _get_response, _object,
)


MARKETS = ("BTC/USDT", "DOGE/USDT", "PEPE/USDT")
SCANNER_MARKETS = (
    "BTC/USDT", "ETH/USDT", "SOL/USDT", "DOGE/USDT",
    "PEPE/USDT", "SHIB/USDT", "XRP/USDT", "BNB/USDT",
)
_PUBLIC = "https://www.tokocrypto.site/api/v3"
_RULES_TTL_MS = 3_600_000
_MAX_BOOK_AGE_MS = 10_000
_ZERO = Decimal(0)


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _quote_expiry(response: httpx.Response, now: int) -> int:
    try:
        issued = parsedate_to_datetime(response.headers.get("Date", ""))
        if issued.utcoffset() is None or issued.utcoffset().total_seconds() != 0:
            raise ValueError
        issued_ms = int(issued.timestamp() * 1000)
    except (TypeError, ValueError, OverflowError, OSError):
        raise VenueError("Waktu kutipan paper tidak bisa diverifikasi.") from None
    age = response.headers.get("Age", "0")
    if not re.fullmatch(r"[0-9]{1,9}", age) or issued_ms > now + 2_000:
        raise VenueError("Waktu kutipan paper tidak bisa diverifikasi.")
    expires = min(issued_ms, now - int(age) * 1_000) + _MAX_BOOK_AGE_MS
    if expires <= now:
        raise VenueError("Kutipan paper sudah kedaluwarsa.")
    return expires


def _snapshot_rules(payload: dict, market: str) -> MarketSnapshot:
    symbols = payload.get("symbols")
    base = market.split("/")[0]
    if not isinstance(symbols, list) or len(symbols) != 1 or not isinstance(symbols[0], dict):
        raise VenueError("Aturan pasangan paper tidak dapat diverifikasi.")
    row = symbols[0]
    if (
        (row.get("symbol"), row.get("baseAsset"), row.get("quoteAsset")) != (base + "USDT", base, "USDT")
        or row.get("status") != "TRADING" or row.get("isSpotTradingAllowed") is not True
        or not isinstance(row.get("orderTypes"), list) or "LIMIT" not in row["orderTypes"]
    ):
        raise VenueError("Pasangan paper sedang tidak menerima order spot limit.")
    source = row.get("filters")
    filters = {}
    if not isinstance(source, list):
        raise VenueError("Aturan pasangan paper tidak dapat diverifikasi.")
    for item in source:
        kind = item.get("filterType") if isinstance(item, dict) else None
        if not isinstance(kind, str) or kind in filters:
            raise VenueError("Aturan pasangan paper tidak dapat diverifikasi.")
        filters[kind] = item
    if not {"PRICE_FILTER", "LOT_SIZE"}.issubset(filters):
        raise VenueError("Aturan ukuran dan harga pasangan paper tidak lengkap.")
    price, lot = filters["PRICE_FILTER"], filters["LOT_SIZE"]
    min_notional = max(
        (_amount(filters[key].get("minNotional")) for key in ("MIN_NOTIONAL", "NOTIONAL") if key in filters),
        default=_ZERO,
    )
    max_notional = (_amount(filters["NOTIONAL"].get("maxNotional")) or None) if "NOTIONAL" in filters else None
    price_tick = _amount(price.get("tickSize"))
    price_min, price_max = _amount(price.get("minPrice")), _amount(price.get("maxPrice")) or None
    quantity_step = _amount(lot.get("stepSize"))
    quantity_min, quantity_max = _amount(lot.get("minQty")), _amount(lot.get("maxQty")) or None
    if (
        min(price_tick, quantity_step) <= 0 or (max_notional is not None and min_notional > max_notional)
        or (price_max is not None and price_min > price_max)
        or (quantity_max is not None and quantity_min > quantity_max)
    ):
        raise VenueError("Aturan pasangan paper tidak konsisten.")
    return MarketSnapshot(
        bid=_ZERO, ask=_ZERO, free_base=_ZERO, free_quote=_ZERO,
        price_tick=price_tick, price_min=price_min, price_max=price_max,
        quantity_min=quantity_min, quantity_max=quantity_max, quantity_step=quantity_step,
        min_notional=min_notional, max_notional=max_notional,
    )


@dataclass(slots=True)
class PaperMarkets:
    rules: dict[str, tuple[int, MarketSnapshot]] = field(default_factory=dict)

    async def quote(self, client: httpx.AsyncClient, market: str) -> MarketSnapshot:
        if market not in SCANNER_MARKETS:
            raise ValueError("Unsupported paper market")
        symbol = market.replace("/", "")
        book_request = _get_response(
            client, f"{_PUBLIC}/depth?symbol={symbol}&limit=5", headers={"Cache-Control": "no-cache"},
        )
        cached = self.rules.get(market)
        if cached is None or _now_ms() >= cached[0]:
            response, payload = await asyncio.gather(
                book_request, _get(client, f"{_PUBLIC}/exchangeInfo?symbol={symbol}"),
            )
            rules = _snapshot_rules(payload, market)
            self.rules[market] = (_now_ms() + _RULES_TTL_MS, rules)
        else:
            rules = cached[1]
            response = await book_request
        expires = _quote_expiry(response, _now_ms())
        depth = _object(response)
        bid, bid_size = _best_level(depth, "bids")
        ask, ask_size = _best_level(depth, "asks")
        if bid > ask:
            raise VenueError("Harga bid dan ask paper tidak konsisten.")
        return replace(rules, bid=bid, ask=ask, bid_quantity=bid_size, ask_quantity=ask_size, quote_expires_ms=expires)
