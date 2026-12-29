"""Exchange stop lifecycle. One durable SELL reservation, even across restarts."""

import os
import time
from contextlib import closing
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from . import live_exchange as venue, stop_exchange as api
from .live_worker import FEE_RESERVE, TERMINAL, SubmissionInFlight, _size, _valid_quote, now_ms

REASON = "Stop-limit Tokocrypto."
OFFSET = Decimal(".005")
SCHEMA = """CREATE TABLE IF NOT EXISTS multi_native_stops(
    client_id TEXT PRIMARY KEY REFERENCES multi_orders(client_id),
    stop_price TEXT NOT NULL, mode TEXT NOT NULL, updated_ms INTEGER NOT NULL,
    cancel_ms INTEGER, executed TEXT NOT NULL DEFAULT '0'
)"""


def enabled():
    value = os.getenv("LIVE_MULTI_NATIVE_STOP", "off").strip().lower()
    if value not in ("off", "on"):
        raise ValueError("Invalid LIVE_MULTI_NATIVE_STOP")
    return value == "on"


def parked(db, state):
    # Only a verified unfilled resting stop permits valuation and hold reviews.
    # The unique pending-order index continues to block every new reservation.
    return bool(state.pending and state.pending.reason == REASON and db.execute(
        """SELECT 1 FROM multi_native_stops WHERE client_id=? AND mode='open'
           AND executed='0' AND cancel_ms IS NULL""", (state.pending.client_id,)).fetchone())


def prices(lot, book, stop_loss):
    """Use the worker's fee-reserved loss threshold; round the trigger toward protection."""
    tick = book.price_tick
    if tick <= 0 or lot.quantity <= 0 or lot.cost <= 0 or not 0 < stop_loss <= Decimal(".03"):
        return None

    def align(raw, rule):
        return book.price_min + ((raw - book.price_min) / tick).to_integral_value(rounding=rule) * tick

    trigger = align(lot.cost * (1 - stop_loss) / (lot.quantity * (1 - FEE_RESERVE)), ROUND_CEILING)
    limit = align(trigger * (1 - OFFSET), ROUND_FLOOR)
    if not book.price_min <= limit < trigger < book.bid or book.price_max and trigger > book.price_max:
        return None
    quantity = _size(lot.quantity / (1 + FEE_RESERVE), limit, book)
    if not quantity or quantity > book.free_base or quantity * (1 + FEE_RESERVE) > lot.quantity:
        return None
    if _size((lot.quantity - quantity) / (1 + FEE_RESERVE), limit, book):
        return None
    return trigger, limit, quantity


