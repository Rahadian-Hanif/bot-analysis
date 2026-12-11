"""Send operational alerts to a configured Telegram chat."""

import logging
import math
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx


logger = logging.getLogger(__name__)


class TelegramDeliveryError(RuntimeError):
    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def _retry_after_seconds(value: object) -> float | None:
    if type(value) not in (int, float, str):
        return None
    try:
        seconds = float(value)
    except (OverflowError, ValueError):
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _retry_after_header(value: str | None) -> float | None:
    if value is None:
        return None
    seconds = _retry_after_seconds(value)
    if seconds is not None:
        return seconds
    try:
        retry_time = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if retry_time.tzinfo is None:
        retry_time = retry_time.replace(tzinfo=timezone.utc)
    return max(0.0, (retry_time - datetime.now(timezone.utc)).total_seconds())


@dataclass(frozen=True, slots=True)
class TelegramNotifier:
    _token: str = field(repr=False)
    _chat_id: int | str = field(repr=False)

    @classmethod
    def from_env(cls) -> "TelegramNotifier | None":
        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        if not token and not chat_id:
            return None
        if not token or not chat_id:
            logger.warning("Telegram alerts require both TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")
            return None
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
            logger.warning("Telegram alerts disabled due to invalid TELEGRAM_BOT_TOKEN format")
            return None
        if not re.fullmatch(r"(?:-?[0-9]{1,16}|@[A-Za-z0-9_]+)", chat_id):
            logger.warning("Telegram alerts disabled due to invalid TELEGRAM_CHAT_ID format")
            return None
        return cls(token, chat_id if chat_id.startswith("@") else int(chat_id))

    async def deliver(self, client: httpx.AsyncClient, text: str) -> None:
        try:
            response = await client.post(
                f"https://api.telegram.org/bot{self._token}/sendMessage",
                json={"chat_id": self._chat_id, "text": text},
                follow_redirects=False,
            )
        except httpx.HTTPError:
            # HTTPX errors can contain the URL, whose path carries the token.
            raise TelegramDeliveryError("Telegram request failed") from None

        try:
            payload = response.json()
        except ValueError:
            payload = None
        if response.is_success and isinstance(payload, dict) and payload.get("ok") is True:
            return

        parameters = payload.get("parameters") if isinstance(payload, dict) else None
        retry_after = None
        if isinstance(parameters, dict):
            retry_after = _retry_after_seconds(parameters.get("retry_after"))
        if retry_after is None:
            retry_after = _retry_after_header(response.headers.get("Retry-After"))
        raise TelegramDeliveryError(
            f"Telegram rejected the message (HTTP {response.status_code})",
            retry_after=retry_after,
        )
