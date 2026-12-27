"""Isolated forward paper fills for the two USDT strategies. No order or storage I/O."""

from decimal import Decimal
from types import SimpleNamespace

from .aggressive_paper_market import _MAX_BOOK_AGE_MS
from .combined_exit import MOMENTUM_EXIT, TARGET, defer_momentum
from .combined_strategy import FAST_TRIGGERS
from .horizon_rules import recovery_ok, safe_size
from .live_store import SCALPING_DUST_FRACTION, SCALPING_DUST_MAX_USDT
from .live_worker import FEE_RESERVE, _size
from .multi_hold import (
    COMBINED_STAGES, FAST_EXIT, MINUTE, REVIEW_GRACE_MS, Hold, current_history,
    estimated_exit, rising, supports_deferral,
)
from .multi_ledger import _day
from .multi_signals import exit_reason
from .scalping_paper import _expected_close
from .scanner_strategy import _fresh


def portfolio():
    """One independent JSON state per arm. Only the sold portion realizes PnL."""
    return dict(buys=0, sells=0, wins=0, net="0", today="0", drawdown="0", peak="0",
                position=None, open_net=None, last=None, blocked=None, dust={}, cooldowns={},
                day=None, carry="0", halted=False, last_signal_ms=0, tick_ms=0)


def _quote(book, now, since):
    return (book is not None and _fresh(book, now)
            and since <= book.quote_expires_ms - _MAX_BOOK_AGE_MS <= now)


def _mark(state, net, limit):
    state["open_net"] = str(net) if state["position"] else None
    equity = Decimal(state["net"]) + net
    peak = max(Decimal(state["peak"]), equity)
    state["peak"] = str(peak)
    state["drawdown"] = str(max(Decimal(state["drawdown"]), peak - equity))
    if Decimal(state["today"]) + net <= -limit:
        state["halted"] = True


def _enter(state, now, config, books, candidates, limit):
    signal = _expected_close(now, "5m")
    if (signal <= state["last_signal_ms"] or not config.started_ms <= signal + 1 <= now
            or now - signal > MINUTE or now + 15 * MINUTE > config.ends_ms):
        return
    for row in candidates:
        name, horizon = row["market"], row["minutes"]
        if (row["signal_ms"] != signal or row.get("admitted", True) is not True
                or not name.endswith("/USDT") or not name[:-5].isalnum()
                or horizon not in COMBINED_STAGES or row.get("risk") == "high"
                or now + horizon * MINUTE > config.ends_ms):
            continue
        if name in state["cooldowns"]:
            state["blocked"] = f"{name} masih dalam jeda setelah rugi."
            continue
        book = books.get(name)
        if not _quote(book, now, signal + 1):
            state["blocked"] = f"Menunggu harga baru untuk {name}."
            continue
        cap = Decimal(str(row["budget"]))
        maximum = 6 if row.get("risk") == "medium" else 8
        if not cap.is_finite() or not 0 < cap <= min(maximum, config.order_limit):
            continue
        size = safe_size(book, cap, config.stop_loss)
        if not size:
            state["blocked"] = f"Volume atau lot {name} tidak memadai."
            continue
        # BUY fee in base, SELL fee in quote. The reserve only constrains size.
        quantity = size * (1 - config.fee_rate)
        cost = size * book.ask * (1 + config.slippage)
        if cost > cap or Decimal(state["today"]) + quantity * book.bid * (1 - FEE_RESERVE) - cost <= -limit:
            state["blocked"] = "Biaya awal melewati sisa anggaran atau ambang rugi harian."
            continue
        state.update(buys=state["buys"] + 1, last_signal_ms=signal, blocked=None, position=dict(
            market=name, opened_ms=now, signal_ms=signal, minutes=15, horizon=horizon,
            quantity=str(quantity), cost=str(cost), ask=str(book.ask), budget=str(cap),
            trigger=row.get("trigger"), reason=row.get("reason"), peak_bid=None,
            wins=row.get("wins"), estimate=row.get("estimate"),
            recovery=False, defer_until_ms=None, confirming=False, pending=None,
        ))
        return


def _review(p, plan, now, book, config, history, lot, net, basis, halted, aggressive):
    """Check protective SELLs before attempting to extend an existing position."""
    opened = p["opened_ms"]
    deadline = plan.deadline(opened)
    peak = Decimal(p["peak_bid"] or 0)
    view = SimpleNamespace(market=p["market"], holdings={p["market"]: lot}, halted=halted,
                           opened_ms=opened, peak_bid=peak, exit_reason=p["pending"])
    if not current_history(history, now):
        history = []
    reason = exit_reason(view, book, config, now, history, check_time=False)
    if reason and (p["pending"] or reason not in ("Sinyal SELL SMA 9/21.", MOMENTUM_EXIT)):
        return reason
    if p["confirming"] and not history:
        return "Konfirmasi momentum tidak tersedia."
    p["confirming"] = False
    if plan.defer_until_ms is not None:
        if (now >= plan.defer_until_ms or not recovery_ok(net, basis)
                or not supports_deferral(history, now)):
            return "Konfirmasi Adaptive SELL berakhir."
        return None
    if plan.recovery_active:
        if not history or net is None or net <= 0 and not recovery_ok(net, basis):
            return "Batas pemulihan 0,5% atau data tren tidak memadai."
    elif plan.minutes > 15 and (net is None or net <= 0):
        return "Perpanjangan berakhir karena laba atau volume tidak memadai."
    if reason and now < deadline and plan.minutes == 15:
        if (reason == MOMENTUM_EXIT and defer_momentum(
                [bar.close for bar in history], plan.horizon_minutes, net, basis)):
            p["confirming"] = True
            return None
        if (reason == "Sinyal SELL SMA 9/21." and plan.exit_policy == "adaptive"
                and net is not None and net < 0 and plan.can_recover(net, basis)
                and supports_deferral(history, now)):
            p["defer_until_ms"] = deadline
            return None
    if reason:
        return reason
    if net is not None and net >= TARGET:
        # Control takes the live fast lock. The experiment may trail a rising
        # move, with the same 0.15% peak protection and a fixed outer deadline.
        if not aggressive or not rising(history, now):
            return FAST_EXIT
        p["peak_bid"] = str(max(peak, book.bid))
    if now < deadline:
        return None
    nxt = plan.next_minutes(opened)
    if (nxt and now <= deadline + REVIEW_GRACE_MS and net is not None
            and (net > 0 or plan.can_recover(net, basis)) and rising(history, now)):
        p.update(minutes=nxt, recovery=net <= 0)
        return None
    return f"Batas pegang {plan.minutes} menit."