class NativeStops:
    def __init__(self, worker):
        self.worker = worker
        self.ledger = worker.ledger
        self.store = worker.ledger.store
        self.retry = 0
        self.key = None

    def _data(self, order):
        with closing(self.store._connect(read_only=True)) as db:
            row = db.execute("SELECT * FROM multi_native_stops WHERE client_id=?", (order.client_id,)).fetchone()
        if not row or order.side != "SELL" or order.reason != REASON:
            raise ValueError("Invalid native stop reservation")
        return row

    def _note(self, order, mode, executed=None, *, cancel=False):
        now = now_ms()
        with self.store._write() as db:
            db.execute("""UPDATE multi_native_stops SET mode=?, updated_ms=?, executed=coalesce(?,executed),
                       cancel_ms=CASE WHEN ? THEN ? ELSE cancel_ms END
                       WHERE client_id=? AND EXISTS(SELECT 1 FROM multi_orders WHERE client_id=? AND status='pending')""",
                       (mode, now, None if executed is None else str(executed or 0), cancel, now,
                        order.client_id, order.client_id))

    async def arm(self, client, credentials):
        if not enabled():
            return
        state = self.ledger.snapshot()
        if not state.market or state.pending or state.exit_reason or state.halted:
            return
        if state.last_signal_ms != self.key:
            self.key, self.retry = state.last_signal_ms, 0
        if time.monotonic() < self.retry:
            return
        control = self.worker.store.snapshot(multi=True)
        if not control.enabled:
            return
        name, lot = state.market, state.holdings[state.market]
        self.retry = time.monotonic() + 30
        try:
            if not await api.supported(client, name, lot.kind):
                self.worker.activity("watching", f"{name} tanpa dukungan stop-limit terverifikasi. Proteksi VPS.")
                return
            book = await venue.read_market(client, credentials, pair=name, kind=lot.kind)
        except venue.VenueError as error:
            self.retry += error.retry_after or 0
            self.worker.activity("watching", f"{name} menunggu verifikasi stop-limit. Proteksi VPS.")
            return
        plan = prices(lot, book, self.worker.settings.stop_loss)
        if not plan or not book.account_can_trade or not _valid_quote(book):
            self.worker.activity("watching", f"{name} belum memenuhi aturan stop-limit. Proteksi VPS.")
            return
        trigger, limit, quantity = plan
        order = self.ledger.reserve(now_ms(), name, lot.kind, "SELL", quantity, limit, REASON,
                                    control.revision, stop_price=trigger)

        def authorize():
            if not _valid_quote(book):
                raise venue.OrderNotSent("Harga stop-limit kedaluwarsa.")
            result = self.ledger.authorize(order.client_id, now_ms())
            if result == "blocked":
                raise venue.OrderNotSent("Pengaturan stop-limit berubah.")
            if result != "allowed":
                raise SubmissionInFlight

        try:
            order_id = await api.submit_stop(client, credentials, pair=name, kind=lot.kind,
                                             client_id=order.client_id, quantity=quantity, price=limit,
                                             stop_price=trigger, authorize=authorize)
        except SubmissionInFlight:
            return
        except (venue.OrderNotSent, venue.OrderRejected) as error:
            self.ledger.rejected(order.client_id, str(error))
            self.retry = time.monotonic() + max(60, error.retry_after or 0)
            self.worker.activity("error", f"Stop-limit {name} tidak terpasang. Proteksi VPS tetap aktif.")
            return
        except venue.VenueError:
            self._note(order, "unknown")
            raise
        self.ledger.remember(order.client_id, order_id)
        self.worker.activity("watching", f"Stop-limit {name} dikirim. Menunggu verifikasi order Tokocrypto.")

    async def _inspect(self, client, credentials, order):
        data = self._data(order)
        try:
            lookup = api.find_stop(client, credentials, pair=order.market, kind=order.kind,
                                   client_id=order.client_id, order_id=order.order_id,
                                   quantity=order.quantity, price=order.price,
                                   stop_price=Decimal(data["stop_price"]), created_ms=order.created_ms,
                                   on_match=lambda: self.ledger.block_sell_recovery(order.client_id))
            if order.order_id is None:
                report = await self.worker._unconfirmed_sell(client, credentials, order, lookup)
                if report is None:
                    return None
            else:
                report = await lookup
            if report is None or not report.details_confirmed or report.executed_qty < Decimal(data["executed"]):
                raise venue.VenueError("Status atau volume stop-limit belum terverifikasi.")
        except venue.VenueError:
            if order.order_id is not None:
                self._note(order, "unknown")
            raise
        self.ledger.remember(order.client_id, report.order_id)
        if report.status in TERMINAL:
            if not report.fees_complete:
                self._note(order, "unknown", report.executed_qty)
            self.worker._receipt(order, report)
            if not report.executed_qty and report.status == "rejected":
                self.retry = time.monotonic() + 60
            elif not report.executed_qty and data["cancel_ms"]:
                self.retry = 0
            return report
        if report.status not in ("new", "partial"):
            self._note(order, "unknown", report.executed_qty)
            self.worker.activity("pending", f"Menunggu status stop-limit {order.market}.")
            return None
        mode = "canceling" if data["cancel_ms"] else "partial" if report.executed_qty else "open"
        self._note(order, mode, report.executed_qty)
        return report

    async def poll(self, client, credentials, state, control):
        """Return true only when the original unfilled position is still fully protected."""
        order = state.pending
        if order.submitted_ms is None and order.order_id is None:
            self.ledger.cancel_unsent(order.client_id, now_ms())
            return False
        report = await self._inspect(client, credentials, order)
        if report is None or report.status in TERMINAL:
            return False
        data = self._data(order)
        if report.executed_qty or report.status == "partial":
            self.ledger.latch_exit(order.market, "Selesaikan sisa stop-limit yang terisi sebagian.")
        if data["cancel_ms"] or report.executed_qty or report.status == "partial":
            self.worker.activity("pending", f"Menunggu konfirmasi sisa stop-limit {order.market}.")
            if control.enabled and now_ms() - (data["cancel_ms"] or 0) >= 10_000:
                await self.release(client, credentials, self.ledger.snapshot().pending)
            return False
        return True

    async def release(self, client, credentials, order):
        """Cancellation acknowledgement alone must never unlock a second SELL."""
        self._data(order)
        if not order.order_id or not self.worker.store.snapshot(multi=True).enabled:
            return False
        self._note(order, "canceling", cancel=True)
        try:
            await api.cancel_stop(client, credentials, order_id=order.order_id)
        except venue.VenueError as error:
            # A fill may have raced the cancellation. Inspect by exact ID again.
            if error.retry_after:
                raise
        result = await self._inspect(client, credentials, order)
        return bool(result and result.status in TERMINAL and not result.executed_qty
                    and result.fees_complete and not self.ledger.snapshot().pending)
