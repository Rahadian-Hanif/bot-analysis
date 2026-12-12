"""Read-only spot balance access for Tokocrypto."""

import hmac
import os
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from urllib.parse import urlencode

import httpx

from bot.market import _TIME_URL


_ACCOUNT_URL = "https://www.tokocrypto.com/open/v1/account/spot"
_INVALID_RESPONSE = "Format respons Tokocrypto tidak dapat diproses."


class AccountConnectionError(RuntimeError):
    """An account lookup failure with a message safe for the dashboard."""


async def _get_payload(
    client: httpx.AsyncClient, url: str, *, api_key: str | None = None
) -> dict[str, Any]:
    headers = {"X-MBX-APIKEY": api_key} if api_key is not None else None
    request = httpx.Request("GET", url, headers=headers)
    try:
        response = await client.send(request, auth=None, follow_redirects=False)
    except httpx.HTTPError:
        response = None

    if response is None or response.is_server_error:
        raise AccountConnectionError("Tokocrypto sedang tidak dapat dihubungi. Coba lagi nanti.")
    if response.status_code in (418, 429):
        raise AccountConnectionError("Tokocrypto membatasi permintaan. Coba lagi nanti.")
    if response.is_redirect:
        raise AccountConnectionError("Tokocrypto mengalihkan permintaan akun.")

    payload = None
    if response.is_success:
        try:
            payload = response.json()
        except (ValueError, RecursionError):
            pass
        if not isinstance(payload, dict) or type(payload.get("code")) is not int:
            raise AccountConnectionError(_INVALID_RESPONSE)
        if payload["code"] == 0:
            return payload

    if api_key is None:
        raise AccountConnectionError("Waktu server Tokocrypto tidak tersedia.")
    raise AccountConnectionError(
        "Tokocrypto menolak permintaan akun. Periksa API key, secret, izin baca, dan daftar IP."
    )


def _balances(data: Any) -> list[dict[str, str]]:
    rows = data.get("accountAssets") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise AccountConnectionError(_INVALID_RESPONSE)

    balances = []
    for row in rows:
        if not isinstance(row, dict):
            raise AccountConnectionError(_INVALID_RESPONSE)
        free, locked = row.get("free"), row.get("locked")
        for value in (free, locked):
            if not isinstance(value, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
                raise AccountConnectionError(_INVALID_RESPONSE)
        if not (Decimal(free) or Decimal(locked)):
            continue
        asset = row.get("asset")
        if not isinstance(asset, str) or len(asset) > 128 or not asset.strip() or not asset.isprintable():
            raise AccountConnectionError(_INVALID_RESPONSE)
        balances.append({"asset": asset, "free": free, "locked": locked})
    return balances


def read_credentials() -> tuple[str, str]:
    api_key = os.getenv("TOKOCRYPTO_API_KEY", "").strip()
    secret = os.getenv("TOKOCRYPTO_API_SECRET", "").strip()
    if api_key and secret and (not re.fullmatch(r"[!-~]+", api_key) or not secret.isascii()):
        raise AccountConnectionError("Format API key atau secret Tokocrypto tidak valid.")
    return api_key, secret


async def spot_account(client: httpx.AsyncClient) -> dict[str, Any]:
    """Return configured connection status and nonzero balances on demand."""
    api_key, secret = read_credentials()
    if not (api_key and secret):
        result = {"status": "not_configured", "balances": []}
        if api_key or secret:
            result["message"] = "Lengkapi API key dan secret Tokocrypto di server."
        return result
    time_payload = await _get_payload(client, _TIME_URL)
    timestamp = time_payload.get("timestamp")
    if type(timestamp) is not int or timestamp <= 0:
        raise AccountConnectionError("Waktu server Tokocrypto tidak valid.")

    query = urlencode({"timestamp": timestamp, "recvWindow": 5000})
    signature = hmac.digest(secret.encode(), query.encode(), "sha256").hex()
    payload = await _get_payload(client, f"{_ACCOUNT_URL}?{query}&signature={signature}", api_key=api_key)
    return {
        "status": "connected",
        "balances": _balances(payload.get("data")),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
