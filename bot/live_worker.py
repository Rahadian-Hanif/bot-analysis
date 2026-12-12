"""Execute confirmed live settings against fresh BTC/USDT candle signals."""

import asyncio
import logging
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_FLOOR, Decimal
from zoneinfo import ZoneInfo

import httpx

from .config import Settings, database_path, is_recent
from .live_exchange import (
    Credentials, MarketSnapshot, OrderNotSent, OrderRejected, OrderReport, VenueError,
    find_order, probe_unknown_submission, read_market, submit_order,
)
from .live_store import LiveDecision, LiveOrder, LiveSettingsConflict, LiveState, LiveStore, live_database_path
from .store import read_status


logger = logging.getLogger(__name__)
ZERO = Decimal(0)
FEE_RESERVE = Decimal("0.01")
JAKARTA = ZoneInfo("Asia/Jakarta")
TERMINAL = frozenset({"filled", "expired", "canceled", "rejected"})
MISSING_ORDER_GRACE_MS = 10 * 60 * 1000
MISSING_ORDER_RECHECK_MS = 30 * 1000
ORDER_SUBMISSION_WINDOW_MS = 60 * 1000


def now_ms() -> int:
    return time.time_ns() // 1_000_000


@dataclass(frozen=True)
class Candidate:
    side: str
    price: Decimal
    quantity: Decimal


def _size(size: Decimal, price: Decimal, market: MarketSnapshot) -> Decimal:
    if price <= ZERO or price < market.price_min or (market.price_max is not None and price > market.price_max):
        return ZERO
    if market.price_tick and (price - market.price_min) % market.price_tick:
        return ZERO
    if market.quantity_max is not None:
        size = min(size, market.quantity_max)
    if market.max_notional is not None:
        size = min(size, market.max_notional / price)
    if size < market.quantity_min:
        return ZERO
    if market.quantity_step:
        steps = ((size - market.quantity_min) / market.quantity_step).to_integral_value(rounding=ROUND_FLOOR)
        size = market.quantity_min + steps * market.quantity_step
    return size if size > ZERO and size * price >= market.min_notional else ZERO


def propose_order(
    state: LiveState, signal: str, market: MarketSnapshot, settings: Settings, *, daily_buy_orders: int = 0,
) -> tuple[Candidate | None, str]:
    if market.free_base < state.quantity:
        return None, "Saldo BTC tersedia lebih kecil dari posisi bot. Periksa transaksi atau order lain di akun."

    # Reserve base commission as well, so a sale can only consume BTC attributed to this bot.
    close_size = _size(state.quantity / (1 + FEE_RESERVE), market.bid, market)
    if close_size:
        liquidation_value = state.quantity * market.bid * (1 - FEE_RESERVE)
        stop_loss = liquidation_value <= state.entry_cost * (1 - settings.stop_loss)
        if state.daily_halted:
            return Candidate("SELL", market.bid, close_size), "Batas rugi harian tercapai. Bot mencoba menutup posisi."
        if stop_loss:
            return Candidate("SELL", market.bid, close_size), "Harga mencapai pemicu stop loss."
        if signal == "SELL":
            return Candidate("SELL", market.bid, close_size), "Sinyal SELL memicu penutupan posisi."
        return None, "Bot masih memegang posisi BTC."
    if state.daily_halted:
        return None, "Batas rugi harian tercapai. Bot menunggu hari berikutnya."
    if signal == "SELL":
        return None, "Posisi BTC bot belum memenuhi ukuran minimum untuk dijual."
    if signal != "BUY":
        return None, "Menunggu sinyal BUY baru."
    if state.max_daily_buy_orders is not None and daily_buy_orders >= state.max_daily_buy_orders:
        return None, "Batas jumlah pembelian harian tercapai. Bot menunggu hari WIB berikutnya."

    # Small residual BTC from an earlier sale stays in the managed position and counts toward its limit.
    budget = min(state.order_limit, market.free_quote, settings.max_position_quote - state.entry_cost)
    size = _size(budget / (market.ask * (1 + FEE_RESERVE)), market.ask, market)
    cost = size * market.ask * (1 + FEE_RESERVE)
    if not size or cost > budget:
        return None, "Saldo atau batas pembelian belum memenuhi ukuran minimum Tokocrypto."
    entry_cost = state.entry_cost + cost
    liquidation = (state.quantity + size) * market.bid * (1 - FEE_RESERVE)
    projected_equity = state.realized_pnl + liquidation - entry_cost
    if (
        state.day_start_equity is not None
        and projected_equity <= state.day_start_equity - state.daily_loss_limit(settings.max_daily_loss_quote)
    ):
        return None, "Estimasi rugi setelah pembelian melewati batas rugi harian."
    if liquidation <= entry_cost * (1 - settings.stop_loss):
        return None, "Estimasi biaya dan selisih harga langsung mencapai batas stop loss."
    return Candidate("BUY", market.ask, size), "Sinyal BUY lolos pemeriksaan saldo, ukuran order, dan risiko."


