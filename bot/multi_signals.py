"""Read-only bridge from the 5m paper ranking to independently rechecked spot signals."""

import math
import sqlite3
import zlib
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import httpx

from .adaptive_model import assess, _features, _trend_gap
from .adaptive_paper import trial_config
from .config import Settings
from .full_feed import _history, endpoint
from .full_models import _decode, _read
from .full_scanner import read_full_report
from .full_universe import Pair, eligible
from .live_exchange import MarketSnapshot, VenueError, _backoff
from .live_worker import FEE_RESERVE, _size
from .market import Candle
from .scalping_paper import _expected_close
from .scanner_strategy import _depth_block, _fresh
from .strategy import analyze


HOLD_MS = 15 * 60_000
SIGNAL_MAX_MS = 60_000
TRAILING = Decimal("0.0015")


def pick(report: dict | None, now: int) -> dict | None:
    """Only consider an actual admission, not a displayed estimate or a past fill."""
    if (not report or report.get("mode") != "paper" or report.get("status") not in {"running", "partial"}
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
        if (row.get("status") == "ready" and row.get("signal") == "BUY" and row.get("admitted") is True
                and not row.get("tracking_only") and row.get("signal_ms") == signal and row.get("trend_up") is True
                and row.get("regime") == "bullish" and row.get("volatility_ok") is True and row.get("neighbors") == 25
                and type(row.get("probability")) in (float, int) and 0.12 <= row["probability"] <= 1
                and type(row.get("estimated_net_usdt")) in (float, int)
                and math.isfinite(row["estimated_net_usdt"]) and row["estimated_net_usdt"] > 0):
            return row
    return None


def display(directory: Path, now: int) -> dict:
    try:
        report = read_full_report(directory, now_ms=now)
        candidate = pick(report, now)
    except (OSError, sqlite3.Error, ArithmeticError, ValueError, KeyError, TypeError):
        report = candidate = None
    return dict(candidate=candidate, coverage=(report or {}).get("coverage", {}),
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
    book: MarketSnapshot, history: list[Candle], budget: Decimal, now: int,
) -> Decimal:
    """Re-evaluate the same frozen model using independent candles and the actual executable ask."""
    if (row != pick(report, now) or row["market"] != pair.market or not eligible(pair, budget)
            or not _fresh(book, now) or not book.account_can_trade or not 0 < budget <= 8
            or book.free_quote < budget or not history or history[-1].close_time != row["signal_ms"]):
        return Decimal(0)
    cutoff = report["coverage"].get("cutoff_ms")
    if type(cutoff) is not int or not 0 < cutoff <= report["started_ms"]:
        return Decimal(0)
    try:
        model = _read(directory / "full-models.db", pair)
        if not model or model.get("status") != "ready":
            return Decimal(0)
        meta, estimator = _decode(model, cutoff)
    except (KeyError, TypeError, ValueError, zlib.error):
        return Decimal(0)
    cfg = replace(
        trial_config(cutoff), started_ms=report["started_ms"], ends_ms=report["ends_ms"],
        order_limit=budget, fee_rate=settings.live_fee_rate, slippage=settings.slippage,
        max_rise_bps=settings.live_max_entry_rise_bps,
    )
    if _depth_block(book, cfg):
        return Decimal(0)
    decision = assess(meta, history, cfg, book, scanner_estimator=estimator)
    if not decision["admitted"] or decision["signal_ms"] != row["signal_ms"]:
        return Decimal(0)
    size = _size(budget / (book.ask * (1 + FEE_RESERVE)), book.ask, book)
    # Must be possible to sell the purchased lot without drawing on any other coins.
    net_qty = size * (1 - FEE_RESERVE)
    at_stop = book.bid * (1 - min(settings.stop_loss, Decimal("0.03")))
    if not size or not book.bid_quantity or book.bid_quantity < size or not book.ask_quantity or book.ask_quantity < size:
        return Decimal(0)
    # At a stop, the next available bid must lie on an actual exchange tick.
    if book.price_tick <= 0 or at_stop < book.price_min:
        return Decimal(0)
    at_stop -= (at_stop - book.price_min) % book.price_tick
    if not _size(net_qty / (1 + FEE_RESERVE), at_stop, book):
        return Decimal(0)
    if net_qty * book.bid * (1 - FEE_RESERVE) <= size * book.ask * (1 - min(settings.stop_loss, Decimal("0.03"))):
        return Decimal(0)
    return size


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
    features = _features(closes, _trend_gap(closes, history[-1].close_time + 1))
    if features[0] <= -20 or features[2] < -features[3] / 2:
        return "Tren melemah atau momentum 5 menit turun 0,2%."
    return None
