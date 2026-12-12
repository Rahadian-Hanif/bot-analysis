"""Tokocrypto spot access for the BTC/USDT live worker."""

import asyncio
import hmac
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode

import httpx

from .market import _TIME_URL


_PRIVATE = "https://www.tokocrypto.com/open/v1"
_PUBLIC = "https://www.tokocrypto.site/api/v3"
_SYMBOL = "BTC_USDT"
_PUBLIC_SYMBOL = "BTCUSDT"
_ZERO = Decimal(0)
_UNAVAILABLE = "Tokocrypto sementara tidak dapat dihubungi."
_INVALID = "Respons Tokocrypto tidak dapat diverifikasi."
_UNKNOWN = "Status pengiriman order belum diketahui. Periksa riwayat Tokocrypto."
_STALE_BOOK = "Data harga Tokocrypto kedaluwarsa atau waktunya belum dapat diverifikasi."
_BOOK_MAX_AGE_MS = 10_000
_STATUS = {
    "-2": "processing", "0": "new", "1": "partial", "2": "filled",
    "3": "canceled", "4": "processing", "5": "rejected", "6": "expired",
}
_TERMINAL = frozenset({"filled", "canceled", "rejected", "expired"})
_DEFINITE_REJECTIONS = frozenset({-1013, -1021, -1022, -1100, -1102, -1111, -1121, -2014, -2015})
_UNKNOWN_CODES = frozenset({-1000, -1001, -1006, -1007})
_INVALID_CLIENT_ID_CODE = 3703
_RECONCILIATION_LIMIT = 200
_SUBMISSION_CLOCK_SKEW_MS = 60_000
_SUBMISSION_HISTORY_GRACE_MS = 10 * 60_000


class VenueError(RuntimeError):
    """A public error safe to show without request credentials or signatures."""

    def __init__(
        self, message: str, *, retry_after: int | None = None,
        http_status: int | None = None, exchange_code: int | None = None,
    ):
        super().__init__(message)
        self.retry_after = retry_after
        self.http_status = http_status
        self.exchange_code = exchange_code


class OrderNotSent(VenueError):
    """The submission failed before the POST could be sent."""


class OrderRejected(VenueError):
    """Tokocrypto definitively refused this request."""

    def __init__(
        self, message: str, *, permission_denied: bool = False, retry_after: int | None = None,
        http_status: int | None = None, exchange_code: int | None = None,
    ):
        super().__init__(message, retry_after=retry_after, http_status=http_status, exchange_code=exchange_code)
        self.permission_denied = permission_denied


@dataclass(frozen=True, slots=True)
class Credentials:
    api_key: str = field(repr=False)
    secret: str = field(repr=False)

    @classmethod
    def from_env(cls) -> "Credentials":
        key = os.getenv("TOKOCRYPTO_TRADE_API_KEY", "").strip()
        secret = os.getenv("TOKOCRYPTO_TRADE_API_SECRET", "").strip()
        if not key or not secret:
            raise VenueError("Lengkapi API key dan secret Tokocrypto untuk trading.")
        if not re.fullmatch(r"[!-~]+", key) or not re.fullmatch(r"[!-~]+", secret):
            raise VenueError("Format kredensial trading Tokocrypto tidak valid.")
        return cls(key, secret)


@dataclass(frozen=True, slots=True)
class MarketSnapshot:
    bid: Decimal
    ask: Decimal
    free_base: Decimal
    free_quote: Decimal
    price_tick: Decimal
    quantity_min: Decimal
    quantity_max: Decimal | None
    quantity_step: Decimal
    min_notional: Decimal
    max_notional: Decimal | None
    price_min: Decimal = _ZERO
    price_max: Decimal | None = None
    account_can_trade: bool = True
    quote_expires_ms: int | None = None
    bid_quantity: Decimal | None = None
    ask_quantity: Decimal | None = None


@dataclass(frozen=True, slots=True)
class OrderReport:
    order_id: str
    status: str
    executed_qty: Decimal
    executed_quote: Decimal
    commission_base: Decimal = _ZERO
    commission_quote: Decimal = _ZERO
    fees_complete: bool = False
    details_confirmed: bool = False
    fees_retry_after: int | None = None
    last_fill_ms: int | None = None


def _amount(value: object) -> Decimal:
    if type(value) not in (str, int, Decimal):
        raise VenueError(_INVALID)
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise VenueError(_INVALID) from None
    if not amount.is_finite() or amount < 0 or not -50 <= amount.as_tuple().exponent <= 50:
        raise VenueError(_INVALID)
    return amount


