"""Freshness limits for the forward paper worker and its market data."""

from .config import INTERVAL_MS


POLL_SECONDS = 30
IDLE_SAMPLE_SECONDS = 15 * 60
_HEARTBEAT_GRACE_MS = 150_000
_MARKET_GRACE_MS = 120_000


def summarize_health(
    *, now_ms: int, ends_ms: int, quote_ms: int | None, telemetry: dict | None, has_position: bool,
) -> dict:
    heartbeat_ms = telemetry["heartbeat_ms"] if telemetry else None
    candle_ms = telemetry["last_candle_ms"] if telemetry else None
    stale = []
    if now_ms >= ends_ms:
        status = "ended"
    elif telemetry is None:
        status = "waiting"
    else:
        first_ms = telemetry["first_heartbeat_ms"]
        heartbeat_due = max(heartbeat_ms, telemetry["retry_until_ms"] or heartbeat_ms)
        if now_ms - heartbeat_due > _HEARTBEAT_GRACE_MS:
            stale.append("worker")
        candle_due = first_ms if candle_ms is None else candle_ms + INTERVAL_MS["15m"]
        if now_ms - candle_due > _MARKET_GRACE_MS:
            stale.append("candles")
        quote_interval = POLL_SECONDS if has_position else IDLE_SAMPLE_SECONDS
        quote_due = first_ms if quote_ms is None else quote_ms + quote_interval * 1_000
        if now_ms - quote_due > _MARKET_GRACE_MS:
            stale.append("quotes")
        if stale:
            status = "stale"
        else:
            status = "healthy" if candle_ms is not None and quote_ms is not None else "waiting"
    return {
        "status": status, "heartbeat_ms": heartbeat_ms, "last_candle_ms": candle_ms,
        "quote_ms": quote_ms, "stale_components": stale,
    }
