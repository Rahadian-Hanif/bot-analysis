"""Read-only bridge from the 5m paper ranking to independently rechecked spot signals."""

import math
import sqlite3
import zlib
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import httpx

from .adaptive_model import assess
from .combined_exit import MOMENTUM_EXIT, momentum_exit
from .adaptive_paper import trial_config
from . import combined_models, combined_strategy, continuation
from .config import Settings
from .full_feed import _history, endpoint
from .full_models import _decode, _read, load_horizons
from .full_scanner import read_full_report
from .full_universe import Pair, eligible
from .horizon_paper import HorizonPaper
from .horizon_rules import enabled, opportunity, safe_size
from .live_exchange import MarketSnapshot, VenueError, _backoff
from .live_worker import FEE_RESERVE
from .market import Candle
from .scalping_paper import _expected_close
from .scanner_strategy import _depth_block, _fresh
from .strategy import analyze


HOLD_MS = 15 * 60_000
SIGNAL_MAX_MS = 60_000
TRAILING = Decimal("0.0015")
STRATEGIES = (
    ("full", "Full Market Scanner", "Crossover SMA di seluruh pasar USDT, 20 kandidat teratas dan 8 koin pantauan"),
    ("sma", "SMA 9/21", "Sinyal saat candle 5 dan 15 menit ditutup untuk semua pair USDT yang memenuhi syarat"),
    ("fast", "Scalping agresif", "SMA 5/13 pada candle 5 menit tertutup"),
    ("spike", "Volume Spike", "Lonjakan volume dan volatilitas dengan penembusan harga"),
    ("breakout", combined_strategy.BREAKOUT, "Penutupan 5 menit melewati harga tertinggi 20 candle sebelumnya, "
     "volume USDT naik dan minimal 2× median 20 candle"),
    ("trend", "Tren dinamis", "Pemulihan tren hanya untuk SMA 9/21 dan prediksi 30 menit atau lebih"),
    ("net", "AI Multi-Horizon", "Estimasi bersih 15, 30, 60, 120, 180 dan 240 menit sesuai model tersedia"),
    ("adaptive", "Adaptive Hold dan Recovery", "Evaluasi pertama pada menit ke-15 dan perpanjangan bersyarat"),
    ("confidence", "Keyakinan BUY", "Minimal 15 dari 25 pembanding untung, median dan estimasi bersih positif"),
    ("training", "Model hasil SELL", "Simulasi aturan jual pada candle 5 menit dengan biaya dan spread terkini"),
    ("cooldown", "Jeda setelah rugi", "BUY pada pair yang sama dijeda 30 menit setelah SELL rugi"),
    ("exit", "Adaptive SELL", "Konfirmasi satu candle untuk penurunan terbatas sebelum evaluasi 15 menit"),
    ("profit", "Profit Lock", "Target bersih 0,002 USDT pada bid dan volume terverifikasi. Proteksi rugi tetap utama."),
)


def pick(report: dict | None, now: int, *, cooldowns=None) -> dict | None:
    """Only consider an actual admission, not a displayed estimate or a past fill."""
    combined = bool(report and report.get("mode") == "combined" and combined_strategy.enabled())
    if (not report or (not combined and report.get("mode") != "paper") or report.get("status") not in {"running", "partial"}
            or not report.get("last_observed_ms") or not 0 <= now - report["last_observed_ms"] <= 25_000
            or not report["started_ms"] <= now < report["ends_ms"] - HOLD_MS):
        return None
    coverage = report.get("coverage") or {}
    signal = _expected_close(now, "5m")
    if (coverage.get("reason") or not coverage.get("ready") or not coverage.get("ticker_ms")
            or not signal < coverage["ticker_ms"] <= report["last_observed_ms"]
            or not 0 < now - signal <= SIGNAL_MAX_MS or signal < report["started_ms"]):
        return None
    for row in report["markets"]:
        minutes = row.get("horizon_minutes", 15)
        if row.get("continuation") is not None and (
            not combined or row["continuation"] is not True or not continuation.enabled()
            or row.get("trigger") != combined_strategy.BREAKOUT or minutes not in (30, 60, 120)
        ):
            continue
        if row.get("adaptive_cost") is not None:
            from .early_momentum import adaptive_enabled

            required, cap = row.get("required_rise_bps"), row.get("allowed_bps")
            if (row["adaptive_cost"] is not True or row.get("continuation") is not True or not adaptive_enabled()
                    or type(required) not in (int, float) or type(cap) not in (int, float)
                    or not 120 < required <= cap <= 135):
                continue
        allowed = (15, 30, 60, 120, 180, 240) if combined else (15, 30, 60, 120)
        if type(minutes) is not int or minutes not in allowed or now + minutes * 60_000 > report["ends_ms"]:
            continue
        if combined and (row.get("exit_trained") is not True or not combined_strategy.confident(row)
                         or (cooldowns or {}).get(row.get("market"), 0) > now
                         or (row.get("trigger") == combined_strategy.BREAKOUT and not combined_strategy.radar_enabled())
                         or row.get("trigger") not in combined_strategy.TRIGGERS or row.get("kind") not in (1, 3)
                         or now + minutes * 60_000 >= report["ends_ms"]):
            continue
        recovering = (combined and row.get("trigger") == "SMA 9/21" and minutes > 15
                      and row.get("dynamic_trend") is True)
        if (row.get("status") == "ready" and row.get("signal") == "BUY" and row.get("admitted") is True
                and not row.get("tracking_only") and row.get("signal_ms") == signal
                and (row.get("trend_up") is True or recovering)
                and row.get("regime") == "bullish" and row.get("volatility_ok") is True and row.get("neighbors") == 25
                and type(row.get("probability")) in (float, int) and 0.12 <= row["probability"] <= 1
                and type(row.get("estimated_net_usdt")) in (float, int)
                and math.isfinite(row["estimated_net_usdt"]) and row["estimated_net_usdt"] > 0):
            return row
    return None


