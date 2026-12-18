"""Signed spot SELL STOP_LOSS_LIMIT. The worker owns reservations and reconciliation."""

import re
from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal

import httpx

from . import live_exchange as venue

_UNKNOWN = "Status stop-limit belum pasti. Periksa order Tokocrypto sebelum SELL."
_INVALID = "Detail stop-limit Tokocrypto tidak cocok dengan reservasi."
_CANCEL = "Pembatalan stop-limit belum terkonfirmasi. Periksa kembali order Tokocrypto."


async def supported(client: httpx.AsyncClient, pair: str, kind: int) -> bool:
    """Use the spot directory on the signed venue, never a similarly named feed symbol."""
    instrument = venue._Instrument(pair, kind)
    info = await venue._get(client, venue._PRIVATE + "/common/symbols", headers={"Cache-Control": "no-cache"})
    data = info.get("data")
    rows = data.get("list") if isinstance(data, dict) else None
    if type(info.get("code")) is not int or info["code"] != 0 or not isinstance(rows, list):
        raise venue.VenueError("Daftar pasangan spot Tokocrypto belum dapat diverifikasi.")
    matches = [r for r in rows if isinstance(r, dict)
               and (r.get("symbol") == instrument.signed
                    or (r.get("baseAsset"), r.get("quoteAsset")) == (instrument.base, "USDT"))]
    if len(matches) != 1:
        return False
    row = matches[0]
    return (row.get("symbol") == instrument.signed and instrument.matches(row)
            and (row.get("baseAsset"), row.get("quoteAsset")) == (instrument.base, "USDT")
            and type(row.get("type")) is int and row["type"] == kind
            and row.get("status", "TRADING") == "TRADING"
            and type(row.get("spotTradingEnable")) in (int, bool) and row["spotTradingEnable"] == 1
            and isinstance(row.get("permissions"), list) and "SPOT" in row["permissions"]
            and isinstance(row.get("orderTypes"), list) and "STOP_LOSS_LIMIT" in row["orderTypes"])


def _validate(client_id, quantity, price, stop_price):
    if (not isinstance(client_id, str) or not re.fullmatch(r"[1-9][0-9]{17}", client_id)
            or any(not isinstance(x, Decimal) or venue._amount(x) <= 0 for x in (quantity, price, stop_price))
            or price > stop_price):
        raise venue.VenueError(_INVALID)


def _order_id(value):
    if type(value) not in (int, str) or not re.fullmatch(r"[1-9][0-9]{0,29}", str(value)):
        raise venue.VenueError(_INVALID)
    return str(value)


def _verify(row, instrument, client_id, quantity, price, stop_price):
    report = venue._order_report(row, client_id, instrument)
    _order_id(row.get("orderId"))
    # The detail endpoint may omit stopPrice and timeInForce. Never accept
    # contradictory values, a different order type, or a sale below our limit.
    if (str(row.get("type")) != "4" or str(row.get("side")) != "1"
            or ("timeInForce" in row and str(row["timeInForce"]) != "1")
            or ("stopPrice" in row and venue._amount(row["stopPrice"]) != stop_price)
            or report.executed_quote < price * report.executed_qty):
        raise venue.VenueError(_INVALID)
    # The standard helper's side-specific checks require an IOC/FOK LIMIT.
    # Keep its common quantity/price and execution checks for this GTC stop.
    venue._check_terms(row, report, None, quantity, price, fill_or_kill=False)
    return report


async def _post(client, credentials, path, fields, *, authorize=None):
    submitting = path == "/orders"
    message = _UNKNOWN if submitting else _CANCEL
    try:
        form = await venue._signed_fields(client, credentials, fields)
    except venue.VenueError as error:
        if submitting:
            raise venue.OrderNotSent(str(error), retry_after=error.retry_after) from None
        raise
    request = httpx.Request(
        "POST", venue._PRIVATE + path, content=form.encode(),
        headers={"X-MBX-APIKEY": credentials.api_key, "Content-Type": "application/x-www-form-urlencoded"},
    )
    if submitting:
        authorize()
    try:
        response = await client.send(request, auth=None, follow_redirects=False)
    except httpx.HTTPError:
        raise venue.VenueError(message) from None
    try:
        payload = venue._object(response)
    except venue.VenueError:
        payload = {}
    code = payload.get("code")
    code = code if type(code) is int and -(2**31) <= code < 2**31 else None
    diagnostic = dict(http_status=response.status_code, exchange_code=code)
    if response.is_success and code == 0 and isinstance(payload.get("data"), dict):
        return payload["data"]
    # A rejected cancellation says nothing about the execution of the original stop.
    if submitting and venue._explicit_rejection(response, payload):
        raise venue.OrderRejected("Tokocrypto menolak order stop-limit.",
                                  permission_denied=venue._permission_denied(payload), **diagnostic)
    raise venue.VenueError(message, retry_after=venue._backoff(response), **diagnostic)