def _object(response: httpx.Response) -> dict:
    try:
        payload = response.json(parse_float=Decimal)
    except (ValueError, RecursionError):
        raise VenueError(_INVALID) from None
    if not isinstance(payload, dict):
        raise VenueError(_INVALID)
    return payload


def _backoff(response: httpx.Response) -> int | None:
    if response.status_code not in (418, 429):
        return None
    delay = response.headers.get("Retry-After", "")
    if re.fullmatch(r"[0-9]{1,9}", delay):
        return max(1, int(delay))
    return 300 if response.status_code == 418 else 60


async def _get_response(client: httpx.AsyncClient, url: str, *, headers: dict | None = None) -> httpx.Response:
    try:
        response = await client.send(httpx.Request("GET", url, headers=headers), auth=None, follow_redirects=False)
    except httpx.HTTPError:
        raise VenueError(_UNAVAILABLE) from None
    if not response.is_success:
        raise VenueError(_UNAVAILABLE, retry_after=_backoff(response))
    return response


async def _get(client: httpx.AsyncClient, url: str, *, headers: dict | None = None) -> dict:
    return _object(await _get_response(client, url, headers=headers))


async def _depth(client: httpx.AsyncClient) -> tuple[dict, int]:
    response = await _get_response(
        client, f"{_PUBLIC}/depth?symbol={_PUBLIC_SYMBOL}&limit=5", headers={"Cache-Control": "no-cache"},
    )
    try:
        response_date = parsedate_to_datetime(response.headers.get("Date", ""))
        if response_date.utcoffset() is None or response_date.utcoffset().total_seconds() != 0:
            raise ValueError
        response_ms = int(response_date.timestamp() * 1000)
    except (ValueError, TypeError, OverflowError, OSError):
        raise VenueError(_STALE_BOOK) from None
    now = time.time_ns() // 1_000_000
    age_header = response.headers.get("Age", "0")
    if not re.fullmatch(r"[0-9]{1,9}", age_header) or response_ms > now + 2_000:
        raise VenueError(_STALE_BOOK)
    expires = min(response_ms, now - int(age_header) * 1000) + _BOOK_MAX_AGE_MS
    if expires <= now:
        raise VenueError(_STALE_BOOK)
    return _object(response), expires


async def _exchange_timestamp(client: httpx.AsyncClient) -> int:
    clock = await _get(client, _TIME_URL)
    timestamp = clock.get("timestamp")
    if type(clock.get("code")) is not int or clock["code"] != 0 or type(timestamp) is not int or timestamp <= 0:
        raise VenueError("Waktu server Tokocrypto belum dapat diverifikasi.")
    return timestamp


async def _signed_fields(
    client: httpx.AsyncClient, credentials: Credentials, fields: dict, *, latest_timestamp: int | None = None,
) -> str:
    timestamp = await _exchange_timestamp(client)
    window = 5000 if latest_timestamp is None else min(5000, latest_timestamp - timestamp)
    if window <= 0:
        raise VenueError("Masa pengiriman order sudah berakhir.")
    query = urlencode({**fields, "timestamp": timestamp, "recvWindow": window})
    signature = hmac.digest(credentials.secret.encode(), query.encode(), "sha256").hex()
    return f"{query}&signature={signature}"


async def _signed_get(client: httpx.AsyncClient, credentials: Credentials, path: str, fields: dict) -> dict:
    query = await _signed_fields(client, credentials, fields)
    payload = await _get(client, f"{_PRIVATE}{path}?{query}", headers={"X-MBX-APIKEY": credentials.api_key})
    data = payload.get("data")
    if type(payload.get("code")) is not int or payload["code"] != 0 or not isinstance(data, dict):
        raise VenueError("Tokocrypto menolak pembacaan akun atau riwayat order.")
    return data


def _balances(account: dict) -> tuple[Decimal, Decimal, bool]:
    rows, can_trade = account.get("accountAssets"), account.get("canTrade")
    if not isinstance(rows, list) or type(can_trade) not in (int, bool) or can_trade not in (0, 1):
        raise VenueError(_INVALID)
    balances = {}
    for row in rows:
        if not isinstance(row, dict):
            raise VenueError(_INVALID)
        asset = row.get("asset")
        if not isinstance(asset, str) or asset.upper() not in {"BTC", "USDT"}:
            continue
        asset = asset.upper()
        if asset in balances:
            raise VenueError(_INVALID)
        balances[asset] = _amount(row.get("free"))
    return balances.get("BTC", _ZERO), balances.get("USDT", _ZERO), bool(can_trade)


