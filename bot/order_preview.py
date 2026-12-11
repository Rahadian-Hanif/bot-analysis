"""Estimate a paper decision against live, read-only spot balances."""

from decimal import ROUND_FLOOR, Decimal, InvalidOperation, localcontext

import httpx

from .account import AccountConnectionError, spot_account
from .config import Settings, is_recent
from .order_market import MarketRules, fetch_market_rules


ZERO = Decimal(0)

HOLD_REASONS = {
    "no_crossover": "Belum ada persilangan moving average.",
    "no_open_position": "Sinyal jual muncul saat posisi paper kosong.",
    "position_already_open": "Posisi paper masih terbuka.",
    "insufficient_cash": "Saldo paper terlalu kecil untuk membuka posisi.",
    "daily_loss_limit": "Batas rugi harian paper tercapai.",
    "entry_would_breach_daily_loss_limit": "Rencana beli melewati batas rugi harian paper.",
    "entry_would_breach_stop_loss": "Rencana beli langsung mencapai batas stop loss paper.",
}


def _available_balance(account: dict, asset: str) -> Decimal:
    matching = [row["free"] for row in account["balances"] if row["asset"].upper() == asset]
    if len(matching) > 1:
        raise AccountConnectionError("Saldo tersedia untuk aset ini tidak dapat dipastikan.")
    return Decimal(matching[0]) if matching else ZERO


def _estimate_candidate(
    decision: dict, settings: Settings, rules: MarketRules, account: dict, result: dict
) -> dict:
    try:
        price = Decimal(decision["fill_price"])
        paper_quantity = Decimal(decision["fill_quantity"])
    except (InvalidOperation, TypeError):
        price = paper_quantity = ZERO
    if any(not value.is_finite() or value <= ZERO for value in (price, paper_quantity)):
        return {**result, "status": "unavailable", "message": "Ukuran atau harga keputusan paper tidak valid."}

    base, quote = settings.symbol.split("/")
    buy = decision["action"] == "BUY"
    asset = quote if buy else base
    available = _available_balance(account, asset)
    if available == ZERO:
        return {**result, "status": "blocked", "message": f"Saldo {asset} tersedia adalah nol."}

    with localcontext() as calculation:
        calculation.prec = 50
        calculation.rounding = ROUND_FLOOR
        quantity = paper_quantity
        if buy:
            budget = min(available, settings.trade_quote, settings.max_position_quote)
            quantity = min(quantity, budget / (price * (1 + settings.fee_rate)))
        else:
            quantity = min(quantity, available)

        if rules.max_notional is not None:
            quantity = min(quantity, rules.max_notional / price)
        for rule in rules.quantity_rules:
            if rule.maximum is not None:
                quantity = min(quantity, rule.maximum)

        # The exchange grid starts at its minimum quantity, which can be nonzero.
        grid = max(rules.quantity_rules, key=lambda rule: rule.step)
        if grid.step and quantity >= grid.minimum:
            steps = ((quantity - grid.minimum) / grid.step).to_integral_value()
            quantity = grid.minimum + steps * grid.step
        if quantity <= ZERO or any(
            quantity < rule.minimum or (rule.step and (quantity - rule.minimum) % rule.step)
            for rule in rules.quantity_rules
        ):
            return {**result, "status": "blocked", "message": "Kuantitas tidak memenuhi batas atau kelipatan Tokocrypto."}

        notional = quantity * price
        if rules.min_notional is not None and notional < rules.min_notional:
            minimum = format(rules.min_notional, "f")
            return {**result, "status": "blocked", "message": f"Estimasi nilai order di bawah minimum {minimum} {quote}."}
        fee = notional * settings.fee_rate
        total = notional + fee if buy else notional - fee

    estimate = {
        key: format(value, "f")
        for key, value in {
            "quantity": quantity, "price": price, "notional": notional,
            "fee": fee, "total": total, "available": available,
        }.items()
    }
    return {
        **result,
        "status": "eligible",
        "message": "Saldo tersedia dan estimasi ukuran order memenuhi pemeriksaan simulasi.",
        "estimate": {**estimate, "available_asset": asset},
    }


async def preview_spot_order(client: httpx.AsyncClient, state: dict, settings: Settings) -> dict:
    decision = state.get("latest_decision")
    result = {"symbol": settings.symbol, "action": None, "candle_close": None}
    no_candidate = {**result, "status": "no_candidate"}
    if not decision or (state["symbol"], state["interval"]) != (settings.symbol, settings.interval):
        return {**no_candidate, "message": "Menunggu keputusan paper untuk pasangan dan interval yang aktif."}

    candle_close = decision["candle_close"]
    stale = {**no_candidate, "message": "Keputusan paper sudah lewat. Tunggu candle berikutnya diproses."}
    if not is_recent(candle_close, settings.interval):
        return stale
    action = decision["action"]
    result.update(action=action, candle_close=candle_close)
    if action == "HOLD":
        message = HOLD_REASONS.get(decision["reason"], "Strategi paper memilih menunggu.")
        return {**result, "status": "no_candidate", "message": message}
    if action not in {"BUY", "SELL"} or not decision["fill_price"] or not decision["fill_quantity"]:
        return {**result, "status": "unavailable", "message": "Ukuran atau harga keputusan paper tidak tersedia."}

    account = await spot_account(client)
    if account["status"] != "connected":
        return {**result, "status": "unavailable", "message": "Hubungkan akun Tokocrypto untuk membaca saldo spot."}
    rules = await fetch_market_rules(client, settings.symbol)
    if not is_recent(candle_close, settings.interval):
        return stale
    return _estimate_candidate(decision, settings, rules, account, result)
