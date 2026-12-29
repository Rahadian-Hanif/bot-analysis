"""Execute confirmed live settings against fresh BTC/USDT candle signals."""

import asyncio
import logging
import os
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_FLOOR, Decimal
from zoneinfo import ZoneInfo

import httpx

from .config import Settings, database_path, is_recent
from .live_entry_cost import estimate_entry_cost
from .live_execution import record_execution_result
from .live_exchange import (
    Credentials, MarketSnapshot, OrderNotSent, OrderRejected, OrderReport, VenueError,
    find_order, probe_unknown_submission, read_market, submit_order,
)
from .live_store import LiveDecision, LiveOrder, LiveSettingsConflict, LiveState, LiveStopState, LiveStore, live_database_path
from .store import read_status


logger = logging.getLogger(__name__)
ZERO = Decimal(0)
FEE_RESERVE = Decimal("0.01")
JAKARTA = ZoneInfo("Asia/Jakarta")
TERMINAL = frozenset({"filled", "expired", "canceled", "rejected"})
MISSING_ORDER_GRACE_MS = 10 * 60 * 1000
MISSING_ORDER_RECHECK_MS = 30 * 1000
ORDER_SUBMISSION_WINDOW_MS = 60 * 1000
STALE_QUOTE = "Harga Tokocrypto sudah kedaluwarsa. Menunggu data baru."
BALANCE_MISMATCH = "Saldo BTC tersedia lebih kecil dari posisi bot. Periksa transaksi atau order lain di akun."
SPOT_UNAVAILABLE = "Akun Tokocrypto sedang tidak mengizinkan perdagangan spot."
ENTRY_COST_LIMIT = "Perkiraan kenaikan bid untuk impas melampaui batas biaya BUY."
FEES_DEFERRED = "BUY terkonfirmasi. BUY baru dijeda, proteksi posisi memakai cadangan biaya sampai rekonsiliasi selesai."
BUY_PAUSED = "BUY dijeda. Pemeriksaan untuk SELL protektif tetap aktif."
BUY_WAIT_NEW_CANDLE = "Menunggu candle baru setelah BUY dilanjutkan."


class SubmissionInFlight(RuntimeError):
    """A reservation was already submitted or is no longer owned by this caller."""


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def _position(state: LiveState) -> tuple[Decimal, Decimal, Decimal]:
    return state.quantity, state.entry_cost, state.realized_pnl


