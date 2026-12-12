"""Read the live ledger and the display-only Tokocrypto snapshots."""

import asyncio
import time
from datetime import datetime
from decimal import Decimal

import httpx

from .account import AccountConnectionError, read_credentials, spot_account
from .live_exchange import Credentials, MarketSnapshot, VenueError, find_order, read_public_market
from .live_reconciliation import reconciliation_report
from .live_store import LiveOrder, LiveStore
from .live_worker import FEE_RESERVE


_READ_TIMEOUT = 8


async def _account_btc(client: httpx.AsyncClient) -> tuple[Decimal | None, Decimal | None, int | None]:
    try:
        account = await asyncio.wait_for(spot_account(client), timeout=_READ_TIMEOUT)
    except (AccountConnectionError, asyncio.TimeoutError):
        return None, None, None
    if account["status"] != "connected":
        return None, None, None
    rows = [balance for balance in account["balances"] if balance["asset"].upper() == "BTC"]
    if len(rows) > 1:
        return None, None, None
    btc = rows[0] if rows else {"free": "0", "locked": "0"}
    observed = int(datetime.fromisoformat(account["updated_at"]).timestamp() * 1_000)
    return Decimal(btc["free"]), Decimal(btc["locked"]), observed


async def _market(client: httpx.AsyncClient, relevant: bool) -> MarketSnapshot | None:
    if not relevant:
        return None
    try:
        return await asyncio.wait_for(read_public_market(client), timeout=_READ_TIMEOUT)
    except (VenueError, asyncio.TimeoutError):
        return None


async def _exchange_order(client: httpx.AsyncClient, order: LiveOrder | None) -> dict:
    if order is None or order.order_id is None:
        return {}
    try:
        key, secret = read_credentials()
        if not (key and secret):
            return {"exchange_check": "unavailable"}
        observed = await asyncio.wait_for(
            find_order(
                client, Credentials(key, secret), client_id=order.client_id, created_ms=order.created_ms,
                order_id=order.order_id, expected_side=order.side, expected_quantity=order.quantity,
                expected_limit=order.price,
            ), timeout=_READ_TIMEOUT,
        )
    except (AccountConnectionError, VenueError, asyncio.TimeoutError):
        return {"exchange_check": "unavailable"}
    if observed is None:
        return {"exchange_check": "not_found"}
    fee_status = ("confirmed" if observed.executed_qty else "none") if observed.fees_complete else "pending"
    return {"exchange": {
        "status": observed.status, "observed_ms": time.time_ns() // 1_000_000,
        "executed_btc": format(observed.executed_qty, "f"),
        "fee_status": fee_status,
    }}


async def load_reconciliation(client: httpx.AsyncClient, store: LiveStore, *, verify_order: bool = False) -> dict:
    before, before_orders, before_protective = await asyncio.to_thread(store.reconciliation_snapshot, fee_reserve=FEE_RESERVE)
    unresolved = [order for order in before_orders if order.status == "pending" or order.fee_accounting_pending]
    target = next((order for order in unresolved if order.order_id), None) if verify_order else None
    balance, market, exchange = await asyncio.gather(
        _account_btc(client), _market(client, bool(before.quantity or unresolved)), _exchange_order(client, target),
    )
    latest, orders, protective = await asyncio.to_thread(store.reconciliation_snapshot, fee_reserve=FEE_RESERVE)
    free, locked, observed_ms = balance
    changed = (before.quantity, before.entry_cost, before_orders, before_protective) != (
        latest.quantity, latest.entry_cost, orders, protective,
    )
    result = reconciliation_report(
        latest, orders, now_ms=time.time_ns() // 1_000_000, free_btc=free, locked_btc=locked,
        account_observed_ms=observed_ms, market=market, comparison_provisional=changed,
    )
    if protective is not None:
        result["position"]["protective_btc"] = format(protective, "f")
    if target is not None:
        for row in result["orders"]:
            if row["client_id"] == target.client_id:
                row.update(exchange)
                break
    return result