def opportunity_report(directory: Path, now: int, *, history=False) -> dict | None:
    # Do not extend the pilot or activate an old candidate when the paired trial stops.
    if combined_strategy.enabled():
        from .combined_scan import read_report
        report = read_report(directory, now, history=history)
    else:
        report = HorizonPaper(directory).report(now)
    original = read_full_report(directory, now_ms=now)
    if (not report or not original or original.get("status") not in ("running", "partial")
            or (combined_strategy.enabled() and report["last_observed_ms"] != original["last_observed_ms"])
            or not original["started_ms"] <= report["started_ms"] <= now
            or report["ends_ms"] != original["ends_ms"]
            or report["coverage"].get("cutoff_ms") != original["coverage"].get("cutoff_ms")):
        return None
    return report


def display(directory: Path, now: int, *, cooldowns=None) -> dict:
    from . import live_aggressive, profit_live
    try:
        report = opportunity_report(directory, now, history=True) if enabled() else read_full_report(directory, now_ms=now)
        report = profit_live.ranked(report, profit_live.load(now), now)
        candidate = pick(report, now, cooldowns=cooldowns)
    except (OSError, sqlite3.Error, ArithmeticError, ValueError, KeyError, TypeError):
        report = candidate = None
    combined = enabled() and combined_strategy.enabled()
    strategies = list(STRATEGIES)
    if live_aggressive.enabled():
        strategies.append(("aggressive", live_aggressive.TRIGGER,
                           "BUY tambahan saat strategi utama tidak memilih pair. Volume ≥3×, minimal 3/15 untung, "
                           "total laba >1,2× rugi, impas ≤1,20%. Perlu sinyal pemantau aktif dan verifikasi worker."))
    return dict(candidate=candidate, opportunities_enabled=enabled(), coverage=(report or {}).get("coverage", {}),
                strategies=[dict(id=k, label=v, role=r) for k, v, r in strategies
                            if k != "breakout" or combined_strategy.radar_enabled()] if combined else [],
                last_decisions=(report or {}).get("last_decisions", []) if combined else [],
                scanner_ends_ms=(report or {}).get("ends_ms"), scanner_status=(report or {}).get("status"),
                last_observed_ms=(report or {}).get("last_observed_ms"))


async def candles(client: httpx.AsyncClient, pair: Pair, signal_ms: int) -> list[Candle]:
    response = await client.get(endpoint(pair, "klines"), params={
        "symbol": pair.symbol, "interval": "5m", "limit": 100, "endTime": signal_ms,
    }, headers={"Cache-Control": "no-cache"})
    if not response.is_success:
        raise VenueError("Menunggu konfirmasi candle dari Tokocrypto.", retry_after=_backoff(response))
    return _history(response.json(), signal_ms + 1, 100)