def _settle(state, now, book, lot, net, basis, reason, limit):
    p = state["position"]
    sold = _size(lot.quantity / (1 + FEE_RESERVE), book.bid, book)
    residual = lot.quantity - sold
    if residual > lot.quantity * SCALPING_DUST_FRACTION or residual * book.bid > SCALPING_DUST_MAX_USDT:
        p["pending"] = reason
        state.update(open_net=None, blocked="Sisa lot terlalu besar untuk menutup posisi.")
        return
    if residual:
        dust = state["dust"].setdefault(p["market"], dict(quantity="0", cost="0"))
        dust["quantity"] = str(Decimal(dust["quantity"]) + residual)
        dust["cost"] = str(Decimal(dust["cost"]) + (lot.cost - basis))
    if net < 0:
        state["cooldowns"][p["market"]] = now + 30 * MINUTE
    state.update(sells=state["sells"] + 1, wins=state["wins"] + int(net > 0),
                 last_signal_ms=_expected_close(now, "5m"),
                 net=str(Decimal(state["net"]) + net), today=str(Decimal(state["today"]) + net),
                 last=dict(market=p["market"], opened_ms=p["opened_ms"], closed_ms=now,
                           hold_minutes=(now - p["opened_ms"]) / MINUTE, net=str(net), reason=reason,
                           ask=p["ask"], bid=str(book.bid), sold=str(sold), basis=str(basis),
                           trigger=p["trigger"], signal_ms=p["signal_ms"], legacy_time=False,
                           horizon_minutes=p["horizon"], horizon=p["horizon"], available_ms=now,
                           net_usdt=float(net), cost_usdt=float(basis), return_pct=float(100 * net / basis),
                           wins=p["wins"], estimate_usdt=p["estimate"]),
                 position=None)
    _mark(state, Decimal(0), limit)


def step(state, now, config, books, candles, candidates, *, aggressive):
    """Process one public tick. Never re-enter on an exit tick or replay an older close."""
    if now <= state["tick_ms"]:
        return
    state.update(tick_ms=now, blocked=None)
    day = _day(now)
    if day != state["day"]:
        # A gain carried through midnight is not extra loss budget for the new
        # day. A missing prior mark must not extend the daily loss allowance.
        carry = max(Decimal(0), Decimal(state["open_net"] or 0))
        state.update(day=day, today="0", carry=str(carry), halted=False)
    state["cooldowns"] = {n: t for n, t in state["cooldowns"].items() if t > now}
    limit = min(config.max_daily_loss, Decimal(1)) - Decimal(state["carry"])
    if not state["position"]:
        if state["halted"]:
            state["blocked"] = "Ambang rugi harian tercapai."
            return
        _enter(state, now, config, books, candidates, limit)
        if not state["position"]:
            return
    p = state["position"]
    name, opened = p["market"], p["opened_ms"]
    book = books.get(name)
    maximum = min(120, p["horizon"]) if aggressive else 240
    end = min(config.ends_ms, opened + maximum * MINUTE)
    policy = "fast" if not aggressive and p["trigger"] in FAST_TRIGGERS else "adaptive"
    plan = Hold(minutes=p["minutes"], pilot_end_ms=end, recovery_enabled=True,
                recovery_active=p["recovery"], exit_policy=policy, horizon_minutes=p["horizon"],
                defer_until_ms=p["defer_until_ms"])
    if not _quote(book, now, opened if now != opened else p["signal_ms"] + 1):
        if not p["pending"] and (now >= plan.deadline(opened) or plan.recovery_active
                                  or plan.defer_until_ms or p["confirming"]):
            p["pending"] = "Batas waktu atau pemulihan berakhir tanpa bid."
        state.update(blocked=f"Menunggu bid baru untuk {name}.", open_net=None)
        return
    lot = SimpleNamespace(quantity=Decimal(p["quantity"]), cost=Decimal(p["cost"]))
    settings = SimpleNamespace(live_fee_rate=config.fee_rate, slippage=config.slippage)
    net, basis = estimated_exit(lot, book, settings)
    if net is not None:
        _mark(state, net, limit)
    else:
        # Even with too little depth for a fill, never ignore a breached risk limit.
        if Decimal(state["today"]) + lot.quantity * book.bid * (1 - FEE_RESERVE) - lot.cost <= -limit:
            state["halted"] = True
        state.update(open_net=None, blocked=f"Volume bid atau lot {name} tidak memadai.")
    if now == opened:
        return
    reason = _review(p, plan, now, book, config, candles.get(name, []), lot, net, basis,
                     state["halted"], aggressive)
    if not reason:
        return
    if net is None:
        p["pending"] = reason
        return
    _settle(state, now, book, lot, net, basis, reason, limit)