def _best_level(book: dict, side: str) -> tuple[Decimal, Decimal]:
    levels = book.get(side)
    if not isinstance(levels, list) or not levels or not isinstance(levels[0], list) or len(levels[0]) < 2:
        raise VenueError(_INVALID)
    price = _amount(levels[0][0])
    quantity = _amount(levels[0][1])
    if not price or not quantity:
        raise VenueError(_INVALID)
    return price, quantity


def _best_price(book: dict, side: str) -> Decimal:
    return _best_level(book, side)[0]


def _filters(metadata: dict) -> dict:
    symbols = metadata.get("symbols")
    if not isinstance(symbols, list) or len(symbols) != 1 or not isinstance(symbols[0], dict):
        raise VenueError(_INVALID)
    market = symbols[0]
    if (
        (market.get("symbol"), market.get("baseAsset"), market.get("quoteAsset")) != (_PUBLIC_SYMBOL, "BTC", "USDT")
        or market.get("status") != "TRADING"
        or market.get("isSpotTradingAllowed") is not True
        or not isinstance(market.get("orderTypes"), list)
        or "LIMIT" not in market["orderTypes"]
    ):
        raise VenueError("Pasar spot BTC/USDT belum menerima order limit.")
    filters = market.get("filters")
    if not isinstance(filters, list):
        raise VenueError(_INVALID)
    result = {}
    for row in filters:
        if not isinstance(row, dict) or not isinstance(row.get("filterType"), str) or row["filterType"] in result:
            raise VenueError(_INVALID)
        result[row["filterType"]] = row
    if not {"PRICE_FILTER", "LOT_SIZE"}.issubset(result):
        raise VenueError(_INVALID)
    return result


async def read_public_market(client: httpx.AsyncClient) -> MarketSnapshot:
    """Read current BTC/USDT quotes, displayed depth, and order rules."""
    metadata, (depth, expires) = await asyncio.gather(
        _get(client, f"{_PUBLIC}/exchangeInfo?symbol={_PUBLIC_SYMBOL}"),
        _depth(client),
    )
    filters = _filters(metadata)
    price, lot = filters["PRICE_FILTER"], filters["LOT_SIZE"]
    bid, bid_quantity = _best_level(depth, "bids")
    ask, ask_quantity = _best_level(depth, "asks")
    if bid > ask:
        raise VenueError(_INVALID)
    minimum_notional = max(
        (_amount(filters[key].get("minNotional")) for key in ("MIN_NOTIONAL", "NOTIONAL") if key in filters),
        default=_ZERO,
    )
    max_notional = (_amount(filters["NOTIONAL"].get("maxNotional")) or None) if "NOTIONAL" in filters else None
    price_min = _amount(price.get("minPrice"))
    price_max = _amount(price.get("maxPrice")) or None
    quantity_min = _amount(lot.get("minQty"))
    quantity_max = _amount(lot.get("maxQty")) or None
    if (
        (max_notional is not None and minimum_notional > max_notional)
        or (price_max is not None and price_min > price_max)
        or (quantity_max is not None and quantity_min > quantity_max)
    ):
        raise VenueError(_INVALID)
    return MarketSnapshot(
        bid=bid, ask=ask, free_base=_ZERO, free_quote=_ZERO, price_tick=_amount(price.get("tickSize")),
        price_min=price_min, price_max=price_max, quantity_min=quantity_min, quantity_max=quantity_max,
        quantity_step=_amount(lot.get("stepSize")), min_notional=minimum_notional,
        max_notional=max_notional, quote_expires_ms=expires,
        bid_quantity=bid_quantity, ask_quantity=ask_quantity,
    )


async def read_market(client: httpx.AsyncClient, credentials: Credentials) -> MarketSnapshot:
    """Combine public market rules with authenticated available balances."""
    market, account = await asyncio.gather(
        read_public_market(client), _signed_get(client, credentials, "/account/spot", {}),
    )
    base, quote, can_trade = _balances(account)
    return replace(market, free_base=base, free_quote=quote, account_can_trade=can_trade)


def _matches_client_id(value: object, client_id: str) -> bool:
    if type(value) is int and value > 0:
        value = str(value)
    return value == client_id