def confirm(
    directory: Path, settings: Settings, report: dict, row: dict, pair: Pair,
    book: MarketSnapshot, history: list[Candle], budget: Decimal, now: int, *, cooldowns=None, prediction=None, check=None,
) -> Decimal:
    """Re-evaluate the same frozen model using independent candles and the actual executable ask."""
    def reject(reason):
        if check:
            check.reject("Verifikasi scanner", reason)
        return Decimal(0)

    combined = combined_strategy.enabled()
    if combined and (not enabled() or report.get("mode") != "combined" or row.get("kind") != pair.kind
                     or type(row.get("kind")) is not int or not pair.rules):
        return reject("Jenis pasar atau mode scanner berbeda.")
    if row != pick(report, now, cooldowns=cooldowns) or row["market"] != pair.market:
        return reject("Kandidat tidak lagi terpilih.")
    if not eligible(pair, budget) or not 0 < budget <= 8:
        return reject("Pair atau nominal di luar batas spot.")
    if not _fresh(book, now):
        return reject("Bid atau ask tidak mutakhir.")
    if not book.account_can_trade:
        return reject("Perdagangan spot tidak tersedia.")
    if not history or history[-1].close_time != row["signal_ms"]:
        return reject("Waktu candle terakhir berbeda dari waktu sinyal.")
    cutoff = report["coverage"].get("cutoff_ms")
    if type(cutoff) is not int or not 0 < cutoff <= report["started_ms"]:
        return reject("Batas waktu pelatihan tidak valid.")
    try:
        model = _read(directory / "full-models.db", pair)
        if not model or model.get("status") != "ready":
            return reject("Model pair belum siap.")
        meta, estimator = _decode(model, cutoff)
    except (KeyError, TypeError, ValueError, sqlite3.Error, zlib.error):
        return reject("Model pair tidak dapat dibaca.")
    cfg = replace(
        trial_config(cutoff), started_ms=report["started_ms"], ends_ms=report["ends_ms"],
        order_limit=budget, fee_rate=settings.live_fee_rate, slippage=settings.slippage,
        max_rise_bps=settings.live_max_entry_rise_bps,
    )
    if enabled():
        minutes = row.get("horizon_minutes")
        allowed = (15, 30, 60, 120, 180, 240) if combined else (15, 30, 60, 120)
        if type(minutes) is not int or minutes not in allowed:
            return reject("Horizon di luar strategi.")
        try:
            scanned = Decimal(row["order_limit_usdt"])
            if not scanned.is_finite() or not 0 < scanned <= 8:
                return reject("Nominal scanner tidak valid.")
            cfg = replace(cfg, order_limit=min(scanned, budget))
            models = load_horizons(directory / "full-models.db", pair, cutoff) if combined or minutes > 15 else {}
            if combined:
                from .exit_learning import load_paths

                key = pair.market, pair.kind
                longer = combined_models.load_models(directory / combined_models.FILENAME, [key], cutoff)
                paths = load_paths(directory, [key], cutoff)
                learner = None
                if row.get("continuation") is True:
                    learner = continuation.Learner().current(cfg, now)
                    if learner is None:
                        return reject("Model momentum lanjutan belum tersedia.")
                decision = combined_strategy.evaluate(meta, estimator, {**(models or {}), **longer.get(key, {})},
                                                      history, cfg, book, market=pair.market, now=now,
                                                      exit_models=paths.get(key, {}), continuation_model=learner)
                if (not decision.get("exit_trained") or not combined_strategy.confident(decision)
                        or decision.get("continuation") is not row.get("continuation")
                        or decision.get("adaptive_cost") is not row.get("adaptive_cost")
                        or decision["trigger"] != row["trigger"] or decision["dynamic_trend"] != row["dynamic_trend"]
                        or decision["signal"] != "BUY" or decision["trend_up"] != row["trend_up"]):
                    return reject(decision.get("reason") if not decision.get("admitted") and decision.get("reason")
                                  else "Pemicu, tren, atau konfirmasi SELL berubah.")
            else:
                decision = opportunity(meta, estimator, models, history, cfg, book)
            limit = Decimal(decision["order_limit_usdt"])
        except (KeyError, TypeError, ArithmeticError, ValueError, sqlite3.Error, zlib.error):
            return reject("Evaluasi model atau data pasar tidak lengkap.")
        if not decision["admitted"]:
            return reject(decision.get("reason") or "Model lokal menolak BUY.")
        if decision["horizon_minutes"] != minutes or decision["signal_ms"] != row["signal_ms"]:
            return reject("Horizon atau waktu sinyal berubah.")
        if book.free_quote < limit or limit > budget:
            return reject("Saldo bebas atau batas risiko tidak mencukupi.")
        quantity = safe_size(book, limit, settings.stop_loss)
        if combined and prediction is not None and quantity:
            prediction.update({k: decision[k] for k in ("wins", "median_net_usdt", "estimated_net_usdt",
                                                         "horizon_minutes")}, observed_ms=now)
        return quantity or reject("Lot atau volume tidak cukup untuk BUY dan stop-loss.")
    if book.free_quote < budget or _depth_block(book, cfg):
        return Decimal(0)
    decision = assess(meta, history, cfg, book, scanner_estimator=estimator)
    if not decision["admitted"] or decision["signal_ms"] != row["signal_ms"]:
        return Decimal(0)
    return safe_size(book, budget, settings.stop_loss)


def exit_reason(state, book: MarketSnapshot, settings: Settings, now: int, history: list[Candle],
                *, check_time: bool = True) -> str | None:
    if state.exit_reason:
        return state.exit_reason
    lot = state.holdings[state.market]
    if state.halted:
        return "Ambang rugi harian tercapai."
    if lot.quantity * book.bid * (1 - FEE_RESERVE) <= lot.cost * (1 - min(settings.stop_loss, Decimal("0.03"))):
        return "Stop-loss posisi."
    if check_time and now >= state.opened_ms + HOLD_MS:
        return "Batas pegang 15 menit."
    if state.peak_bid and book.bid <= state.peak_bid * (1 - TRAILING):
        return "Bid turun 0,15% dari puncak yang menguntungkan."
    if (len(history) < 65 or history[-1].close_time != _expected_close(now, "5m")
            or history[-1].close_time <= state.opened_ms):
        return None
    closes = [bar.close for bar in history]
    if analyze(closes, 9, 21).signal == "SELL":
        return "Sinyal SELL SMA 9/21."
    if momentum_exit(closes):
        return MOMENTUM_EXIT
    return None
