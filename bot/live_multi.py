"""One opt-in real portfolio. The paper service cannot submit or settle orders."""

import asyncio
import logging
import sqlite3
import time
from dataclasses import replace
from decimal import Decimal, ROUND_CEILING

import httpx

from . import live_exchange as venue
from . import buy_selection, home_live, home_model, turbo_exit, turbo_forecast, turbo_pair
from . import dahono, live_aggressive, live_turbo, multi_risk, native_stops, profit_live, settled_risk
from .combined_exit import MOMENTUM_EXIT, defer_momentum
from .config import Settings
from .full_feed import _LIST
from .full_scanner import read_full_report
from .full_stream import MarketStream
from .full_universe import Pair, parse_universe
from .live_store import SCALPING_DUST_MAX_USDT, LiveStore
from .live_worker import (
    FEE_RESERVE, TERMINAL, LiveWorker, SubmissionInFlight, _size, _valid_quote, now_ms,
)
from .multi_ledger import Ledger, Order
from .multi_hold import (
    FAST_EXIT, REVIEW_GRACE_MS, TARGET, adaptive_enabled, combined_enabled, current_history, estimated_exit,
    rising, supports_deferral,
)
from .multi_signals import SIGNAL_MAX_MS, candles, confirm, exit_reason, opportunity_report, pick
from .horizon_rules import enabled as horizon_entries
from .research import research_directory
from .scalping_paper import _expected_close


_RESIDUAL_RULES_MS = 300_000
_REFRESH_BEFORE_MS = 4_000
_RESIDUAL_TIMEOUT = 3.0
_ADAPTIVE_PROFIT = "Adaptive SELL kembali untung setelah biaya."


async def directory(client: httpx.AsyncClient) -> dict[str, Pair]:
    response = await client.get(_LIST, headers={"Cache-Control": "no-cache"})
    if not response.is_success:
        raise venue.VenueError("Daftar pasangan spot belum tersedia.", retry_after=venue._backoff(response))
    return parse_universe(response.json())


def limits(control, settings):
    return (
        min(control.order_limit, settings.max_position_quote, Decimal(8)),
        min(control.daily_loss_limit(settings.max_daily_loss_quote), Decimal(1)),
        control.max_daily_buy_orders,
    )


def _fast_target(lot, book, settings):
    # The bid must support the sellable quantity after fees and slippage.
    if not _valid_quote(book):
        return False
    net, _ = estimated_exit(lot, book, settings)
    if net is None or net < TARGET:
        return False
    qty = _size(lot.quantity / (1 + FEE_RESERVE), book.bid, book)
    return not _size((lot.quantity - qty) / (1 + FEE_RESERVE), book.bid, book)


def _sell_terms(book: venue.MarketSnapshot, quantity: Decimal, reason: str,
                slippage: Decimal, *, allow_partial: bool) -> tuple[Decimal, Decimal] | None:
    if not book.bid_quantity:
        return None
    if book.bid_quantity >= quantity:
        return book.bid, quantity
    if reason in (FAST_EXIT, turbo_exit.PROFIT, _ADAPTIVE_PROFIT):
        return None

    if allow_partial:
        minimum = max(book.min_notional, SCALPING_DUST_MAX_USDT) / book.bid
        steps = ((minimum - book.quantity_min) / book.quantity_step).to_integral_value(rounding=ROUND_CEILING)
        remainder = book.quantity_min + max(0, steps) * book.quantity_step
        partial = _size(min(book.bid_quantity, quantity - remainder), book.bid, book)
        if partial:
            return book.bid, partial

    volume = book.bid_quantity
    floor = book.bid * (1 - slippage)
    for price, size in book.deeper_bids:
        if price < floor or _size(quantity, price, book) != quantity:
            break
        volume += size
        if volume >= quantity:
            return price, quantity
    return None