def _valid_quote(market: MarketSnapshot) -> bool:
    return market.quote_expires_ms is not None and now_ms() < market.quote_expires_ms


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
        return None, BALANCE_MISMATCH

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
    if state.buy_paused:
        return None, BUY_PAUSED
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

    def poll_delay(self) -> float:
        return self.settings.poll_seconds

    def protective_quantity(self, state: LiveState, market: MarketSnapshot) -> Decimal:
        return state.quantity

    def activity(self, status: str, message: str) -> None:
        self.store.update_activity(status, message, now_ms())

    def stop_activity(
        self, status: str, message: str, *, bid: Decimal | None = None, trigger_price: Decimal | None = None,
    ) -> None:
        self.store.record_stop_status(LiveStopState(
            self.settings.intrabar_stop_mode, status, message, now_ms(), bid, trigger_price,
        ))

    def execution_result(
        self, order: LiveOrder, *, last_fill_ms: int | None = None, message: str | None = None,
    ) -> None:
        try:
            record_execution_result(self.store.path, client_id=order.client_id, last_fill_ms=last_fill_ms, message=message)
        except sqlite3.Error as error:
            logger.warning("Order %s execution report could not be saved (%s)", order.client_id, type(error).__name__)

    def apply_report(self, order: LiveOrder, report: OrderReport) -> None:
        self.store.remember_order_id(order.client_id, report.order_id)
        if (order.side == "BUY" and report.details_confirmed and not report.fees_complete
                and report.status in {"filled", "canceled", "expired"} and report.executed_qty > ZERO):
            self.store.defer_buy_fees(
                order.client_id, order_id=report.order_id, status=report.status,
                executed_qty=report.executed_qty, executed_quote=report.executed_quote,
            )
            self.activity("watching", FEES_DEFERRED)
            if report.fees_retry_after:
                raise VenueError(FEES_DEFERRED, retry_after=report.fees_retry_after)
            return
        if report.status not in TERMINAL or not report.fees_complete:
            self.activity("pending", "Menunggu hasil dan biaya aktual dari Tokocrypto.")
            if report.fees_retry_after:
                raise VenueError("Tokocrypto menunda pembacaan biaya order.", retry_after=report.fees_retry_after)
            return
        self.store.settle_order(
            order.client_id, order_id=report.order_id, status=report.status,
            executed_qty=report.executed_qty, executed_quote=report.executed_quote,
            commission_base=report.commission_base, commission_quote=report.commission_quote,
            last_fill_ms=report.last_fill_ms,
        )
        if report.last_fill_ms is not None:
            self.execution_result(order, last_fill_ms=report.last_fill_ms)
        self.activity("watching", "Status order sudah dikonfirmasi melalui Tokocrypto.")

    async def read_order(
        self, client: httpx.AsyncClient, credentials: Credentials, order: LiveOrder,
    ) -> OrderReport | None:
        return await find_order(
            client, credentials, client_id=order.client_id, created_ms=order.created_ms, order_id=order.order_id,
            expected_side=order.side, expected_quantity=order.quantity, expected_limit=order.price,
        )

    async def reconcile(self, client: httpx.AsyncClient, credentials: Credentials, order: LiveOrder) -> None:
        try:
            report = await self.read_order(client, credentials, order)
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

    async def send(
        self, client: httpx.AsyncClient, credentials: Credentials, order: LiveOrder, *, quote_expires_ms: int | None = None,
        expected_revision: int | None = None, signal_ms: int | None = None,
    ) -> None:
        submission_deadline = order.created_ms + ORDER_SUBMISSION_WINDOW_MS
        if quote_expires_ms is not None:
            submission_deadline = min(submission_deadline, quote_expires_ms)

        def before_post() -> None:
            sent_ms = now_ms()
            if sent_ms >= submission_deadline:
                raise OrderNotSent("Masa pengiriman order sudah berakhir.")
            authorization = self.store.authorize_submission(
                order, sent_ms, expected_revision=expected_revision, fee_rate=self.settings.live_fee_rate,
                fee_reserve=FEE_RESERVE, signal_ms=signal_ms,
            )
            if authorization == "blocked":
                raise OrderNotSent("Pengaturan atau batas risiko berubah sebelum order dikirim.")
            if authorization != "allowed":
                raise SubmissionInFlight

        try:
            report = await submit_order(
                client, credentials, side=order.side, price=order.price,
                quantity=order.quantity, client_id=order.client_id,
                latest_submission_ms=submission_deadline,
                before_post=before_post,
            )
        except SubmissionInFlight:
            return
        except (OrderRejected, OrderNotSent) as error:
            if isinstance(error, OrderNotSent):
                if not self.store.reject_unsent_order(order.client_id):
                    return
            else:
                if error.http_status is not None or error.exchange_code is not None:
                    self.store.note_uncertain_submission(
                        order.client_id, http_status=error.http_status, exchange_code=error.exchange_code,
                    )
                self.store.settle_order(
                    order.client_id, order_id=None, status="rejected", executed_qty=ZERO,
                    executed_quote=ZERO, commission_base=ZERO, commission_quote=ZERO,
                )
            self.execution_result(order, message=str(error))
            if isinstance(error, OrderRejected) and error.permission_denied:
                latest = self.store.snapshot()
                try:
                    self.store.set_settings(
                        False, latest.order_limit, now_ms(), expected_revision=latest.revision, actor="system:tokocrypto",
                    )
                except LiveSettingsConflict:
                    pass
            self.activity("error", str(error))
            if error.retry_after:
                raise
        except VenueError as error:
            self.store.note_uncertain_submission(
                order.client_id, http_status=error.http_status, exchange_code=error.exchange_code,
            )
            self.execution_result(order, message=str(error))
            logger.warning(
                "Order %s submission unconfirmed (HTTP=%s, exchange_code=%s)",
                order.client_id, error.http_status, error.exchange_code,
            )
            self.activity("pending", "Respons pengiriman belum pasti. Bot hanya akan memeriksa status order ini.")
            raise
        else:
            self.apply_report(order, report)

    async def check_stop(
        self, client: httpx.AsyncClient, credentials: Credentials, state: LiveState, market: MarketSnapshot,
        *, deferred_buy_id: str | None = None,
    ) -> bool:
        """Observe every quoted cycle. Return whether the strategy must wait this cycle."""
        threshold = state.entry_cost * (1 - self.settings.stop_loss) / (state.quantity * (1 - FEE_RESERVE))
        if not _valid_quote(market):
            self.stop_activity("blocked", STALE_QUOTE, trigger_price=threshold)
            self.activity("error", STALE_QUOTE)
            return True

        prices = {"bid": market.bid, "trigger_price": threshold}
        if not market.account_can_trade or market.free_base < state.quantity:
            reason = SPOT_UNAVAILABLE if not market.account_can_trade else BALANCE_MISMATCH
            self.stop_activity("blocked", reason, **prices)
            self.activity("error", reason)
            return True

        quantity = _size(self.protective_quantity(state, market) / (1 + FEE_RESERVE), market.bid, market)
        if not quantity:
            self.stop_activity("dust", "Posisi tersisa belum memenuhi ukuran minimum jual.", **prices)
            return False
        if market.bid > threshold:
            self.stop_activity("watching", "Harga dipantau untuk posisi BTC.", **prices)
            return False
        if self.settings.intrabar_stop_mode == "shadow":
            self.stop_activity("triggered", "Ambang stop-loss tercapai dalam mode pantau.", **prices)
            return False

        created_at = now_ms()
        if market.quote_expires_ms is None or created_at >= market.quote_expires_ms:
            self.stop_activity("blocked", STALE_QUOTE, trigger_price=threshold)
            self.activity("error", STALE_QUOTE)
            return True
        order = self.store.claim_order(
            side="SELL", candle_close=created_at, price=market.bid, quantity=quantity,
            expected_revision=state.revision, created_ms=created_at, expected_position=_position(state),
            stop_trigger_price=threshold,
            deferred_buy_id=deferred_buy_id, fee_reserve=FEE_RESERVE if deferred_buy_id else None,
        )
        if order is None:
            reason = "Menunggu jeda antarpercobaan stop-loss atau pemeriksaan status posisi."
            self.stop_activity("cooldown", reason, **prices)
            self.activity("waiting", reason)
            return True
        self.stop_activity("triggered", "Ambang stop-loss tercapai. SELL limit IOC dicadangkan.", **prices)
        await self.send(
            client, credentials, order, quote_expires_ms=market.quote_expires_ms,
            expected_revision=state.revision, signal_ms=created_at,
        )
        return True

    async def reconcile_deferred_buy(
        self, client: httpx.AsyncClient, credentials: Credentials, order: LiveOrder,
    ) -> None:
        try:
            report = await self.read_order(client, credentials, order)
        except VenueError as error:
            self.stop_activity("blocked", str(error))
            raise
        if report is None or not report.details_confirmed or (
            report.order_id, report.status, report.executed_qty, report.executed_quote,
        ) != (order.order_id, order.status, order.executed_qty, order.executed_quote):
            reason = "Detail BUY belum cocok dengan fill terkonfirmasi. Periksa akun dan riwayat Tokocrypto."
            self.stop_activity("blocked", reason)
            self.activity("error", reason)
            return
        if report.fees_retry_after:
            raise VenueError(FEES_DEFERRED, retry_after=report.fees_retry_after)
        if report.fees_complete:
            self.store.finalize_deferred_buy_fees(
                order.client_id, order_id=report.order_id, status=report.status,
                executed_qty=report.executed_qty, executed_quote=report.executed_quote,
                commission_base=report.commission_base, commission_quote=report.commission_quote,
                last_fill_ms=report.last_fill_ms,
            )
            if report.last_fill_ms is not None:
                self.execution_result(order, last_fill_ms=report.last_fill_ms)
            self.activity("watching", "Biaya BUY terkonfirmasi dan posisi bersih sudah direkonsiliasi.")
            return
        state = self.store.protective_state(FEE_RESERVE)
        if not state.enabled:
            self.stop_activity("paused", "Trading live dijeda. Rekonsiliasi biaya BUY berlanjut.")
            self.activity("paused", "Trading live dijeda sambil menunggu biaya BUY.")
            return
        self.activity("watching", FEES_DEFERRED)
        if state.quantity <= ZERO:
            self.stop_activity("dust", "Jumlah BTC yang bisa diproteksi menunggu konfirmasi biaya.")
            return
        try:
            market = await read_market(client, credentials)
        except VenueError as error:
            self.stop_activity("blocked", str(error))
            raise
        await self.check_stop(client, credentials, state, market, deferred_buy_id=order.client_id)

    async def tick(self, client: httpx.AsyncClient) -> None:
        state = self.store.snapshot()
        pending = self.store.pending_order()
        deferred = self.store.deferred_buy()
        if not state.enabled and pending is None and deferred is None:
            self.stop_activity("paused", "Trading live dijeda.")
            if state.activity_state == "error":
                self.activity("error", state.activity_message)
            else:
                self.activity("paused", "Trading live dijeda.")
            return
        credentials = Credentials.from_env()
        if pending is not None:
            trigger = pending.stop_trigger_price
            self.stop_activity(
                "pending", "Menunggu rekonsiliasi order sebelum mengecek stop-loss.",
                bid=pending.price if trigger is not None else None, trigger_price=trigger,
            )
            await self.reconcile(client, credentials, pending)
            return
        if deferred is not None:
            await self.reconcile_deferred_buy(client, credentials, deferred)
            return
        if self.settings.symbol != "BTC/USDT":
            reason = "Trading live tersedia untuk pasangan BTC/USDT."
            self.stop_activity("blocked", reason)
            self.activity("error", reason)
            return

        market = None
        if state.quantity > ZERO:
            try:
                market = await read_market(client, credentials)
            except VenueError as error:
                self.stop_activity("blocked", str(error))
                raise
            current = self.store.snapshot()
            if current.revision != state.revision or _position(current) != _position(state):
                return
            if await self.check_stop(client, credentials, current, market):
                return
        else:
            self.stop_activity("waiting", "Belum ada posisi BTC yang dikelola.")

        await self.trade_candle(client, credentials, state, market)

    async def trade_candle(
        self, client: httpx.AsyncClient, credentials: Credentials, state: LiveState, market: MarketSnapshot | None,
    ) -> None:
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
            if market is None:
                market = await read_market(client, credentials)
        except VenueError as error:
            self.store.record_decision(LiveDecision(close, signal, "SKIP", str(error)))
            raise
        if not market.account_can_trade or not _valid_quote(market):
            reason = SPOT_UNAVAILABLE if not market.account_can_trade else STALE_QUOTE
            self.store.record_decision(LiveDecision(close, signal, "SKIP", reason))
            self.activity("error", reason)
            return
        current = self.store.snapshot()
        if current.revision != state.revision or _position(current) != _position(state):
            return

        equity = current.realized_pnl + current.quantity * market.bid * (1 - FEE_RESERVE) - current.entry_cost
        position = _position(current)
        checked_at = now_ms()
        day = datetime.fromtimestamp(checked_at / 1000, JAKARTA).date().isoformat()
        current = self.store.start_day(day, equity)
        if current.revision != state.revision or position != _position(current):
            return
        if (
            current.day_start_equity is not None
            and equity <= current.day_start_equity - current.daily_loss_limit(self.settings.max_daily_loss_quote)
        ):
            self.store.halt_for_day(day, expected_revision=current.revision)
            current = self.store.snapshot()
        if current.revision != state.revision or not is_recent(close, self.settings.interval):
            return
        if not _valid_quote(market):
            self.store.record_decision(LiveDecision(close, signal, "SKIP", STALE_QUOTE))
            self.activity("error", STALE_QUOTE)
            return

        buy_orders = self.store.daily_buy_orders(checked_at) if current.max_daily_buy_orders is not None else 0
        candidate, reason = propose_order(current, signal, market, self.settings, daily_buy_orders=buy_orders)
        if candidate is not None and candidate.side == "BUY" and close <= current.buy_resumed_since_ms:
            candidate, reason = None, BUY_WAIT_NEW_CANDLE
        entry_cost = None
        if signal == "BUY" and (candidate is None or candidate.side == "BUY"):
            entry_cost = estimate_entry_cost(
                bid=market.bid, ask=market.ask, fee_rate=self.settings.live_fee_rate,
                slippage=self.settings.slippage, max_rise_bps=self.settings.live_max_entry_rise_bps,
            )
            if candidate is not None and not entry_cost.within_limit:
                candidate, reason = None, ENTRY_COST_LIMIT
        if candidate is None:
            self.store.record_decision(LiveDecision(
                close, signal, "HOLD" if signal == "HOLD" else "SKIP", reason, entry_cost=entry_cost,
            ))
            self.last_checked = (close, current.revision)
            self.activity("waiting", reason)
            return
        created_at = now_ms()
        if datetime.fromtimestamp(created_at / 1000, JAKARTA).date().isoformat() != day or not _valid_quote(market):
            return
        order = self.store.claim_order(
            side=candidate.side, candle_close=close, price=candidate.price, quantity=candidate.quantity,
            expected_revision=current.revision, created_ms=created_at, expected_position=position,
            decision=LiveDecision(close, signal, candidate.side, reason, entry_cost=entry_cost),
        )
        self.last_checked = (close, current.revision)
        if order is not None:
            # A durable reservation precedes the only POST. On restart the pending branch only queries it.
            await self.send(
                client, credentials, order, quote_expires_ms=market.quote_expires_ms,
                expected_revision=current.revision, signal_ms=close,
            )


