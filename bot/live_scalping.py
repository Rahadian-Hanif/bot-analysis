"""Opt-in BTC scalp collection with the existing live order executor."""

import asyncio
import logging
import sqlite3
from dataclasses import replace
from datetime import datetime
from decimal import Decimal

import httpx

from .config import Settings
from .live_entry_cost import estimate_entry_cost
from .live_exchange import Credentials, MarketSnapshot, read_market
from .live_store import (
    SCALPING_DUST_FRACTION, SCALPING_DUST_MAX_USDT, SCALPING_PILOT_MAX_DAILY_BUYS,
    SCALPING_PILOT_MAX_DAILY_LOSS, SCALPING_PILOT_MAX_ORDER, LiveDecision, LiveState, LiveStore,
)
from .live_worker import (
    BALANCE_MISMATCH, ENTRY_COST_LIMIT, FEE_RESERVE, JAKARTA, SPOT_UNAVAILABLE, STALE_QUOTE, ZERO,
    LiveWorker, _position, _size, _valid_quote, now_ms, propose_order,
)
from .scalping_ai_live_data import ScalpingFeatures, ScalpingOpenBuy, scalping_features
from .scalping_paper import _FAST_INTERVAL, _TREND_INTERVAL, _SignalFeed
from .scalping_store import MAX_HOLD_MINUTES, QUOTE_INTERVAL_SECONDS
from .strategy import Analysis


_HOLD_MS = MAX_HOLD_MINUTES * 60_000
_BPS = Decimal(10_000)
logger = logging.getLogger(__name__)


def _day(timestamp_ms: int) -> str:
    return datetime.fromtimestamp(timestamp_ms / 1000, JAKARTA).date().isoformat()


def _gap(analysis: Analysis) -> Decimal:
    return _BPS * (analysis.fast_ma_value / analysis.slow_ma_value - 1)


def _owned_position_open(owner: ScalpingOpenBuy, market: MarketSnapshot) -> bool:
    if owner.remaining_qty <= ZERO:
        return False
    # A sizeable portion can temporarily be under the exchange minimum. It
    # remains open and never authorizes a new BUY until it is sold.
    return not (
        owner.has_sell and owner.remaining_qty <= owner.executed_qty * SCALPING_DUST_FRACTION
        and owner.remaining_qty * market.bid <= SCALPING_DUST_MAX_USDT
        and not _size(owner.remaining_qty / (1 + FEE_RESERVE), market.bid, market)
    )


def _baseline_dust(state: LiveState, market: MarketSnapshot) -> bool:
    return (
        state.quantity * market.bid <= SCALPING_DUST_MAX_USDT and state.entry_cost <= SCALPING_DUST_MAX_USDT
        and not _size(state.quantity / (1 + FEE_RESERVE), market.bid, market)
    )


def _scalp_sale_balance(owner: ScalpingOpenBuy, state: LiveState, market: MarketSnapshot) -> Decimal:
    # Earlier bot dust can round into a later SELL, but only up to the same
    # amount the label builder can allocate without mixing material positions.
    dust_allowance = min(owner.executed_qty * SCALPING_DUST_FRACTION, SCALPING_DUST_MAX_USDT / market.bid)
    return min(state.quantity, owner.remaining_qty + dust_allowance)