class MultiWorker(LiveWorker):
    def __init__(self, store: LiveStore, settings: Settings):
        super().__init__(store, settings)
        self.adaptive = adaptive_enabled()
        self.ledger = Ledger(store.path)
        self.ledger.initialize()
        self.turbo_recovery = turbo_exit.Recovery(store)
        self.risk_tiers = settled_risk.mode() == "tiered"
        native_stops.enabled()  # Validate settings before accepting a live signal.
        self.stops = native_stops.NativeStops(self)
        self.directory = research_directory()
        self.start = now_ms()
        self.checked = None
        self.turbo_checked = None
        self.turbo_model = None
        self.advisory = None
        self.stream = MarketStream()
        self.stream_task = None
        self.rules = {}
        self.fallback = {}
        self.residuals = {}
        self.residual_backoff = {}
        self.history = []
        self.history_key = None
        self.confirming_signal = None
        self.last_read = {}
        self.wait_until = 0
        self.fee_check = 0
        self.exit_due = None
        self.busy = False

    def poll_delay(self):
        seconds = 4 if self.busy else 6
        if self.exit_due and self.exit_due > now_ms():
            seconds = min(seconds, max(1, (self.exit_due - now_ms()) / 1000))
        return max(seconds, self.wait_until - time.monotonic())

    async def close(self):
        if self.advisory:
            self.advisory.cancel()
            await asyncio.gather(self.advisory, return_exceptions=True)
        if self.stream_task:
            self.stream_task.cancel()
            await asyncio.gather(self.stream_task, return_exceptions=True)

    def _receipt(self, order: Order, report: venue.OrderReport) -> None:
        self.ledger.remember(order.client_id, report.order_id)
        if (order.side == "BUY" and report.status in TERMINAL and report.details_confirmed
                and report.executed_qty > 0 and not report.fees_complete):
            self.ledger.defer_buy(order.client_id, report, now_ms())
            self.fee_check = time.monotonic() + max(15, report.fees_retry_after or 0)
            self.activity("watching", f"BUY {order.market} terisi. Proteksi SELL aktif sambil menunggu biaya.")
            return
        if report.status not in TERMINAL or not report.fees_complete or (
            report.executed_qty and not report.details_confirmed
        ):
            self.activity("pending", f"{order.market} menunggu konfirmasi eksekusi dan biaya.")
            if report.fees_retry_after:
                self.wait_until = time.monotonic() + report.fees_retry_after
            return
        self.ledger.settle(order.client_id, report, now_ms())
        self.activity("watching", f"{order.side} {order.market} terkonfirmasi ({report.status}).")

    async def _lookup(self, client, credentials, order: Order):
        block = self.ledger.block_sell_recovery if order.side == "SELL" else self.ledger.block_buy_recovery
        return await venue.find_order(
            client, credentials, client_id=order.client_id, created_ms=order.created_ms,
            order_id=order.order_id, expected_side=order.side, expected_quantity=order.quantity,
            expected_limit=order.price, pair=order.market, kind=order.kind, fill_or_kill=order.side == "BUY",
            on_match=lambda: block(order.client_id),
        )

    async def _unconfirmed_sell(self, client, credentials, order, lookup):
        from .live_worker import MISSING_ORDER_GRACE_MS

        started = now_ms()
        grace = order.submitted_ms is None or started - order.submitted_ms < MISSING_ORDER_GRACE_MS
        try:
            report = await lookup
            if report is not None:
                return report
            if grace:
                if order.reason == native_stops.REASON:
                    raise venue.VenueError("Status stop-limit belum terverifikasi.")
                self.wait_until = time.monotonic() + 15
                self.activity("pending", f"Status SELL {order.market} belum pasti. Pengiriman ulang diblokir.")
                return None
            check = self.ledger.sell_check(order)
            if check and await venue.probe_unknown_submission(
                    client, credentials, client_id=order.client_id, created_ms=order.created_ms,
                    pair=order.market, kind=order.kind, sell=check):
                if self.ledger.confirm_missing_sell(order, check, started, now_ms()):
                    self.activity("watching", f"Reservasi SELL {order.market} ditutup setelah dua pemeriksaan bursa.")
                else:
                    self.activity("pending", f"SELL {order.market} belum ditemukan. Menunggu pemeriksaan kedua.")
                return None
        except venue.UnexplainedActivity:
            self.ledger.block_sell_recovery(order.client_id)
        except venue.VenueError as error:
            if grace:
                raise
            self.wait_until = max(self.wait_until, time.monotonic() + (error.retry_after or 0))
        self.ledger.clear_sell_check(order.client_id)
        self.wait_until = max(self.wait_until, time.monotonic() + 15)
        self.activity("pending", f"SELL {order.market} diblokir karena bukti belum lengkap. "
                      "Periksa order, transaksi dan saldo Tokocrypto secara manual.")
        return None

    async def _unconfirmed_buy(self, client, credentials, order, lookup):
        from .live_worker import MISSING_ORDER_GRACE_MS

        started = now_ms()
        try:
            report = await lookup
            if report is not None:
                return report
            if started - order.submitted_ms < MISSING_ORDER_GRACE_MS:
                self.wait_until = time.monotonic() + 15
                self.activity("pending", f"Status BUY {order.market} belum pasti. Pengiriman ulang diblokir.")
                return None
            if self.ledger.can_recover_buy(order) and await venue.probe_unknown_submission(
                    client, credentials, client_id=order.client_id, created_ms=order.created_ms,
                    pair=order.market, kind=order.kind, strict_buy=True):
                if self.ledger.confirm_missing_buy(order, started, now_ms()):
                    self.activity("watching", f"Reservasi BUY {order.market} ditutup setelah dua pemeriksaan bursa.")
                else:
                    self.wait_until = time.monotonic() + 15
                    self.activity("pending", f"BUY {order.market} belum ditemukan. Menunggu pemeriksaan kedua.")
                return None
        except venue.UnexplainedActivity:
            self.ledger.block_buy_recovery(order.client_id)
        except (venue.VenueError, httpx.HTTPError, OSError):
            self.ledger.clear_buy_check(order.client_id)
            raise
        self.ledger.clear_buy_check(order.client_id)
        self.wait_until = time.monotonic() + 15
        self.activity("pending", f"BUY {order.market} diblokir. Periksa order, transaksi dan saldo Tokocrypto.")
        return None

    async def _reconcile(self, client, credentials, order: Order):
        if order.submitted_ms is None and order.order_id is None:
            if self.ledger.cancel_unsent(order.client_id, now_ms()):
                self.activity("waiting", "Reservasi kedaluwarsa sebelum dikirim. Menunggu pemeriksaan baru.")
            return
        lookup = self._lookup(client, credentials, order)
        if order.side == "SELL" and order.order_id is None:
            report = await self._unconfirmed_sell(client, credentials, order, lookup)
            if report is None:
                return
        elif order.side == "BUY" and order.order_id is None:
            report = await self._unconfirmed_buy(client, credentials, order, lookup)
            if report is None:
                return
        else:
            report = await lookup
        if report is None:
            self.wait_until = time.monotonic() + 15
            self.activity("pending", f"Status {order.market} belum pasti. Pengiriman ulang diblokir.")
            return
        self._receipt(order, report)

    async def _refresh_fees(self, client, credentials, order):
        if time.monotonic() < self.fee_check:
            return
        self.fee_check = time.monotonic() + 45
        try:
            report = await self._lookup(client, credentials, order)
        except venue.VenueError as error:
            self.fee_check = time.monotonic() + max(45, error.retry_after or 0)
            return
        if report and report.details_confirmed and report.fees_complete:
            self.ledger.finalize_buy(order.client_id, report)
        elif report and report.fees_retry_after:
            self.fee_check = time.monotonic() + max(45, report.fees_retry_after)

    async def _send(self, client, credentials, order: Order, until: int, *, recheck=None, check=None):
        authorized_ms = None

        def authorize():
            nonlocal authorized_ms
            now = now_ms()
            if now >= until:
                raise venue.OrderNotSent("Kutipan sudah kedaluwarsa.")
            outcome = self.ledger.authorize(order.client_id, now)
            if outcome == "blocked":
                raise venue.OrderNotSent("Izin transaksi atau batas risiko berubah.")
            if outcome != "allowed":
                raise SubmissionInFlight
            authorized_ms = now
            if recheck is not None:
                try:
                    current = recheck()
                except (sqlite3.Error, OSError, ArithmeticError, ValueError, TypeError, KeyError, IndexError) as exc:
                    raise venue.OrderNotSent("Scanner tidak dapat diverifikasi sebelum BUY.") from exc
                if not current:
                    raise venue.OrderNotSent("Pilihan scanner berubah sebelum pengiriman BUY.")
            if order.side == "BUY" and now_ms() >= until:
                raise venue.OrderNotSent("Harga atau prediksi kedaluwarsa saat reservasi BUY.")

        self.busy = True
        try:
            report = await venue.submit_order(
                client, credentials, side=order.side, price=order.price, quantity=order.quantity,
                client_id=order.client_id, latest_submission_ms=until, before_post=authorize,
                pair=order.market, kind=order.kind, fill_or_kill=order.side == "BUY",
            )
        except SubmissionInFlight:
            return
        except (venue.OrderRejected, venue.OrderNotSent) as error:
            if order.side == "BUY" and isinstance(error, venue.OrderNotSent):
                if not self.ledger.reject_unsent_buy(order.client_id, str(error), authorized_ms):
                    return
                if check:
                    check.reject("Verifikasi ulang", str(error), stop=True)
            else:
                self.ledger.rejected(order.client_id, str(error))
            self.wait_until = time.monotonic() + max(10, error.retry_after or 0)
            self.activity("error", f"{order.side} {order.market}. {error}")
            return
        except venue.VenueError:
            if order.side == "SELL":
                self.ledger.block_sell_recovery(order.client_id)
            elif authorized_ms is not None:
                self.ledger.block_buy_recovery(order.client_id)
            self.activity("pending", f"{order.market} menunggu verifikasi. Order tidak dikirim ulang.")
            raise
        self._receipt(order, report)

    async def _refresh_residual(self, client, name, kind, slots):
        async with slots:
            if time.monotonic() < self.residual_backoff.get(kind, 0):
                return
            key = (name, kind)
            now = now_ms()
            rules_until, cached = self.residuals.get(key, (0, None))
            try:
                if cached is None or now >= rules_until:
                    book = await venue.read_public_market(client, pair=name, kind=kind)
                    rules_until = now + _RESIDUAL_RULES_MS
                else:
                    book = await venue.read_residual_depth(client, Pair(name, kind, cached))
            except venue.VenueError as error:
                if error.retry_after:
                    self.residual_backoff[kind] = max(self.residual_backoff.get(kind, 0),
                                                      time.monotonic() + error.retry_after)
                return
            except (httpx.HTTPError, OSError, ValueError, ArithmeticError):
                return
            if _valid_quote(book):
                self.residuals[key] = rules_until, book
                self.rules[name] = Pair(name, kind, book)

    def _residual_books(self, holdings):
        books = self.stream.books(set(holdings), now_ms())
        for name, lot in holdings.items():
            cached = self.residuals.get((name, lot.kind))
            if cached and _valid_quote(cached[1]) and (
                    name not in books or cached[1].quote_expires_ms > books[name].quote_expires_ms):
                books[name] = cached[1]
        return {n: b for n, b in books.items() if _valid_quote(b)}

    async def _prices(self, client, state):
        """Keep residuals separate, even for the same market as the previous pilot."""
        if not state.holdings:
            self.stream.configure({})
            return {}
        # No requests for dust can delay the active position, including on restart.
        self.stream.configure({n: self.rules[n] for n, lot in state.holdings.items()
                               if n in self.rules and self.rules[n].kind == lot.kind})
        if self.stream_task is None or self.stream_task.done():
            self.stream_task = asyncio.create_task(self.stream.run())
        if not state.market:
            # Refresh in parallel before the quote expires during candidate checks.
            # The rules cache never extends a quote or supplies an execution price.
            books = self._residual_books(state.holdings)
            before = now_ms() + _REFRESH_BEFORE_MS
            needed = [(n, lot.kind) for n, lot in state.holdings.items()
                      if n not in books or books[n].quote_expires_ms <= before]
            if needed:
                slots = asyncio.Semaphore(3)
                try:
                    async with asyncio.timeout(_RESIDUAL_TIMEOUT):
                        await asyncio.gather(*(self._refresh_residual(client, n, k, slots) for n, k in needed))
                except TimeoutError:
                    pass
                books = self._residual_books(state.holdings)
            return books

        now = now_ms()
        books = self.stream.books(set(state.holdings), now)
        name = state.market
        if name not in books:
            lot = state.holdings[name]
            key = (name, lot.kind)
            last = self.fallback.get(key)
            if last is not None and _valid_quote(last):
                books[name] = last
            elif now >= self.last_read.get(key, 0):
                self.last_read[key] = now + 12_000
                books[name] = self.fallback[key] = await venue.read_public_market(client, pair=name, kind=lot.kind)
                self.rules[name] = Pair(name, lot.kind, books[name])
        return {n: b for n, b in books.items() if _valid_quote(b)}

    async def _exit(self, client, credentials, state, control, books):
        name = state.market
        lot = state.holdings[name]
        plan = self.ledger.hold(state)
        confirming = self.confirming_signal is not None and self.confirming_signal == state.last_signal_ms
        self.exit_due = plan.deadline(state.opened_ms)
        deadline_reason = f"Batas pegang {plan.minutes} menit."
        if name not in books:
            self.turbo_recovery.previous = None
            if not state.exit_reason:
                if now_ms() >= self.exit_due:
                    self.ledger.latch_exit(name, deadline_reason)
                elif self.turbo_recovery.active(state):
                    self.ledger.latch_exit(name, turbo_exit.FAILED)
                elif plan.recovery_active:
                    self.ledger.latch_exit(name, "Adaptive Recovery berakhir. Bid belum tersedia.")
                elif plan.defer_until_ms is not None or confirming:
                    self.ledger.latch_exit(name, "Adaptive SELL berakhir. Bid belum tersedia.")
            self.activity("watching", f"{name} menunggu bid baru untuk pemeriksaan SELL.")
            return
        book = books[name]
        now = now_ms()
        close = _expected_close(now, "5m")
        reason = exit_reason(state, book, self.settings, now, [], check_time=False)
        net, basis = estimated_exit(lot, book, self.settings) if plan.pilot_end_ms else (None, Decimal(0))
        review_turbo = False
        if not reason and plan.trigger in live_turbo.TRIGGERS:
            reason = live_turbo.protective_exit(state, book.bid, now, net)
            review_turbo = (turbo_exit.enabled() and plan.horizon_minutes == 5
                            and reason in (None, live_turbo.REVIEW_EXIT))
            if review_turbo:
                if self.turbo_recovery.active(state) and net is not None and net > 0:
                    reason = turbo_exit.PROFIT
                elif reason == live_turbo.REVIEW_EXIT:
                    # A deferral is possible only after checking the regular SMA and momentum exits.
                    if self.turbo_recovery.can_wait(state, control.revision, now, book, net, basis):
                        reason = None
                    elif self.turbo_recovery.active(state):
                        reason = turbo_exit.FAILED
        if not reason and plan.defer_until_ms is not None:
            if now >= plan.defer_until_ms:
                reason = "Batas tunda Adaptive SELL tercapai."
            elif (not _valid_quote(book) or state.equity is None or self.ledger.deferred()
                  or net is None or net <= 0 and not plan.can_recover(net, basis)):
                reason = "Adaptive SELL berakhir. Batas rugi atau data jual tidak memadai."
            elif net > 0:
                reason = _ADAPTIVE_PROFIT
        if not reason and plan.recovery_active:
            from .horizon_rules import recovery_ok

            if (net is None or (net <= 0 and not recovery_ok(net, basis))
                    or not _valid_quote(book) or state.equity is None or self.ledger.deferred()):
                reason = "Adaptive Recovery berakhir. Rugi melebihi 0,5% atau data jual tidak memadai."
        elif not reason and plan.minutes > 15 and (net is None or net <= 0):
            reason = "Perpanjangan berakhir. Laba bersih atau volume jual tidak lagi memadai."
        can_review = (plan.next_minutes(state.opened_ms) is not None and net is not None
                      and (net > 0 or plan.can_recover(net, basis))
                      and not self.ledger.deferred() and state.equity is not None)
        if not reason and now >= self.exit_due and (not can_review or now > self.exit_due + REVIEW_GRACE_MS):
            reason = deadline_reason
        if not reason and close > state.opened_ms:
            if self.history_key != (name, close):
                self.history_key, self.history = (name, close), []
                try:
                    self.history = await candles(client, self.rules[name], close)
                except (httpx.HTTPError, venue.VenueError, ValueError, ArithmeticError):
                    if (review_turbo and now_ms() >= state.opened_ms + 3 * live_turbo.MINUTE):
                        reason = turbo_exit.FAILED
                    elif (now_ms() < self.exit_due and not plan.recovery_active
                            and plan.defer_until_ms is None and not confirming):
                        self.activity("watching", f"{name} menunggu data tren. Stop-loss tetap dipantau.")
                        return
            now = now_ms()
            reason = reason or exit_reason(state, book, self.settings, now, self.history, check_time=False)
            # Re-evaluate the actual sellable loss on every quote, including
            # polls inside the same candle. No sticky delay or deadline change.
            if (reason == MOMENTUM_EXIT and not state.exit_reason and plan.horizon_minutes
                    and plan.minutes == 15 and plan.defer_until_ms is None and now < self.exit_due
                    and state.equity is not None and not self.ledger.deferred()
                    and _valid_quote(book) and current_history(self.history, now)
                    and defer_momentum([bar.close for bar in self.history], plan.horizon_minutes, net, basis)):
                self.confirming_signal = state.last_signal_ms
                self.activity("watching", f"{name} · Adaptive SELL {plan.horizon_minutes} menit. "
                              "Menunggu konfirmasi candle 5 menit sambil memantau batas rugi.")
                return
            self.confirming_signal = None
            if not reason and confirming and (not _valid_quote(book) or not current_history(self.history, now)):
                reason = "Adaptive SELL berakhir. Konfirmasi momentum tidak tersedia."
            if not reason and plan.recovery_active and (
                    not _valid_quote(book) or not current_history(self.history, now)):
                reason = "Adaptive Recovery berakhir. Riwayat tren atau harga tidak mutakhir."
            if (plan.exit_policy == "adaptive" and not state.exit_reason
                    and reason in (None, "Sinyal SELL SMA 9/21.")):
                if plan.defer_until_ms is not None:
                    if now >= plan.defer_until_ms or not _valid_quote(book) or not supports_deferral(self.history, now):
                        reason = "Adaptive SELL berakhir. Tenggat, tren atau harga tidak mendukung."
                    else:
                        reason = None
                elif (reason and net is not None and net < 0 and plan.can_recover(net, basis)
                      and _valid_quote(book) and supports_deferral(self.history, now)
                      and self.ledger.adaptive_review(state, plan, now, control.revision, book.bid,
                                                      net, basis, book.quote_expires_ms)):
                    self.activity("watching", f"{name} · Adaptive SELL menunggu pemulihan dalam batas hold.")
                    return
        if review_turbo and not reason:
            now = now_ms()
            reason = live_turbo.protective_exit(state, book.bid, now, net)
            if (reason == live_turbo.REVIEW_EXIT and _expected_close(now, "5m") > state.opened_ms
                    and not current_history(self.history, now)):
                reason = turbo_exit.FAILED
            reason = self.turbo_recovery.review(self.ledger, state, plan, control.revision, now, book,
                                                net, basis, reason)
            if not reason and self.turbo_recovery.active(state):
                if not _valid_quote(book) or now_ms() >= self.exit_due:
                    reason = turbo_exit.FAILED
                else:
                    self.activity("watching", f"{name} · Adaptive Exit Turbo, bid pulih. "
                                  "Jual saat laba bersih positif atau paling lambat menit ke-5.")
                    return
        # Keep every existing protective signal above the optional profit rules.
        if (not reason and plan.exit_policy == "adaptive" and net is not None and net >= TARGET
                and book.bid > (state.peak_bid or 0) and _valid_quote(book)
                and self.ledger.adaptive_review(state, plan, now_ms(), control.revision, book.bid,
                                               net, basis, book.quote_expires_ms)):
            state = replace(state, peak_bid=book.bid)
        fast = (not reason and plan.profit_lock and not self.ledger.deferred()
                and _fast_target(lot, book, self.settings))
        if not reason and now >= self.exit_due:
            # No extension on stale quotes, unverified costs, failed trend data or a missed review.
            extended = None
            if not fast and can_review and _valid_quote(book) and rising(self.history, now):
                extended = self.ledger.extend_hold(state, plan, now_ms(), control.revision,
                                                   book.bid, net, book.quote_expires_ms, basis=basis)
            if extended:
                self.exit_due = extended.deadline(state.opened_ms)
                self.activity("watching", f"{name} · {extended.note}")
                return
            reason = deadline_reason
        if not reason and not fast:
            self.activity("watching", f"Memantau {name} untuk SELL, stop-loss, dan batas {plan.minutes} menit.")
            return
        if reason:
            self.ledger.latch_exit(name, reason)
        trade = await venue.read_market(client, credentials, pair=name, kind=lot.kind)
        if not trade.account_can_trade or not _valid_quote(trade):
            raise venue.VenueError(f"{name} belum bisa dijual pada harga terverifikasi.")

        def verified_exit(quote):
            stamp = now_ms()
            bids = {n: b.bid for n, b in books.items() if _valid_quote(b)}
            bids[name] = quote.bid
            mark = self.ledger.mark_partial if state.holdings.keys() - bids.keys() else self.ledger.mark
            latest = mark(stamp, bids, limits(control, self.settings)[1])
            protective = exit_reason(latest, quote, self.settings, stamp, [], check_time=False)
            if not protective and plan.trigger in live_turbo.TRIGGERS:
                value, _ = estimated_exit(lot, quote, self.settings)
                protective = live_turbo.protective_exit(latest, quote.bid, stamp, value)
            if not protective and stamp >= self.exit_due:
                protective = deadline_reason
            if protective:
                self.ledger.latch_exit(name, protective)
                return protective
            return FAST_EXIT if _fast_target(lot, quote, self.settings) else None

        if not reason:
            reason = verified_exit(trade)
            if not reason:
                self.activity("watching", f"{name} belum mencapai target bersih pada bid terverifikasi.")
                return
        if state.pending:
            size = _size(lot.quantity / (1 + FEE_RESERVE), trade.bid, trade)
            if size < state.pending.quantity or not _sell_terms(
                    trade, size, reason, self.settings.slippage, allow_partial=False):
                self.activity("watching", f"{name} tetap dilindungi stop-limit sambil menunggu volume jual.")
                return
            if state.pending.reason != native_stops.REASON or not await self.stops.release(
                    client, credentials, state.pending):
                return
            # Funds may have been locked, released or filled while cancelling.
            # Only a verified zero-fill terminal order gets here.
            trade = await venue.read_market(client, credentials, pair=name, kind=lot.kind)
            if not trade.account_can_trade or not _valid_quote(trade):
                raise venue.VenueError(f"{name} menunggu harga baru setelah pembatalan stop-limit.")
            if reason == FAST_EXIT:
                reason = verified_exit(trade)
                if not reason:
                    self.activity("watching", f"{name} target laba berubah setelah pembatalan stop-limit.")
                    return
        quantity = _size(lot.quantity / (1 + FEE_RESERVE), trade.bid, trade)
        if not quantity:
            self.ledger.close_dust(name, trade)
            self.activity("watching", f"{name} sisa volume di bawah minimum pasar.")
            return
        terms = _sell_terms(trade, quantity, reason, self.settings.slippage, allow_partial=state.pending is None)
        if trade.free_base < lot.quantity or not terms:
            self.activity("watching", f"SELL {name} menunggu saldo dan volume bid yang cukup.")
            if not state.pending:
                self.wait_until = time.monotonic() + 10
            return
        price, quantity = terms
        order = self.ledger.reserve(now_ms(), name, lot.kind, "SELL", quantity, price, reason, control.revision)
        await self._send(client, credentials, order, trade.quote_expires_ms)

    async def _opinion(self, row, trigger, history, book, features, cost):
        try:
            result = await dahono.second_opinion(self.store, row, trigger, history, book, features, cost, now_ms())
            logging.getLogger(__name__).info("Second Opinion %s %s %s", row["market"], row["signal_ms"], result)
        except (ValueError, TypeError, ArithmeticError, sqlite3.Error, OSError, httpx.HTTPError):
            logging.getLogger(__name__).warning("Pendapat kedua tidak tersedia.")

    async def _entry(self, client, credentials, state, control, books, *, reviewed=None, check=None):
        now = now_ms()
        cap, loss, daily = limits(control, self.settings)
        if control.buy_paused or state.halted or (daily is not None and state.daily_buys >= daily):
            self.activity("waiting", "BUY dijeda atau batas harian pilot multi-koin tercapai.")
            return
        missing = sorted(n for n in state.holdings if n not in books or not _valid_quote(books[n]))
        if missing:
            self.activity("waiting", f"Menunggu harga terbaru {', '.join(missing[:3])} sebelum BUY.")
            return
        if horizon_entries() and not self.adaptive:
            self.activity("waiting", "Strategi multi-horizon memerlukan Adaptive Hold.")
            return
        report = opportunity_report(self.directory, now) if horizon_entries() else read_full_report(self.directory, now_ms=now)
        cooldowns = self.ledger.cooldowns(now) if combined_enabled() else {}
        multiple = buy_selection.enabled() and combined_enabled()
        signal = now // 60_000 * 60_000 - 1
        if multiple:
            skipped = buy_selection.exclusions(self.store, signal, check.market if check else None)
            if skipped is None:
                self.activity("waiting", "Pemeriksaan menit ini selesai. Menunggu candle berikutnya.")
                return
            # The same exclusions apply to the initial pick and every later recheck.
            cooldowns.update({name: signal + 60_001 for name in skipped})
        frame = profit_live.load(now) if combined_enabled() else None
        report = profit_live.ranked(report, frame, now)

        def select(snapshot, stamp):
            primary = pick(snapshot, stamp, cooldowns=cooldowns)
            if primary or not (self.risk_tiers and self.adaptive and horizon_entries() and native_stops.enabled()):
                return primary
            return (live_aggressive.candidate(snapshot, stamp, cooldowns)
                    or live_turbo.candidate(self.directory, snapshot, stamp, cooldowns, self.ledger, frame=frame))

        row = select(report, now)
        if (row and row.get("trigger") in live_turbo.TRIGGERS and frame and multiple
                and turbo_pair.enabled() and home_live.enabled()):
            if self.turbo_model is None or self.turbo_model.cutoff != signal:
                self.turbo_model = await asyncio.to_thread(turbo_pair.fit, self.store, self.settings, signal)
            model = getattr(self.turbo_model, "home", None)
            if model and model.cutoff == signal:
                # Same frozen ranker for initial selection, final review and all rechecks.
                frame = dict(frame, home_ranker=model)
                row = select(report, now)
        if reviewed and row != reviewed[0]:
            if check:
                check.reject("Verifikasi ulang", "Kandidat berubah setelah penilaian DeepSeek.")
            self.activity("waiting", "Kandidat berubah sesudah penilaian Dahono.")
            return
        if not row:
            if not report or report["status"] not in {"running", "partial"}:
                self.activity("waiting", "Menunggu Full Market Scanner aktif dan mutakhir.")
            else:
                self.activity("waiting", "Menunggu BUY baru yang lolos Full Market Scanner.")
            return
        name, stamp = row["market"], row["signal_ms"]
        turbo = row.get("trigger") in live_turbo.TRIGGERS
        checked = None if multiple else (self.turbo_checked if turbo else self.checked)
        if stamp <= max(self.start, control.enabled_since_ms, control.buy_resumed_since_ms,
                        state.last_signal_ms or 0, 0 if reviewed else (checked or 0)):
            self.activity("waiting", "Menunggu sinyal baru setelah pemeriksaan terakhir.")
            return
        if turbo:
            self.turbo_checked = stamp
        else:
            self.checked = stamp
        first = multiple and reviewed is None
        if first:
            check = buy_selection.Check(stamp, name, row.get("trigger") or "Utama")
            if stamp != signal or not check.begin(self.store, now, skipped):
                return
        try:
            await self._verify_entry(client, credentials, state, control, books, reviewed, check,
                                     now, cap, loss, report, cooldowns, frame, select, row)
        finally:
            if first:
                check.finish(self.store)

    async def _verify_entry(self, client, credentials, state, control, books, reviewed, check,
                            now, cap, loss, report, cooldowns, frame, select, row):
        name, stamp = row["market"], row["signal_ms"]
        turbo = row.get("trigger") in live_turbo.TRIGGERS

        def skip(stage, reason, *, stop=False):
            if check:
                check.reject(stage, reason, stop=stop)
            self.activity("waiting", f"BUY {name} dilewati. {reason}")

        burst = row.get("trigger") == live_aggressive.TRIGGER or turbo
        context = row["context_ms"] if turbo else stamp
        paired = turbo and turbo_pair.enabled()
        if paired:
            if not check or not profit_live.enabled():
                return skip("Turbo", "Pencatatan sinyal dan pembelajaran Turbo belum aktif.")
            if self.turbo_model is None or self.turbo_model.cutoff != stamp:
                self.turbo_model = await asyncio.to_thread(turbo_pair.fit, self.store, self.settings, stamp)
            fitted = self.turbo_model
            if fitted is None:
                return skip("Turbo", "Bukti 3 dan 5 menit belum tersedia atau tidak mutakhir.")
            check.training = fitted.summary
        elif burst:
            fitted = await asyncio.to_thread(live_aggressive.fit, self.settings, context, now)
            if not fitted:
                return skip("Model", "Model AI lokal belum siap atau data latih terlambat.")
        elif self.risk_tiers:
            rating = multi_risk.score(self.store, row, cap, now, control.revision)
            cap = Decimal(rating["cap_usdt"])
            if cap <= 0:
                return skip("Risiko", rating["reason"])
        if check:
            check.stage = "Daftar pasar"
        listing = await directory(client)
        pair = listing.get(name)
        if not pair or not pair.rules:
            return skip("Pasar", "Pair tidak tersedia untuk spot di Tokocrypto.")
        # The paper process cannot dictate the order size, price or even the final BUY signal.
        minute_trigger = None
        minute_features = [] if turbo else None
        if turbo:
            if check:
                check.stage = "Candle 1 menit"
            minute_trigger = await live_turbo.verify_minutes(client, pair, row, features=minute_features, check=check)
            if not minute_trigger:
                return skip("Candle 1 menit", check.reason if check else "Konfirmasi 1 menit gagal.")
            if check:
                check.trigger = minute_trigger
        if check:
            check.stage = "Candle 5 menit"
        history = await candles(client, pair, context)
        if check:
            check.stage = "Harga dan saldo"
        book = await venue.read_market(client, credentials, pair=name, kind=pair.kind)
        now = now_ms()
        prediction = {} if combined_enabled() else None
        if check and turbo and len(minute_features) == 2 and book.bid > 0:
            spread = float(10000 * (book.ask / book.bid - 1))
            check.forecasts = turbo_forecast.score(frame, stamp, now, *minute_features, spread)

        def verify_burst(limit):
            args = (fitted, row, pair, book, history, limit, now, prediction)
            if paired:
                return turbo_pair.confirm(*args, minute_trigger=minute_trigger, minute_features=minute_features,
                                          check=check, settings=self.settings)
            return live_aggressive.confirm(*args, minute_trigger=minute_trigger, check=check)

        if burst:
            qty = verify_burst(cap)
        else:
            qty = confirm(self.directory, self.settings, report, row, pair, book, history, cap, now,
                          cooldowns=cooldowns, prediction=prediction, check=check)
        if not qty or prediction == {}:
            if check and check.near:
                if reviewed is not None:
                    check.near["skip"] = "final_review"
                elif not dahono.enabled() or not dahono.near_limit():
                    check.near["skip"] = "disabled"
                elif self.advisory and not self.advisory.done():
                    check.near["skip"] = "busy"
                elif not _valid_quote(book) or not 0 < now_ms() - stamp <= SIGNAL_MAX_MS:
                    check.near["skip"] = "stale"
                else:
                    cost = profit_live.entry_cost(book, self.settings.live_fee_rate, self.settings.slippage)
                    if cost["feasible"] and cost["cost"] <= min(120., float(self.settings.live_max_entry_rise_bps)):
                        check.near["offered"] = True
                        self.advisory = asyncio.create_task(self._opinion(
                            row, check.trigger, history, book, minute_features, cost["cost"]))
                    else:
                        check.near["skip"] = "cost"
            if check and check.status == "rejected":
                self.activity("waiting", f"{check.trigger} · BUY {name} dilewati. {check.reason}")
                return
            return skip("AI lokal", "Verifikasi BUY lokal gagal.")
        if self.risk_tiers:
            verified = dict(row, spread_bps=float((book.ask / book.bid - 1) * 10_000),
                            wins=(prediction or {}).get("wins"))
            if burst:
                verified.update(volatility_bps=prediction["volatility_bps"],
                                wins=prediction["wins"] * 25 // 15)
            if turbo:
                verified.update(trigger=minute_trigger, horizon_minutes=prediction["horizon_minutes"])
            rating = multi_risk.score(self.store, verified, cap, now, control.revision)
            if burst and rating["level"] == "medium" and cap > 6:
                qty = verify_burst(Decimal(6))
            if not qty:
                return skip("Risiko", check.reason if check else "Verifikasi ulang 6 USDT gagal.")
            if qty * book.ask * (1 + FEE_RESERVE) > Decimal(rating["cap_usdt"]):
                return skip("Risiko", rating["reason"])
        if name in state.holdings and book.free_base < state.holdings[name].quantity:
            raise venue.VenueError("Saldo aset lebih kecil dari sisa posisi pilot.")
        if (not all(_valid_quote(b) for b in books.values()) or not _valid_quote(book)
                or horizon_entries() and select(report, now_ms()) != row):
            return skip("Verifikasi ulang", "Harga kedaluwarsa atau kandidat berubah.")
        until = min(book.quote_expires_ms, stamp + SIGNAL_MAX_MS, *(b.quote_expires_ms for b in books.values()))

        def scanner_current():
            at = now_ms()
            latest = opportunity_report(self.directory, at)
            latest = profit_live.ranked(latest, frame, at)
            if select(latest, now_ms()) != row:
                return False
            settings = self.store.snapshot(multi=True)
            return settings.enabled and not settings.buy_paused and settings.revision == control.revision

        recheck = scanner_current if combined_enabled() else None
        if recheck:
            if not recheck():
                return skip("Verifikasi ulang", "Pilihan scanner berubah saat verifikasi.")
            until = min(until, report["last_observed_ms"] + 25_000,
                        report["ends_ms"] - row["horizon_minutes"] * 60_000)
            if now_ms() >= until:
                return skip("Waktu", "Masa berlaku sinyal, harga atau scanner habis.")
        self.ledger.mark(now, {n: b.bid for n, b in books.items()}, loss)
        self.rules[name] = pair
        reason = (f"BUY Multi-Horizon {row['horizon_minutes']} menit terverifikasi." if horizon_entries()
                  else "BUY Full Market Scanner terverifikasi.")
        trigger = row.get("trigger") if combined_enabled() else None
        if trigger:
            source = "AI Momentum Lanjutan" if row.get("continuation") else "Multi-Horizon"
            if row.get("adaptive_cost") is True:
                source = "AI Lonjakan · biaya adaptif"
            reason = f"BUY Gabungan · {trigger} · {source} {row['horizon_minutes']} menit terverifikasi."
        if burst:
            now = now_ms()
            if turbo:
                trigger = minute_trigger
                reason = f"BUY {trigger} · 1m terverifikasi, konfirmasi AI 5m, keluar maksimal 5 menit."
                if paired:
                    reason = f"BUY {trigger} · prediksi 3 dan 5 menit lolos, keluar maksimal 5 menit."
                    if prediction["paired"].get("route") == "home":
                        reason = f"BUY {trigger} · AI Momentum Lanjutan 3/5 menit, keluar maksimal 5 menit."
                    latest = prediction["paired"].get("latest")
                    if type(latest) is not int or not 0 < latest < stamp:
                        return skip("Turbo", "Waktu hasil pembanding tidak terverifikasi.")
                    until = min(until, latest + home_model.EVIDENCE_MAX_AGE_MS + 1)
                until = min(until, report["ends_ms"] - prediction["horizon_minutes"] * 60_000)
            if now >= until or now - prediction["observed_ms"] > 25_000:
                return skip("Waktu", "Sinyal atau prediksi kedaluwarsa.")
        if profit_live.enabled() and combined_enabled():
            now = now_ms()
            if paired and (not frame or not 0 <= now - frame["observed"] <= 15_000
                           or not all(now - 720_000 < (frame["models"].get(key) or {}).get("cutoff", 0) <= stamp
                                      for key in ("3m", "1m"))):
                return skip("Turbo", "Menunggu konfirmasi model biaya terbaru.")
            if paired:
                until = min(until, frame["observed"] + 15_001,
                            *(frame["models"][k]["cutoff"] + 720_000 for k in ("3m", "1m")))
            if now >= until:
                return skip("Waktu", "Harga atau sinyal kedaluwarsa sebelum penilaian biaya.")
            gate = profit_live.inspect(self.store, frame, row, pair, book, history, minute_features,
                                       self.settings, now, qty, repeated=reviewed is not None)
            if gate != "pass":
                why = "biaya impas melewati batas" if gate == "cost" else "pola hasil bersih negatif terkonfirmasi"
                return skip("Biaya" if gate == "cost" else "Prediksi", why + ".")
        if dahono.enabled():
            via_home = (prediction or {}).get("paired", {}).get("route") == "home"
            if not trigger or not prediction or not combined_enabled():
                return skip("DeepSeek", "Prediksi lokal tidak tersedia.", stop=True)
            if reviewed is None:
                data = dahono.indicators(row, trigger, history, book, prediction)
                result = await dahono.review(self.store, row, control.revision, trigger, data, now_ms())
                if result in ("veto", "pending"):
                    return skip("DeepSeek", "Veto DeepSeek." if result == "veto" else "Penilaian masih berlangsung.",
                                stop=result == "pending")
                if result not in ("no_key", "quota"):
                    # Recompute everything, including the book and local cap, after network latency.
                    fresh_control = self.store.snapshot(multi=True)
                    fresh_state = self.ledger.snapshot(now_ms())
                    if (not fresh_control.enabled or fresh_control.revision != control.revision
                            or fresh_state.market or fresh_state.pending or self.ledger.deferred()
                            or now_ms() > stamp + SIGNAL_MAX_MS):
                        return skip("Verifikasi ulang", "Status akun atau waktu sinyal berubah.", stop=True)
                    fresh_books = await self._prices(client, fresh_state)
                    return await self._entry(client, credentials, fresh_state, fresh_control, fresh_books,
                                             reviewed=(row, trigger, result, qty, prediction["horizon_minutes"], via_home),
                                             check=check)
            else:
                _, source_trigger, result, prior_qty, prior_horizon, prior_home = reviewed
                if (trigger != source_trigger or prediction["horizon_minutes"] != prior_horizon
                        or qty > prior_qty or via_home != prior_home):
                    return skip("Verifikasi ulang", "Parameter BUY berubah setelah DeepSeek.")
            reason += " DeepSeek setuju." if result == "approved" else " Cadangan AI lokal."
        if check:
            check.stage = "Reservasi"
        order = self.ledger.reserve(
            now, name, pair.kind, "BUY", qty, book.ask, reason,
            control.revision, signal_ms=stamp, bid=book.bid,
            pilot_end_ms=report["ends_ms"] if self.adaptive else None, trigger=trigger, prediction=prediction,
        )
        if check:
            check.status, check.reason = "passed", "Lolos verifikasi dan reservasi BUY."
        await self._send(client, credentials, order, until, recheck=recheck, check=check)
        await self.stops.arm(client, credentials)

    async def tick(self, client):
        try:
            await self._tick(client)
        except (sqlite3.Error, ValueError, ArithmeticError, OSError):
            self.turbo_recovery.previous = None
            raise

    async def _tick(self, client):
        control = self.store.snapshot(multi=True)
        state = self.ledger.snapshot(now_ms())
        self.busy = bool(state.pending or state.market)
        self.exit_due = None
        if state.pending and state.pending.reason == native_stops.REASON:
            try:
                protected = await self.stops.poll(client, venue.Credentials.from_env(), state, control)
            except (venue.VenueError, httpx.HTTPError, OSError, ValueError, ArithmeticError):
                self.turbo_recovery.previous = None
                if self.turbo_recovery.active(state):
                    self.ledger.latch_exit(state.market, turbo_exit.FAILED)
                raise
            if not protected:
                self.turbo_recovery.previous = None
                if self.turbo_recovery.active(state) and self.ledger.snapshot().market == state.market:
                    self.ledger.latch_exit(state.market, turbo_exit.FAILED)
                return
            state = self.ledger.snapshot(now_ms())
        elif state.pending:
            credentials = venue.Credentials.from_env()
            await self._reconcile(client, credentials, state.pending)
            if state.pending.side == "BUY":
                await self.stops.arm(client, credentials)
            return
        if not control.enabled:
            self.activity("paused", "Trading dijeda. Stop-limit di bursa tetap berlaku." if state.pending
                          else "Trading multi-koin dijeda termasuk SELL.")
            return
        credentials = venue.Credentials.from_env()
        if not state.market and (self.store.pending_order() or self.store.deferred_buy()
                                 or control.entry_cost > Decimal("0.80")):
            self.activity("error", "Selesaikan rekonsiliasi dan posisi BTC lama sebelum BUY.")
            return
        try:
            books = await self._prices(client, state)
        except (venue.VenueError, httpx.HTTPError, OSError, ValueError, ArithmeticError):
            self.turbo_recovery.previous = None
            if state.market:
                plan = self.ledger.hold(state)
                if self.turbo_recovery.active(state):
                    self.ledger.latch_exit(state.market, turbo_exit.FAILED)
                elif plan.recovery_active:
                    self.ledger.latch_exit(state.market, "Adaptive Recovery berakhir. Bid belum tersedia.")
                elif (plan.defer_until_ms is not None
                      or self.confirming_signal is not None and self.confirming_signal == state.last_signal_ms):
                    self.ledger.latch_exit(state.market, "Adaptive SELL berakhir. Bid belum tersedia.")
            raise
        _, loss, _ = limits(control, self.settings)
        bids = {n: b.bid for n, b in books.items()}
        if not state.holdings.keys() - books.keys():
            state = self.ledger.mark(now_ms(), bids, loss)
        elif state.market in bids:
            state = self.ledger.mark_partial(now_ms(), bids, loss)
        deferred = self.ledger.deferred()
        if state.market:
            try:
                await self._exit(client, credentials, state, control, books)
            finally:
                # A partial SELL may still leave a tradable balance after the fee reserve clears.
                if deferred:
                    pending = self.ledger.snapshot().pending
                    if not pending or pending.reason == native_stops.REASON:
                        await self._refresh_fees(client, credentials, deferred)
            await self.stops.arm(client, credentials)
        elif deferred:
            self.activity("waiting", "BUY dijeda sampai biaya transaksi sebelumnya terkonfirmasi.")
            await self._refresh_fees(client, credentials, deferred)
        else:
            await self._entry(client, credentials, state, control, books)