def _multi_unsettled(store: LiveStore) -> bool:
    with closing(store._connect(read_only=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='multi_state'").fetchone():
            return False
        return bool(db.execute(
            "SELECT EXISTS(SELECT 1 FROM multi_state WHERE market IS NOT NULL)"
            " OR EXISTS(SELECT 1 FROM multi_orders WHERE status='pending')"
            " OR EXISTS(SELECT 1 FROM multi_deferred WHERE active=1)"
        ).fetchone()[0])


async def _execute_worker(store: LiveStore) -> None:
    settings = Settings.from_env()
    pilot_mode = os.getenv("LIVE_SCALPING_PILOT", "off").strip().lower()
    if pilot_mode not in {"off", "collect"}:
        raise ValueError("LIVE_SCALPING_PILOT must be off or collect")
    multi = os.getenv("LIVE_MULTI_PILOT", "off").strip().lower()
    if multi not in {"off", "on"}:
        raise ValueError("LIVE_MULTI_PILOT must be off or on")
    combined = os.getenv("LIVE_MULTI_COMBINED", "off").strip().lower()
    if combined not in ("off", "on"):
        raise ValueError("LIVE_MULTI_COMBINED must be off or on")
    if combined == "on" and (multi != "on" or os.getenv("LIVE_MULTI_HOLD", "").strip().lower() != "adaptive"
                             or os.getenv("LIVE_MULTI_OPPORTUNITIES", "").strip().lower() != "on"):
        raise ValueError("Combined spot mode requires the adaptive multi-horizon pilot")
    if multi == "on":
        if pilot_mode != "collect" or settings.stop_loss != Decimal("0.03"):
            raise ValueError("The multi-coin pilot requires collect limits and a 3% stop")
        from .live_multi import MultiWorker
        worker = MultiWorker(store, settings)
    elif _multi_unsettled(store):
        raise ValueError("Cannot switch to BTC with an unresolved multi-coin position or order")
    elif pilot_mode == "collect" or store.scalping_entry() is not None:
        from .live_scalping import ScalpingLiveWorker

        worker = ScalpingLiveWorker(store, settings, collect=pilot_mode == "collect")
    else:
        worker = LiveWorker(store, settings)
    try:
        async with httpx.AsyncClient(timeout=8, trust_env=False, follow_redirects=False) as client:
            while True:
                retry_after = 0
                try:
                    await worker.tick(client)
                except VenueError as error:
                    retry_after = error.retry_after or 0
                    if store.pending_order() is not None or (multi == "on" and worker.ledger.snapshot().pending):
                        worker.activity("pending", "Menunggu Tokocrypto untuk memastikan status order tertunda.")
                    else:
                        worker.activity("error", str(error))
                except (sqlite3.Error, ValueError, ArithmeticError, OSError, httpx.HTTPError) as error:
                    error_code = getattr(error, "sqlite_errorname", None) or type(error).__name__
                    logger.error("Live worker paused this cycle (%s)", error_code)
                    try:
                        worker.activity("error", "Pemeriksaan live terhenti. Periksa catatan worker.")
                    except sqlite3.Error as activity_error:
                        logger.warning("Cannot record failed cycle (%s)", type(activity_error).__name__)
                await asyncio.sleep(max(retry_after, worker.poll_delay()))
    finally:
        if multi == "on":
            await worker.close()
        worker.activity("offline", "Worker live berhenti.")


async def run() -> None:
    store = LiveStore(live_database_path())
    store.initialize()
    # Compose uses Linux. Hold the kernel lock for the entire lifespan, including recovery.
    with store.path.with_suffix(".worker.lock").open("a+b") as lock:
        if os.name == "posix":
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        elif os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        await _execute_worker(store)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    asyncio.run(run())