async def submit_stop(
    client: httpx.AsyncClient, credentials: venue.Credentials, *, pair: str, kind: int,
    client_id: str, quantity: Decimal, price: Decimal, stop_price: Decimal, authorize: Callable[[], None],
) -> str:
    """Authorize immediately before the only POST. A missing receipt never causes a retry."""
    try:
        instrument = venue._Instrument(pair, kind)
        _validate(client_id, quantity, price, stop_price)
    except venue.VenueError:
        raise venue.OrderNotSent(_INVALID) from None
    if not callable(authorize):
        raise venue.OrderNotSent("Otorisasi stop-limit tidak tersedia.")
    fields = dict(symbol=instrument.signed, side=1, type=4, timeInForce=1, clientId=client_id,
                  quantity=venue._wire_decimal(quantity), price=venue._wire_decimal(price),
                  stopPrice=venue._wire_decimal(stop_price))
    row = await _post(client, credentials, "/orders", fields, authorize=authorize)
    try:
        return _verify(row, instrument, client_id, quantity, price, stop_price).order_id
    except (venue.VenueError, ArithmeticError):
        raise venue.VenueError(_UNKNOWN) from None


async def find_stop(
    client: httpx.AsyncClient, credentials: venue.Credentials, *, pair: str, kind: int, client_id: str,
    order_id: str | None, quantity: Decimal, price: Decimal, stop_price: Decimal, created_ms: int,
) -> venue.OrderReport | None:
    """Look up only our stop. None means unresolved and is never permission for another order."""
    instrument = venue._Instrument(pair, kind)
    _validate(client_id, quantity, price, stop_price)
    if type(created_ms) is not int or created_ms <= 0:
        raise venue.VenueError(_INVALID)
    prior = None
    if order_id is None:
        # Tokocrypto permits duplicate client IDs. An ambiguous or truncated
        # result must not select an order to cancel.
        start = max(0, created_ms - venue._SUBMISSION_CLOCK_SKEW_MS)
        history = await venue._signed_get(client, credentials, "/orders", dict(
            symbol=instrument.signed, type=-1, limit=venue._RECONCILIATION_LIMIT, startTime=start))
        matches = [r for r in venue._history_rows(history, complete=True)
                   if venue._matches_client_id(r.get("clientId"), client_id)]
        if not matches:
            return None
        if len(matches) != 1:
            raise venue.VenueError(_INVALID)
        row = matches[0]
        if "createTime" in row and venue._amount(row["createTime"]) < start:
            raise venue.VenueError(_INVALID)
        prior = _verify(row, instrument, client_id, quantity, price, stop_price)
        order_id = prior.order_id
    order_id = _order_id(order_id)
    details = await venue._signed_get(client, credentials, "/orders/detail", {"orderId": order_id, "clientId": client_id})
    report = _verify(details, instrument, client_id, quantity, price, stop_price)
    if (report.order_id != order_id or (prior and (report.executed_qty < prior.executed_qty
            or report.executed_quote < prior.executed_quote
            or (prior.status in venue._TERMINAL and report != prior)))):
        raise venue.VenueError(_INVALID)
    report = replace(report, details_confirmed=True)
    if report.status not in venue._TERMINAL or not report.executed_qty:
        return report
    try:
        trades = await venue._signed_get(client, credentials, "/orders/trades", {
            "symbol": instrument.signed, "orderId": order_id,
        })
    except venue.VenueError as error:
        return replace(report, fees_retry_after=error.retry_after)
    return venue._fees(report, details, trades, instrument)


async def cancel_stop(client: httpx.AsyncClient, credentials: venue.Credentials, *, order_id: str) -> None:
    """Cancel by verified exchange ID only. Always reconcile separately, including racing fills."""
    order_id = _order_id(order_id)
    data = await _post(client, credentials, "/orders/cancel", {"orderId": order_id})
    if _order_id(data.get("orderId")) != order_id:
        raise venue.VenueError(_CANCEL)