def _order_report(row: object, client_id: str) -> OrderReport:
    if (
        not isinstance(row, dict)
        or not _matches_client_id(row.get("clientId"), client_id)
        or row.get("symbol") not in {_SYMBOL, _PUBLIC_SYMBOL}
    ):
        raise VenueError(_INVALID)
    order_id = str(row.get("orderId"))
    status = _STATUS.get(str(row.get("status")))
    if not re.fullmatch(r"[0-9]{1,30}", order_id) or status is None:
        raise VenueError(_INVALID)
    executed_qty = _amount(row.get("executedQty"))
    executed_quote = _amount(row.get("executedQuoteQty"))
    if bool(executed_qty) != bool(executed_quote) or (status == "filled" and not executed_qty):
        raise VenueError(_INVALID)
    return OrderReport(order_id, status, executed_qty, executed_quote, fees_complete=status in _TERMINAL and not executed_qty)


def _permission_denied(payload: dict) -> bool:
    message = str(payload.get("msg", payload.get("message", ""))).casefold()
    return payload.get("code") == -2015 or any(part in message for part in (
        "invalid api-key", "invalid api key", "permission for action", "api key permission",
        "api-key permission", "spot trading permission",
    ))


def _invalid_client_id(payload: dict) -> bool:
    message = payload.get("msg", payload.get("message"))
    return (
        type(payload.get("code")) is int and payload["code"] == _INVALID_CLIENT_ID_CODE
        and isinstance(message, str) and message.strip().casefold().removesuffix(".") == "invalid client id"
    )


def _explicit_rejection(response: httpx.Response, payload: dict) -> bool:
    if not (response.is_success or response.is_client_error) or response.status_code in (408, 418, 429):
        return False
    code = payload.get("code")
    if type(code) is not int or code == 0 or code in _UNKNOWN_CODES:
        return False
    if code in _DEFINITE_REJECTIONS or _permission_denied(payload) or _invalid_client_id(payload):
        return True
    message = str(payload.get("msg", payload.get("message", ""))).casefold()
    return any(part in message for part in (
        "insufficient balance", "filter failure", "new order rejected",
    ))


def _wire_decimal(amount: Decimal) -> str:
    plain = format(amount, "f")
    return plain.rstrip("0").rstrip(".") if "." in plain else plain


async def submit_order(
    client: httpx.AsyncClient, credentials: Credentials, *, side: str,
    price: Decimal, quantity: Decimal, client_id: str,
    latest_submission_ms: int | None = None,
    before_post: Callable[[], None] | None = None,
) -> OrderReport:
    """Send exactly one limit IOC order for a previously recorded client ID."""
    if side not in {"BUY", "SELL"} or not re.fullmatch(r"[1-9][0-9]{17}", client_id):
        raise OrderNotSent("Sisi atau ID order tidak valid.")
    if not (price.is_finite() and price > 0 and quantity.is_finite() and quantity > 0):
        raise OrderNotSent("Harga atau kuantitas order tidak valid.")
    fields = {
        "symbol": _SYMBOL, "side": 0 if side == "BUY" else 1, "type": 1, "timeInForce": 2,
        "price": _wire_decimal(price), "quantity": _wire_decimal(quantity), "clientId": client_id,
    }
    try:
        form = await _signed_fields(client, credentials, fields, latest_timestamp=latest_submission_ms)
    except VenueError as exc:
        raise OrderNotSent(str(exc), retry_after=exc.retry_after) from None
    request = httpx.Request(
        "POST", f"{_PRIVATE}/orders", content=form.encode(),
        headers={"X-MBX-APIKEY": credentials.api_key, "Content-Type": "application/x-www-form-urlencoded"},
    )
    if before_post is not None:
        before_post()
    try:
        response = await client.send(request, auth=None, follow_redirects=False)
    except httpx.HTTPError:
        raise VenueError(_UNKNOWN) from None
    try:
        payload = _object(response)
    except VenueError:
        payload = {}
    code = payload.get("code")
    exchange_code = code if type(code) is int and -(2**31) <= code < 2**31 else None
    diagnostic = {"http_status": response.status_code, "exchange_code": exchange_code}
    if retry_after := _backoff(response):
        raise VenueError(_UNKNOWN, retry_after=retry_after, **diagnostic)
    if response.is_success and exchange_code == 0:
        try:
            return _order_report(payload.get("data"), client_id)
        except VenueError:
            raise VenueError(_UNKNOWN, **diagnostic) from None
    if _explicit_rejection(response, payload):
        message = (
            "Tokocrypto menolak format ID order." if _invalid_client_id(payload)
            else "Tokocrypto menolak order. Periksa izin Spot Trading, saldo, dan aturan pasar."
        )
        raise OrderRejected(
            message,
            permission_denied=_permission_denied(payload), **diagnostic,
        )
    raise VenueError(_UNKNOWN, **diagnostic)