class ScalpingLiveWorker(LiveWorker):
    """Use one shared order ledger and service for the baseline and the pilot."""

    def __init__(self, store: LiveStore, settings: Settings, *, collect: bool):
        super().__init__(store, settings)
        self.collect = collect
        self.activated_ms = now_ms()
        self.feed = _SignalFeed()
        self.scalp_signal_checked = 0
        self.exit_due_ms: int | None = None
        self.shadow_task: asyncio.Task[None] | None = None
        from .scalping_ai import ScalpingShadow

        self.shadow = ScalpingShadow(store)

    def poll_delay(self) -> float:
        if not self.collect and self.exit_due_ms is None:
            return super().poll_delay()
        delay = min(self.settings.poll_seconds, QUOTE_INTERVAL_SECONDS)
        if self.exit_due_ms is None:
            return delay
        remaining = (self.exit_due_ms - now_ms()) / 1000
        return min(delay, remaining) if remaining > 0 else delay

    def protective_quantity(self, state: LiveState, market: MarketSnapshot) -> Decimal:
        owner = self.store.scalping_entry()
        if owner is None or owner.remaining_qty <= ZERO:
            return state.quantity
        return _scalp_sale_balance(owner, state, market)

    async def trade_candle(
        self, client: httpx.AsyncClient, credentials: Credentials, state: LiveState, market: MarketSnapshot | None,
    ) -> None:
        if state.quantity > ZERO and market is None:
            market = await read_market(client, credentials)
        owner = self.store.scalping_entry()
        owned = owner is not None and state.quantity > ZERO and (
            market is None or _owned_position_open(owner, market)
        )
        self.exit_due_ms = ((owner.opened_ms or owner.created_ms) + _HOLD_MS) if owned else None
        if not owned and not self.collect:
            await super().trade_candle(client, credentials, state, market)
            return
        if not owned and state.quantity > ZERO and market is not None:
            sellable = _size(state.quantity / (1 + FEE_RESERVE), market.bid, market)
            if owner is None and not _baseline_dust(state, market):
                if sellable:
                    await super().trade_candle(client, credentials, state, market)
                else:
                    self.activity("waiting", "Pilot menunggu posisi SMA lama bisa dijual.")
                return
            if owner is not None and sellable:
                self.activity("error", "Sisa BTC gabungan bisa dijual. BUY pilot menunggu rekonsiliasi saldo.")
                return

        checked_at = now_ms()
        due = self.exit_due_ms is not None and checked_at >= self.exit_due_ms
        if not owned:
            if not self.collect or state.buy_paused:
                self.activity("waiting", "BUY pilot dijeda.")
                return
            if self.store.daily_buy_orders(checked_at) >= SCALPING_PILOT_MAX_DAILY_BUYS:
                self.activity("waiting", "Batas BUY pilot tercapai. Bot menunggu hari WIB berikutnya.")
                return
            if not await self._find_signal(client, checked_at):
                return

        if market is None:
            market = await read_market(client, credentials)
        if not market.account_can_trade or not _valid_quote(market) or market.free_base < state.quantity:
            reason = SPOT_UNAVAILABLE if not market.account_can_trade else (
                STALE_QUOTE if not _valid_quote(market) else BALANCE_MISMATCH
            )
            self.activity("error", reason)
            return

        current = self.store.snapshot()
        position = _position(current)
        if current.revision != state.revision or position != _position(state):
            return
        checked_at = now_ms()
        day = _day(checked_at)
        equity = current.realized_pnl + current.quantity * market.bid * (1 - FEE_RESERVE) - current.entry_cost
        current = self.store.start_day(day, equity)
        if current.revision != state.revision or position != _position(current):
            return
        loss_limit = min(current.daily_loss_limit(self.settings.max_daily_loss_quote), SCALPING_PILOT_MAX_DAILY_LOSS)
        if current.day_start_equity is not None and equity <= current.day_start_equity - loss_limit:
            self.store.halt_for_day(day, expected_revision=current.revision)
            current = self.store.snapshot()
            if current.revision != state.revision or position != _position(current):
                return

        # Loss and timed exits may proceed immediately even without candle data.
        due = due or (self.exit_due_ms is not None and now_ms() >= self.exit_due_ms)
        if owned and not (due or current.daily_halted):
            await self.feed.refresh(client, now_ms())
        checked_at = now_ms()
        if _day(checked_at) != day or not _valid_quote(market):
            return
        signal_ms, signal = self._fresh_signal(checked_at)
        due = due or (self.exit_due_ms is not None and checked_at >= self.exit_due_ms)
        force_sell = owned and (due or current.daily_halted)
        if owned:
            signal = "SELL" if force_sell or signal == "SELL" else "HOLD"
        elif signal != "BUY":
            self.activity("waiting", "Menunggu sinyal BUY scalping sesuai tren 15 menit.")
            return
        if not force_sell and signal_ms is not None and signal_ms <= self.scalp_signal_checked:
            signal_ms, signal = None, "HOLD"
        if not owned and (signal_ms is None or signal != "BUY"):
            return

        pilot_state = replace(
            current,
            order_limit=min(current.order_limit, SCALPING_PILOT_MAX_ORDER),
            max_daily_buy_orders=min(current.max_daily_buy_orders, SCALPING_PILOT_MAX_DAILY_BUYS)
            if current.max_daily_buy_orders is not None else SCALPING_PILOT_MAX_DAILY_BUYS,
            max_daily_loss=loss_limit,
        )
        candidate, reason = propose_order(
            pilot_state, signal, market, self.settings, daily_buy_orders=self.store.daily_buy_orders(checked_at),
        )
        if candidate is None:
            if signal_ms is not None:
                self.scalp_signal_checked = signal_ms
            self.activity("waiting", reason)
            return

        features = entry_cost = None
        if candidate.side == "BUY":
            if signal_ms is None or signal_ms <= current.buy_resumed_since_ms:
                return
            self.scalp_signal_checked = signal_ms
            entry_cost = estimate_entry_cost(
                bid=market.bid, ask=market.ask, fee_rate=self.settings.live_fee_rate,
                slippage=self.settings.slippage, max_rise_bps=self.settings.live_max_entry_rise_bps,
            )
            if not entry_cost.within_limit or market.ask_quantity is None or market.ask_quantity < candidate.quantity:
                reason = ENTRY_COST_LIMIT if not entry_cost.within_limit else "Volume ask tidak cukup untuk BUY pilot."
                self.store.record_decision(LiveDecision(signal_ms, "BUY", "SKIP", reason, entry_cost=entry_cost))
                self.activity("waiting", reason)
                return
            features = scalping_features(
                signal_ms, checked_at, market, _gap(self.feed.confirmed[_FAST_INTERVAL][1]),
                _gap(self.feed.confirmed[_TREND_INTERVAL][1]),
            )
            reason = "BUY pilot scalping lolos sinyal 5 menit, tren 15 menit, dan batas risiko."
        elif owned:
            maximum = _scalp_sale_balance(owner, current, market) / (1 + FEE_RESERVE)
            if market.bid_quantity is not None:
                maximum = min(maximum, market.bid_quantity)
            quantity = _size(min(candidate.quantity, maximum), market.bid, market)
            if quantity <= ZERO:
                self.activity("waiting", "SELL pilot menunggu bid yang memenuhi ukuran minimum.")
                return
            candidate = replace(candidate, quantity=quantity)
            if due and not current.daily_halted:
                reason = "Batas pegang 15 menit tercapai. Bot mencoba SELL pilot."
        else:
            return

        created = now_ms()
        if _day(created) != day or not _valid_quote(market):
            return
        # Protective and overdue exits get a fresh reservation time so a zero-fill
        # IOC can retry after reconciliation without reusing a client order ID.
        if candidate.side == "SELL" and (force_sell or signal_ms is None):
            signal_ms, signal = created, "SELL"
        if signal_ms is None:
            return
        if signal_ms != created:
            self.scalp_signal_checked = signal_ms
        order = self.store.claim_order(
            side=candidate.side, candle_close=signal_ms, price=candidate.price, quantity=candidate.quantity,
            expected_revision=current.revision, created_ms=created, expected_position=position,
            decision=LiveDecision(signal_ms, signal, candidate.side, reason, entry_cost=entry_cost),
            scalping_features=features,
        )
        if order is not None:
            try:
                await self.send(
                    client, credentials, order, quote_expires_ms=market.quote_expires_ms,
                    expected_revision=current.revision, signal_ms=signal_ms,
                )
            finally:
                # Keep shadow inference off the order submission path.
                if features is not None and (self.shadow_task is None or self.shadow_task.done()):
                    self.shadow_task = asyncio.create_task(self._score_shadow(features))

    def _fresh_signal(self, checked_at: int) -> tuple[int | None, str]:
        _, (signal_ms, signal), _ = self.feed.signals(checked_at, self.activated_ms)
        return signal_ms, signal

    async def _find_signal(self, client: httpx.AsyncClient, checked_at: int) -> bool:
        await self.feed.refresh(client, checked_at)
        signal_ms, signal = self._fresh_signal(now_ms())
        if signal == "BUY" and signal_ms is not None and signal_ms > self.scalp_signal_checked:
            return True
        self.activity("waiting", "Menunggu sinyal BUY scalping sesuai tren 15 menit.")
        return False

    async def _score_shadow(self, features: ScalpingFeatures) -> None:
        try:
            score = await asyncio.wait_for(asyncio.to_thread(self.shadow.score, features), timeout=1)
            logger.info("Scalping shadow at %s: %s", features.signal_ms, score.status)
        except (OSError, ValueError, ArithmeticError, TimeoutError, sqlite3.Error) as error:
            logger.warning("Skor bayangan scalping tidak tersedia (%s)", type(error).__name__)
