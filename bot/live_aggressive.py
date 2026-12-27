"""Opt-in secondary entry. The observer supplies a hint, never an order."""
import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from math import isfinite

from . import adaptive_aggressive_model as model, adaptive_aggressive_store, combined_strategy
from .adaptive_paper import trial_config
from .buy_diagnostics import database
from .full_universe import eligible
from .horizon_rules import safe_size
from .scanner_strategy import _fresh
from .training_strategy import BAR_MS

TRIGGER = "Adaptive Aggressive"


def enabled():
    return os.getenv("LIVE_ADAPTIVE_AGGRESSIVE") == "on" and combined_strategy.enabled()


def candidate(report, now, cooldowns):
    if not enabled() or not report or report.get("mode") != "combined":
        return None
    signal = now // BAR_MS * BAR_MS - 1
    coverage = report.get("coverage") or {}
    stamp = report.get("last_observed_ms") or 0
    if (now - signal > 60_000 or report.get("status") not in ("running", "partial")
            or not report["started_ms"] <= signal or not 0 <= now - stamp <= 25_000
            or not coverage.get("ready") or coverage.get("reason")
            or not signal < (coverage.get("ticker_ms") or 0) <= stamp):
        return None
    data = adaptive_aggressive_store.read_report(now)
    if (data.get("status") != "running" or data.get("note") or data.get("paired_ms") != signal + 1
            or not signal < data["observed_ms"] <= now or now - data["observed_ms"] > 25_000):
        return None
    hint = data.get("latest") or {}
    name, minutes = hint.get("market"), hint.get("minutes")
    if (hint.get("trigger") != TRIGGER or hint.get("admitted") is not True
            or hint.get("signal_ms") != signal or hint.get("neighbors") != 15
            or type(hint.get("wins")) is not int or not 3 <= hint["wins"] <= 15
            or not isinstance(name, str) or not name.endswith("/USDT") or not name[:-5].isalnum()
            or cooldowns.get(name, 0) > now or type(minutes) is not int or minutes not in (15, 30, 60, 120)
            or now + minutes * 60_000 >= min(data["ends_ms"], report["ends_ms"])
            or any(r.get("market") == name and r.get("signal") == "SELL" for r in report["markets"])):
        return None
    return dict(market=name, signal_ms=signal, trigger=TRIGGER, horizon_minutes=minutes,
                wins=hint["wins"], neighbors=15, observer_end=data["ends_ms"])


def fit(settings, signal, now):
    """Independently reconstruct labels known strictly before this close."""
    cfg = replace(trial_config(signal), fee_rate=settings.live_fee_rate, slippage=settings.slippage,
                  max_rise_bps=min(Decimal(120), settings.live_max_entry_rise_bps),
                  stop_loss=min(Decimal(".03"), settings.stop_loss))
    try:
        with closing(sqlite3.connect(database().resolve().as_uri() + "?mode=ro", uri=True, timeout=.3)) as db:
            db.execute("PRAGMA query_only=ON")
            period, ends, observed, fee, slip = db.execute(
                "SELECT period,ends,observed,fee,slip FROM monitor WHERE id=1").fetchone()
            if (period <= signal < now < ends and 0 <= now - observed <= 45_000
                    and Decimal(fee) == cfg.fee_rate and Decimal(slip) == cfg.slippage):
                return cfg, model.train(db, period, signal)
    except (sqlite3.Error, OSError, ArithmeticError, ValueError, TypeError, KeyError):
        return None


def confirm(fitted, row, pair, book, history, cap, now, prediction, *, minute_trigger=None, check=None):
    def reject(stage, reason, *, near=None):
        if check:
            check.reject(stage, reason, near=near)
        return Decimal(0)

    if not enabled() or not fitted or not 0 < cap <= 8 or not eligible(pair, cap):
        return reject("Pasar", "Pair atau nominal tidak memenuhi aturan spot.")
    cfg, estimator = fitted
    signal = row["signal_ms"]
    minute = minute_trigger is not None
    context = now // BAR_MS * BAR_MS - 1 if minute else signal
    if minute:
        from . import live_turbo
        if (not live_turbo.enabled() or minute_trigger not in live_turbo.TRIGGERS
                or row.get("context_ms") != context or signal != now // 60_000 * 60_000 - 1
                or estimator.trained < 15):
            return reject("Turbo", "Konteks menit berubah atau model belum siap.")
    if row["market"] != pair.market or not 0 < now - signal <= 60_000 or estimator.cutoff != context:
        return reject("Sinyal", "Pair atau waktu sinyal tidak sesuai dengan model.")
    if not _fresh(book, now):
        return reject("Harga", "Bid dan ask belum valid atau kedaluwarsa.")
    if not book.account_can_trade:
        return reject("Akun", "Perdagangan spot tidak tersedia.")
    features = model.setup(history, context, minute_context=minute, check=check)
    if not features:
        return Decimal(0)
    if combined_strategy._trigger(history, [b.close for b in history], pair.market)[1] == "SELL":
        return reject("Sinyal", "Veto SELL pada candle terkonfirmasi.")
    verdict = estimator.predict(features, book, cfg, minute_context=minute)
    if not verdict["admitted"]:
        # Independent advisory sample only. The local model's rejection is final.
        # Keep this evidence local, never pass it to the external reviewer.
        near = None
        if (verdict.get("reason") == model.EDGE_REJECTION
                and type(verdict.get("neighbors")) is int and verdict["neighbors"] == 15
                and type(verdict.get("wins")) is int and 0 <= verdict["wins"] <= 15
                and type(verdict.get("estimate")) in (int, float) and isfinite(verdict["estimate"])):
            near = {k: verdict.get(k) for k in ("wins", "neighbors", "estimate", "minutes")}
        return reject("AI lokal", verdict["reason"], near=near)
    if ((not minute and verdict["minutes"] != row["horizon_minutes"])
            or verdict["neighbors"] != 15 or not 3 <= verdict["wins"] <= 15
            or not isfinite(verdict["estimate"]) or verdict["estimate"] <= 0):
        return reject("AI lokal", "Horizon, pembanding atau estimasi neto tidak terkonfirmasi.")
    limit = min(cap, Decimal(verdict["budget"]))
    if limit < 6 or book.free_quote < limit:
        return reject("Dana", "Nominal atau USDT bebas tidak mencukupi.")
    qty = safe_size(book, limit, cfg.stop_loss)
    if qty:
        scale = float(limit / Decimal(verdict["budget"]))
        prediction.update(wins=verdict["wins"], neighbors=15, horizon_minutes=verdict["minutes"],
                          observed_ms=now, volatility_bps=features["volatility_pct"] * 100,
                          estimated_net_usdt=verdict["estimate"] * scale,
                          median_net_usdt=verdict["median"] * scale)
    return qty or reject("Ukuran", "Lot atau volume tidak cukup untuk BUY dan stop-loss.")