def _fees(report: OrderReport, details: dict, trades: dict) -> OrderReport:
    """Use confirmed fills, tax, and exchange fees before settling the order."""
    rows = trades.get("list")
    if not isinstance(rows, list) or not rows or str(trades.get("rebateStatus", 10)) != "10":
        return report
    qty = quote = _ZERO
    commissions = {"BTC": _ZERO, "USDT": _ZERO}
    seen = set()
    try:
        for trade in rows:
            if not isinstance(trade, dict) or str(trade.get("orderId")) != report.order_id:
                return report
            trade_id = str(trade.get("tradeId"))
            if not re.fullmatch(r"[0-9]{1,30}", trade_id) or trade_id in seen or str(trade.get("rebateStatus", 10)) != "10":
                return report
            seen.add(trade_id)
            qty += _amount(trade.get("qty"))
            quote += _amount(trade.get("quoteQty"))
            fee = _amount(trade.get("commission"))
            if fee:
                asset = trade.get("commissionAsset")
                if asset not in ("BTC", "USDT"):
                    return report
                commissions[asset] += fee
        if (qty, quote) != (report.executed_qty, report.executed_quote):
            return report
        if "taxFee" in details:
            tax = _amount(details["taxFee"])
            if tax:
                asset = details.get("taxFeeAsset")
                if asset not in ("BTC", "USDT"):
                    return report
                commissions[asset] += tax
        elif any(_amount(row.get("taxAmount")) for row in rows):
            return report
        cfx_fee = _amount(details.get("cfxFee", 0))
        fill_cfx_fees = [
            (_amount(row["cfxFee"]), row.get("cfxFeeAsset")) for row in rows if "cfxFee" in row
        ]
        reported_cfx = sum((fee for fee, _ in fill_cfx_fees), _ZERO)
        if reported_cfx > cfx_fee or (len(fill_cfx_fees) == len(rows) and reported_cfx != cfx_fee):
            return report
        if cfx_fee:
            asset = details.get("cfxFeeAsset")
            if "cfxFeeAsset" not in details:
                # Tokocrypto deducts the exchange fee from proceeds. Its spot detail response
                # can omit the currency, so confirm the received asset against the tax currency.
                asset = {"0": "BTC", "1": "USDT"}.get(str(details.get("side")))
                if asset is None or asset != details.get("taxFeeAsset"):
                    return report
            if asset not in ("BTC", "USDT"):
                return report
            if any(fee and currency not in (None, asset) for fee, currency in fill_cfx_fees):
                return report
            commissions[asset] += cfx_fee
    except VenueError:
        return report
    times = [str(row.get("time")) for row in rows]
    last_fill_ms = max(map(int, times)) if all(re.fullmatch(r"[1-9][0-9]{11,15}", value) for value in times) else None
    return replace(
        report, commission_base=commissions["BTC"], commission_quote=commissions["USDT"],
        fees_complete=True, last_fill_ms=last_fill_ms,
    )


def _history_rows(data: dict, *, complete: bool = False) -> list[dict]:
    rows = data.get("list")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise VenueError(_INVALID)
    if complete:
        total = data.get("total", len(rows))
        if (
            len(rows) >= _RECONCILIATION_LIMIT
            or data.get("hasMore", False) is not False
            or not re.fullmatch(r"[0-9]{1,20}", str(total)) or int(total) != len(rows)
        ):
            raise VenueError("Riwayat Tokocrypto belum lengkap untuk memeriksa pengiriman order.")
    return rows


