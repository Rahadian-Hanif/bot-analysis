"""Capture attempt timing and compare live fills with their order limits."""

import re
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from statistics import median
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .live_store import LiveOrder, LiveStore


EXECUTION_SCHEMA = """
CREATE TABLE IF NOT EXISTS live_order_execution (
    client_id TEXT PRIMARY KEY REFERENCES live_orders(client_id),
    sent_ms INTEGER CHECK (sent_ms > 0),
    signal_ms INTEGER CHECK (signal_ms > 0 AND signal_ms <= sent_ms),
    last_fill_ms INTEGER CHECK (last_fill_ms > 0),
    estimated_fee_rate TEXT,
    message TEXT
)
"""

_URL = re.compile(r"\b(?:https?|wss?)://\S+", re.IGNORECASE)
_SECRET = re.compile(
    r"\b(signature|secret|authorization|x-mbx-apikey|api[ _-]?key)\s*[:=]\s*"
    r"(?:(?:bearer|basic)\s+)?[^\s,&;]+",
    re.IGNORECASE,
)


def _timestamp(value: int | None) -> bool:
    return type(value) is int and 0 < value < 2**63


def record_submission(
    connection: sqlite3.Connection,
    *,
    client_id: str,
    sent_ms: int,
    signal_ms: int | None,
    estimated_fee_rate: Decimal,
) -> bool:
    """Arm one submission using the same transaction as its authorization."""
    if not _timestamp(sent_ms):
        raise ValueError("Execution send time must be a positive timestamp.")
    if signal_ms is not None and (not _timestamp(signal_ms) or signal_ms > sent_ms):
        raise ValueError("Signal time must be at or before the execution send time.")
    if not estimated_fee_rate.is_finite() or not 0 <= estimated_fee_rate < 1:
        raise ValueError("Estimated fee rate must be finite and between zero and one.")
    cursor = connection.execute(
        """
        INSERT INTO live_order_execution (client_id, sent_ms, signal_ms, estimated_fee_rate)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (client_id) DO UPDATE SET
            sent_ms = excluded.sent_ms,
            signal_ms = excluded.signal_ms,
            estimated_fee_rate = excluded.estimated_fee_rate
        WHERE live_order_execution.sent_ms IS NULL
        """,
        (client_id, sent_ms, signal_ms, format(estimated_fee_rate, "f")),
    )
    return cursor.rowcount == 1


def record_execution_result(
    path: str | Path, *, client_id: str, last_fill_ms: int | None = None, message: str | None = None,
) -> None:
    """Record a verified fill time or an application-owned, displayable reason."""
    fill_time = last_fill_ms if _timestamp(last_fill_ms) else None
    reason = None
    if message:
        readable = "".join(char if char.isprintable() else " " for char in message)
        redacted = _SECRET.sub(r"\1=[disembunyikan]", _URL.sub("[URL]", readable))
        reason = " ".join(redacted.split())[:240] or None
    if fill_time is None and reason is None:
        return
    uri = Path(path).resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection, connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(
            """
            INSERT INTO live_order_execution (client_id, last_fill_ms, message)
            VALUES (?, ?, ?)
            ON CONFLICT (client_id) DO UPDATE SET
                last_fill_ms = CASE
                    WHEN live_order_execution.last_fill_ms IS NULL
                        OR excluded.last_fill_ms > live_order_execution.last_fill_ms
                    THEN excluded.last_fill_ms ELSE live_order_execution.last_fill_ms END,
                message = COALESCE(live_order_execution.message, excluded.message)
            """,
            (client_id, fill_time, reason),
        )


def _number(value: Decimal | None) -> str | None:
    return format(value, "f") if value is not None else None


def _duration(start: int | None, end: int | None) -> int | None:
    if start is None or end is None or end < start:
        return None
    return end - start


def _report_row(order: "LiveOrder", trace: sqlite3.Row | None) -> dict:
    sent = trace["sent_ms"] if trace is not None else None
    signal = trace["signal_ms"] if trace is not None else None
    fill_time = trace["last_fill_ms"] if trace is not None else None
    rate = trace["estimated_fee_rate"] if trace is not None else None
    fill_price = difference_bps = estimated_fee = actual_fee = None
    if order.executed_qty > 0 and order.executed_quote > 0:
        fill_price = order.executed_quote / order.executed_qty
        difference = fill_price - order.price if order.side == "BUY" else order.price - fill_price
        difference_bps = difference * 10_000 / order.price
        if rate is not None:
            estimated_fee = order.executed_quote * Decimal(rate)
        if order.status != "pending" and not order.fee_accounting_pending:
            actual_fee = order.commission_quote + order.commission_base * fill_price
    return {
        "client_id": order.client_id,
        "order_id": order.order_id,
        "side": order.side,
        "status": order.status,
        "created_ms": order.created_ms,
        "signal_to_send_ms": _duration(signal, sent),
        "send_to_fill_ms": _duration(sent, fill_time) if fill_price is not None else None,
        "limit_price_usdt": _number(order.price),
        "fill_price_usdt": _number(fill_price),
        "price_difference_bps": _number(difference_bps),
        "estimated_fee_usdt": _number(estimated_fee),
        "actual_fee_usdt": _number(actual_fee),
        "message": trace["message"] if trace is not None else None,
        "submission_http_status": order.submission_http_status,
        "submission_exchange_code": order.submission_exchange_code,
    }


def execution_report(store: "LiveStore", limit: int = 30) -> dict:
    if type(limit) is not int or not 0 <= limit <= 100:
        raise ValueError("Execution report limit must be between 0 and 100.")
    orders = store.recent_orders(limit)
    traces = {}
    if orders:
        clients = tuple(order.client_id for order in orders)
        placeholders = ",".join("?" for _ in clients)
        uri = Path(store.path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                f"SELECT * FROM live_order_execution WHERE client_id IN ({placeholders})", clients,
            )
            traces = {row["client_id"]: row for row in rows}
    result = [_report_row(order, traces.get(order.client_id)) for order in orders]
    latencies = [row["send_to_fill_ms"] for row in result if row["send_to_fill_ms"] is not None]
    return {
        "orders": result,
        "summary": {
            "orders": len(result),
            "fills": sum(row["fill_price_usdt"] is not None for row in result),
            "sampled_latency": len(latencies),
            "median_send_to_fill_ms": median(latencies) if latencies else None,
        },
    }