class LiveWorker:
    def __init__(self, store: LiveStore, settings: Settings):
        self.store = store
        self.settings = settings
        self.last_checked: tuple[int, int] | None = None

    def activity(self, status: str, message: str) -> None:
        self.store.update_activity(status, message, now_ms())

    def apply_report(self, order: LiveOrder, report: OrderReport) -> None:
        self.store.remember_order_id(order.client_id, report.order_id)
        if report.status not in TERMINAL or not report.fees_complete:
            self.activity("pending", "Menunggu hasil dan biaya aktual dari Tokocrypto.")
            return
        self.store.settle_order(
            order.client_id, order_id=report.order_id, status=report.status,
            executed_qty=report.executed_qty, executed_quote=report.executed_quote,
            commission_base=report.commission_base, commission_quote=report.commission_quote,
        )
        self.activity("watching", "Status order sudah dikonfirmasi melalui Tokocrypto.")

    async def reconcile(self, client: httpx.AsyncClient, credentials: Credentials, order: LiveOrder) -> None:
        try:
            report = await find_order(
                client, credentials, client_id=order.client_id, created_ms=order.created_ms, order_id=order.order_id,
            )
        except VenueError:
            if order.first_missing_ms is not None:
                self.store.clear_missing_order_observation(order.client_id)
            raise
        if report is not None:
            self.apply_report(order, report)
            return
        if order.order_id is not None or now_ms() - order.created_ms < MISSING_ORDER_GRACE_MS:
            self.activity("pending", "Tokocrypto belum mengonfirmasi status order. Pengiriman order berikutnya dijeda.")
            return

        try:
            absent = await probe_unknown_submission(
                client, credentials, client_id=order.client_id, created_ms=order.created_ms,
            )
        except VenueError:
            if order.first_missing_ms is not None:
                self.store.clear_missing_order_observation(order.client_id)
            raise
        if not absent:
            if order.first_missing_ms is not None:
                self.store.clear_missing_order_observation(order.client_id)
            self.activity("pending", "Riwayat Tokocrypto belum cukup untuk menutup catatan order ini.")
            return

        closed = self.store.confirm_missing_order(
            order.client_id, now_ms(), grace_ms=MISSING_ORDER_GRACE_MS,
            min_confirmation_interval_ms=MISSING_ORDER_RECHECK_MS,
        )
        if closed:
            logger.info("Closed local order %s after two independent history checks", order.client_id)
            self.activity("watching", "Catatan order ditutup di bot setelah dua pemeriksaan riwayat Tokocrypto.")
        else:
            self.activity("pending", "Order belum ditemukan di Tokocrypto. Bot akan mengecek ulang riwayat.")

    async def send(self, client: httpx.AsyncClient, credentials: Credentials, order: LiveOrder) -> None:
        try:
            report = await submit_order(
                client, credentials, side=order.side, price=order.price,
                quantity=order.quantity, client_id=order.client_id,
                latest_submission_ms=order.created_ms + ORDER_SUBMISSION_WINDOW_MS,
            )
        except (OrderRejected, OrderNotSent) as error:
            if error.http_status is not None or error.exchange_code is not None:
                self.store.note_uncertain_submission(
                    order.client_id, http_status=error.http_status, exchange_code=error.exchange_code,
                )
            self.store.settle_order(
                order.client_id, order_id=None, status="rejected", executed_qty=ZERO,
                executed_quote=ZERO, commission_base=ZERO, commission_quote=ZERO,
            )
            if isinstance(error, OrderRejected) and error.permission_denied:
                latest = self.store.snapshot()
                try:
                    self.store.set_settings(False, latest.order_limit, now_ms(), expected_revision=latest.revision)
                except LiveSettingsConflict:
                    pass
            self.activity("error", str(error))
            if error.retry_after:
                raise
        except VenueError as error:
            self.store.note_uncertain_submission(
                order.client_id, http_status=error.http_status, exchange_code=error.exchange_code,
            )
            logger.warning(
                "Order %s submission unconfirmed (HTTP=%s, exchange_code=%s)",
                order.client_id, error.http_status, error.exchange_code,
            )
            self.activity("pending", "Respons pengiriman belum pasti. Bot hanya akan memeriksa status order ini.")
            raise
        else:
            self.apply_report(order, report)

    async def tick(self, client: httpx.AsyncClient) -> None:
        state = self.store.snapshot()
        pending = self.store.pending_order()
        if not state.enabled and pending is None:
            if state.activity_state == "error":
                self.activity("error", state.activity_message)
            else:
                self.activity("paused", "Trading live dijeda.")
            return
        credentials = Credentials.from_env()
        if pending is not None:
            await self.reconcile(client, credentials, pending)
            return
        if self.settings.symbol != "BTC/USDT":
            self.activity("error", "Trading live tersedia untuk pasangan BTC/USDT.")
            return

        source = await asyncio.to_thread(read_status, database_path())
        decision = source["latest_decision"]
        if (
            (source["symbol"], source["interval"]) != (self.settings.symbol, self.settings.interval)
            or not decision or not is_recent(decision["candle_close"], self.settings.interval)
        ):
            self.activity("waiting", "Menunggu sinyal dari candle terbaru.")
            return
        close = decision["candle_close"]
        if close <= state.enabled_since_ms:
            self.activity("waiting", "Menunggu candle pertama setelah live diaktifkan.")
            return
        if self.last_checked == (close, state.revision):
            self.activity(state.activity_state, state.activity_message)
            return

        signal = decision["signal"]
        try:
            market = await read_market(client, credentials)
        except VenueError as error:
            self.store.record_decision(LiveDecision(close, signal, "SKIP", str(error)))
            raise
        if not market.account_can_trade:
            reason = "Akun Tokocrypto sedang tidak mengizinkan perdagangan spot."
            self.store.record_decision(LiveDecision(close, signal, "SKIP", reason))
            self.activity("error", reason)
            return
        current = self.store.snapshot()
        if current.revision != state.revision:
            return

        equity = current.realized_pnl + current.quantity * market.bid * (1 - FEE_RESERVE) - current.entry_cost
        position = (current.quantity, current.entry_cost, current.realized_pnl)
        checked_at = now_ms()
        day = datetime.fromtimestamp(checked_at / 1000, JAKARTA).date().isoformat()
        current = self.store.start_day(day, equity)
        if current.revision != state.revision or position != (current.quantity, current.entry_cost, current.realized_pnl):
            return
        if (
            current.day_start_equity is not None
            and equity <= current.day_start_equity - current.daily_loss_limit(self.settings.max_daily_loss_quote)
        ):
            self.store.halt_for_day(day, expected_revision=current.revision)
            current = self.store.snapshot()
        if current.revision != state.revision or not is_recent(close, self.settings.interval):
            return

        buy_orders = self.store.daily_buy_orders(checked_at) if current.max_daily_buy_orders is not None else 0
        candidate, reason = propose_order(current, signal, market, self.settings, daily_buy_orders=buy_orders)
        if candidate is None:
            self.store.record_decision(LiveDecision(close, signal, "HOLD" if signal == "HOLD" else "SKIP", reason))
            self.last_checked = (close, current.revision)
            self.activity("waiting", reason)
            return
        created_at = now_ms()
        if datetime.fromtimestamp(created_at / 1000, JAKARTA).date().isoformat() != day:
            return
        order = self.store.claim_order(
            side=candidate.side, candle_close=close, price=candidate.price, quantity=candidate.quantity,
            expected_revision=current.revision, created_ms=created_at, expected_position=position,
            decision=LiveDecision(close, signal, candidate.side, reason),
        )
        self.last_checked = (close, current.revision)
        if order is not None:
            # A durable reservation precedes the only POST. On restart the pending branch only queries it.
            await self.send(client, credentials, order)


async def run() -> None:
    store = LiveStore(live_database_path())
    store.initialize()
    worker = LiveWorker(store, Settings.from_env())
    try:
        async with httpx.AsyncClient(timeout=8, trust_env=False, follow_redirects=False) as client:
            while True:
                delay = worker.settings.poll_seconds
                try:
                    await worker.tick(client)
                except VenueError as error:
                    delay = max(delay, error.retry_after or 0)
                    if store.pending_order() is not None:
                        worker.activity("pending", "Menunggu Tokocrypto untuk memastikan status order tertunda.")
                    else:
                        worker.activity("error", str(error))
                except (sqlite3.Error, ValueError, ArithmeticError) as error:
                    error_code = getattr(error, "sqlite_errorname", None) or type(error).__name__
                    logger.error("Live worker paused this cycle (%s)", error_code)
                    worker.activity("error", "Pemeriksaan live terhenti. Periksa catatan worker.")
                await asyncio.sleep(delay)
    finally:
        worker.activity("offline", "Worker live berhenti.")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    asyncio.run(run())