async def find_order(
    client: httpx.AsyncClient, credentials: Credentials, *, client_id: str,
    created_ms: int, order_id: str | None = None,
    expected_side: str | None = None, expected_quantity: Decimal | None = None,
    expected_limit: Decimal | None = None,
) -> OrderReport | None:
    """Read the receipt for the exact client ID; never resend a missing order."""
    if order_id is None:
        query = {"symbol": _SYMBOL, "type": -1, "limit": _RECONCILIATION_LIMIT}
        history = await _signed_get(client, credentials, "/orders", {
            **query, "startTime": max(0, created_ms - _SUBMISSION_CLOCK_SKEW_MS),
        })
        matched = [row for row in _history_rows(history) if _matches_client_id(row.get("clientId"), client_id)]
        if not matched:
            recent = await _signed_get(client, credentials, "/orders", query)
            matched = [row for row in _history_rows(recent) if _matches_client_id(row.get("clientId"), client_id)]
        if not matched:
            return None
        if len(matched) != 1:
            raise VenueError("Lebih dari satu order memakai ID yang sama. Periksa riwayat Tokocrypto.")
        order_id = _order_report(matched[0], client_id).order_id

    details = await _signed_get(client, credentials, "/orders/detail", {"orderId": order_id, "clientId": client_id})
    report = _order_report(details, client_id)
    if report.order_id != order_id:
        raise VenueError(_INVALID)
    if expected_side is not None:
        side = {"BUY": "0", "SELL": "1"}.get(expected_side)
        if side is None or str(details.get("side")) != side:
            raise VenueError(_INVALID)
    if expected_quantity is not None and (
        not expected_quantity.is_finite() or expected_quantity <= _ZERO
        or _amount(details.get("origQty")) != expected_quantity
        or report.executed_qty > expected_quantity
        or (report.status == "filled" and report.executed_qty != expected_quantity)
    ):
        raise VenueError(_INVALID)
    if expected_limit is not None:
        if not expected_limit.is_finite() or expected_limit <= _ZERO or _amount(details.get("price")) != expected_limit:
            raise VenueError(_INVALID)
        limit_quote = expected_limit * report.executed_qty
        if (expected_side == "BUY" and report.executed_quote > limit_quote) or (
            expected_side == "SELL" and report.executed_quote < limit_quote
        ):
            raise VenueError(_INVALID)
    if expected_side is not None and expected_quantity is not None and expected_limit is not None:
        if report.status == "rejected" and report.executed_qty:
            raise VenueError(_INVALID)
        report = replace(report, details_confirmed=True)
    if report.status in _TERMINAL and report.executed_qty:
        try:
            trades = await _signed_get(client, credentials, "/orders/trades", {"symbol": _SYMBOL, "orderId": order_id})
        except VenueError as error:
            if not report.details_confirmed:
                raise
            return replace(report, fees_retry_after=error.retry_after)
        return _fees(report, details, trades)
    return report


async def probe_unknown_submission(
    client: httpx.AsyncClient, credentials: Credentials, *, client_id: str, created_ms: int,
) -> bool:
    """Look for a complete absence of exchange activity after the IOC submission window."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", client_id) or type(created_ms) is not int or created_ms <= 0:
        raise ValueError("Invalid pending order reference or creation time")
    window_start = max(0, created_ms - _SUBMISSION_CLOCK_SKEW_MS)
    window_end = created_ms + _SUBMISSION_HISTORY_GRACE_MS
    now = await _exchange_timestamp(client)
    if now <= window_end:
        return False
    query = {"symbol": _SYMBOL, "limit": _RECONCILIATION_LIMIT}
    interval = {"startTime": window_start, "endTime": window_end}

    # Distinct authenticated views detect an open order, historical order, or execution.
    for path, parameters in (
        ("/orders", {**query, "type": 1}),
        ("/orders", {**query, **interval, "type": 2}),
        ("/orders/trades", {**query, **interval}),
    ):
        data = await _signed_get(client, credentials, path, parameters)
        if _history_rows(data, complete=True):
            return False

    # A second historical query catches exact IDs and any time-filter omissions.
    recent = await _signed_get(client, credentials, "/orders", {**query, "type": -1})
    for row in _history_rows(recent, complete=True):
        if _matches_client_id(row.get("clientId"), client_id):
            return False
        created = str(row.get("createTime"))
        if row.get("symbol") not in {_SYMBOL, _PUBLIC_SYMBOL} or not re.fullmatch(r"[0-9]{1,20}", created):
            raise VenueError(_INVALID)
        exchange_created_ms = int(created)
        if not 0 < exchange_created_ms <= now:
            raise VenueError(_INVALID)
        if window_start <= exchange_created_ms <= window_end:
            return False

    account = await _signed_get(client, credentials, "/account/spot", {})
    _balances(account)
    for row in account["accountAssets"]:
        asset = row.get("asset")
        if not isinstance(asset, str) or not asset:
            raise VenueError(_INVALID)
        if asset.upper() in {"BTC", "USDT"} and _amount(row.get("locked")):
            return False
    return True
